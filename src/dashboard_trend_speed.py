"""Read-only market input and a separate, on-demand SQLite cache for Trend Speed."""

import hashlib
import json
import os
import sqlite3
from contextlib import closing
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import db
import session_bars as sb
from trend_speed import TrendSpeed


CACHE_VERSION = 2
MINUTE = timedelta(minutes=1)
# Bar length (None: one trading day) and the days sent when a chart is opened.
TIMEFRAMES = {
    "15m": (timedelta(minutes=15), 30),
    "1h": (timedelta(hours=1), 90),
    "4h": (timedelta(hours=4), 365),
    "1d": (None, 365),
}
TAIPEI = timezone(timedelta(hours=8))
HISTORY_PAGE = 180


def _epoch(stamp):
    return int(stamp.replace(tzinfo=TAIPEI).timestamp())


def _json(data):
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _sessions(first, cutoff, calendar):
    """Verified sessions take precedence. Older bars and Mock use observed sessions."""
    if first >= cutoff:
        return []
    sessions = []
    legacy_end = min(cutoff, calendar.start.to_pydatetime()) if calendar else cutoff
    day = first.date() - timedelta(days=1)
    while day <= legacy_end.date() and first < legacy_end:
        for start, end, night in (
            (datetime.combine(day, sb.DAY_START), datetime.combine(day, sb.DAY_END), False),
            (datetime.combine(day, sb.NIGHT_START),
             datetime.combine(day + timedelta(days=1), sb.NIGHT_END), True),
        ):
            if not calendar or end <= calendar.start.to_pydatetime():
                sessions.append((start, end, night, False))
        day += timedelta(days=1)
    if calendar:
        for start, end in calendar.sessions:
            if end <= first or start >= cutoff:
                continue
            start, end = start.to_pydatetime(), end.to_pydatetime()
            night = start.time() >= sb.NIGHT_START or start.time() < sb.NIGHT_END
            if start == calendar.start and start.time() < sb.NIGHT_END:
                # The published coverage starts at midnight in an open night
                # session. Keep the session's 15:00 grid across that boundary.
                start = datetime.combine(start.date() - timedelta(days=1), sb.NIGHT_START)
            sessions.append((start, end, night, True))
    return sessions


def _slots(sessions, first, cutoff, interval):
    """Closed buckets as (spans, night, verified), anchored to each session open."""
    slots = []
    for start, end, night, verified in sessions:
        while start < end:
            stop = min(start + interval, end)
            if start >= first and stop <= cutoff:
                slots.append((((start, stop),), night, verified))
            start = stop
    return slots


def _daily_slots(source, code, sessions, first, cutoff):
    """One bucket per trading day: every night session since the last day session, then the day."""
    slots, spans, certified = [], [], True
    for start, end, night, verified in sessions:
        if start < first or end > cutoff:
            continue
        # Without a calendar, a session with no bars is a weekend or holiday.
        if not verified and not source.execute(
            "SELECT 1 FROM minute_bars WHERE code=? AND minute_start>=? AND minute_start<? LIMIT 1",
            (code, start.isoformat(" "), end.isoformat(" ")),
        ).fetchone():
            continue
        spans.append((start, end))
        certified = certified and verified
        if not night:
            slots.append((tuple(spans), False, certified))
            spans, certified = [], True
    return slots


def _closed_bars(source, code, slots, empty_minutes, state):
    if not slots:
        return []
    minutes = source.execute(
        """SELECT minute_start,open,high,low,close,volume FROM minute_bars
           WHERE code=? AND minute_start>=? AND minute_start<? ORDER BY minute_start""",
        (code, slots[0][0][0][0].isoformat(" "), slots[-1][0][-1][1].isoformat(" ")),
    )
    rows = ((datetime.fromisoformat(row[0]), tuple(row)[1:]) for row in minutes)
    pending = next(rows, None)
    result = []
    for spans, night, verified in slots:
        prices = {}
        for start, end in spans:
            while pending is not None and pending[0] < end:
                if pending[0] >= start and all(value is not None for value in pending[1]):
                    prices[pending[0]] = pending[1]
                pending = next(rows, None)
        count = sum((end - start) // MINUTE for start, end in spans)
        missing = count - len(prices)
        if missing and verified:
            missing = sum(start + i * MINUTE not in prices and start + i * MINUTE not in empty_minutes
                          for start, end in spans for i in range((end - start) // MINUTE))
        # A daily bar is stamped with its day session, so it carries the trading date.
        base = dict(time=_epoch(spans[-1][0]), end=_epoch(spans[-1][1]), night=night)
        if prices and not missing:
            ohlcv = list(prices.values())
            bar = dict(base, open=ohlcv[0][0], high=max(row[1] for row in ohlcv),
                       low=min(row[2] for row in ohlcv), close=ohlcv[-1][3],
                       volume=sum(row[4] for row in ohlcv), no_trade=count - len(prices))
            bar.update(state.step(bar["open"], bar["close"]))
            result.append(bar)
        elif missing and (verified or prices):
            result.append(dict(base, missing=missing))
    return result


def _market_head(source, code):
    revision = source.execute("SELECT revision FROM market_data_versions WHERE code=?", (code,)).fetchone()
    newest = source.execute(
        "SELECT minute_start FROM minute_bars WHERE code=? ORDER BY minute_start DESC LIMIT 1", (code,),
    ).fetchone()
    return (revision[0] if revision else 0, newest[0] if newest else None)


def _append_only(source, code, previous, revision, newest):
    if revision == previous["revision"]:
        return newest == previous["newest"]
    if newest is None or previous["newest"] is None or newest <= previous["newest"] or revision < previous["revision"]:
        return False
    # The repo inserts new keys and updates or deletes existing keys. Every
    # added tail row consumes one revision, so extra revisions imply a repair.
    count, first = source.execute(
        "SELECT COUNT(*), MIN(minute_start) FROM minute_bars WHERE code=? AND minute_start>?",
        (code, previous["newest"]),
    ).fetchone()
    return count == revision - previous["revision"] and (not previous["end"] or first >= previous["end"])


def _cache_meta(cache, key):
    row = cache.execute("SELECT payload FROM snapshots WHERE source=?", (key,)).fetchone()
    return json.loads(row[0]) if row else None


def _refresh(cache, source, key, provenance, code, now, calendar, interval):
    revision, newest = _market_head(source, code)
    previous = _cache_meta(cache, key)
    reuse = (previous is not None and previous["provenance"] == provenance
             and (not previous["end"] or previous["end"] <= now.isoformat(" "))
             and _append_only(source, code, previous, revision, newest))
    if reuse and newest == previous["newest"] and previous["checked_at"] == now.isoformat(" "):
        return previous

    cutoff = min(now, datetime.fromisoformat(newest) + MINUTE) if newest else None
    empty_minutes = calendar.empty_minutes if calendar else ()
    if cutoff is not None:
        while cutoff < now and cutoff in empty_minutes:
            cutoff += MINUTE
    end = previous["end"] if reuse else None
    earliest = None
    if end:
        first = datetime.fromisoformat(end)
    elif newest:
        earliest = datetime.fromisoformat(source.execute(
            "SELECT minute_start FROM minute_bars WHERE code=? ORDER BY minute_start LIMIT 1", (code,),
        ).fetchone()[0])
        # Include the bucket containing the first observation, even overnight.
        # A trading day can open before a long holiday, so a daily chart looks further back.
        first = datetime.combine(earliest.date() - timedelta(days=1 if interval else 20), datetime.min.time())
    else:
        first = now
    sessions = _sessions(first, cutoff, calendar) if cutoff is not None else []
    slots = (_slots(sessions, first, cutoff, interval) if interval
             else _daily_slots(source, code, sessions, first, cutoff))
    if earliest is not None:
        slots = [slot for slot in slots if slot[0][-1][1] > earliest]
    if reuse and not slots:
        return previous
    state = TrendSpeed(**previous["state"]) if reuse else TrendSpeed()
    rows = _closed_bars(source, code, slots, empty_minutes, state)

    if not reuse:
        cache.execute("DELETE FROM bars WHERE source=?", (key,))
    if rows:
        cache.executemany("INSERT INTO bars(source,time,complete,payload) VALUES (?,?,?,?)",
                          ((key, row["time"], "close" in row, _json(row)) for row in rows))
    meta = dict(
        provenance=provenance, revision=revision, newest=newest,
        checked_at=now.isoformat(" "),
        end=slots[-1][0][-1][1].isoformat(" ") if slots else end,
        version=previous["version"] if reuse and not rows else uuid4().hex,
        state=asdict(state),
    )
    cache.execute("INSERT OR REPLACE INTO snapshots(source,payload) VALUES (?,?)", (key, _json(meta)))
    return meta


def load_chart(path, code, mode, now, calendar, calendar_version, timeframe="15m", *, before=None, since=None, etags=()):
    """Return an ETag and page, or an ETag and None when the page is unchanged."""
    interval, recent_days = TIMEFRAMES[timeframe]
    path = Path(path).resolve()
    stat = path.stat()
    identity = [stat.st_dev, stat.st_ino, getattr(stat, "st_birthtime_ns", None)]
    if os.name == "nt" and identity[-1] is None:
        identity[-1] = stat.st_ctime_ns
    provenance = [CACHE_VERSION, identity, calendar_version]
    key = _json([str(path), mode, code])
    now = now.to_pydatetime().replace(second=0, microsecond=0)
    cache_path = path.with_name(f"dashboard_{timeframe}_cache.db")
    if cache_path.exists() and cache_path.samefile(path):
        raise OSError("Trend Speed cache must be separate from market data")
    with closing(sqlite3.connect(cache_path, timeout=10)) as cache, db.read_session(path) as source:
        source.execute("BEGIN")
        with cache:
            cache.execute("BEGIN IMMEDIATE")
            cache.execute("CREATE TABLE IF NOT EXISTS snapshots (source TEXT PRIMARY KEY, payload TEXT NOT NULL)")
            cache.execute("""CREATE TABLE IF NOT EXISTS bars (
                source TEXT, time INTEGER, complete INTEGER NOT NULL, payload TEXT NOT NULL,
                PRIMARY KEY(source,time)) WITHOUT ROWID""")
            meta = _refresh(cache, source, key, provenance, code, now, calendar, interval)
            etag = '"' + hashlib.sha256(_json([meta["version"], before, since]).encode()).hexdigest() + '"'
            if etag in etags or "*" in etags:
                return etag, None
            return etag, dict(_page(cache, key, meta, before, since, recent_days),
                              code=code, timeframe=timeframe, recent_days=recent_days)


def _page(cache, key, meta, before, since, recent_days):
    last = cache.execute(
        "SELECT time, payload FROM bars WHERE source=? AND complete=1 ORDER BY time DESC LIMIT 1", (key,),
    ).fetchone()
    recent_from = last[0] - recent_days * 86400 if last else None
    if before is not None:
        rows = cache.execute("SELECT payload FROM bars WHERE source=? AND time<? ORDER BY time DESC LIMIT ?",
                             (key, before, HISTORY_PAGE)).fetchall()[::-1]
    elif since is not None or recent_from is not None:
        start = min(since, recent_from) if since is not None and recent_from is not None else (since if since is not None else recent_from)
        rows = cache.execute("SELECT payload FROM bars WHERE source=? AND time>=? ORDER BY time", (key, start))
    else:
        rows = cache.execute("SELECT payload FROM bars WHERE source=? ORDER BY time", (key,))
    bars = [json.loads(row[0]) for row in rows]
    has_more = bool(bars and cache.execute("SELECT 1 FROM bars WHERE source=? AND time<? LIMIT 1",
                                          (key, bars[0]["time"])).fetchone())
    return dict(bars=bars, recent_from=recent_from, has_more=has_more,
                version=meta["version"], last_closed_at=json.loads(last[1])["end"] if last else None)
