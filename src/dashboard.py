"""Market chart and order dashboard, with optional offline Mock API replay.

The monitor collects production market data in a separate process. Order routes
delegate to the independent localhost trade API. Configuration-selected Mock instead supplies a local broker and a fresh
isolated database; no monitor process or broker credentials are needed.

The page re-fetches once a minute, which matches how often the monitor has
anything new.

``/api/state`` includes independent market-health information and the legacy
``stale_minutes`` field. ``health_watchdog`` supervises data and service progress
without a browser; read-only ``/api/health`` never refreshes service heartbeats.

::

    /opt/homebrew/Caskroom/miniconda/base/bin/conda run -n tss python \
        src/dashboard.py --code TMFR1 --port 8765
"""

from __future__ import annotations

import argparse
import hashlib
import os
import sqlite3
import sys
import time
from collections import OrderedDict
from threading import Lock
from functools import wraps
from contextlib import asynccontextmanager, nullcontext
from pathlib import Path

import pandas as pd
from fastapi import FastAPI, HTTPException, Query, Request
from typing import Literal

from pydantic import BaseModel, Field, StrictBool
from fastapi.responses import HTMLResponse, Response
from fastapi.staticfiles import StaticFiles

sys.path.insert(0, str(Path(__file__).resolve().parent))

import db
import market_clock
import market_health as mh
import session_bars as sb
import snr_core as snr
import gap_zones
from supertrend import confirmed_supertrend
import indicator_coverage as coverage
from supertrend_ai import confirmed_supertrend_ai, DEFAULTS as SUPERTREND_AI_DEFAULTS
import trendline as tl
import trading
from service_control import ServiceControl, run_server
from runtime_config import RuntimeConfig, DEFAULT_RUNTIME
from dashboard_config import DashboardConfig
from dashboard_trend_speed import TIMEFRAMES as TREND_SPEED_TIMEFRAMES, load_chart as load_trend_speed_chart
from trade_client import TradeClient, command_id
from latency_trace import LatencyRecorder, identity, order_link, trace_scope
from starlette.concurrency import run_in_threadpool
from trading_models import (OrderIn, TradeLevelsIn, TradeCurveIn, TradeCurveSelectionIn,
                            TradeRiskSettingsIn, ContractSubscriptionIn, CurveEntryIn, ExternalPositionIn, PositionActionIn, CorePositionActionIn,
                            SwingPositionActionIn)
from mock_routes import router as mock_router
from order_routes import create_router as create_order_router, mock_command

WEB_DIR = Path(__file__).resolve().parent / "web"
LWC_BUNDLE = WEB_DIR / "lightweight-charts.standalone.production.js"
LWC_VERSION = "5.2.1"
LWC_URL = (
    "https://cdn.jsdelivr.net/npm/lightweight-charts@"
    f"{LWC_VERSION}/dist/lightweight-charts.standalone.production.js"
)

UP_COLOR = "#20ca26"
DOWN_COLOR = "#e92929"
TRENDLINE_COLOR = "#f5c542"
Timeframe = Literal["1m", "5m", "15m", "1h"]
TIMEFRAME_MINUTES = {"1m": 1, "5m": 5, "15m": 15, "1h": 60}

# ``_load`` re-reads every minute bar and resamples, so one browser poll hitting
# four endpoints would do that work four times over.  The monitor only has
# something new once a minute; five seconds is enough to collapse a poll's worth
# of requests into a single read while never showing a stale price.
_LOAD_TTL_SECONDS = 5.0
_LOAD_CACHE: dict[tuple[str, int], tuple[float, object]] = {}
_AI_CACHE = OrderedDict()
_AI_CACHE_LOCK = Lock()

CONFIG = {"code": "TMFR1", "db_path": db.DEFAULT_DB_PATH, "days": 30}
_TREND_SPEED_CALENDAR = mh.CalendarCache()
_TREND_SPEED_CALENDAR_LOCK = Lock()
_TRADING_SERVICE: trading.TradingService | TradeClient | None = None


@asynccontextmanager
async def _lifespan(_app):
    runtime = getattr(_app.state, "mock_runtime", None)
    control = ServiceControl(CONFIG.get('control_db_path', CONFIG['db_path']), 'dashboard', CONFIG.get('mode', 'simulation')).start()
    _app.state.control = control
    try:
        if runtime is not None:
            runtime.start()
        yield
    finally:
        try:
            if runtime is not None:
                runtime.close()
            if _TRADING_SERVICE is not None:
                _TRADING_SERVICE.close()
        finally:
            control.close()


app = FastAPI(title="TMF S/R monitor", lifespan=_lifespan)
app.include_router(mock_router)

from custom_box_routes import create_router as create_custom_box_router
app.include_router(create_custom_box_router(lambda: dict(
    db_path=CONFIG['db_path'], code=CONFIG['code'],
    mode='mock' if _mock_runtime() is not None else CONFIG.get('mode', 'simulation'),
    now=_dashboard_now)))

# Keep calendar configuration and replay locking separate from chart loading.
def _pnl_context():
    runtime = getattr(app.state, 'mock_runtime', None)
    return dict(db_path=CONFIG['db_path'], mode='mock' if runtime is not None else CONFIG.get('mode', 'simulation'),
                now=_dashboard_now, lock=runtime.lock if runtime is not None else None)


from pnl_calendar import create_router as create_pnl_router
app.include_router(create_pnl_router(_pnl_context))
app.include_router(create_order_router(lambda:dict(db_path=CONFIG['db_path'],code=CONFIG['code'],
    mode='mock' if _mock_runtime() is not None else CONFIG.get('mode','simulation')),lambda:_trading_service()))

@app.middleware('http')
async def trading_identity(request: Request, call_next):
    token = command_id.set(request.headers.get('Idempotency-Key'))
    inspection_read = request.method == 'GET' and request.url.path.startswith('/api/trading/reconciliation/')
    recorder = _latency_recorder() if request.url.path.startswith('/api/trading/') and not inspection_read else None
    trace_id = identity(request.headers.get('Idempotency-Key') or request.headers.get('X-Trace-Id'))
    began = recorder.record('dashboard_request_received', trace_id=trace_id, command_id=command_id.get()) if recorder else None
    try:
        with trace_scope(trace_id=trace_id, command_id=command_id.get()):
            response = await call_next(request)
        if recorder:
            recorder.record('dashboard_response_ready', started=began, trace_id=trace_id,
                            command_id=command_id.get(), state=str(response.status_code))
        return response
    finally:
        command_id.reset(token)
        if recorder:
            await run_in_threadpool(recorder.flush)


def _latency_recorder():
    key = (str(Path(CONFIG['db_path']).resolve()), CONFIG['code'], CONFIG.get('mode', 'simulation'))
    cached = getattr(app.state, 'latency_recorder', None)
    if cached is None or cached[0] != key:
        cached = (key, LatencyRecorder(CONFIG['db_path'], 'dashboard', key[1], key[2], clock=_dashboard_now))
        app.state.latency_recorder = cached
    return cached[1]


class BrowserLatencyIn(BaseModel):
    event: Literal['browser_command_completed', 'browser_orders_rendered']
    command_id: str | None = Field(default=None, max_length=128)
    order_id: str | None = Field(default=None, max_length=128)
    snapshot_id: str | None = Field(default=None, max_length=64)
    client_elapsed_ms: float = Field(ge=0, le=86400000, allow_inf_nan=False)
    client_observed_at: str = Field(max_length=64, pattern=r'^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?\+08:00$')


@app.post('/api/latency/browser', status_code=204)
def api_browser_latency(body: BrowserLatencyIn):
    # Client timing is diagnostic only; it cannot renew health or change orders.
    if _mock_runtime() is not None:
        return
    with db.read_session(CONFIG['db_path']) as conn:
        if body.event == 'browser_command_completed':
            row = conn.execute('SELECT code,mode FROM trade_commands WHERE id=?', (body.command_id,)).fetchone()
        else:
            row = conn.execute('SELECT code,simulation FROM managed_orders WHERE id=?', (body.order_id,)).fetchone()
        if row is None or row[0] != CONFIG['code']:
            return
        mode = row[1] if body.event == 'browser_command_completed' else ('simulation' if row[1] else 'production')
        if mode != CONFIG.get('mode', 'simulation'):
            return
    fields = order_link(CONFIG['db_path'], body.order_id) if body.order_id else dict(trace_id=body.command_id, command_id=body.command_id)
    _latency_recorder().record(body.event, order_id=body.order_id, snapshot_id=identity(body.snapshot_id),
        client_elapsed_ms=body.client_elapsed_ms, client_observed_at=body.client_observed_at, **fields)
    _latency_recorder().flush()


@app.get('/api/latency')
def api_latency(trace_id: str | None = None, order_id: str | None = None):
    import json
    trace_id = identity(trace_id)
    if order_id:
        trace_id = order_link(CONFIG['db_path'], order_id).get('trace_id')
    if not trace_id and not order_id:
        return []
    clause, params = 'trace_id=?', [trace_id]
    if order_id:
        clause, params = '(trace_id=? OR order_id=?)', [trace_id, order_id]
    with db.read_session(CONFIG['db_path']) as conn:
        rows = conn.execute(f'''SELECT * FROM latency_events WHERE {clause} AND code=? AND mode=?
            ORDER BY occurred_at,id LIMIT 500''', [*params, CONFIG['code'], CONFIG.get('mode', 'simulation')]).fetchall()
    return [{**dict(row), 'document': json.loads(row['document'])} for row in rows]


@app.get('/api/trading/commands/{identity}')
def api_trade_command(identity: str):
    service = _trading_service()
    if not isinstance(service, TradeClient):
        if _mock_runtime() is not None:
            return mock_command(service,identity)
        raise HTTPException(404, '此模式未使用獨立 trade 指令')
    return service.command(identity)



@app.get("/api/health")
def api_health():
    """Read-only; opening a health endpoint never logs in or renews a heartbeat."""
    settings = mh.load_settings(CONFIG.get("health_config", mh.DEFAULT_CONFIG))
    ready, monitor = mh.monitor_ready(CONFIG["db_path"], CONFIG["code"], _dashboard_now(), settings)
    return {"bars_ready": ready, "monitor": monitor,
            "trading": mh.read_health(mh.health_path(CONFIG["db_path"], "trading", CONFIG["code"]))}


def _mock_runtime():
    return getattr(app.state, "mock_runtime", None)


def _dashboard_now():
    runtime = _mock_runtime()
    return runtime.now() if runtime is not None else market_clock.now()


def _mock_locked(function):
    """Keep replay/reset and a complete dashboard request on the same state."""
    @wraps(function)
    def wrapped(*args, **kwargs):
        runtime = _mock_runtime()
        with runtime.lock if runtime else nullcontext():
            return function(*args, **kwargs)
    return wrapped


def _trading_service() -> trading.TradingService | TradeClient:
    global _TRADING_SERVICE
    if _mock_runtime() is not None:
        return _mock_runtime().service
    if _TRADING_SERVICE is None or _TRADING_SERVICE.db_path != Path(CONFIG["db_path"]):
        if _TRADING_SERVICE is not None:
            _TRADING_SERVICE.close()
        _TRADING_SERVICE = TradeClient(CONFIG["db_path"], CONFIG["code"],
                                       url=CONFIG.get("trade_url", "http://127.0.0.1:8766"),
                                       mode=CONFIG.get("mode", "simulation"))
    return _TRADING_SERVICE


def ensure_lwc_bundle() -> None:
    """lightweight-charts ships no Python package, so the file is vendored by hand.

    Vendored rather than loaded from a CDN because a monitoring page that goes
    blank when the network hiccups is worse than no page at all.
    """
    if LWC_BUNDLE.exists():
        return
    raise SystemExit(
        f"missing {LWC_BUNDLE}\n  fetch it once with:\n"
        f"  curl -fsSL -o {LWC_BUNDLE} {LWC_URL}"
    )


def _cached_load(code: str, days: int, *, need_minutes=False):
    runtime = _mock_runtime()
    with db.session(CONFIG['db_path']) as conn:
        version = db.chart_versions(conn, code)
    version = (*version, id(runtime.service), runtime.cursor) if runtime else version
    key = (str(Path(CONFIG['db_path']).resolve()), code, days, need_minutes)
    now = time.monotonic()
    cached = _LOAD_CACHE.get(key)
    if cached is not None and now - cached[0] < dashboard_settings().cache_seconds and cached[1] == version:
        return cached[2]
    data = _load(code, days, need_minutes=need_minutes)
    _LOAD_CACHE[key] = (now, version, data)
    return data


def _minutes(data):
    if data['minute_bars'] is None:
        with db.session(CONFIG['db_path']) as conn:
            data['minute_bars'] = db.load_minute_bars(conn, data['code'])
    return data['minute_bars']


def _epoch(stamp) -> int:
    """Seconds since the epoch, reading a naive Taipei stamp *as* UTC.

    lightweight-charts has no timezone support -- it renders every UTCTimestamp
    as UTC -- and every timestamp in tmf.db is naive Taipei wall clock.  So
    taking the naive value at face value is exactly what makes the axis print
    Taipei time.  Adding an 8h offset here would push the labels to 16:45.
    """
    return int(pd.Timestamp(stamp).value // 10**9)


def _epochs(stamps: pd.Series) -> list[int]:
    return [int(value) for value in pd.to_datetime(stamps).astype("int64") // 10**9]


def _bars_payload(data) -> list[dict]:
    hourly, visible = data.get("chart_bars", data["hourly"]), data["visible"]
    tail = len(visible)
    # delta volume holds its direction across doji bars, so it has to be computed
    # on the full history and sliced afterwards -- computing it on the visible
    # window alone would guess the sign of the first bar.
    delta = snr.delta_volume(hourly).iloc[-tail:].to_numpy()
    times = _epochs(visible["timestamp"])
    return [
        {
            "time": times[i],
            "open": float(row.open),
            "high": float(row.high),
            "low": float(row.low),
            "close": float(row.close),
            "volume": float(row.volume),
            "delta_volume": float(delta[i]),
        }
        for i, row in enumerate(visible.itertuples(index=False))
    ]


def _boxes_payload(data, *, hourly=False) -> list[dict]:
    """Boxes clipped to the visible window, with an explicit ``open`` flag.

    ``open`` says "this box's right edge is still advancing", which the browser
    draws as "extend to the right edge of the pane".  It is decided here, off the
    same frame the bars come from: inferring it in the browser from
    ``right_time == last_bar_time`` would break for one poll every time an hourly
    bar closes between the two requests.
    """
    visible = data["visible"]
    if visible.empty:
        return []
    if hourly:
        bars = data["hourly"]
        cutoff = min(_dashboard_now(), pd.Timestamp(data["last_minute"]["minute_start"])
                     + pd.Timedelta(minutes=1))
        closed = bars["timestamp"] + pd.Timedelta(hours=1) <= cutoff
        boxes = snr.collect_snr_boxes(bars, creation_limit=int(closed.sum()) - 1)
        # A superseded box can end at the newest candle's start. Only the
        # boxes still advancing past that candle should extend across the pane.
        open_ids = set(boxes.loc[boxes["right_time"] > bars["timestamp"].iloc[-1], "box_id"])
        overrides = {}
    else:
        boxes = data["boxes"]
        overrides = data.get("box_overrides") or {}
    if boxes.empty:
        return []
    if not hourly and "chart_bars" not in data:
        # A 15m pivot can fall inside the latest 1h candle. Project its edges
        # onto the containing candle, so clipping/nearest-index lookup neither
        # hides it nor shifts it forward to the next hour.
        boxes = boxes.copy()
        for column in ("left_time", "right_time"):
            boxes[column] = boxes[column].map(lambda stamp: sb.hour_start_of(stamp) or stamp)
    start = visible["timestamp"].iloc[0]
    end = visible["timestamp"].iloc[-1]
    clipped = snr.clip_boxes(boxes, start, end)
    rows = []
    for box in clipped.itertuples(index=False):
        rows.append(
            {
                "box_id": int(box.box_id),
                "box_type": str(box.box_type),
                "state": str(box.state),
                "top": float(box.top),
                "bottom": float(box.bottom),
                "left_time": _epoch(box.left_time),
                "right_time": _epoch(box.right_time),
                "open": box.box_id in open_ids if hourly else bool(pd.Timestamp(box.right_time) >= end),
                "holds": int(box.holds),
                "breakouts": int(box.breakouts),
                "delta_volume": float(box.delta_volume),
                "created_time": _json_safe(box.created_time),
                "adjusted": (str(box.box_type), pd.Timestamp(box.created_time)) in overrides,
            }
        )
    return rows


def _gaps_payload(data) -> list[dict]:
    visible = data['visible']
    start, end = visible['timestamp'].iloc[0], visible['timestamp'].iloc[-1]
    rows = []
    for zone in gap_zones.collect(data['hourly'], _dashboard_now()):
        opened = zone['filled_at'] is None
        right = end if opened else zone['right_time']
        if right < start or zone['left_time'] > end:
            continue
        rows.append({
            'box_id': zone['gap_id'], 'box_type': 'gap',
            'direction': zone['direction'], 'state': 'open' if opened else 'filled',
            'top': zone['top'], 'bottom': zone['bottom'],
            'left_time': _epoch(max(start, zone['left_time'])),
            'right_time': _epoch(min(end, right)), 'open': opened,
        })
    return rows


def _drawing_values(data, line: dict) -> pd.Series:
    """Sample each drawing in its source timeframe on the selected candle grid."""
    timeframe = line.get("timeframe", "1h")
    sources = data.setdefault("drawing_bars", {"1h": data["hourly"]})
    if timeframe not in sources:
        sources[timeframe] = tl.source_bars(_minutes(data), timeframe)
    bars = data.get("chart_bars", data["hourly"])
    return tl.values_at_times(sources[timeframe], line["anchors"], bars["timestamp"],
                              line.get("kind") or "line", timeframe)


def _series_payload(data) -> list[dict]:
    """Indicator curves as a generic, open-ended list.

    The browser builds whatever this returns by ``type`` and ``pane``, so a new
    indicator is a change here and nowhere else.  Panes: 0 price, 1 volume.
    Everything is computed on the full history and sliced to the window, so
    rolling windows are not distorted by the window edge.

    ``autoscale: False`` keeps a series out of the price scale's fit: the zoom
    follows the candles, not a trendline extended far off-screen.
    """
    hourly, visible = data.get("chart_bars", data["hourly"]), data["visible"]
    tail = len(visible)
    times = _epochs(visible["timestamp"])
    rising = (visible["close"] >= visible["open"]).to_numpy()

    specs = [
        {
            "name": "volume",
            "label": "volume",
            "pane": 1,
            "type": "histogram",
            "color": UP_COLOR,
            "values": hourly["volume"].astype(float),
            "color_by_candle": True,
            "precision": 0,
        },
    ]
    for line in data.get("trendlines") or []:
        specs.append(
            {
                "name": f"trendline_{line['id']}",
                "label": f"[{line.get('timeframe', '1h')}] {line.get('label') or tl.default_label(line)}",
                "pane": 0,
                "type": "line",
                "color": line.get("color") or TRENDLINE_COLOR,
                "line_width": 2,
                "last_value_visible": True,
                "autoscale": False,
                "values": _drawing_values(data, line),
                "precision": 0,
            }
        )

    out = []
    for spec in specs:
        values = spec["values"].iloc[-tail:].to_numpy()
        points = []
        for index, stamp in enumerate(times):
            value = values[index]
            if pd.isna(value):
                # Whitespace: keeps every series on the candles' time grid, which
                # is what makes bar N sit at logical index N for all of them.
                points.append({"time": stamp})
                continue
            point = {"time": stamp, "value": float(value)}
            if spec.get("color_by_candle"):
                point["color"] = UP_COLOR if rising[index] else DOWN_COLOR
            points.append(point)
        out.append(
            {
                "name": spec["name"],
                "label": spec["label"],
                "pane": spec["pane"],
                "type": spec["type"],
                "color": spec["color"],
                "line_width": spec.get("line_width", 1),
                "last_value_visible": spec.get("last_value_visible", True),
                "autoscale": spec.get("autoscale", True),
                "price_format": {
                    "type": "price",
                    "precision": spec["precision"],
                    "minMove": 10 ** -spec["precision"],
                },
                "data": points,
            }
        )
    return out


def _supertrend_payload(data, timeframe):
    """One confirmed 1h calculation, projected at each displayed candle's close.

    A 09:45 hourly result first becomes available at 10:45. On a 5m chart
    that is the 10:40 candle, never the earlier minutes in that hour. The
    current partial display candle is capped at the last stored minute's close.
    """
    visible = data['visible']
    times = _epochs(visible['timestamp'])
    payload = dict(timeframe='1h', atr_length=10, multiplier=3.0,
                   confirmed_only=True, data=[{'time': stamp} for stamp in times])
    if visible.empty:
        return payload
    cutoff = min(_dashboard_now(), pd.Timestamp(data['last_minute']['minute_start'])
                 + pd.Timedelta(minutes=1))
    hourly = data['hourly']
    # A missing minute must not masquerade as a complete hourly input. Keep a
    # NaN event for that hour so projection does not silently carry an old trend.
    closed = hourly.loc[hourly['timestamp'] + pd.Timedelta(hours=1) <= cutoff].copy()
    if closed.empty:
        return payload
    cache = data['supertrend_cache']
    key = pd.util.hash_pandas_object(closed[coverage.fields(
        closed, ['timestamp', 'session_id', 'high', 'low', 'close', 'minutes'])], index=False).values.tobytes()
    if cache.get('key') == key:
        closed = cache['closed']
    else:
        closed = confirmed_supertrend(closed, cutoff)
        cache.update(key=key, closed=closed)
    display = pd.DataFrame({'display_time': visible['timestamp'].to_numpy()})
    display['known_at'] = (display['display_time']
                          + pd.Timedelta(minutes=TIMEFRAME_MINUTES[timeframe])).clip(upper=cutoff)
    projected = pd.merge_asof(display, closed[['available_at', 'timestamp', 'supertrend',
                                              'supertrend_direction']],
                              left_on='known_at', right_on='available_at', direction='backward')
    midpoint = ((visible['open'] + visible['close']) / 2).to_numpy()
    for i, row in enumerate(projected.itertuples(index=False)):
        if pd.notna(row.supertrend):
            payload['data'][i].update(value=float(row.supertrend),
                                      direction=int(row.supertrend_direction),
                                      source_time=_epoch(row.timestamp),
                                      midpoint=float(midpoint[i]))
    return payload


def _supertrend_ai_payload(data, timeframe):
    """LuxAlgo trailing stop on its own closed 15m grid; no signal scores."""
    if timeframe != '15m':
        return None
    visible = data['visible']
    payload = dict(timeframe='15m', indicator='LuxAlgo SuperTrend AI',
                   parameters=SUPERTREND_AI_DEFAULTS, confirmed_only=True,
                   data=[{'time': stamp} for stamp in _epochs(visible['timestamp'])])
    if visible.empty:
        return payload
    cutoff = min(_dashboard_now(), pd.Timestamp(data['last_minute']['minute_start']) + pd.Timedelta(minutes=1))
    bars = data['chart_bars']
    closed = bars.loc[bars['timestamp'] + pd.Timedelta(minutes=15) <= cutoff]
    # Independent of the display-window cache: intermediate minute updates do
    # not re-run clustering, while closed-bar corrections invalidate the hash.
    fields = coverage.fields(closed, ['timestamp', 'session_id', 'high', 'low', 'close', 'minutes'])
    key = hashlib.sha256(pd.util.hash_pandas_object(closed[fields], index=False).values.tobytes()).digest()
    with _AI_CACHE_LOCK:
        calculated = _AI_CACHE.get(key)
        if calculated is not None:
            _AI_CACHE.move_to_end(key)
    if calculated is None:
        calculated = confirmed_supertrend_ai(closed, cutoff)
        with _AI_CACHE_LOCK:
            _AI_CACHE[key] = calculated
            _AI_CACHE.move_to_end(key)
            while len(_AI_CACHE) > 4:
                _AI_CACHE.popitem(last=False)
    by_time = calculated.set_index('timestamp')
    for point, row in zip(payload['data'], visible.itertuples(index=False)):
        if row.timestamp not in by_time.index:
            continue
        value = by_time.loc[row.timestamp]
        if pd.notna(value.supertrend):
            point.update(value=float(value.supertrend), direction=int(value.supertrend_direction))
    return payload


def _json_safe(value):
    """pandas/numpy scalars and NaT/NaN are not JSON-serialisable as-is."""
    if value is None:
        return None
    if isinstance(value, (pd.Timestamp,)):
        return None if pd.isna(value) else value.isoformat(sep=" ")
    if isinstance(value, float) and pd.isna(value):
        return None
    if hasattr(value, "item"):
        try:
            return value.item()
        except Exception:  # noqa: BLE001
            return str(value)
    return value


def _records(frame: pd.DataFrame) -> list[dict]:
    if frame is None or frame.empty:
        return []
    return [
        {key: _json_safe(value) for key, value in row.items()}
        for row in frame.to_dict(orient="records")
    ]


def _load(code: str, days: int, *, need_minutes=False):
    """Hourly bars, boxes and the ATR for the window the page shows."""
    with db.session(CONFIG["db_path"]) as conn:
        conn.execute('BEGIN')
        trendlines = db.load_trendlines(conn, code)
        need_minutes = need_minutes or any(line.get('timeframe', '1h') != '1h' for line in trendlines)
        summary = conn.execute('SELECT COUNT(*), MIN(minute_start), MAX(minute_start) FROM minute_bars WHERE code=?', (code,)).fetchone()
        last = conn.execute('SELECT * FROM minute_bars WHERE code=? ORDER BY minute_start DESC LIMIT 1', (code,)).fetchone()
        derived = conn.execute('SELECT * FROM dashboard_derived_versions WHERE code=?', (code,)).fetchone()
        revision = db.chart_versions(conn, code)[0]
        hourly = db.load_hourly_bars(conn, code)
        fast = (derived is not None and derived['revision'] == revision
                and derived['minute_count'] == summary[0] and derived['first_minute'] == summary[1]
                and derived['last_minute'] == summary[2] and len(hourly) == derived['hourly_count'])
        minute_bars = None if fast and not need_minutes else db.load_minute_bars(conn, code)
        calendar = (None if _mock_runtime() is not None else mh.SessionCalendar.load(
            mh.load_settings(CONFIG.get('health_config', mh.DEFAULT_CONFIG)).calendar_path).for_code(code))
        if not fast and not minute_bars.empty:
            hourly = sb.minute_bars_to_hourly(minute_bars)
        if not hourly.empty:
            hourly = coverage.annotate(hourly, 60, calendar, minute_bars=minute_bars, conn=conn, code=code)
        reversals = db.load_reversals(conn, code, limit=300)
        boxes_db = db.load_boxes(conn, code)
        visits = db.load_visits(conn, code, limit=30)
        alerts = db.load_alerts(conn, code, limit=30)
        book_rows = db.count_orderbook_rows(conn, code)
        box_overrides = db.load_box_overrides(conn, code)

    if not summary[0]:
        return None
    cutoff = hourly["hour_start"].max() - pd.Timedelta(days=days)
    visible = hourly[hourly["hour_start"] >= cutoff].reset_index(drop=True)

    atr = None
    if len(hourly) > snr.DEFAULT_ATR_LENGTH:
        series = snr.pine_atr(hourly, snr.DEFAULT_ATR_LENGTH)
        raw = series.iloc[-1]
        atr = float(raw) if pd.notna(raw) else None

    return {
        "code": code,
        "minute_bars": minute_bars,
        "minute_count": summary[0],
        "last_minute": dict(last),
        "hourly": hourly,
        "supertrend_cache": {},
        "indicator_calendar": calendar,
        "visible": visible,
        "boxes": boxes_db,
        "reversals": reversals,
        "visits": visits,
        "alerts": alerts,
        "book_rows": book_rows,
        "atr": atr,
        "trendlines": trendlines,
        "box_overrides": box_overrides,
    }


def dashboard_settings():
    return CONFIG.get('dashboard_settings', DashboardConfig())


@app.get('/api/ready')
def api_ready():
    return {'pid': os.getpid(), 'mode': CONFIG.get('mode', 'simulation')}


@app.get('/api/dashboard-config')
def api_dashboard_config():
    return {**dashboard_settings().public(), 'history_days': CONFIG['days']}


@app.get("/")
def index() -> HTMLResponse:
    page = (WEB_DIR / "lwc.html").read_text(encoding='utf-8')
    page = page.replace('{{default_entry_quantity}}', str(dashboard_settings().default_entry_quantity))
    for timeframe in TREND_SPEED_TIMEFRAMES:
        page = page.replace('{{trend_visible_bars_' + timeframe + '}}',
                            str(dashboard_settings().window(timeframe).visible_bars))
    return HTMLResponse(page)


@app.get("/api/chart/{timeframe}-trend-speed")
@_mock_locked
def api_trend_speed_chart(
    request: Request, response: Response, timeframe: Literal["15m", "1h", "4h", "1d"],
    before: int | None = Query(default=None, ge=0),
    since: int | None = Query(default=None, ge=0),
):
    if since is not None and before is not None:
        raise HTTPException(422, "before and since cannot be combined")
    mode = 'mock' if _mock_runtime() is not None else CONFIG.get('mode', 'simulation')
    code = CONFIG["code"]
    calendar = version = None
    if mode != 'mock':
        calendar_path = mh.load_settings(CONFIG.get('health_config', mh.DEFAULT_CONFIG)).calendar_path
        with _TREND_SPEED_CALENDAR_LOCK:
            calendar = _TREND_SPEED_CALENDAR.load(calendar_path)
            version = [str(value) for value in _TREND_SPEED_CALENDAR.key or ()]
        if calendar.error:
            raise HTTPException(503, "Trend Speed session calendar unavailable")
        calendar = calendar.for_code(code)
    candidates = [value.strip().removeprefix('W/') for value in request.headers.get('If-None-Match', '').split(',')]
    try:
        etag, payload = load_trend_speed_chart(
            CONFIG["db_path"], code, mode, _dashboard_now(), calendar, version, timeframe,
            before=before, since=since, etags=candidates,
        )
    except (OSError, sqlite3.Error) as error:
        raise HTTPException(503, "Trend Speed chart cache unavailable") from error
    headers = {"ETag": etag, "Cache-Control": "private, no-cache"}
    if payload is None:
        return Response(status_code=304, headers=headers)
    response.headers.update(headers)
    return payload


@app.get("/api/chart")
@_mock_locked
def api_chart(
    code: str | None = None, days: int = Query(default=0, ge=0, le=365),
    timeframe: Timeframe | None = None,
    limit: int = Query(default=0, ge=0, le=10000),
    include_hourly_boxes: bool = False,
) -> dict:
    """Bars, boxes and indicator curves from a single read, so they agree.

    One endpoint rather than three because the box edges are expressed in bar
    times: if an hourly bar closed between separate requests, the bars and the
    boxes would disagree about where the right edge of the chart is.
    """
    code = code or CONFIG["code"]
    timeframe = timeframe or dashboard_settings().default_timeframe
    limit = limit or dashboard_settings().window(timeframe).load_bars
    data = _cached_load(code, days or CONFIG["days"], need_minutes=timeframe != "1h")
    if data is None:
        runtime = _mock_runtime()
        if runtime is not None and code == runtime.code and runtime.cursor == 0:
            return {"code": code, "timeframe": timeframe,
                    "generated_at": _dashboard_now().isoformat(sep=" "),
                    "bars": [], "gaps": [], "boxes": [], "hourly_boxes": [], "series": [], "trendlines": [],
                    "has_more": False, "limit": limit,
                    "supertrend": {"timeframe": "1h", "atr_length": 10, "multiplier": 3.0,
                                   "confirmed_only": True, "data": []},
                    "supertrend_ai": {"timeframe": "15m", "indicator": "LuxAlgo SuperTrend AI",
                                      "parameters": SUPERTREND_AI_DEFAULTS, "confirmed_only": True,
                                      "data": []} if timeframe == '15m' else None}
        raise HTTPException(status_code=404, detail=f"no minute bars stored for {code}")
    if timeframe != "1h":
        bars = sb.minute_bars_to_interval(_minutes(data), TIMEFRAME_MINUTES[timeframe])
        bars = coverage.annotate(bars, TIMEFRAME_MINUTES[timeframe], data.get('indicator_calendar'),
                                 minute_bars=_minutes(data))
        # Share the hourly view's cutoff so the same historical boxes remain visible.
        visible = bars[bars["timestamp"] >= data["visible"]["timestamp"].iloc[0]].reset_index(drop=True)
        data = {**data, "chart_bars": bars, "visible": visible}
    # Keep calculation history and drawing source geometry intact. Only the
    # response window is bounded; never mutate the shared cached view.
    has_more = len(data['visible']) > limit
    data = {**data, 'visible': data['visible'].tail(limit).reset_index(drop=True)}
    return {
        "code": code,
        "timeframe": timeframe,
        "limit": limit,
        "has_more": has_more,
        "generated_at": _dashboard_now().isoformat(sep=" "),
        "bars": _bars_payload(data),
        "boxes": _boxes_payload(data),
        "hourly_boxes": _boxes_payload(data, hourly=True) if include_hourly_boxes else [],
        "gaps": _gaps_payload(data),
        "series": _series_payload(data),
        "supertrend": _supertrend_payload(data, timeframe),
        "supertrend_ai": _supertrend_ai_payload(data, timeframe),
        "trendlines": data.get("trendlines") or [],
    }


@app.get("/api/bars")
@_mock_locked
def api_bars(
    code: str | None = None, days: int = Query(default=0, ge=0, le=365),
    timeframe: Timeframe | None = None,
    limit: int = Query(default=0, ge=0, le=10000),
) -> dict:
    payload = api_chart(code=code, days=days, timeframe=timeframe, limit=limit)
    return {k: payload[k] for k in ("code", "timeframe", "generated_at", "bars")}


@app.get("/api/boxes")
@_mock_locked
def api_boxes(
    code: str | None = None, days: int = Query(default=0, ge=0, le=365),
    timeframe: Timeframe | None = None,
    limit: int = Query(default=0, ge=0, le=10000),
) -> dict:
    payload = api_chart(code=code, days=days, timeframe=timeframe, limit=limit)
    return {k: payload[k] for k in ("code", "generated_at", "boxes")}


@app.get("/api/series")
@_mock_locked
def api_series(
    code: str | None = None, days: int = Query(default=0, ge=0, le=365),
    timeframe: Timeframe | None = None,
    limit: int = Query(default=0, ge=0, le=10000),
) -> dict:
    payload = api_chart(code=code, days=days, timeframe=timeframe, limit=limit)
    return {k: payload[k] for k in ("code", "generated_at", "series")}


# --------------------------------------------------------------------------------------
# Trendlines and box edits -- the only writes the dashboard makes.  sqlite runs in
# WAL mode, so they do not block the monitor; the monitor picks them up next cycle.
# --------------------------------------------------------------------------------------
class Anchor(BaseModel):
    time: int
    price: float = Field(allow_inf_nan=False)


class TrendlineIn(BaseModel):
    code: str | None = None
    label: str | None = Field(default=None, max_length=40)
    color: str | None = Field(default=None, max_length=20)
    anchors: list[Anchor] = Field(min_length=2, max_length=20)
    kind: Literal["line", "curve"] = "line"
    timeframe: Literal["1m", "5m", "15m", "1h"] = "1h"


def _invalidate_cache() -> None:
    _LOAD_CACHE.clear()


@app.get("/api/trendlines")
@_mock_locked
def api_trendlines(code: str | None = None) -> list[dict]:
    code = code or CONFIG["code"]
    data = _cached_load(code, CONFIG['days'])
    if data is None:
        return []
    lines = [dict(line) for line in data['trendlines']]
    sources = {'1h': data['hourly']}
    for line in lines:
        line['curve_price'] = None
        if line['kind'] in tl.KINDS:
            timeframe = line['timeframe']
            if timeframe not in sources:
                sources[timeframe] = tl.source_bars(_minutes(data), timeframe)
            value = tl.values_at_times(sources[timeframe], line['anchors'],
                [pd.Timestamp(data['last_minute']['minute_start'])], kind=line['kind'], timeframe=timeframe).iloc[0]
            line['curve_price'] = float(value) if pd.notna(value) else None
    return lines


@app.post("/api/trendlines")
@_mock_locked
def api_create_trendline(body: TrendlineIn) -> dict:
    code = body.code or CONFIG["code"]
    anchors = [anchor.model_dump() for anchor in body.anchors]
    if len({anchor["time"] for anchor in anchors}) != len(anchors):
        raise HTTPException(status_code=422, detail="anchors must be on different bars")
    if body.kind == "curve" and len(anchors) != 3:
        raise HTTPException(status_code=422, detail="a curve takes exactly 3 anchors")
    with db.session(CONFIG["db_path"]) as conn:
        line_id = db.insert_trendline(
            conn, code, anchors, label=body.label, color=body.color, kind=body.kind, timeframe=body.timeframe
        )
    _invalidate_cache()
    return {"id": line_id}


@app.delete("/api/trendlines/{line_id}")
@_mock_locked
def api_delete_trendline(line_id: int) -> dict:
    with db.session(CONFIG["db_path"]) as conn:
        if not db.delete_trendline(conn, line_id):
            raise HTTPException(status_code=404, detail=f"no trendline {line_id}")
    _invalidate_cache()
    return {"deleted": line_id}


@app.get("/api/trading/curve-entry")
@_mock_locked
def api_curve_entry_status() -> dict:
    service = _trading_service()
    return {"entry": service.curve_entry.snapshot(), "auto_entry_enabled": service.auto_entry_enabled(),
            "simulation": service.simulation}


@app.post("/api/trading/curve-entry")
@_mock_locked
def api_arm_curve_entry(body: CurveEntryIn) -> dict:
    try:
        return _trading_service().curve_entry.arm(**body.model_dump())
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except HTTPException:
        raise
    except Exception as error:
        raise HTTPException(status_code=503, detail=str(error)) from error


@app.delete("/api/trading/curve-entry")
@_mock_locked
def api_cancel_curve_entry() -> dict:
    return {"entry": _trading_service().curve_entry.cancel()}


@app.get("/api/trading/status")
@_mock_locked
def api_trading_status() -> dict:
    runtime = _mock_runtime()
    with runtime.lock if runtime else nullcontext():
        result = _trading_service().status()
        if runtime:
            result.update(mock=True, mode="離線 Mock API")
        return result


@app.get("/api/trading/contracts")
@_mock_locked
def api_trading_contracts() -> list[dict]:
    try:
        return _trading_service().contracts()
    except HTTPException:
        raise
    except Exception as error:  # noqa: BLE001
        raise HTTPException(status_code=503, detail=str(error)) from error


@app.post("/api/trading/subscribe")
@_mock_locked
def api_subscribe_trading_contract(body: ContractSubscriptionIn) -> dict:
    try:
        return _trading_service().subscribe_contract(body.contract_code)
    except HTTPException:
        raise
    except Exception as error:  # noqa: BLE001
        raise HTTPException(status_code=503, detail=str(error)) from error


@app.get("/api/trading/margin")
@_mock_locked
def api_trading_margin() -> dict:
    try:
        return _trading_service().margin()
    except HTTPException:
        raise
    except Exception as error:  # noqa: BLE001
        raise HTTPException(status_code=503, detail=str(error)) from error


@app.get("/api/trading/orders")
@_mock_locked
def api_trading_orders() -> list[dict]:
    runtime = _mock_runtime()
    with runtime.lock if runtime else nullcontext():
        return _trading_service().orders(current_only=True)


@app.post("/api/trading/orders")
@_mock_locked
def api_place_order(body: OrderIn) -> dict:
    try:
        runtime = _mock_runtime()
        with runtime.lock if runtime else nullcontext():
            service = _trading_service()
            result = service.place_order(body.model_dump())
            if runtime:
                runtime.sync()
                result = service._public_order(service._active_order(result["id"]))
            return result
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except HTTPException:
        raise
    except Exception as error:  # noqa: BLE001
        raise HTTPException(status_code=503, detail=str(error)) from error


@app.post('/api/trading/external-positions/adopt')
@_mock_locked
def api_adopt_external_position(body: ExternalPositionIn) -> dict:
    service = _trading_service()
    if not isinstance(service, TradeClient):
        raise HTTPException(422, '外部部位接管僅支援獨立 trade 服務')
    try:
        return service.adopt_external_position(**body.model_dump())
    except ValueError as error:
        raise HTTPException(422, str(error)) from error


@app.post("/api/trading/orders/{order_id}/cancel")
@_mock_locked
def api_cancel_trade_entry(order_id: str) -> dict:
    try:
        return _trading_service().cancel_entry(order_id)
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except HTTPException:
        raise
    except Exception as error:  # noqa: BLE001
        raise HTTPException(status_code=503, detail=str(error)) from error


def _position_action(position_id, body, action):
    try:
        runtime=_mock_runtime()
        if runtime:
            from order_routes import execute_mock
            identity=command_id.get()
            if not identity:
                raise HTTPException(400,'交易請求必須提供 Idempotency-Key')
            result=execute_mock(runtime.service,identity,action,body.model_dump(),target=position_id)
            runtime.sync()
            return result
        return getattr(_trading_service(), action)(position_id, **body.model_dump())
    except KeyError as error:
        raise HTTPException(404, '找不到管理部位') from error
    except (trading.RiskConflict, trading.RiskConfirmation) as error:
        raise HTTPException(409, str(error)) from error
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    except RuntimeError as error:
        raise HTTPException(409, '操作結果待核對，請查詢原指令，不自動重送') from error


@app.post('/api/trading/positions/{position_id}/close')
@_mock_locked
def api_close_position(position_id: str, body: PositionActionIn):
    return _position_action(position_id, body, 'close_position')


@app.put('/api/trading/positions/{position_id}/core')
@_mock_locked
def api_set_position_core(position_id: str, body: CorePositionActionIn):
    return _position_action(position_id, body, 'set_position_role')


@app.put('/api/trading/positions/{position_id}/swing')
@_mock_locked
def api_set_position_swing(position_id: str, body: SwingPositionActionIn):
    return _position_action(position_id, body, 'set_position_swing')


@app.put("/api/trading/orders/{order_id}/levels")
@_mock_locked
def api_update_trade_levels(order_id: str, body: TradeLevelsIn) -> dict:
    try:
        return _trading_service().update_levels(order_id, body.stop_price, body.target_price)
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except trading.RiskConflict as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except trading.RiskConfirmation as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@app.put("/api/trading/orders/{order_id}/risk-settings")
@_mock_locked
def api_update_trade_risk(order_id: str, body: TradeRiskSettingsIn) -> dict:
    try:
        return _trading_service().update_risk_settings(order_id, **body.model_dump())
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except trading.RiskConfirmation as error:
        raise HTTPException(status_code=409, detail={"code": "confirmation_required", "message": str(error)}) from error
    except trading.RiskConflict as error:
        raise HTTPException(status_code=409, detail={"code": "risk_conflict", "message": str(error)}) from error
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@app.put("/api/trading/orders/{order_id}/curve")
@_mock_locked
def api_update_trade_curve(order_id: str, body: TradeCurveIn) -> dict:
    try:
        result = _trading_service().update_curve(order_id, body.target_price)
        _invalidate_cache()
        return result
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except (trading.RiskConflict, trading.RiskConfirmation) as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@app.put("/api/trading/orders/{order_id}/curve-selection")
@_mock_locked
def api_select_trade_curve(order_id: str, body: TradeCurveSelectionIn) -> dict:
    try:
        result = _trading_service().set_order_curve(order_id, body.curve_id)
        _invalidate_cache()
        return result
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except (trading.RiskConflict, trading.RiskConfirmation) as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


class BoxOverrideIn(BaseModel):
    code: str | None = None
    box_type: Literal["support", "resistance"]
    created_time: str
    top: float
    bottom: float


@app.put("/api/boxes/override")
@_mock_locked
def api_set_box_override(body: BoxOverrideIn) -> dict:
    code = body.code or CONFIG["code"]
    if not body.top > body.bottom:
        raise HTTPException(status_code=422, detail="top must be above bottom")
    with db.session(CONFIG["db_path"]) as conn:
        if not db.set_box_override(
            conn, code, body.box_type, body.created_time, body.top, body.bottom
        ):
            raise HTTPException(status_code=404, detail="no such box")
    _invalidate_cache()
    return {"box_type": body.box_type, "created_time": body.created_time, "top": body.top, "bottom": body.bottom}


@app.delete("/api/boxes/override")
@_mock_locked
def api_delete_box_override(
    box_type: Literal["support", "resistance"], created_time: str, code: str | None = None
) -> dict:
    code = code or CONFIG["code"]
    with db.session(CONFIG["db_path"]) as conn:
        if not db.delete_box_override(conn, code, box_type, created_time):
            raise HTTPException(status_code=404, detail="no override for that box")
    _invalidate_cache()
    return {"deleted": created_time}


@app.get("/api/state")
@_mock_locked
def api_state(code: str | None = None) -> dict:
    code = code or CONFIG["code"]
    data = _cached_load(code, CONFIG["days"])
    if data is None:
        runtime = _mock_runtime()
        if runtime is not None and code == runtime.code and runtime.cursor == 0:
            return {"code": code, "ready": False,
                    "message": "回放尚未開始，按播放或 +1 分鐘載入第一根 K 棒"}
        return {"code": code, "ready": False, "message": "no minute bars stored yet"}

    last_minute = data["last_minute"]
    last_price = float(last_minute["close"])
    last_stamp = pd.Timestamp(last_minute["minute_start"])
    stale_minutes = (_dashboard_now() - last_stamp).total_seconds() / 60.0

    sides = {}
    for box_type in ("support", "resistance"):
        box = snr.current_box(data["boxes"], box_type)
        if box is None:
            sides[box_type] = None
            continue
        pct = snr.zone_pct(last_price, box)
        sides[box_type] = {
            "box_id": int(box["box_id"]),
            "state": str(box["state"]),
            "top": float(box["top"]),
            "bottom": float(box["bottom"]),
            "height": snr.box_height(box),
            "zone_pct": None if pd.isna(pct) else float(pct),
            "inside": bool(0.0 <= pct <= 1.0) if pd.notna(pct) else False,
        }

    open_visits = data["visits"][data["visits"]["is_open"] == 1]
    book_source = None
    if data["book_rows"]:
        with db.session(CONFIG["db_path"]) as conn:
            row = conn.execute(
                "SELECT source, levels FROM orderbook_snapshots WHERE code = ? "
                "ORDER BY id DESC LIMIT 1",
                (code,),
            ).fetchone()
        if row:
            book_source = {"source": row["source"], "levels": row["levels"]}

    return {
        "code": code,
        "ready": True,
        "server_time": _dashboard_now().isoformat(sep=" "),
        "last_minute_start": last_stamp.isoformat(sep=" "),
        "last_price": last_price,
        "stale_minutes": round(stale_minutes, 1),
        "market_health": (None if _mock_runtime() is not None else api_health()),
        "in_session": sb.is_trading_time(_dashboard_now()),
        "hourly_bars": len(data["hourly"]),
        "minute_bars": data["minute_count"],
        "hourly_atr": data["atr"],
        "sides": sides,
        "open_visits": _records(open_visits),
        "recent_visits": _records(data["visits"].head(15)),
        "recent_reversals": _records(data["reversals"].head(15)),
        "recent_alerts": _records(data["alerts"].head(15)),
        "orderbook_rows": data["book_rows"],
        "book_source": book_source,
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--runtime-config", type=Path, default=DEFAULT_RUNTIME)
    parser.add_argument("--dashboard-config", type=Path, default=None)
    parser.add_argument("--code", default=None)
    parser.add_argument("--db", type=Path, default=None)
    parser.add_argument("--health-config", type=Path, default=None)
    parser.add_argument("--trade-url", default=None)
    parser.add_argument("--days", type=int, default=None, help="how much history to chart")
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:

    args = parse_args(argv)
    runtime_config = RuntimeConfig.load(args.runtime_config)
    settings = DashboardConfig.load(args.dashboard_config or runtime_config.dashboard_config)
    code = args.code or runtime_config.signal_code
    db_path = args.db or runtime_config.unified_db
    app.state.mock_runtime = None
    if runtime_config.mode == 'mock':
        from tempfile import mkdtemp
        from mock_runtime import MockRuntime
        from mock_config import load_mock_config
        db_path = Path(mkdtemp(prefix="shioaji-mock-")) / "mock.db"
        app.state.mock_runtime = MockRuntime(db_path, code, config=load_mock_config(runtime_config.mock_config),
                                             settings_path=runtime_config.trading_config)
        print(f"離線 Mock API · 獨立資料庫 {db_path} · 回放初始暫停", flush=True)
    CONFIG.update(code=code, db_path=db_path, days=args.days or settings.history_days,
                  health_config=args.health_config or runtime_config.health_config,
                  trade_url=args.trade_url or runtime_config.trade_url, mode=runtime_config.mode,
                  dashboard_settings=settings, control_db_path=runtime_config.unified_db)
    args.host, args.port = args.host or settings.host, args.port or settings.port
    ensure_lwc_bundle()
    app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")
    print(f"dashboard for {code} -> http://{args.host}:{args.port}", flush=True)
    run_server(app, host=args.host, port=args.port, log_level="warning",
               control=lambda: getattr(app.state, 'control', None))
    return 0


if __name__ == "__main__":
    sys.exit(main())
