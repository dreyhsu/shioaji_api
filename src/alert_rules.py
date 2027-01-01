"""Which Telegram alerts the latest 1-minute bar has earned.

Rules checked on the newest minute's close and each switched on and
tuned from ``config/alerts.ini``:

* ``support_bottom_third``   -- close inside the live support box, in its bottom
  ``zone_max`` (default 1/3).
* ``resistance_top_third``   -- close inside the live resistance box, in its top
  part (``zone_pct >= zone_min``, default 2/3).
* ``box_enter``              -- the previous minute closed outside the newest
  drawn box and this minute closed anywhere inside it, including broken boxes.
* ``box_in_out``             -- the previous minute closed inside a drawn box and
  this minute closed outside it, either way: a support box held (up) or broke
  (down), a resistance box broke (up) or held (down).  Close-to-close only, no
  exit buffer, so it fires on the very minute the close leaves the box.
* ``trendline_near``         -- close within ``distance_points`` (or
  ``distance_atr`` x hourly ATR) of a drawn line.
* ``trendline_break_below_up``   -- close below a *rising* line.  Once per line.
* ``trendline_break_above_down`` -- close above a *falling* line.  Once per line.

A line's value and slope are read at the newest bar of its saved source
timeframe (normally the forming one), using the chart's bar-index maths. Past
its end point a line carries on along its end tangent. Rules still run on
closed 1-minute candles, including for 5m, 15m and 1h drawings.

This module only decides; throttling (the cooldown and the once-per-line rule)
lives in ``monitor.send_rule`` because it needs the alert history in the DB.

Zero shioaji dependency, like ``patterns.py``.
"""

from __future__ import annotations

import copy
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pandas as pd

import snr_core as snr
from config_io import read_config
from custom_boxes import ALERT_DEFAULTS as CUSTOM_BOX_DEFAULTS
import telegram_notify as tg
import trendline as tl

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "alerts.ini"

RULES = (
    "support_bottom_third",
    "resistance_top_third",
    "box_enter",
    "box_in_out",
    "trendline_near",
    "trendline_break_below_up",
    "trendline_break_above_down",
)
ONCE_RULES = ("trendline_break_below_up", "trendline_break_above_down")

DEFAULTS: dict[str, Any] = {
    "telegram_enabled": True,
    "gap_formed": {"enabled": True},
    "gap_entered": {"enabled": True},
    "gap_filled": {"enabled": True},
    "supertrend_opposite": {"enabled": True},
    "supertrend_near": {"enabled": True, "distance_percent": 0.5, "cooldown_minutes": 10},
    "supertrend_bollinger_pullback": {"enabled": True, "cooldown_minutes": 30},
    "session_open_supertrend": {"enabled": True, "monitor_minutes": 30, "cooldown_minutes": 5},
    "cooldown_minutes": 10,
    "support_bottom_third": {"enabled": True, "zone_max": 1 / 3},
    "resistance_top_third": {"enabled": True, "zone_min": 2 / 3},
    "box_enter": {"enabled": True},
    "box_in_out": {"enabled": True},
    "custom_box_reversal": dict(CUSTOM_BOX_DEFAULTS),
    "custom_box_near": {"enabled": False, "distance_points": 30., "cooldown_minutes": 15.},
    "core_entry_watch": {"enabled": True, "cooldown_minutes": 15.},
    "early_reversal": {"enabled": False, "move_percent": 0.8, "window_minutes": 3},
    "trendline_near": {
        "enabled": True,
        "kinds": ["curve", "line"],
        "distance_points": 30,
        "distance_atr": None,
    },
    "trendline_break_below_up": {"enabled": True, "kinds": ["curve", "line"], "buffer_points": 0},
    "trendline_break_above_down": {"enabled": True, "kinds": ["curve", "line"], "buffer_points": 0},
}


# --------------------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------------------
def merge_config(user: dict | None) -> dict:
    """``user`` laid over :data:`DEFAULTS`; a missing key keeps its default."""
    merged = copy.deepcopy(DEFAULTS)
    for key, value in (user or {}).items():
        if key.startswith("_"):
            continue  # "_comment" style keys are documentation
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key].update(value)
        else:
            merged[key] = value
    if not isinstance(merged["telegram_enabled"], bool):
        raise ValueError("telegram_enabled must be a JSON boolean (true or false)")
    opening = merged["session_open_supertrend"]
    if not isinstance(opening, dict):
        raise ValueError("session_open_supertrend must be a JSON object")
    window = opening["monitor_minutes"]
    if isinstance(window, bool) or not isinstance(window, int) or window <= 0:
        raise ValueError("session_open_supertrend.monitor_minutes must be a positive integer")
    cooldown = opening["cooldown_minutes"]
    if (isinstance(cooldown, bool) or not isinstance(cooldown, (int, float))
            or not math.isfinite(cooldown) or cooldown < 0):
        raise ValueError("session_open_supertrend.cooldown_minutes must be finite and nonnegative")
    near = merged["supertrend_near"]
    if not isinstance(near, dict):
        raise ValueError("supertrend_near must be a JSON object")
    if not isinstance(near["enabled"], bool):
        raise ValueError("supertrend_near.enabled must be a JSON boolean")
    for name in ("distance_percent", "cooldown_minutes"):
        value = near[name]
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(value) or value < 0):
            raise ValueError(f"supertrend_near.{name} must be finite and nonnegative")
    pullback = merged["supertrend_bollinger_pullback"]
    if not isinstance(pullback, dict):
        raise ValueError("supertrend_bollinger_pullback must be a JSON object")
    if not isinstance(pullback["enabled"], bool):
        raise ValueError("supertrend_bollinger_pullback.enabled must be a JSON boolean")
    value = pullback["cooldown_minutes"]
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(value) or value < 0):
        raise ValueError("supertrend_bollinger_pullback.cooldown_minutes must be finite and nonnegative")
    from custom_box_alerts import validate
    validate(merged['custom_box_reversal'])
    from custom_box_near_alerts import validate as validate_box_near
    validate_box_near(merged['custom_box_near'])
    from core_entry_watch import validate as validate_core_watch
    validate_core_watch(merged['core_entry_watch'])
    from early_reversal_alerts import validate as validate_early_reversal
    validate_early_reversal(merged['early_reversal'])
    return merged


class AlertConfig:
    """The JSON config, re-read whenever its file version changes.

    Tuning a threshold should not need a monitor restart, and a typo in the file
    should not take alerts down: a file that fails to parse keeps the last good
    config and reports the problem through ``last_error``.
    """

    def __init__(self, path: Path | str = DEFAULT_CONFIG_PATH) -> None:
        self.path = Path(path)
        self._version: tuple[int, int, int] | None = None
        self.data: dict = merge_config(None)
        self.last_error: str | None = None
        self.reload()

    def reload(self) -> bool:
        """Re-read if the file changed; returns whether a new config was loaded."""
        try:
            stat = self.path.stat()
            version = (stat.st_mtime_ns, stat.st_size, stat.st_ino)
        except FileNotFoundError:
            if self._version is not None or self.last_error is None:
                self.last_error = f"{self.path} not found; using defaults"
            self._version = None
            return False
        if version == self._version:
            return False
        self._version = version
        try:
            self.data = merge_config(read_config(self.path))
            self.last_error = None
            return True
        except (OSError, ValueError) as error:
            self.last_error = f"{self.path}: {error}; keeping previous config"
            return False

    @property
    def telegram_enabled(self) -> bool:
        return self.data["telegram_enabled"]

    def rule(self, name: str) -> dict:
        return self.data.get(name) or {}

    def enabled(self, name: str) -> bool:
        return bool(self.rule(name).get("enabled", False))

    def cooldown_minutes(self, name: str) -> float:
        own = self.rule(name).get("cooldown_minutes")
        return float(own if own is not None else self.data.get("cooldown_minutes", 10))


# --------------------------------------------------------------------------------------
# Evaluation
# --------------------------------------------------------------------------------------
@dataclass
class Candidate:
    rule: str
    key: str  # what the cooldown / once-only rule is counted against
    once: bool
    message: str


def _box_key(side, box):
    # IDs are renumbered as the rolling history moves. Use the 15m box's birth
    # timestamp for persistent deduplication when it is available.
    created = box.get("created_time")
    if created is not None and pd.notna(created):
        return f"{side}:15m:{pd.Timestamp(created).isoformat()}"
    return f"{side}:{int(box['box_id'])}"


def _box_rules(code, close, minute_start, side, box, config: AlertConfig) -> list[Candidate]:
    if box is None:
        return []
    pct = snr.zone_pct(close, box)
    if pd.isna(pct):
        return []
    if side == "support":
        rule = "support_bottom_third"
        hit = config.enabled(rule) and 0.0 <= pct <= float(config.rule(rule)["zone_max"])
    else:
        rule = "resistance_top_third"
        hit = config.enabled(rule) and float(config.rule(rule)["zone_min"]) <= pct <= 1.0
    if not hit:
        return []
    box_id = int(box["box_id"])
    return [
        Candidate(
            rule=rule,
            key=_box_key(side, box),
            once=False,
            message=tg.format_zone_alert(
                code=code,
                box_type=side,
                box_id=box_id,
                box_top=float(box["top"]),
                box_bottom=float(box["bottom"]),
                price=close,
                zone_pct=float(pct),
                minute_start=minute_start,
            ),
        )
    ]


def _in_box(price: float, box) -> bool:
    return float(box["bottom"]) <= price <= float(box["top"])


def _entry_rules(code, close, prev_close, minute_start, boxes, config):
    rule = "box_enter"
    if prev_close is None or not config.enabled(rule):
        return []
    return [Candidate(
        rule=rule, key=_box_key(side, box), once=False,
        message=tg.format_box_entry_alert(
            code=code, box_type=side, box_id=int(box["box_id"]),
            box_top=float(box["top"]), box_bottom=float(box["bottom"]),
            price=close, minute_start=minute_start,
        ),
    ) for side, box in boxes.items()
      if box is not None and not _in_box(prev_close, box) and _in_box(close, box)]


def _exit_rules(code, close, prev_close, minute_start, boxes, config: AlertConfig) -> list[Candidate]:
    rule = "box_in_out"
    if prev_close is None or not config.enabled(rule):
        return []
    out = []
    for side in ("support", "resistance"):
        box = boxes.get(side)
        if box is None or not _in_box(prev_close, box) or _in_box(close, box):
            continue
        top, bottom = float(box["top"]), float(box["bottom"])
        box_id = int(box["box_id"])
        out.append(
            Candidate(
                rule=rule,
                key=_box_key(side, box),
                once=False,
                message=tg.format_box_exit_alert(
                    code=code,
                    box_type=side,
                    box_id=box_id,
                    box_top=top,
                    box_bottom=bottom,
                    price=close,
                    direction="up" if close > top else "down",
                    minute_start=minute_start,
                ),
            )
        )
    return out


def line_now(hourly: pd.DataFrame, line: dict) -> tuple[float, float] | None:
    """``(value, slope_per_bar)`` at the newest source-timeframe bar."""
    if hourly is None or len(hourly) < 2:
        return None
    kind = line.get("kind") or "line"
    points = tl.anchor_indices(hourly, line["anchors"], kind)
    if points is None:
        return None
    n = len(hourly) - 1
    value = tl.value_at(points, n, kind)
    previous = tl.value_at(points, n - 1, kind)
    if value is None:
        return None
    if previous is None:
        # The line starts on this very bar: slope from its own next step.
        following = tl.value_at(points, n + 1, kind)
        return float(value), float(following - value)
    return float(value), float(value - previous)


def _trendline_rules(code, close, minute_start, hourly, trendlines, hourly_atr, config,
                     minute_bars=None) -> list[Candidate]:
    out = []
    sources = {"1h": hourly}
    for line in trendlines or []:
        timeframe = line.get("timeframe", "1h")
        if timeframe not in tl.TIMEFRAME_MINUTES:
            continue
        if timeframe not in sources:
            if minute_bars is None or minute_bars.empty:
                continue
            sources[timeframe] = tl.source_bars(minute_bars, timeframe)
        kind = line.get("kind") or "line"
        now = line_now(sources[timeframe], line)
        if now is None:
            continue
        value, slope = now
        line_id = int(line["id"])
        label = line.get("label") or tl.default_label(line)
        key = f"line:{line_id}"

        def emit(rule, event, once):
            out.append(
                Candidate(
                    rule=rule,
                    key=key,
                    once=once,
                    message=tg.format_line_alert(
                        code=code,
                        label=label,
                        event=event,
                        price=close,
                        line_value=value,
                        slope=slope,
                        minute_start=minute_start,
                        timeframe=timeframe,
                    ),
                )
            )

        rule = "trendline_near"
        settings = config.rule(rule)
        if config.enabled(rule) and kind in settings.get("kinds", []):
            threshold = settings.get("distance_points")
            if settings.get("distance_atr") is not None and hourly_atr:
                threshold = float(settings["distance_atr"]) * float(hourly_atr)
            if threshold is not None and abs(close - value) <= float(threshold):
                emit(rule, "near", False)

        rule = "trendline_break_below_up"
        settings = config.rule(rule)
        if (
            config.enabled(rule)
            and kind in settings.get("kinds", [])
            and slope > 0
            and close < value - float(settings.get("buffer_points") or 0)
        ):
            emit(rule, "break_below_up", True)

        rule = "trendline_break_above_down"
        settings = config.rule(rule)
        if (
            config.enabled(rule)
            and kind in settings.get("kinds", [])
            and slope < 0
            and close > value + float(settings.get("buffer_points") or 0)
        ):
            emit(rule, "break_above_down", True)
    return out


def evaluate(
    *,
    code: str,
    minute_bar,
    boxes: dict,
    prev_minute_bar=None,
    hourly: pd.DataFrame,
    trendlines: list[dict],
    hourly_atr: float | None,
    config: AlertConfig,
    minute_bars: pd.DataFrame | None = None,
) -> list[Candidate]:
    """Every rule the newest minute satisfies, before any throttling.

    ``boxes`` maps side -> newest drawn box (or None), even when broken;
    ``prev_minute_bar`` is the minute
    before ``minute_bar`` (None when there is none), for the close-to-close
    ``box_in_out`` rule.
    """
    if minute_bar is None:
        return []
    close = float(minute_bar["close"])
    minute_start = minute_bar["minute_start"]
    out: list[Candidate] = []
    for side in ("support", "resistance"):
        out += _box_rules(code, close, minute_start, side, boxes.get(side), config)
    prev_close = None if prev_minute_bar is None else float(prev_minute_bar["close"])
    out += _entry_rules(code, close, prev_close, minute_start, boxes, config)
    out += _exit_rules(code, close, prev_close, minute_start, boxes, config)
    out += _trendline_rules(code, close, minute_start, hourly, trendlines, hourly_atr, config,
                            minute_bars=minute_bars)
    return out
