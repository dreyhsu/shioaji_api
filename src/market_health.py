"""Session-aware validation and atomic health files, independent of SQLite writes.

An explicit exchange calendar is required to certify completeness. Without it,
weekday hours are only a polling hint; they never certify recovery or enable
curve signals. No file, network or broker access occurs at import time.
"""
from __future__ import annotations

from dataclasses import dataclass, fields
from datetime import timedelta
import hashlib
import importlib.metadata
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import uuid

import pandas as pd
import market_clock
from config_io import read_config
from connection_recovery import RecoveryPolicy
from file_lease import FileLease, LeaseUnavailable

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = ROOT / "config" / "market_health.ini"
IS_WINDOWS = sys.platform == "win32"


@dataclass(frozen=True)
class HealthSettings:
    calendar_path: str = str(ROOT / "config" / "market_calendar.ini")
    bar_lag_seconds: float = 180
    tick_stale_seconds: float = 10
    tick_recovery_seconds: float = 60
    book_stale_seconds: float = 60
    heartbeat_seconds: float = 180
    order_sync_seconds: float = 60
    pending_order_sync_seconds: float = 2
    position_sync_seconds: float = 600
    accounting_retry_seconds: float = 60
    margin_sync_seconds: float = 900
    realized_sync_seconds: float = 900
    operation_timeout_seconds: float = 120
    api_timeout_ms: int = 30000
    recovery_failure_threshold: int = 2
    recovery_initial_seconds: float = 5
    recovery_maximum_seconds: float = 120
    recovery_slow_after: int = 6
    recovery_cooldown_seconds: float = 600
    # Promote only after simulation verifies cross-session login/logout effects.
    trading_reconnect_enabled: bool = False
    alert_repeat_seconds: float = 900
    notification_retry_seconds: float = 60

    def __post_init__(self):
        for item in fields(self):
            value = getattr(self, item.name)
            if item.name not in {"calendar_path", "trading_reconnect_enabled"}:
                if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
                    raise ValueError(f"{item.name} must be positive and finite")
        if type(self.trading_reconnect_enabled) is not bool:
            raise ValueError("trading_reconnect_enabled must be boolean")
        if self.tick_recovery_seconds < self.tick_stale_seconds:
            raise ValueError("tick recovery must allow a subscription grace period")
        if type(self.api_timeout_ms) is not int or type(self.recovery_failure_threshold) is not int or type(self.recovery_slow_after) is not int:
            raise ValueError("timeouts and failure counts must be integers")
        self.policy()

    def policy(self):
        return RecoveryPolicy(self.recovery_failure_threshold, self.recovery_initial_seconds,
                              self.recovery_maximum_seconds, self.recovery_slow_after, self.recovery_cooldown_seconds)


def load_settings(path=DEFAULT_CONFIG):
    path = Path(path)
    if not path.exists():
        return HealthSettings()
    values = read_config(path)
    if not isinstance(values, dict) or set(values) - {item.name for item in fields(HealthSettings)}:
        raise ValueError(f"invalid market health settings: {path}")
    if "calendar_path" in values:
        values["calendar_path"] = str((path.parent / values["calendar_path"]).resolve())
    return HealthSettings(**values)


class CalendarCache:
    """Process-local calendar, invalidated on edits, replacement or disappearance."""

    def __init__(self):
        self.key = self.calendar = None

    def load(self, path):
        path = Path(path)
        try:
            stat = path.stat()
            key = (path, stat.st_mtime_ns, stat.st_size, stat.st_ino, stat.st_ctime_ns)
        except OSError:
            key = None
        if key is None or self.key != key or self.calendar is None or self.calendar.error:
            self.calendar = SessionCalendar.load(path)
            self.key = key
        return self.calendar


class SessionCalendar:
    """Explicit Taipei session intervals, including special closes and holidays.

    coverage_start/end certify ALL sessions in that interval; holidays are the
    absence of sessions. Empty-minute evidence is explicit and never fabricated.
    """
    def __init__(self, document=None):
        self.source = None
        self.start = self.end = None
        self.sessions = []
        self.empty_minutes = set()
        self._global_empty_minutes = self.empty_minutes
        self.empty_minutes_by_code = {}
        self.error = "exchange calendar not configured"
        if document is None:
            return
        if not document.get("source"):
            raise ValueError("calendar requires a provenance/source")
        if any(word in str(document["source"]).lower() for word in ("example only", "replace with")):
            raise ValueError("example calendar must be reviewed before use")
        self.source = str(document["source"])
        self.start, self.end = map(pd.Timestamp, (document["coverage_start"], document["coverage_end"]))
        if self.start.tzinfo or self.end.tzinfo or self.start >= self.end:
            raise ValueError("calendar coverage must be increasing naive Taipei timestamps")
        for row in document["sessions"]:
            start, end = map(pd.Timestamp, (row["start"], row["end"]))
            if start.tzinfo or end.tzinfo or not self.start <= start < end <= self.end:
                raise ValueError("session outside calendar coverage")
            if start != start.floor("min") or end != end.floor("min"):
                raise ValueError("sessions must use minute boundaries")
            self.sessions.append((start, end))
        self.sessions.sort()
        if any(a[1] > b[0] for a, b in zip(self.sessions, self.sessions[1:])):
            raise ValueError("overlapping calendar sessions")
        for row in document.get("confirmed_empty_minutes", []):
            stamp = pd.Timestamp(row["minute_start"])
            if not row.get("evidence") or not any(a <= stamp < b for a, b in self.sessions):
                raise ValueError("empty minute needs in-session evidence")
            code = row.get('code')
            if code is not None:
                if not isinstance(code, str) or not code.isalnum():
                    raise ValueError('empty minute needs a valid contract code')
                self.empty_minutes_by_code.setdefault(code, set()).add(stamp)
            else:
                self.empty_minutes.add(stamp)
        self.error = None

    def for_code(self, code):
        """Apply no-trade evidence only to the instrument it certifies."""
        from copy import copy
        result = copy(self)
        result.empty_minutes = self._global_empty_minutes | self.empty_minutes_by_code.get(code, set())
        return result

    @classmethod
    def load(cls, path):
        try:
            return cls(read_config(path))
        except (OSError, ValueError, KeyError, TypeError) as error:
            result = cls()
            result.error = f"calendar unavailable: {type(error).__name__}"
            return result

    def covered(self, stamp):
        return self.start is not None and self.start <= pd.Timestamp(stamp) < self.end

    def consecutive_trading_minutes(self, previous, current):
        """Accept contiguous candles or verified close-to-open session boundaries.

        A session break contains no missing trading minutes. Missing candles at
        either edge, or an entire missing session, must still reject the pair.
        """
        previous, current = pd.Timestamp(previous), pd.Timestamp(current)
        minute = pd.Timedelta(minutes=1)
        if current - previous == minute:
            return True
        if not self.covered(previous) or not self.covered(current):
            return False
        return any(previous == end - minute and current == next_start
                   for (_, end), (next_start, _) in zip(self.sessions, self.sessions[1:]))

    def active(self, now):
        now = pd.Timestamp(now)
        if self.covered(now):
            return any(start <= now < end for start, end in self.sessions)
        # Only a polling hint. Friday's night session continues into Saturday.
        clock = now.time()
        if clock >= pd.Timestamp("15:00").time():
            return now.weekday() < 5
        if clock < pd.Timestamp("05:00").time():
            return (now - pd.Timedelta(days=1)).weekday() < 5
        return now.weekday() < 5 and pd.Timestamp("08:45").time() <= clock < pd.Timestamp("13:45").time()

    def expected_minutes(self, start, now):
        """Only CLOSED minutes; session end is exclusive."""
        pieces = []
        for left, right in self.sessions:
            left = max(left, pd.Timestamp(start).ceil("min"))
            right = min(right, pd.Timestamp(now).floor("min"))
            if left < right:
                pieces.extend(pd.date_range(left, right - pd.Timedelta(minutes=1), freq="min"))
        return set(pieces) - self.empty_minutes


def _bar_validation_facts(bars, now, calendar, since, lag_seconds, pending_repair_minutes):
    """History-sized work; facts change only with data or minute/maturity boundaries."""
    stamps = set(pd.to_datetime(bars["minute_start"])) if not bars.empty else set()
    closed = sorted(stamp for stamp in stamps if stamp + pd.Timedelta(minutes=1) <= now)
    latest = closed[-1] if closed else None
    expected = calendar.expected_minutes(since, now)
    # Delay is tolerated only at the live edge, never as an unexplained interior gap.
    mature = {stamp for stamp in expected if stamp + pd.Timedelta(minutes=1, seconds=lag_seconds) <= now}
    if latest is not None:
        mature |= {stamp for stamp in expected if stamp < latest}
    if not calendar.active(now):
        mature = expected  # final closing minute must be fetched after session end
    missing = sorted(mature - stamps)
    # Explicitly incomplete tick minutes remain absent from strategy data and
    # visible as repair work, but do not disable trading on current complete bars.
    pending_repair = sorted((expected - stamps) & set(pd.to_datetime(list(pending_repair_minutes))))
    blocking_missing = sorted(set(missing) - set(pending_repair))
    expected_latest = max(expected) if expected else None
    return dict(latest=latest, expected=bool(expected), expected_latest=expected_latest,
                missing=missing, pending_repair=pending_repair, blocking_missing=blocking_missing,
                future_count=sum(stamp > now for stamp in stamps))


def _bar_validation_result(facts, now, calendar, since, lag_seconds):
    latest, expected_latest = facts['latest'], facts['expected_latest']
    active = calendar.active(now)
    lag = (None if latest is None or expected_latest is None else
           max(0, ((now - pd.Timedelta(minutes=1) if active else expected_latest) - latest).total_seconds()))
    current_start = next((start for start, end in calendar.sessions if start <= now < end), None)
    opening_grace = (current_start is not None and (latest is None or latest < current_start)
                     and (now - current_start).total_seconds() <= lag_seconds + 60)
    covered = calendar.covered(now) and calendar.covered(since)
    ready = (covered and not facts['blocking_missing'] and not facts['future_count'] and not opening_grace
             and (not facts['expected'] or latest is not None and lag is not None and lag <= lag_seconds))
    return {"ready": ready, "calendar_verified": covered, "calendar_error": calendar.error,
            "active_session": active, "opening_grace": opening_grace, "last_minute_start": iso(latest),
            "expected_minute_start": iso(expected_latest), "lag_seconds": lag,
            "missing_count": len(facts['missing']), "missing_sample": [iso(stamp) for stamp in facts['missing'][:20]],
            "blocking_missing_count": len(facts['blocking_missing']),
            "pending_repair_count": len(facts['pending_repair']),
            "pending_repair_sample": [iso(stamp) for stamp in facts['pending_repair'][:20]],
            "future_count": facts['future_count'],
            "validation_since": iso(since)}


def validate_bars(bars, now, calendar, *, since, lag_seconds=180, pending_repair_minutes=()):
    now, since = pd.Timestamp(now), pd.Timestamp(since)
    facts = _bar_validation_facts(bars, now, calendar, since, lag_seconds, pending_repair_minutes)
    return _bar_validation_result(facts, now, calendar, since, lag_seconds)


class BarValidationCache:
    """Reuse historical checks, but recompute time-sensitive readiness on every call.

    Callers replace the bars frame/calendar when their contents change. Non-integral
    lag budgets have a separate maturity boundary; caching by minute alone is unsafe.
    """
    def __init__(self):
        self.bars = self.calendar = self.key = self.facts = None

    def validate(self, bars, now, calendar, *, since, lag_seconds=180, pending_repair_minutes=()):
        now, since = pd.Timestamp(now), pd.Timestamp(since)
        key = (since, now.floor('min'), (now - pd.Timedelta(seconds=lag_seconds)).floor('min'),
               lag_seconds, tuple(pending_repair_minutes))
        if bars is not self.bars or calendar is not self.calendar or key != self.key:
            facts = _bar_validation_facts(bars, now, calendar, since, lag_seconds, pending_repair_minutes)
            self.bars, self.calendar, self.key, self.facts = bars, calendar, key, facts
        return _bar_validation_result(self.facts, now, calendar, since, lag_seconds)


def iso(value):
    return None if value is None else pd.Timestamp(value).isoformat(sep=" ")


def health_path(db_path, role, code):
    if not code.isalnum() or role not in {"monitor", "trading"}:
        raise ValueError("invalid health identity")
    path = Path(db_path).resolve()
    return path.parent / ".health" / path.name / f"{role}-{code}.json"


def read_health(path):
    try:
        result = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        return result if isinstance(result, dict) else {}
    except (OSError, ValueError):
        return {}


def atomic_json(path, document):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(document, stream, ensure_ascii=False, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        # Windows readers/antivirus may briefly deny replacing an open file.
        # Keep the old snapshot intact and retry briefly; permanent denial is
        # still reported rather than deleting the destination or hiding I/O errors.
        for attempt in range(4):
            try:
                os.replace(temporary, path)
                break
            except PermissionError:
                if not IS_WINDOWS or attempt == 3:
                    raise
                time.sleep(0.01 * 2 ** attempt)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def fingerprint():
    sources = {}
    for name in ("monitor.py", "monitor_ticks.py", "tick_fetcher.py", "market_fetcher.py", "position_manager.py",
                 "dashboard.py", "trading.py", "shioaji_client.py", "market_health.py", "connection_recovery.py",
                 "db.py", "orderbook.py", "session_bars.py", "market_clock.py", "curve_entry.py", "curve_entry_controller.py",
                 "shioaji_order_adapter.py", "place_order.py", "file_lease.py", "external_reconciliation.py",
                 "monitor_notify.py", "alert_rules.py", "latency_trace.py", "trade.py", "trade_service.py", "tick_protection.py", "broker_sync.py"):
        sources[name] = hashlib.sha256((ROOT / "src" / name).read_bytes()).hexdigest()
    try:
        revision = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True, timeout=2).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        revision = "unknown"
    return {"pid": os.getpid(), "python": sys.executable, "cwd": str(Path.cwd()),
            "revision": revision, "source_hashes": sources, "shioaji": importlib.metadata.version("shioaji")}


class HealthPublisher:
    """One writer per DB/role/code, with a lock released automatically on death."""
    def __init__(self, db_path, role, code, mode, *, clock=market_clock.now):
        self.path = health_path(db_path, role, code)
        self.clock = clock
        self.lock = None
        self.document = {"schema": 1, "instance": uuid.uuid4().hex, "role": role, "code": code,
                         "db_path": str(Path(db_path).resolve()), "mode": mode,
                         "started_at": iso(clock()), "state": "starting"}

    def acquire(self):
        if self.lock is not None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lease = FileLease(self.path.with_suffix(".lock"))
        try:
            lease.acquire()
        except LeaseUnavailable:
            raise RuntimeError(f"another {self.document['role']} owns {self.path}") from None
        self.lock = lease
        try:
            self.document.update(fingerprint())
            self.publish()
        except BaseException:
            self.lock = None
            lease.close()
            raise

    def publish(self, **changes):
        if self.lock is None:
            raise RuntimeError("health publisher must acquire ownership first")
        self.document.update(changes)
        self.document["heartbeat_at"] = iso(self.clock())
        atomic_json(self.path, self.document)

    def close(self):
        if self.lock is not None:
            try:
                self.publish(state="stopped")
            finally:
                self.lock.close()
                self.lock = None


def monitor_ready(db_path, code, now, settings, *, mode=None):
    document = read_health(health_path(db_path, "monitor", code))
    try:
        age = (pd.Timestamp(now) - pd.Timestamp(document["heartbeat_at"])).total_seconds()
        ready = (document["db_path"] == str(Path(db_path).resolve()) and document["code"] == code
                 and (mode is None or document.get("mode") == mode)
                 and document["state"] == "healthy" and document["bars"]["ready"]
                 and -5 <= age <= settings.heartbeat_seconds)
        completed_age = (pd.Timestamp(now) - pd.Timestamp(document.get('cycle_completed_at', document['heartbeat_at']))).total_seconds()
        ready = ready and -5 <= completed_age <= settings.heartbeat_seconds
        if document.get('operation'):
            operation_age = (pd.Timestamp(now) - pd.Timestamp(document['operation_started'])).total_seconds()
            ready = ready and -5 <= operation_age <= settings.operation_timeout_seconds
        calendar = SessionCalendar.load(settings.calendar_path)
        if not calendar.covered(now):
            ready = False
        elif calendar.active(now):
            last = pd.Timestamp(document["bars"]["last_minute_start"])
            ready = ready and pd.notna(last) and -5 <= (pd.Timestamp(now) - last - pd.Timedelta(minutes=1)).total_seconds() <= settings.bar_lag_seconds
        return bool(ready), document
    except (KeyError, TypeError, ValueError):
        return False, document
