"""Shioaji order entry and persistent tick/1m-close exit monitoring."""

from __future__ import annotations

import json
import math
import os
import threading
import time
import uuid
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any
from functools import wraps

import pandas as pd
import shioaji as sj
from dotenv import load_dotenv

import db
from config_io import read_config, loads_config
from order_reconciliation import pending_command
from latency_trace import link_order, order_link, trace_scope
import market_clock
import market_health as mh
from connection_recovery import RecoveryGate, error_kind
import session_bars as sb
import snr_core as snr
import shioaji_client as sc
import trendline as tl
from place_order import OrderRequest, OrderContext, validate_request, place_order
from shioaji_order_adapter import ShioajiOrderAdapter
from curve_entry_controller import CurveEntryController
from entry_notify import EntryNotifier
import pnl_calendar
from profit_lock import ProfitLockPolicy
import external_reconciliation as er
from position_reconciliation import plan_cover_repairs, position_totals, ReconciliationPending
from alert_rules import DEFAULT_CONFIG_PATH as DEFAULT_ALERTS_PATH

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SETTINGS_PATH = PROJECT_ROOT / "config" / "trading.ini"
TICK_STALE_SECONDS = 10
MONITOR_INTERVAL_SECONDS = 0.5


class CancelNotSubmitted(ValueError):
    """A cancellation was rejected before any broker mutation was attempted."""


class RiskConflict(ValueError):
    """The editor's snapshot is no longer current."""


class RiskConfirmation(ValueError):
    """Saving these settings can immediately trigger an exit."""


def risk_locked(method):
    @wraps(method)
    def locked(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)
    return locked


def align_tick(price: float, tick: float, direction: int = 0) -> float:
    units = price / tick
    units = math.ceil(units - 1e-9) if direction > 0 else math.floor(units + 1e-9) if direction < 0 else round(units)
    return round(units * tick, 10)


def stop_target_prices(action: str, entry_price: float, atr: float,
                       stop_atr_multiplier: float = 0.5,
                       target_atr_multiplier: float = 2.0) -> tuple[float, float]:
    """Return ATR defaults using the multipliers captured for this order."""
    if action not in {"Buy", "Sell"}:
        raise ValueError("action must be Buy or Sell")
    if not math.isfinite(entry_price) or not math.isfinite(atr) or atr <= 0:
        raise ValueError("entry price and ATR must be finite; ATR must be positive")
    for value in (stop_atr_multiplier, target_atr_multiplier):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
            raise ValueError("ATR multipliers must be positive finite numbers")
    direction = 1 if action == "Buy" else -1
    return entry_price - direction * stop_atr_multiplier * atr, entry_price + direction * target_atr_multiplier * atr


def order_stop_target_prices(row, entry_price=None, atr=None):
    """Legacy orders keep their historical defaults, independent of live INI edits."""
    return stop_target_prices(row['action'], row['avg_fill_price'] if entry_price is None else entry_price,
        row['atr'] if atr is None else atr, row.get('stop_atr_multiplier', 0.5), row.get('target_atr_multiplier', 2.0))


def crossed_exit(action: str, price: float, stop: float | None, target: float | None) -> str | None:
    """Return the first applicable fixed exit reason for the latest quote."""
    if action == "Buy":
        if stop is not None and price <= stop:
            return "stop"
        if target is not None and price >= target:
            return "target"
    else:
        if stop is not None and price >= stop:
            return "stop"
        if target is not None and price <= target:
            return "target"
    return None


def crossed_curve_close(
    action: str,
    previous_close: float,
    previous_curve: float,
    current_close: float,
    current_curve: float,
) -> bool:
    """Check the direction of a close-to-close crossing; callers validate timing."""
    if action == "Buy":
        return previous_close > previous_curve and current_close <= current_curve
    if action == "Sell":
        return previous_close < previous_curve and current_close >= current_curve
    raise ValueError("action must be Buy or Sell")


def _value(obj: Any, name: str, default=None):
    try:
        result = getattr(obj, name)
    except Exception:  # noqa: BLE001 - Shioaji fields can be lazy wrappers
        return default
    if result is None:
        return default
    return result


def _enum_text(value: Any) -> str:
    return str(getattr(value, "value", value))


def _trade_status(trade: Any) -> str:
    return _enum_text(_value(_value(trade, "status"), "status", "Unknown"))


def _trade_id(trade: Any) -> str | None:
    return _value(_value(trade, "order"), "id") or _value(_value(trade, "status"), "id")


def _fill_summary(trade: Any, *, confirmed_price_only=False) -> tuple[int, float | None]:
    status = _value(trade, "status")
    filled = int(_value(status, "deal_quantity", 0) or 0)
    deals = _value(status, "deals", []) or []
    if isinstance(deals, dict):
        deals = list(deals.values())
    total_quantity = 0
    total_value = 0.0
    invalid_deal_price = False
    for deal in deals:
        quantity = int(_value(deal, "quantity", 0) or 0)
        price = float(_value(deal, "price", 0) or 0)
        if quantity > 0 and (not math.isfinite(price) or price <= 0):
            invalid_deal_price = True
        total_quantity += quantity
        total_value += quantity * price
    if total_quantity:
        if confirmed_price_only and invalid_deal_price:
            return max(filled, total_quantity), None
        return max(filled, total_quantity), total_value / total_quantity
    average = _value(status, "average_price") or _value(status, "deal_price")
    order = _value(trade, "order")
    if average is None and filled and not confirmed_price_only:
        average = _value(status, "modified_price") or _value(order, "price")
    if confirmed_price_only and average is not None and (not math.isfinite(float(average)) or float(average) <= 0):
        average = None
    return filled, None if average is None else float(average)


class TradingService:
    """Own one Shioaji session and reconcile managed order state across restarts.

    ``api_factory`` is injectable so order logic can be exercised without network
    access.  Production callers use the installed Shioaji SDK from the ``tss``
    environment and the project's existing .env settings.
    """

    def __init__(
        self,
        db_path: Path | str,
        code: str,
        *,
        settings_path: Path | str = DEFAULT_SETTINGS_PATH,
        api_factory=None,
        simulation: bool | None = None,
        clock=None,
        start_worker: bool = True,
        sdk=None,
        enable_telegram: bool = True,
        alerts_path: Path | str = DEFAULT_ALERTS_PATH,
        health_enabled: bool | None = None,
        health_settings: mh.HealthSettings | None = None,
        health_config: Path | str = mh.DEFAULT_CONFIG,
        calendar: mh.SessionCalendar | None = None,
        monotonic=None,
    ) -> None:
        self.db_path = Path(db_path)
        self.code = code
        self.settings_path = Path(settings_path)
        self.api_factory = api_factory
        self._simulation = simulation
        self._now = clock or (lambda: market_clock.now())
        self._worker_enabled = start_worker
        self._sdk = sdk or sj
        self._lock = threading.RLock()
        self._api = None
        self._api_context: AbstractContextManager | None = None
        self._connect_error: str | None = None
        self._subscribed: set[str] = set()
        self._quotes: dict[str, dict] = {}
        self._quote_aliases: dict[str, str] = {}
        self._curve_cache: dict[tuple[int, str], tuple[float, float | None]] = {}
        self._curve_break_cache: dict[tuple[str, int, str, str], tuple[float, str | None]] = {}
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._last_sync = 0.0
        self._connected_simulation = None
        self.health_settings = health_settings or mh.load_settings(health_config)
        self._health_enabled = api_factory is None if health_enabled is None else health_enabled
        self._calendar = calendar or mh.SessionCalendar.load(self.health_settings.calendar_path)
        self._calendar_injected = calendar is not None
        self._monotonic = monotonic or time.monotonic
        self._recovery = RecoveryGate(self.health_settings.policy(), clock=self._monotonic)
        self._health = None
        self._generation = 0
        self._session_down = threading.Event()
        self._wanted: set[str] = set()
        self._subscription_at: dict[str, float] = {}
        self._resubscribe_at: dict[str, float] = {}
        self._quote_received: dict[str, float] = {}
        self._last_fresh_receipt: dict[str, float] = {}
        self._last_order_sync_at = None
        self._last_order_event_at = None
        self._last_position_sync_at = None
        self._broker_positions = []
        self._broker_ready = not self._health_enabled
        self._reconcile_required = self._health_enabled
        self._reconcile_error = None
        self._sync_ok = False
        self._last_external_sync = float('-inf')
        self._last_history_backfill = float('-inf')
        self._exit_blocks = {}
        self._entry_rebase = self._health_enabled
        self.curve_entry = CurveEntryController(self)
        self.entry_notifier = EntryNotifier(db_path, enabled=enable_telegram, alerts_path=alerts_path)
        from position_manager import PositionManager
        self.positions = PositionManager(self)

    @property
    def simulation(self) -> bool:
        if self._simulation is not None:
            return self._simulation
        load_dotenv(PROJECT_ROOT / ".env")
        return os.getenv("SHIOAJI_SIMULATION", "1") == "1"

    def auto_exit_enabled(self) -> bool:
        return self._setting_enabled("auto_exit_enabled")

    def auto_entry_enabled(self) -> bool:
        return self._setting_enabled("auto_entry_enabled")

    def _setting_enabled(self, key) -> bool:
        try:
            config = read_config(self.settings_path)
            return config.get(key, True) is True
        except (OSError, ValueError, AttributeError):
            return True

    def breakeven_settings(self) -> dict[str, float]:
        return self._point_settings({"breakeven_trigger_points": 100.0, "breakeven_offset_points": 5.0})

    def atr_settings(self) -> dict[str, Any]:
        """Reload new-order defaults atomically; invalid edits retain the last valid pair."""
        defaults = dict(stop_atr_multiplier=0.5, target_atr_multiplier=2.0)
        previous = getattr(self, '_atr_settings_valid', (None, defaults))
        try:
            raw = self.settings_path.read_text(encoding='utf-8-sig')
            settings = previous[1]
            if raw != previous[0]:
                config = loads_config(raw, self.settings_path)
                settings = {key: config.get(key, value) for key, value in defaults.items()}
                for value in settings.values():
                    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
                        raise ValueError('invalid ATR multiplier')
                settings = {key: float(value) for key, value in settings.items()}
            self._atr_settings_valid = (raw, settings)
            error = None
        except (OSError, ValueError, TypeError, OverflowError) as exc:
            settings = previous[1]
            error = 'settings_unavailable' if isinstance(exc, OSError) else 'invalid_config'
        return {**settings, 'atr_config_error': error}

    def _profit_lock_policy(self, row=None) -> ProfitLockPolicy:
        """Reload a whole policy, retaining the last valid policy on edit/read errors."""
        if row and row.get('_core_position'):
            return self.positions.order_policy(row)
        previous = getattr(self, '_profit_lock_valid', (None, ProfitLockPolicy()))
        try:
            raw = self.settings_path.read_text(encoding='utf-8-sig')
            policy = previous[1] if raw == previous[0] else ProfitLockPolicy.from_config(loads_config(raw, self.settings_path))
            self._profit_lock_valid = (raw, policy)
            self._profit_lock_config_error = None
            return policy
        except (OSError, ValueError, TypeError, OverflowError) as error:
            # Publish only the safe classification, never arbitrary config/exception text.
            self._profit_lock_config_error = 'settings_unavailable' if isinstance(error, OSError) else 'invalid_config'
            return previous[1]

    def profit_lock_settings(self) -> dict[str, Any]:
        policy = self._profit_lock_policy()
        return {**policy.public(), 'profit_lock_config_error': self._profit_lock_config_error}

    def _point_settings(self, defaults: dict[str, float]) -> dict[str, float]:
        """Reload point settings like the existing trading switches; retain safe defaults."""
        try:
            config = read_config(self.settings_path)
        except (OSError, ValueError):
            return defaults
        if not isinstance(config, dict):
            return defaults
        for key in defaults:
            value = config.get(key)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                continue
            try:
                value = float(value)
            except OverflowError:
                continue
            if math.isfinite(value) and value >= 0:
                defaults[key] = value
        return defaults

    def _order_breakeven_settings(self, row):
        settings = self.breakeven_settings()
        for key in settings:
            if row.get(key) is not None:
                settings[key] = float(row[key])
        return settings

    def _open(self):
        if self._api is not None:
            return self._api
        self._generation += 1
        generation = self._generation
        try:
            return self._open_generation(generation)
        except Exception:
            self._close_api()
            raise

    def _open_generation(self, generation):
        mode = self.simulation
        if self.api_factory is not None:
            self._api = self.api_factory(self.simulation)
        else:
            self._api_context = sc.connect(simulation=self.simulation)
            self._api = self._api_context.__enter__()
            if not self.simulation:
                load_dotenv(PROJECT_ROOT / ".env")
                required = ("SHIOAJI_CA_PATH", "SHIOAJI_CA_PASSWD", "SHIOAJI_PERSON_ID")
                missing = [name for name in required if not os.getenv(name)]
                if missing:
                    self._close_api()
                    raise RuntimeError("正式環境缺少憑證設定：" + ", ".join(missing))
                self._api.activate_ca(
                    ca_path=os.environ["SHIOAJI_CA_PATH"],
                    ca_passwd=os.environ["SHIOAJI_CA_PASSWD"],
                    person_id=os.environ["SHIOAJI_PERSON_ID"],
                )
        def on_tick(quote):
            with self._lock:
                if generation == self._generation:
                    self._on_tick(quote)
        self._api.set_on_tick_fop_v1_callback(on_tick)
        sc.bind_session_down(self._api, lambda: self._session_down.set() if generation == self._generation else None)
        if hasattr(self._api, "set_order_callback"):
            def on_order(*_args):
                if generation == self._generation:
                    self._last_order_event_at = mh.iso(self._now())
            self._api.set_order_callback(on_order)
        self._connected_simulation = mode
        self._connect_error = None
        for key in sorted(self._wanted):
            self._subscribe(self._find_contract(key))
        self._recover_subscriptions()
        self._start_worker()
        return self._api

    def _close_api(self) -> None:
        self._generation += 1
        if self._health_enabled:
            self._broker_ready = self._sync_ok = False
            self._reconcile_required = True
        self._subscribed.clear()
        self._quotes.clear()
        self._quote_received.clear()
        self._last_fresh_receipt.clear()
        self._quote_aliases.clear()
        self._subscription_at.clear()
        self._resubscribe_at.clear()
        if self._api_context is not None:
            try:
                self._api_context.__exit__(None, None, None)
            except Exception:  # noqa: BLE001
                pass
        elif self._api is not None:
            try:
                self._api.logout()
            except Exception:  # noqa: BLE001
                pass
        self._api = None
        self._api_context = None
        self._connected_simulation = None

    def _validate_connected_mode(self):
        if self._health is not None and self._health.document["mode"] != ("simulation" if self.simulation else "production"):
            raise ValueError("交易環境已改變，請重啟服務並重新確認")
        if self._api is not None and self._connected_simulation != self.simulation:
            raise ValueError("交易環境已改變，請重啟服務並重新確認")

    def _active_orders(self) -> list[dict]:
        with db.session(self.db_path) as conn:
            rows = conn.execute(
                "SELECT * FROM managed_orders WHERE active = 1 AND code = ? AND simulation = ? ORDER BY created_at DESC",
                (self.code, int(self.simulation)),
            ).fetchall()
        return [dict(row) for row in rows]

    def _recover_subscriptions(self) -> None:
        for row in self._active_orders():
            self._wanted.add(str(row["contract_code"]))
            self._subscription_at.setdefault(str(row["contract_code"]), self._monotonic())
            try:
                contract = self._find_contract(row["contract_code"])
                tick = float(_value(contract, "tick", 1) or 1)
                if tick != float(row.get("contract_tick") or 1):
                    with db.session(self.db_path) as conn:
                        conn.execute("UPDATE managed_orders SET contract_tick = ?, risk_revision = risk_revision + 1 WHERE id = ?",
                                     (tick, row["id"]))
                        conn.commit()
                self._subscribe(contract)
            except Exception as error:  # noqa: BLE001
                self._connect_error = f"合約行情恢復失敗：{error}"
        entry = self.curve_entry.snapshot()
        if entry and entry["state"] == "armed":
            self._wanted.add(str(entry["contract_code"]))
            self._subscription_at.setdefault(str(entry["contract_code"]), self._monotonic())
            try:
                self._subscribe(self._find_contract(entry["contract_code"]))
            except Exception as error:
                self._connect_error = f"進場行情恢復失敗：{error}"

    def _start_worker(self) -> None:
        if not self._worker_enabled:
            return
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._monitor_loop, name="shioaji-trading", daemon=True)
        self._thread.start()

    def _subscribe(self, contract) -> None:
        code = str(contract.code)
        self._wanted.add(code)
        symbol = str(_value(contract, "symbol", code))
        for alias in (code, symbol, _value(contract, "target_code"), _value(contract, "full_code")):
            if not alias:
                continue
            alias = str(alias)
            previous = self._quote_aliases.get(alias)
            self._quote_aliases[alias] = code if previous in {None, code} else ""
            if alias != code and self._quote_aliases[alias] == code:
                self._wanted.discard(alias)
        if code in self._subscribed:
            return
        self._subscription_at[code] = self._monotonic()
        self._api.quote.subscribe(
            contract, quote_type=self._sdk.QuoteType.Tick, version=self._sdk.QuoteVersion.v1
        )
        self._subscribed.add(code)

    def _on_tick(self, quote) -> None:
        try:
            alias = str(_value(quote, "code", ""))
            code = self._quote_aliases.get(alias, alias)
            price = float(_value(quote, "close"))
            stamp = pd.Timestamp(_value(quote, "datetime", self._now()))
            if stamp.tzinfo is not None:
                stamp = stamp.tz_convert("Asia/Taipei").tz_localize(None)
            if not math.isfinite(price) or price <= 0:
                return
            with self._lock:
                previous = self._quotes.get(code)
                if previous and stamp < previous["at"]:
                    return
                self._quotes[code] = {"price": price, "at": stamp}
                self._quote_received[code] = self._monotonic()
                if -5 <= (self._now() - stamp).total_seconds() <= self.health_settings.tick_stale_seconds:
                    self._last_fresh_receipt[code] = self._monotonic()
                    for row in self._active_orders():
                        if row["contract_code"] == code:
                            self._apply_breakeven(row, price)
        except Exception:  # noqa: BLE001 - callback runs on Shioaji's quote thread
            return

    def _trades_by_id(self, *, force=False) -> dict[str, Any]:
        if self._api is None:
            return {}
        try:
            kwargs = {"timeout": self.health_settings.api_timeout_ms} if self.api_factory is None else {}
            self._api.update_status(self._api.futopt_account, **kwargs)
            trades = {
                str(_trade_id(trade)): trade
                for trade in self._api.list_trades()
                if _trade_id(trade)
            }
            self._sync_pnl_history(trades)
            self._sync_ok = True
            self._last_order_sync_at = mh.iso(self._now())
            if self._position_checks_enabled():
                self._reconcile_required = True
                self._broker_ready = False
            return trades
        except Exception as error:  # noqa: BLE001
            self._sync_ok = self._broker_ready = False
            if self._health_enabled and error_kind(error) in {"session", "transport", "authentication"}:
                self._recovery.fail(error_kind(error), immediate=error_kind(error) in {"session", "authentication"})
            self._connect_error = f"委託狀態同步失敗：{type(error).__name__}"
            return {}

    def _position_checks_enabled(self):
        return self._health_enabled or callable(getattr(self._api, 'list_positions', None))

    def _sync_managed_orders(self, *, force=False):
        """Run on the order worker, before any strategy decision or new entry."""
        trades = self._trades_by_id(force=force)
        self.positions.observe(trades)
        for row in self._active_orders():
            entry = trades.get(str(row['entry_trade_id']))
            exit_trade = trades.get(str(row['exit_trade_id'])) if row.get('exit_trade_id') else None
            if entry is not None or exit_trade is not None:
                self._persist_trade_state(row['id'], entry=entry, exit_trade=exit_trade)
        self.positions.ensure_waves()
        if self.positions.offline_book():
            self.positions.reconcile(trades, authoritative=True)
        if self._position_checks_enabled() and self._reconcile_required:
            self._reconcile_broker(trades)
        self.positions.reconcile(trades, authoritative=self._broker_ready or not self._position_checks_enabled())
        if self.positions.error:
            self._broker_ready=False
            self._reconcile_required=True
            self._reconcile_error=self.positions.error
        return trades

    def _apply_cover_repairs(self, repairs):
        if not repairs:
            return
        stamp = mh.iso(self._now())
        with db.session(self.db_path) as conn:
            conn.execute('BEGIN IMMEDIATE')
            for source, target, source_changes, target_changes, trade, fills in repairs:
                for original, changes in ((source, source_changes), (target, target_changes)):
                    changes = dict(changes, updated_at=stamp, risk_revision=int(original['risk_revision']) + 1)
                    assignments = ', '.join(f'{key}=?' for key in changes)
                    cursor = conn.execute(f'UPDATE managed_orders SET {assignments} WHERE id=? AND risk_revision=? AND updated_at=?',
                        (*changes.values(), original['id'], original['risk_revision'], original['updated_at']))
                    if cursor.rowcount != 1:
                        raise ReconciliationPending('部位在核對期間已更新，等待重新核對')
                conn.execute('INSERT INTO order_reconciliations VALUES (?,?,?,?,?)',
                    (source['id'], target['id'], source['entry_trade_id'], json.dumps(dict(
                        source_before=source, target_before=target, source_changes=source_changes,
                        target_changes=target_changes), ensure_ascii=False), stamp))
                # A Cover is an exit fill of the original position, never a second entry.
                conn.execute("DELETE FROM pnl_fills WHERE order_id=? AND phase='entry'", (source['id'],))
                self._save_pnl(conn, {**target, **target_changes})
                conn.execute("DELETE FROM pnl_fills WHERE order_id=? AND phase='exit'", (target['id'],))
                conn.executemany('INSERT INTO pnl_fills VALUES (?,?,?,?,?,?,?,?)',
                    [(target['id'], 'exit', key, str(source['entry_trade_id']), at, day, qty, price)
                     for key, at, day, qty, price in fills])
                conn.execute('UPDATE pnl_order_metadata SET exit_error=NULL, updated_at=? WHERE order_id=?', (stamp, target['id']))
            conn.commit()
        for _, target, _, changes, _, _ in repairs:
            self.entry_notifier.notify_exit({**target, **changes})

    def _remember_order_identity(self, conn, row, entry):
        order = _value(entry, 'order')
        seqno = str(_value(order, 'seqno', '')).strip()
        ordno = str(_value(order, 'ordno', '')).strip()
        day = er.trading_day(row['created_at'], self._calendar)
        if not seqno or not ordno or set(ordno) == {'0'} or day is None:
            return
        account = _value(order, 'account', self._api.futopt_account)
        key = er.account_key(account)
        if key != er.account_key(self._api.futopt_account):
            raise ValueError('broker order account mismatch')
        existing = conn.execute('SELECT * FROM broker_order_identities WHERE order_id=?', (row['id'],)).fetchone()
        identity = (str(_trade_id(entry)), key, seqno, day, ordno)
        if existing and (tuple(existing[name] for name in ('broker_trade_id', 'account_key', 'seqno', 'entry_date')) != identity[:4]
                         or existing['ordno'] and existing['ordno'] != ordno):
            raise ReconciliationPending('進場委託身分已變動，暫停交易等待核對')
        conn.execute('''INSERT INTO broker_order_identities
            (order_id,broker_trade_id,account_key,seqno,entry_date,ordno,updated_at) VALUES (?,?,?,?,?,?,?)
            ON CONFLICT(order_id) DO UPDATE SET broker_trade_id=excluded.broker_trade_id,
            account_key=excluded.account_key, seqno=excluded.seqno, entry_date=excluded.entry_date,
            ordno=excluded.ordno, updated_at=excluded.updated_at''',
            (row['id'], *identity, mh.iso(self._now())))

    def _reconcile_external_closes(self, rows, actual, kwargs):
        """Only the broker worker reads accounting; throttle unresolved mismatches."""
        expected = position_totals(rows)
        backfill_only = not actual and not expected
        previous = self._last_external_sync
        if backfill_only:
            previous = max(previous, self._last_history_backfill)
        if (not callable(getattr(self._api, 'list_profit_loss', None))
                or not callable(getattr(self._api, 'list_profit_loss_detail', None))
                or self._monotonic() - previous < self.health_settings.realized_sync_seconds):
            return
        with db.read_session(self.db_path) as conn:
            if pending_command(conn, self.code, 'simulation' if self.simulation else 'production'):
                return
            lot_check = getattr(self, '_broker_lots_mismatch', None)
            if backfill_only:
                # Historical reporting is optional and shares the broker worker.
                # Never put its RPCs in front of an open position's protection.
                if rows or self.positions.attempts():
                    return
                rows = [dict(row) for row in conn.execute('''SELECT o.* FROM managed_orders o
                    JOIN pnl_order_metadata m ON m.order_id=o.id WHERE o.code=? AND o.simulation=?
                    AND o.active=0 AND o.external_exit_quantity=o.filled_quantity AND o.filled_quantity>0
                    AND o.exit_trade_id IS NULL AND m.exit_error='broker_position_sync_pending_realized_detail' ''',
                    (self.code, int(self.simulation)))]
                if not rows:
                    return
            elif (not any(quantity > actual.get(pair, 0) for pair, quantity in expected.items())
                  and not (callable(lot_check) and lot_check(rows))):
                return
            history = [dict(row) for row in conn.execute('''SELECT * FROM managed_orders
                WHERE simulation=? AND filled_quantity>0''', (int(self.simulation),))]
            fills = {}
            for fill in conn.execute('''SELECT f.* FROM pnl_fills f JOIN managed_orders o ON o.id=f.order_id
                WHERE o.simulation=? AND f.phase='entry' AND f.broker_trade_id=o.entry_trade_id''',
                (int(self.simulation),)):
                fills.setdefault(fill['order_id'], []).append(dict(fill))
            identities = {row['order_id']: dict(row) for row in conn.execute('SELECT * FROM broker_order_identities')}
            used = {item['evidence_key'] for item in conn.execute('SELECT * FROM external_close_reconciliations')
                    if item['order_id'] not in {row['id'] for row in rows}}
        dates = [fill['fill_date'] for row in rows for fill in fills.get(row['id'], [])]
        if not dates:
            return
        if backfill_only:
            self._last_history_backfill = self._monotonic()
        else:
            self._last_external_sync = self._monotonic()
        account = self._api.futopt_account
        key = er.account_key(account)
        today = self._now().date().isoformat()
        business_day = er.trading_day(self._now(), self._calendar) or today
        ends = [today] + ([business_day] if business_day > today else [])
        contracts = {row['contract_code'] for row in rows}
        event = getattr(self, 'event', None)
        try:
            details, ranges = self._realized_details(account, min(dates), ends, contracts, kwargs)
        except Exception as error:
            if not backfill_only:
                raise
            if callable(event):
                event('realized_backfill_deferred', error_type=type(error).__name__)
            return
        if callable(event):
            event('external_close_checked', ranges=ranges,
                  account_key=key, detail_count=len(details), details=details)
        repairs = er.plan_external_closes(rows, history, fills, identities, details, actual, key, self._calendar, used,
                                          entry_lots=getattr(self, '_broker_entry_lots', None),
                                          backfill_only=backfill_only)
        if not repairs:
            return
        self._commit_external_closes(repairs, account, actual, kwargs)

    def _realized_details(self, account, begin, ends, contracts, kwargs):
        # Some broker accounting queries return no history when the upper bound
        # is a future business date. Read calendar-day history independently.
        # Each result's ephemeral detail IDs must be consumed before the next query.
        from collections import Counter
        merged, ranges = Counter(), []
        for end in ends:
            summaries = self._api.list_profit_loss(account, begin_date=begin, end_date=end, **kwargs)
            records, queried = [], set()
            for summary in summaries:
                code = str(_value(summary, 'code', ''))
                if self._quote_aliases.get(code, code) not in contracts:
                    continue
                detail_id = _value(summary, 'id')
                if detail_id is None or detail_id in queried:
                    continue
                queried.add(detail_id)
                for detail in self._api.list_profit_loss_detail(account, detail_id=detail_id, **kwargs):
                    code = str(_value(detail, 'code', ''))
                    if self._quote_aliases.get(code, code) in contracts:
                        records.append(er.normalize_detail(detail, self._quote_aliases))
            # Preserve identical actual fills; overlapping date queries do not
            # double their multiplicity or turn a partial close into a full one.
            merged |= Counter(json.dumps(record, sort_keys=True) for record in records)
            ranges.append(dict(from_date=begin, to_date=end, detail_count=len(records)))
        details = [json.loads(record) for record, count in merged.items() for _ in range(count)]
        return details, ranges

    def _commit_external_closes(self, repairs, account, actual, kwargs):
        event = getattr(self, 'event', None)
        # Accounting may take time. Recheck the whole account before committing.
        fresh = {}
        fresh_positions = self._api.list_positions(account, **kwargs)
        for position in fresh_positions:
            code, action = str(_value(position, 'code', '')), _enum_text(_value(position, 'direction', ''))
            if action not in {'Buy', 'Sell'}:
                raise ValueError('unrecognized position direction')
            pair = self._quote_aliases.get(code, code), action
            fresh[pair] = fresh.get(pair, 0) + int(_value(position, 'quantity', 0))
        if {pair: quantity for pair, quantity in fresh.items() if quantity} != actual:
            raise ReconciliationPending('外部平倉核對期間券商部位已變動，等待重新核對')
        confirm_lots = getattr(self, '_confirm_broker_lots', None)
        if callable(confirm_lots):
            confirm_lots(fresh_positions, actual, kwargs)
        stamp = mh.iso(self._now())
        with db.session(self.db_path) as conn:
            conn.execute('BEGIN IMMEDIATE')
            for repair in repairs:
                row, changes = repair['before'], repair['changes']
                updates = dict(changes, risk_revision=int(row['risk_revision']) + 1, updated_at=stamp)
                cursor = conn.execute('UPDATE managed_orders SET ' + ','.join(f'{name}=?' for name in updates)
                    + ' WHERE id=? AND active=? AND risk_revision=? AND updated_at=?',
                    (*updates.values(), row['id'], row['active'], row['risk_revision'], row['updated_at']))
                if cursor.rowcount != 1:
                    raise ReconciliationPending('部位在外部平倉核對期間已更新，等待重新核對')
                conn.execute('INSERT INTO external_close_reconciliations VALUES (?,?,?,?) '
                    'ON CONFLICT(order_id) DO UPDATE SET document=excluded.document,reconciled_at=excluded.reconciled_at',
                    (row['id'], repair['evidence_key'], json.dumps(repair, ensure_ascii=False), stamp))
                conn.execute('INSERT INTO position_sync_events VALUES (?,?,?,?)',
                    (str(uuid.uuid4()), row['id'], json.dumps(repair, ensure_ascii=False), stamp))
                self._save_pnl(conn, {**row, **changes})
                conn.execute("DELETE FROM pnl_fills WHERE order_id=? AND phase='exit'", (row['id'],))
                # P&L detail supplies a business date, never an intraday timestamp.
                conn.executemany('INSERT INTO pnl_fills VALUES (?,?,?,?,?,?,?,?)',
                    [(row['id'], 'exit', f"realized:{repair['evidence_key']}:{index}",
                      'realized:' + repair['evidence_key'], record['date'], record['date'],
                      record['quantity'], record['cover_price']) for index, record in enumerate(repair['details'])])
                conn.executemany('INSERT OR REPLACE INTO external_exit_costs VALUES (?,?,?)',
                    [(row['id'], f"realized:{repair['evidence_key']}:{index}", record['entry_price'])
                     for index, record in enumerate(repair['details'])])
                conn.execute('UPDATE pnl_order_metadata SET exit_error=NULL,updated_at=? WHERE order_id=?',
                    (stamp, row['id']))
            conn.commit()
        # Historical external fills are accounted for without replaying alerts.
        if callable(event):
            event('external_positions_synchronized', adjustments=[dict(order_id=repair['before']['id'],
                previous_remaining=int(repair['before']['filled_quantity']) - int(repair['before']['exit_filled_quantity']),
                remaining=int(repair['before']['filled_quantity']) - int(
                    repair['changes'].get('exit_filled_quantity', repair['before']['exit_filled_quantity'])))
                for repair in repairs])

    def _reconcile_broker(self, trades):
        """Never clear uncertain submission claims or infer that missing means flat."""
        self._reconcile_diagnostic = None
        if not self._sync_ok:
            return
        self._broker_ready = False
        self._reconcile_required = True
        rows = self._active_orders()
        terminal = {"Filled", "Cancelled", "Failed", "Rejected"}
        known_ids = {str(row[key]) for row in rows for key in ("entry_trade_id", "exit_trade_id") if row.get(key)}
        known_ids |= self.positions.known_ids(trades)
        unmanaged = [trade for trade_id, trade in trades.items()
                     if trade_id not in known_ids and _trade_status(trade) not in terminal]
        for row in rows:
            if (row["entry_status"] not in terminal and str(row["entry_trade_id"]) not in trades
                    and row.get('order_origin') != 'external_order'
                    or row.get("exit_status") in {"unknown", "submitting", "cancelling_entry", "waiting_entry_cancel"}
                    and not row.get("exit_trade_id")
                    or row.get("exit_trade_id") and str(row["exit_trade_id"]) not in trades
                    and not (row.get('exit_status') in {'Failed', 'Rejected', 'Cancelled'}
                             and int(row['exit_filled_quantity']) == 0)):
                self._reconcile_error = "委託身分或送單結果待券商核對；不自動重送"
                return
        stage = 'positions'
        try:
            kwargs = {"timeout": self.health_settings.api_timeout_ms} if self.api_factory is None else {}
            positions = self._api.list_positions(self._api.futopt_account, **kwargs)
            # Inspection persistence runs after accepted commands/protection;
            # never normalize historical observations in the entry fast path.
            self._inspection_pending = (self._generation, trades, positions)
            stage = 'position_totals'
            actual = {}
            for position in positions:
                code = str(_value(position, "code", ""))
                direction = _enum_text(_value(position, "direction", ""))
                if direction not in {"Buy", "Sell"}:
                    raise ValueError("unrecognized position direction")
                key = (self._quote_aliases.get(code, code), direction)
                actual[key] = actual.get(key, 0) + int(_value(position, "quantity", 0))
            actual = {key: value for key, value in actual.items() if value}
            self._last_position_sync_at = mh.iso(self._now())
            self._broker_positions = [dict(contract_code=code, action=action, quantity=quantity)
                                      for (code, action), quantity in sorted(actual.items())]
            synchronize = getattr(self, '_synchronize_broker_authority', None)
            if callable(synchronize):
                stage = 'app_order_sync'
                imported = synchronize(trades, positions, actual, kwargs)
                rows = self._active_orders()
                known_ids = {str(row[key]) for row in rows for key in ('entry_trade_id','exit_trade_id') if row.get(key)}
                known_ids |= self.positions.known_ids(trades)
                unmanaged = [trade for identity,trade in trades.items() if identity not in known_ids | imported
                             and _trade_status(trade) not in terminal]
            if unmanaged:
                # Pending App orders keep the gate closed, while read-only lot
                # validation can still expose accounting/schema failures. Do
                # not apply repairs or adopt inventory on this path.
                stage = 'open_position_lots'
                prepare_lots = getattr(self, '_prepare_broker_lots', None)
                if callable(prepare_lots):
                    prepare_lots(rows, positions, actual, kwargs)
                self._reconcile_diagnostic = dict(stage='unmanaged_orders', count=len(unmanaged),
                    statuses=sorted({_trade_status(trade) for trade in unmanaged}))
                self._reconcile_error = "券商有本機未管理的未結束委託；請核對後恢復"
                return
            entry_fills = {}
            if any(row.get('broker_octype') == 'Cover' for row in rows):
                with db.read_session(self.db_path) as conn:
                    for row in rows:
                        phase = 'cover' if row.get('broker_octype') == 'Cover' else 'entry'
                        entry_fills[row['id']] = [tuple(fill) for fill in conn.execute(
                            'SELECT fill_key, filled_at, fill_date, quantity, price FROM pnl_fills WHERE order_id=? AND phase=? AND broker_trade_id=?',
                            (row['id'], phase, str(row['entry_trade_id'])))]
                        if phase == 'cover' and not entry_fills[row['id']]:
                            entry_fills[row['id']] = [tuple(fill) for fill in conn.execute(
                                "SELECT fill_key, filled_at, fill_date, quantity, price FROM pnl_fills WHERE order_id=? AND phase='entry' AND broker_trade_id=?",
                                (row['id'], str(row['entry_trade_id'])))]
            stage = 'cover_repair'
            repair_rows = [row for row in rows if not (
                row.get('order_origin')=='external_order' and row.get('broker_octype')=='Cover')]
            repairs = plan_cover_repairs(repair_rows, trades, actual, self._quote_aliases, entry_fills)
            self._apply_cover_repairs(repairs)
            expected = position_totals(self._active_orders())
            prepare_lots = getattr(self, '_prepare_broker_lots', None)
            stage = 'open_position_lots'
            lot_mismatch = prepare_lots(self._active_orders(), positions, actual, kwargs) if callable(prepare_lots) else False
            if expected != actual or lot_mismatch:
                stage = 'external_closes'
                self._reconcile_external_closes(self._active_orders(), actual, kwargs)
                expected = position_totals(self._active_orders())
                synchronize = getattr(self, '_reconcile_external_positions', None)
                if callable(synchronize):
                    stage = 'external_adoption'
                    synchronize(self._active_orders(), positions, actual, kwargs)
                    expected = position_totals(self._active_orders())
                check_lots = getattr(self, '_broker_lots_mismatch', None)
                stage = 'remaining_lots'
                lot_mismatch = check_lots(self._active_orders()) if callable(check_lots) else False
                if expected != actual or lot_mismatch:
                    differences = []
                    for code, action in sorted(expected.keys() | actual.keys()):
                        pair = code, action
                        if expected.get(pair, 0) != actual.get(pair, 0):
                            direction = '多單' if action == 'Buy' else '空單'
                            differences.append(f"{code} {direction} 券商 {actual.get(pair, 0)} 口／本機 {expected.get(pair, 0)} 口")
                    unmanaged = any(quantity > expected.get(pair, 0) for pair, quantity in actual.items())
                    reason = '含本機未管理部位，請人工核對' if unmanaged else '等待外部平倉明細核對'
                    if not differences:
                        differences.append('總口數相同，但進場批次與本機管理紀錄不一致')
                    self._reconcile_error = '券商部位與本機管理部位不一致：' + '；'.join(differences) + '；' + reason
                    return
        except ReconciliationPending as error:
            self._reconcile_diagnostic = dict(stage=stage, error_type=type(error).__name__)
            self._reconcile_error = str(error)
            return
        except Exception as error:
            # Report only our code location, never broker payloads, exception
            # messages or traceback locals that may contain credentials.
            diagnostic = dict(stage=stage, error_type=type(error).__name__)
            frame = error.__traceback__
            while frame is not None:
                location = Path(frame.tb_frame.f_code.co_filename)
                if location.parent.resolve() == PROJECT_ROOT / 'src':
                    diagnostic.update(module=location.stem, function=frame.tb_frame.f_code.co_name,
                                      line=frame.tb_lineno)
                frame = frame.tb_next
            self._reconcile_diagnostic = diagnostic
            self._reconcile_error = f"券商部位核對失敗：{type(error).__name__}"
            return
        self._reconcile_required = False
        self._broker_ready = True
        self._reconcile_error = None
        self._connect_error = None

    def _curve_data_ready(self):
        if not self._health_enabled:
            return True
        ready, document = mh.monitor_ready(self.db_path, self.code, self._now(), self.health_settings,
                                           mode="simulation" if self.simulation else "production")
        return ready

    def _entry_data_ready(self, entry):
        if not self._health_enabled:
            return not self._reconcile_error
        ready, document = mh.monitor_ready(self.db_path, self.code, self._now(), self.health_settings,
                                           mode="simulation" if self.simulation else "production")
        if not ready or not self._broker_ready or self._recovery.pending:
            self._entry_rebase = True
            return False
        ready_since = pd.Timestamp(document.get("ready_since") or entry["check_from"]).ceil("min")
        baseline = max(ready_since, pd.Timestamp(entry["check_from"]))
        if self._entry_rebase:
            baseline = max(baseline, pd.Timestamp(self._now()).ceil("min"))
            self._entry_rebase = False
        if baseline > pd.Timestamp(entry["check_from"]):
            self.curve_entry._update(entry["id"], check_from=mh.iso(baseline), last_checked_minute=None)
            return False
        return True

    def _quote_health(self):
        now = pd.Timestamp(self._now())
        result = {}
        for code in sorted(self._wanted):
            quote = self._quotes.get(code)
            age = None if quote is None else (now - quote["at"]).total_seconds()
            receipt_age = (None if code not in self._quote_received
                           else self._monotonic() - self._quote_received[code])
            fresh = (age is not None and receipt_age is not None and -5 <= age <= self.health_settings.tick_stale_seconds
                     and receipt_age <= self.health_settings.tick_stale_seconds)
            result[code] = {"fresh": fresh, "age_seconds": age, "receipt_age_seconds": receipt_age,
                            "last_quote_at": None if quote is None else mh.iso(quote["at"])}
        return result

    def _publish_health(self, **changes):
        if self._health is not None:
            self._health.publish(generation=self._generation, recovery=self._recovery.snapshot(),
                                 quotes=self._quote_health(), broker_ready=self._broker_ready,
                                 reconciliation_error=self._reconcile_error,
                                 last_order_sync_at=self._last_order_sync_at,
                                 last_position_sync_at=self._last_position_sync_at,
                                 broker_positions=self._broker_positions,
                                 last_order_event_at=self._last_order_event_at, **changes)

    def _maintain_connection(self):
        if not self._health_enabled:
            return
        if not self._calendar_injected:
            self._calendar = mh.SessionCalendar.load(self.health_settings.calendar_path)
        if self._session_down.is_set():
            self._session_down.clear()
            self._broker_ready = False
            self._reconcile_required = True
            self._quotes.clear()
            self._quote_received.clear()
            self._last_fresh_receipt.clear()
            self._recovery.fail("session_down", immediate=True)
        active = self._calendar.active(self._now())
        if self._api is not None and active and self._calendar.covered(self._now()):
            for code, health in self._quote_health().items():
                if health["fresh"]:
                    self._resubscribe_at.pop(code, None)
                    continue
                since = self._last_fresh_receipt.get(code, self._subscription_at.get(code, self._monotonic()))
                if self._monotonic() - since < self.health_settings.tick_recovery_seconds:
                    continue
                # Silence is not proof of a dead session. Try one subscription
                # repair, with a separate grace period before replacing the API.
                if code not in self._resubscribe_at:
                    self._resubscribe_at[code] = self._monotonic()
                    try:
                        contract = self._find_contract(code)
                        self._api.quote.unsubscribe(contract, quote_type=self._sdk.QuoteType.Tick,
                                                    version=self._sdk.QuoteVersion.v1)
                        self._subscribed.discard(code)
                        self._subscribe(contract)
                    except Exception as error:
                        self._recovery.fail(error_kind(error), immediate=True)
                elif self._monotonic() - self._resubscribe_at[code] >= self.health_settings.tick_recovery_seconds:
                    self._recovery.fail("tick_stalled")
        if self._recovery.due and self.health_settings.trading_reconnect_enabled:
            self._publish_health(state="recovering", operation="reconnect", operation_started=mh.iso(self._now()))
            self._recovery.attempted()
            self._broker_ready = False
            self._reconcile_required = self._entry_rebase = True
            self._close_api()
            try:
                self._open()
                self._recovery.pending = False  # wait for quotes and broker reconciliation
            except Exception as error:
                self._recovery.fail(error_kind(error), immediate=True)
                self._connect_error = f"重新連線失敗：{type(error).__name__}"
        if (self._api is not None and self._broker_ready and not self._reconcile_required
                and all(row["fresh"] for row in self._quote_health().values())):
            self._recovery.success()
            self._connect_error = None

    def _save_pnl(self, conn, row, *, entry=None, exit_trade=None):
        # Reporting failure must not roll back a broker-confirmed order state or
        # interrupt exit protection. The reader detects absent/incomplete fills.
        conn.execute('SAVEPOINT pnl_write')
        try:
            try:
                contract = self._find_contract(row['contract_code'])
                multiplier = _value(contract, 'multiplier')
                currency = _enum_text(_value(contract, 'currency', _value(contract, 'quote_ccy', '')))
            except Exception:
                multiplier, currency = None, None
            pnl_calendar.save_fills(conn, row, entry=None if row.get('broker_octype') == 'Cover' else entry, exit_trade=exit_trade,
                multiplier=multiplier, currency=currency, observed_at=self._now().isoformat())
        except Exception as error:
            conn.execute('ROLLBACK TO pnl_write')
            print(f'[PnL] 成交明細保存失敗：{type(error).__name__}')
        finally:
            conn.execute('RELEASE pnl_write')

    def _sync_pnl_history(self, trades):
        """Recover closed orders from the same trade cache, without broker queries."""
        ids = list(trades)
        if not ids:
            return
        try:
            with db.session(self.db_path) as conn:
                for start in range(0, len(ids), 200):
                    batch = ids[start:start + 200]
                    placeholders = ','.join('?' for _ in batch)
                    # Look up current broker IDs by index rather than scanning
                    # all historical closed orders on every trading cycle.
                    rows = conn.execute(f'''SELECT * FROM managed_orders
                        WHERE entry_trade_id IN ({placeholders}) UNION SELECT * FROM managed_orders
                        WHERE exit_trade_id IN ({placeholders})''', (*batch, *batch)).fetchall()
                    for row in rows:
                        if row['active'] or row['code'] != self.code or row['simulation'] != int(self.simulation):
                            continue
                        self._save_pnl(conn, dict(row), entry=trades.get(row['entry_trade_id']),
                                       exit_trade=trades.get(row['exit_trade_id']))
                conn.commit()
        except Exception as error:
            print(f'[PnL] 歷史成交明細保存失敗：{type(error).__name__}')

    @risk_locked
    def _persist_trade_state(self, row_id: str, *, entry=None, exit_trade=None) -> None:
        original = self._active_order(row_id)
        now = self._now().isoformat(sep=" ")
        new_fill = False
        new_exit_fill = False
        # Callback payloads never mutate orders. Reject a regressing SDK cache
        # view as well, while allowing new partial fills after cancellation.
        terminal = {'Filled', 'Cancelled', 'Failed', 'Rejected'}
        for phase, trade, quantity_key, status_key in (
            ('entry', entry, 'filled_quantity', 'entry_status'),
            ('exit', exit_trade, 'exit_filled_quantity', 'exit_status')):
            if trade is None:
                continue
            count, _ = _fill_summary(trade, confirmed_price_only=True)
            if phase == 'exit':
                count += int(original.get('external_exit_quantity', 0))
            old_count = int(original.get(quantity_key, 0))
            if count < old_count or (count == old_count and original.get(status_key) in terminal
                                     and _trade_status(trade) not in terminal):
                if phase == 'entry':
                    entry = None
                else:
                    exit_trade = None
                latency = getattr(self, 'latency', None)
                if latency:
                    if hasattr(self, '_report_repair_needed'):
                        self._report_repair_needed = True
                    latency.record('broker_cache_regression_ignored', order_id=row_id, phase=phase,
                        cumulative_quantity=count, **order_link(self.db_path, row_id))
        updates: dict[str, Any] = {"updated_at": now}
        if entry is not None:
            filled, avg = _fill_summary(entry, confirmed_price_only=True)
            status = _trade_status(entry)
            current = self._active_order(row_id)
            new_fill = filled > int(current.get("filled_quantity", 0))
            updates.update(filled_quantity=filled, entry_status=status)
            octype = _enum_text(_value(_value(entry, 'order'), 'octype', ''))
            if octype in {'New', 'NewPosition', 'Cover', 'Auto', 'DayTrade'}:
                updates['broker_octype'] = octype
            if octype == 'Cover':
                # Broker execution is real, but it did not create a new position.
                new_fill = False
                updates['auto_exit'] = 0
            terminal = status in {"Filled", "Cancelled", "Failed", "Rejected"}
            if terminal and current.get("exit_status") == "waiting_entry_cancel":
                # Once the remainder is confirmed terminal, the watchdog may
                # submit an exit for the final broker-confirmed filled quantity.
                updates["exit_status"] = None
            if (filled > 0 and current.get("curve_id") is not None
                    and int(current.get("filled_quantity", 0)) == 0):
                updates["curve_check_from"] = pd.Timestamp(self._now()).ceil("min").isoformat(sep=" ")
            if filled > 0 and avg is not None:
                updates["avg_fill_price"] = avg
                if current.get('profit_lock_enabled') and current.get('avg_fill_price') is None:
                    # Default protection starts from the first confirmed fill,
                    # so a resting order cannot consume pre-fill tick extremes.
                    updates['profit_lock_started_at'] = now
                if not int(current.get("levels_customized", 0)) and current['atr'] > 0:
                    stop, target = order_stop_target_prices(current, entry_price=avg)
                    tick = float(current.get("contract_tick") or 1)
                    updates.update(stop_price=align_tick(stop, tick), target_price=None if current.get("curve_id") else align_tick(target, tick))
                if current.get("breakeven_enabled") and current.get("breakeven_triggered_at"):
                    direction = 1 if current["action"] == "Buy" else -1
                    offset = self._order_breakeven_settings(current)["breakeven_offset_points"]
                    protection = align_tick(avg + direction * offset, float(current.get("contract_tick") or 1), direction)
                    old_floor = current.get("breakeven_price")
                    if old_floor is not None:
                        protection = max(protection, old_floor) if direction > 0 else min(protection, old_floor)
                    stop = updates.get("stop_price", current["stop_price"])
                    updates.update(breakeven_price=protection, stop_price=max(stop, protection) if direction > 0 else min(stop, protection), levels_customized=1)
            if terminal and filled == 0 and status in {"Cancelled", "Failed", "Rejected"}:
                updates.update(active=0, auto_exit=0)
        if exit_trade is not None:
            quantity, avg_exit = _fill_summary(exit_trade, confirmed_price_only=True)
            external_quantity = int(original.get('external_exit_quantity', 0))
            if external_quantity:
                with db.read_session(self.db_path) as conn:
                    external_value = conn.execute("SELECT SUM(quantity*price) FROM pnl_fills WHERE order_id=? "
                        "AND phase='exit' AND broker_trade_id LIKE 'realized:%'", (row_id,)).fetchone()[0]
                if quantity and avg_exit is not None and external_value is not None:
                    avg_exit = (avg_exit * quantity + external_value) / (quantity + external_quantity)
                elif quantity:
                    avg_exit = None
                else:
                    avg_exit = original.get('avg_exit_price')
                quantity += external_quantity
            new_exit_fill = quantity > int(original.get('exit_filled_quantity', 0))
            status = _trade_status(exit_trade)
            updates.update(exit_filled_quantity=quantity, exit_status=status)
            if quantity > 0 and (avg_exit is not None or new_exit_fill):
                updates['avg_exit_price'] = avg_exit
            row = self._active_order(row_id)
            if quantity >= int(row["filled_quantity"]):
                updates["active"] = 0
            elif status in {"Cancelled", "Failed", "Rejected"}:
                # Do not retry an ambiguous exit automatically; it needs review.
                updates["error"] = f"平倉委託狀態：{status}，請確認剩餘部位"
                code = str(_value(_value(exit_trade, 'status'), 'status_code', '')).strip()
                if code and code.isascii() and code.isalnum() and len(code) <= 12:
                    updates['exit_status_code'] = code
                    if code == '99Q1':
                        updates['error'] += '（99Q1：超過客戶可平倉口數）'
        risk_keys = {"avg_fill_price", "filled_quantity", "exit_filled_quantity", "active", "stop_price", "target_price", "breakeven_price"}
        if any(key in risk_keys and value != original.get(key) for key, value in updates.items()):
            updates["risk_revision"] = int(original.get("risk_revision", 0)) + 1
        if self._position_checks_enabled() and any(updates.get(key, original.get(key)) != original.get(key)
                for key in ('filled_quantity', 'exit_filled_quantity', 'entry_status', 'exit_status', 'broker_octype', 'active')):
            self._reconcile_required = True
            self._broker_ready = False
        assignments = ", ".join(f"{key} = ?" for key in updates)
        with db.session(self.db_path) as conn:
            if entry is not None:
                self._remember_order_identity(conn, original, entry)
            conn.execute(
                f"UPDATE managed_orders SET {assignments} WHERE id = ?",
                (*updates.values(), row_id),
            )
            self._save_pnl(conn, {**original, **updates}, entry=entry, exit_trade=exit_trade)
            if entry is not None and updates.get('broker_octype') == 'Cover':
                try:
                    fills = pnl_calendar.normalized_fills(entry)
                    if sum(fill[3] for fill in fills) == int(updates['filled_quantity']):
                        conn.execute("DELETE FROM pnl_fills WHERE order_id=? AND phase='cover'", (row_id,))
                        conn.executemany('INSERT INTO pnl_fills VALUES (?,?,?,?,?,?,?,?)',
                            [(row_id, 'cover', key, str(_trade_id(entry)), at, day, qty, price)
                             for key, at, day, qty, price in fills])
                except (ValueError, TypeError, OverflowError, OSError):
                    pass  # incomplete reports cannot erase previously verified fills
            conn.commit()

        if new_fill or new_exit_fill:
            latency = getattr(self, 'latency', None)
            if latency is not None:
                fields = order_link(self.db_path, row_id)
                for phase, changed, key in (('entry', new_fill, 'filled_quantity'),
                                             ('exit', new_exit_fill, 'exit_filled_quantity')):
                    if changed:
                        broker_stamp = None
                        try:
                            with db.read_session(self.db_path) as conn:
                                broker_stamp = conn.execute('SELECT MAX(filled_at) FROM pnl_fills WHERE order_id=? AND phase=?',
                                                            (row_id, phase)).fetchone()[0]
                        except Exception as error:
                            latency.error = type(error).__name__
                        latency.record('fill_persisted', order_id=row_id, phase=phase,
                            broker_trade_id=original['entry_trade_id'] if phase == 'entry' else original.get('exit_trade_id'),
                            cumulative_quantity=updates[key], broker_filled_at=broker_stamp,
                            generation=self._generation, **fields)
        if new_fill and original.get('order_origin') != 'external_order' and not getattr(self,'_reconciliation_suppress_notifications',False):
            self.entry_notifier.notify(self._active_order(row_id))
        if new_exit_fill and not getattr(self,'_reconciliation_suppress_notifications',False):
            notification = self._active_order(row_id)
            if int(notification.get('external_exit_quantity', 0)):
                # Notification describes this SDK exit, excluding earlier App fills.
                sdk_quantity, sdk_average = _fill_summary(exit_trade, confirmed_price_only=True)
                notification = dict(notification, filled_quantity=int(notification['filled_quantity']) - int(notification['external_exit_quantity']),
                                    exit_filled_quantity=sdk_quantity, avg_exit_price=sdk_average)
            self.entry_notifier.notify_exit(notification)

    def _profit_lock_updates(self, row: dict, price: float | None, *, policy=None) -> dict:
        """Protect the tick peak using one coherent policy for the entire tick batch."""
        if not row.get('profit_lock_enabled') or row.get('avg_fill_price') is None:
            return {}
        direction = 1 if row['action'] == 'Buy' else -1
        peak = float(row.get('profit_lock_peak_points') or 0)
        if price is not None:
            peak = max(peak, direction * (price - row['avg_fill_price']))
        updates = {}
        if peak != float(row.get('profit_lock_peak_points') or 0):
            updates['profit_lock_peak_points'] = peak
        policy = (self.positions.order_policy(row) if row.get('_core_position') else self._profit_lock_policy()) if policy is None else policy
        if not row.get('profit_lock_triggered_at'):
            if peak < policy.trigger_points:
                return updates
        protection = align_tick(row['avg_fill_price'] + direction * policy.retained_points(peak),
                                float(row.get('contract_tick') or 1), direction)
        previous = row.get('profit_lock_price')
        if previous is not None:
            protection = max(previous, protection) if direction > 0 else min(previous, protection)
        stop = row.get('stop_price')
        stop = protection if stop is None else max(stop, protection) if direction > 0 else min(stop, protection)
        desired = dict(profit_lock_price=protection, stop_price=stop, levels_customized=1,
                       profit_lock_triggered_at=row.get('profit_lock_triggered_at') or self._now().isoformat(sep=' '))
        updates.update({key: value for key, value in desired.items() if row.get(key) != value})
        return updates

    def _profit_lock_quote(self, row, price):
        return price

    def _apply_breakeven(self, row: dict, price: float) -> dict:
        """Apply protections to the callback/replay price; independent trade consumes its unified tick tape."""
        if (row.get('broker_octype') == 'Cover' or not row.get("active") or row.get("triggered_at")
                or row.get("exit_trade_id") or row.get("exit_status")
                or int(row["filled_quantity"]) <= int(row["exit_filled_quantity"])):
            return row
        entry = row.get("avg_fill_price")
        direction = 1 if row["action"] == "Buy" else -1
        updates = {}
        box_mode = row.get('take_profit_mode') == 'box'
        if box_mode:
            from box_exit import advance
            quote = self._quotes.get(row['contract_code'])
            if quote and quote['at'] >= pd.Timestamp(row['updated_at']):
                updates.update(advance(row, price, quote['at']))
        if not box_mode and row.get('breakeven_enabled') and not row.get('breakeven_triggered_at'):
            settings = self._order_breakeven_settings(row)
            if entry is not None and direction * (price - entry) > settings['breakeven_trigger_points']:
                protection = align_tick(entry + direction * settings['breakeven_offset_points'],
                                        float(row.get('contract_tick') or 1), direction)
                stop = row.get('stop_price')
                stop = protection if stop is None else max(stop, protection) if direction > 0 else min(stop, protection)
                updates.update(stop_price=stop, breakeven_price=protection, levels_customized=1,
                               breakeven_triggered_at=self._now().isoformat(sep=' '))
        if not box_mode:
            updates.update(self._profit_lock_updates({**row, **updates}, price))
        if not updates:
            return row
        risk_changed = int(any(key != 'profit_lock_peak_points' for key in updates))
        updates['updated_at'] = self._now().isoformat(sep=' ')
        assignments = ', '.join(f'{key} = ?' for key in updates)
        with db.session(self.db_path) as conn:
            if row.get('_strategy_position'):
                from position_manager import save_core
                save_core(conn,{**row,**updates,'risk_revision':row['risk_revision']+risk_changed})
            else:
                conn.execute(f'UPDATE managed_orders SET {assignments}, risk_revision = risk_revision + ? WHERE id = ?',
                             (*updates.values(), risk_changed, row['id']))
            conn.commit()
        return self.positions.lookup(row['id']) or self._active_order(row["id"])

    def _active_order(self, row_id: str) -> dict:
        with db.session(self.db_path) as conn:
            row = conn.execute("SELECT * FROM managed_orders WHERE id = ? AND code = ? AND simulation = ?",
                               (row_id, self.code, int(self.simulation))).fetchone()
        return {} if row is None else dict(row)

    def _exit_signal(self, row: dict, price: float) -> str | None:
        if row.get('take_profit_mode') == 'box':
            return crossed_exit(row['action'],price,row.get('stop_price'),None) or (
                'box' if row.get('box_exit_hit_at') else None)
        stop_signal = crossed_exit(row["action"], price, float(row["stop_price"]), None)
        if stop_signal:
            return stop_signal
        target = row["target_price"]
        if row.get("curve_id") is not None:
            try:
                return self._curve_close_break(row)
            except Exception:  # noqa: BLE001
                return "curve_unavailable"
        return crossed_exit(row["action"], price, float(row["stop_price"]), target)

    def _curve_close_break(self, row: dict) -> str | None:
        """Evaluate completed 1m closes in the saved curve source timeframe."""
        if not self._curve_data_ready():
            return "curve_unavailable"
        cache_key = (
            str(row["id"]), int(row["curve_id"]), row["code"],
            str(row.get("curve_check_from") or ""),
        )
        cached = self._curve_break_cache.get(cache_key)
        if cached and time.monotonic() - cached[0] < 0.75:
            return cached[1]
        with db.session(self.db_path) as conn:
            curve = conn.execute(
                "SELECT anchors, timeframe, kind FROM trendlines WHERE id = ? AND code = ? AND kind IN ('line', 'curve') AND enabled = 1",
                (int(row["curve_id"]), row["code"]),
            ).fetchone()
            minutes = db.load_minute_bars(conn, row["code"])
        if curve is None or len(minutes) < 2:
            self._curve_break_cache[cache_key] = (time.monotonic(), "curve_unavailable")
            return "curve_unavailable"

        now = pd.Timestamp(self._now())
        minutes = minutes[minutes["minute_start"] + pd.Timedelta(minutes=1) <= now].reset_index(drop=True)
        if len(minutes) < 2:
            self._curve_break_cache[cache_key] = (time.monotonic(), "curve_unavailable")
            return "curve_unavailable"
        latest_start = pd.Timestamp(minutes.iloc[-1]["minute_start"])
        if (now - (latest_start + pd.Timedelta(minutes=1))).total_seconds() > 180:
            self._curve_break_cache[cache_key] = (time.monotonic(), "curve_unavailable")
            return "curve_unavailable"
        check_from = row.get("curve_check_from")
        if not check_from:
            baseline = now.ceil("min").isoformat(sep=" ")
            with db.session(self.db_path) as conn:
                conn.execute(
                    "UPDATE managed_orders SET curve_check_from = ? WHERE id = ? AND curve_check_from IS NULL",
                    (baseline, row["id"]),
                )
                conn.commit()
            self._curve_break_cache[cache_key] = (time.monotonic(), None)
            return None
        check_from = pd.Timestamp(check_from)
        if latest_start < check_from:
            self._curve_break_cache[cache_key] = (time.monotonic(), None)
            return None

        timeframe = curve['timeframe']
        source = tl.source_bars(minutes, timeframe)
        anchors = json.loads(curve['anchors'])
        points = tl.anchor_indices(source, anchors, curve['kind'])
        if not points:
            self._curve_break_cache[cache_key] = (time.monotonic(), "curve_unavailable")
            return "curve_unavailable"

        eligible = minutes.index[minutes['minute_start'] >= check_from].tolist()
        positions = sorted({position for index in eligible if index > 0 for position in (index - 1, index)})
        projected = tl.values_at_times(source, anchors, minutes.iloc[positions]['minute_start'], kind=curve['kind'], timeframe=timeframe)
        values = dict(zip(positions, projected))
        result = None
        for index in eligible:
            if index == 0:
                continue
            previous, current = minutes.iloc[index - 1], minutes.iloc[index]
            if not self._calendar.consecutive_trading_minutes(previous["minute_start"], current["minute_start"]):
                continue
            previous_curve, current_curve = values[index - 1], values[index]
            if not math.isfinite(previous_curve) or not math.isfinite(current_curve):
                result = "curve_unavailable"
                continue
            if crossed_curve_close(
                row["action"], float(previous["close"]), previous_curve,
                float(current["close"]), current_curve,
            ):
                result = "curve"
                break
        self._curve_break_cache[cache_key] = (time.monotonic(), result)
        return result

    def _curve_value(self, row: dict) -> float | None:
        cache_key = (int(row["curve_id"]), row["code"])
        cached = self._curve_cache.get(cache_key)
        if cached and time.monotonic() - cached[0] < 2:
            return cached[1]
        with db.session(self.db_path) as conn:
            curve = conn.execute(
                "SELECT anchors, timeframe, kind FROM trendlines WHERE id = ? AND code = ? AND kind IN ('line', 'curve') AND enabled = 1",
                cache_key,
            ).fetchone()
            minutes = db.load_minute_bars(conn, row["code"])
        if curve is None or minutes.empty:
            self._curve_cache[cache_key] = (time.monotonic(), None)
            return None
        source = tl.source_bars(minutes, curve['timeframe'])
        # Use the same fractional source-bar geometry as the chart and signals.
        stamp = pd.Timestamp(minutes.iloc[-1]["minute_start"])
        value = tl.values_at_times(source, json.loads(curve['anchors']), [stamp], kind=curve['kind'], timeframe=curve['timeframe']).iloc[0]
        result = None if not math.isfinite(value) else float(value)
        self._curve_cache[cache_key] = (time.monotonic(), result)
        return result

    def _record_exit_block(self, row, reason, cause):
        latency = getattr(self, 'latency', None)
        if latency is None:
            return
        key = row['id']
        now = self._monotonic()
        previous = self._exit_blocks.get(key)
        marker = (self._generation, reason, cause)
        if previous and previous[0] == marker and now - previous[1] < 60:
            return
        if len(self._exit_blocks) >= 256:
            self._exit_blocks.pop(next(iter(self._exit_blocks)))
        self._exit_blocks[key] = (marker, now)
        latency.record('auto_exit_blocked', generation=self._generation, order_id=key,
                       phase=reason, reason=cause)

    @risk_locked
    def _try_auto_exit(self, row: dict, reason: str) -> None:
        if self.positions.manages_order(row['id']):
            # The strategy engine owns all exits, including closed strategies
            # whose original broker lot now backs another surviving strategy.
            return
        if self.positions.allocated().get(row['id']) or any(
                (core['contract_code'],core['action']) == (row['contract_code'],row['action']) and core['active']
                for core in self.positions.cores()):
            if self.positions.wave_quantity(row) and self.auto_exit_enabled():
                self.positions.try_auto_close(row, reason)
            return
        if self._position_checks_enabled() and not self._broker_ready:
            self._record_exit_block(row, reason, 'broker_not_ready')
            return  # unknown broker state must not produce a second closing order
        with db.session(self.db_path) as conn:
            conn.execute(
                "UPDATE managed_orders SET triggered_at = COALESCE(triggered_at, ?), "
                "trigger_reason = COALESCE(trigger_reason, ?), "
                "risk_revision = risk_revision + CASE WHEN triggered_at IS NULL THEN 1 ELSE 0 END, updated_at = ? WHERE id = ?",
                (self._now().isoformat(sep=" "), reason, self._now().isoformat(sep=" "), row["id"]),
            )
            conn.commit()
        if (not self.auto_exit_enabled() or row.get("exit_trade_id")
                or row.get("exit_status") in {"unknown", "waiting_entry_cancel", "cancelling_entry"}):
            return
        if self._position_checks_enabled():
            self._sync_managed_orders(force=True)
            if not self._broker_ready:
                self._record_exit_block(row, reason, 'broker_not_ready')
                return
            row = self._active_order(row['id'])
            if not row or not row['active'] or row.get('broker_octype') == 'Cover':
                return
            reserved = getattr(self, '_external_close_reserved', None)
            if callable(reserved) and reserved(row):
                self._record_exit_block(row, reason, 'app_cover_pending')
                return
        if row.get("entry_status") not in {"Filled", "Cancelled", "Failed", "Rejected"}:
            # A partially filled entry can still add contracts after the exit
            # trigger. Cancel its unfilled remainder first, then reconcile the
            # confirmed fill count before calculating the close quantity.
            trades = self._sync_managed_orders(force=True)
            entry_trade = trades.get(str(row["entry_trade_id"]))
            if entry_trade is None:
                with db.session(self.db_path) as conn:
                    conn.execute(
                        "UPDATE managed_orders SET exit_status = 'unknown', error = ?, updated_at = ? WHERE id = ?",
                        ("進場委託仍可能成交，但券商狀態無法查詢；已暫停自動平倉", self._now().isoformat(sep=" "), row["id"]),
                    )
                    conn.commit()
                return
            with db.session(self.db_path) as conn:
                cursor = conn.execute(
                    "UPDATE managed_orders SET exit_status = 'cancelling_entry', updated_at = ? "
                    "WHERE id = ? AND exit_trade_id IS NULL AND exit_status IS NULL",
                    (self._now().isoformat(sep=" "), row["id"]),
                )
                conn.commit()
            if not cursor.rowcount:
                return
            try:
                self._api.cancel_order(entry_trade)
                with db.session(self.db_path) as conn:
                    conn.execute(
                        "UPDATE managed_orders SET exit_status = 'waiting_entry_cancel', updated_at = ? WHERE id = ?",
                        (self._now().isoformat(sep=" "), row["id"]),
                    )
                    conn.commit()
            except Exception as error:  # noqa: BLE001 - uncertain cancellation must not race an exit
                with db.session(self.db_path) as conn:
                    conn.execute(
                        "UPDATE managed_orders SET exit_status = 'unknown', error = ?, updated_at = ? WHERE id = ?",
                        (f"取消未成交進場委託失敗，請先核對券商端：{error}", self._now().isoformat(sep=" "), row["id"]),
                    )
                    conn.commit()
            return
        quantity = max(0, int(row["filled_quantity"]) - int(row["exit_filled_quantity"]))
        if quantity <= 0:
            return
        # Claim the exit before talking to the broker so another monitor cycle cannot
        # submit a duplicate. An ambiguous network error remains locked for review.
        with db.session(self.db_path) as conn:
            cursor = conn.execute(
                "UPDATE managed_orders SET exit_status = 'submitting', triggered_at = COALESCE(triggered_at, ?), "
                "trigger_reason = COALESCE(trigger_reason, ?), updated_at = ? "
                "WHERE id = ? AND active = 1 AND exit_trade_id IS NULL AND exit_status IS NULL",
                (self._now().isoformat(sep=" "), reason, self._now().isoformat(sep=" "), row["id"]),
            )
            conn.commit()
        if not cursor.rowcount:
            return
        began = None
        sdk_completed = False
        try:
            contract = self._find_contract(row["contract_code"])
            action = self._sdk.Action.Sell if row["action"] == "Buy" else self._sdk.Action.Buy
            order = self._sdk.Order(
                action=action,
                price=0,
                quantity=quantity,
                price_type=self._sdk.FuturesPriceType.MKT,
                order_type=self._sdk.OrderType.IOC,
                octype=self._sdk.FuturesOCType.Cover,
                account=self._api.futopt_account,
            )
            kwargs = {"timeout": self.health_settings.api_timeout_ms} if self.api_factory is None else {}
            latency = getattr(self, 'latency', None)
            timing = order_link(self.db_path, row['id']) if latency else {}
            began = latency.record('sdk_order_started', order_id=row['id'], phase='exit',
                                    generation=self._generation, **timing) if latency else None
            trade = self._api.place_order(contract, order, **kwargs)
            sdk_completed = True
            if latency:
                latency.record('sdk_order_completed', started=began, order_id=row['id'], phase='exit',
                    broker_trade_id=str(_trade_id(trade)), state=_trade_status(trade), generation=self._generation, **timing)
            trade_id = _trade_id(trade)
            if not trade_id:
                raise RuntimeError("Shioaji 沒有回傳平倉委託編號")
            with db.session(self.db_path) as conn:
                conn.execute(
                    "UPDATE managed_orders SET exit_trade_id = ?, exit_status = ?, updated_at = ? WHERE id = ?",
                    (str(trade_id), _trade_status(trade), self._now().isoformat(sep=" "), row["id"]),
                )
                conn.commit()
        except Exception as error:  # noqa: BLE001 - don't blindly retry an uncertain order
            if getattr(self, 'latency', None) is not None and began is not None:
                self.latency.record('order_result_persist_failed' if sdk_completed else 'sdk_order_failed', order_id=row['id'], phase='exit',
                    started=began, error_type=type(error).__name__, generation=self._generation, **timing)
            self._broker_ready = False
            self._reconcile_required = True
            self._reconcile_error = "出場送單結果待券商核對；不自動重送"
            with db.session(self.db_path) as conn:
                conn.execute(
                    "UPDATE managed_orders SET exit_status = 'unknown', error = ?, updated_at = ? WHERE id = ?",
                    (str(error), self._now().isoformat(sep=" "), row["id"]),
                )
                conn.commit()

    def _monitor_loop(self) -> None:
        while not self._stop.wait(MONITOR_INTERVAL_SECONDS):
            try:
                self.process_market_update()
            except Exception as error:  # noqa: BLE001 - keep the watchdog alive
                self._connect_error = f"交易監控錯誤：{error}"
                self._publish_health(state="failed", operation=None, error={"kind": error_kind(error), "type": type(error).__name__})

    def process_market_update(self):
        """Run the same signal/fill/exit cycle for replay and wall-clock drivers."""
        with self._lock:
            self._publish_health(state="checking", operation="market_update", operation_started=mh.iso(self._now()))
            self._validate_connected_mode()
            self._maintain_connection()
            self._last_sync = 0
            self._curve_break_cache.clear()
            self._curve_cache.clear()
            self._monitor_once()
            # Reconcile synchronous fills; asynchronous adapters settle on later cycles.
            self._last_sync = 0
            self._monitor_once()
            quotes = self._quote_health()
            healthy = (self._api is not None and self._broker_ready and not self._recovery.pending
                       and all(item["fresh"] for item in quotes.values()))
            self._publish_health(state="healthy" if healthy else "degraded", operation=None,
                                 cycle_completed_at=mh.iso(self._now()), error=self._connect_error)

    @risk_locked
    def _monitor_once(self, *, before_protection=None) -> None:
        if not self._api:
            return
        self._validate_connected_mode()
        active_rows = self._active_orders()
        now_mono = time.monotonic()
        if now_mono - self._last_sync >= 1.0:
            self._sync_managed_orders()
            self._last_sync = now_mono
        try:
            self.curve_entry.check()
        except Exception as error:
            self._connect_error = f"進場監控錯誤：{type(error).__name__}"
            self.curve_entry.fail_pending(error)
        if before_protection is not None:
            before_protection()
        self._initialize_pending_atr()
        self._protect_orders(active_rows)

    def _protect_orders(self, active_rows, *, ticks_only=False):
        if ticks_only:
            self.positions.protect(ticks_only=True)
        else:
            self.positions.protect()
        for row in active_rows:
            # A fill/status sync above may have changed the managed row (including
            # confirming a remainder cancellation), so make exit decisions from
            # the refreshed persisted state rather than the stale snapshot.
            row = self._active_order(row["id"])
            if not row or not int(row["active"]):
                continue
            if row.get('broker_octype') == 'Cover':
                continue
            if self.positions.manages_order(row['id']):
                continue
            if not self.positions.wave_quantity(row) or self.positions.has_pending(row):
                continue
            if row.get('order_origin') == 'external_position' and not row.get('auto_exit'):
                continue  # adopted inventory waits for an explicit risk-settings save
            if int(row["filled_quantity"]) <= int(row["exit_filled_quantity"]):
                continue
            with self._lock:
                quote = self._quotes.get(row["contract_code"])
            if not quote:
                continue
            if self._monitor_risk_quote(row) is None:
                continue
            if ticks_only:
                if self._defer_fast_exit(row):
                    continue
            else:
                with db.session(self.db_path) as conn:
                    conn.execute(
                        "UPDATE managed_orders SET last_quote = ?, last_quote_at = ?, updated_at = ? WHERE id = ?",
                        (quote["price"], quote["at"].isoformat(sep=" "), self._now().isoformat(sep=" "), row["id"]),
                    )
                    conn.commit()
            row = self._apply_breakeven(row, quote["price"])
            signal = self._exit_signal(row, quote["price"])
            if signal and signal != "curve_unavailable":
                self._try_auto_exit(row, signal)
            elif signal == "curve_unavailable" and not ticks_only:
                with db.session(self.db_path) as conn:
                    conn.execute(
                        "UPDATE managed_orders SET error = ?, updated_at = ? WHERE id = ?",
                        ("停利曲線或訊號行情暫不可用；曲線停利暫停，固定停損仍監控", self._now().isoformat(sep=" "), row["id"]),
                    )
                    conn.commit()

    def ensure_connected(self):
        with self._lock:
            self._validate_connected_mode()
            if self._health_enabled and self._health is None:
                self._health = mh.HealthPublisher(self.db_path, "trading", self.code,
                                                 "simulation" if self.simulation else "production", clock=self._now)
                try:
                    self._health.acquire()
                except Exception as error:
                    self._health = None
                    self._connect_error = str(error)
                    raise
            self._start_worker()
            if self._api is None:
                if self._health_enabled and self._recovery.pending:
                    raise RuntimeError("連線故障，等待恢復或人工核對")
                try:
                    self._publish_health(state="connecting", operation="login", operation_started=mh.iso(self._now()))
                    return self._open()
                except Exception as error:  # noqa: BLE001
                    self._connect_error = f"{type(error).__name__}: {error}"
                    if self._health_enabled:
                        self._recovery.fail(error_kind(error), immediate=True)
                        self._publish_health(state="failed", operation=None, error={"kind": error_kind(error), "type": type(error).__name__})
                    raise
            return self._api

    def status(self, *, include_orders: bool = True) -> dict:
        try:
            self.ensure_connected()
            connected = True
            error = self._connect_error
        except Exception:
            connected = False
            error = self._connect_error
        latest = None
        with self._lock:
            if self._quotes:
                latest = max(self._quotes.values(), key=lambda row: row["at"])
        age = None if latest is None else max(0.0, (self._now() - latest["at"]).total_seconds())
        quotes = self._quote_health()
        quotes_ready = bool(quotes) and all(row["fresh"] for row in quotes.values())
        bars_ready = self._curve_data_ready()
        broker_ready = self._broker_ready if self._position_checks_enabled() else connected
        return {
            "simulation": self.simulation,
            "mode": "模擬環境" if self.simulation else "正式環境",
            "connected": connected and broker_ready,
            "session_present": self._api is not None,
            "quote_connected": quotes_ready,
            "quote_contracts": quotes,
            "bars_ready": bars_ready,
            "broker_ready": broker_ready,
            "recovery": self._recovery.snapshot(),
            "reconnect_enabled": self.health_settings.trading_reconnect_enabled,
            "protection": {"fixed_exit": quotes_ready and broker_ready and self.auto_exit_enabled(),
                           "breakeven": quotes_ready and broker_ready,
                           "curve_exit": quotes_ready and broker_ready and bars_ready and self.auto_exit_enabled(),
                           "curve_entry": quotes_ready and broker_ready and bars_ready and self.auto_entry_enabled(),
                           "broker_protection": "unverified"},
            "reconciliation_error": self._reconcile_error,
            "reconciliation_diagnostic": getattr(self, '_reconcile_diagnostic', None),
            "last_position_sync_at": self._last_position_sync_at,
            "broker_positions": self._broker_positions,
            "last_quote": None if latest is None else latest["price"],
            "last_quote_at": None if latest is None else latest["at"].isoformat(sep=" "),
            "quote_age_seconds": age,
            "auto_exit_enabled": self.auto_exit_enabled(),
            "auto_entry_enabled": self.auto_entry_enabled(),
            **self.breakeven_settings(),
            **self.atr_settings(),
            **self.profit_lock_settings(),
            "curve_entry": self.curve_entry.snapshot(),
            "core_supertrends": self.positions.preview(),
            "core_entry_atr": self.positions.core_entry_atr(),
            "core_position": self.positions.policy().public(),
            "core_config_error": self.positions.config_error,
            "position_error": self.positions.error,
            "error": error,
            **({"orders": self.orders(current_only=True)} if include_orders else {}),
        }

    def _contract_roots(self) -> tuple[str, ...]:
        return (self.code[:3],)

    def contracts(self, *, subscribe_first=True) -> list[dict]:
        api = self.ensure_connected()
        contracts = []
        roots = self._contract_roots()
        for root_name in roots:
            root = getattr(api.Contracts.Futures, root_name, None)
            if root is None:
                raise RuntimeError(f"找不到期貨商品類別 {root_name}")
            for contract in root:
                month = str(_value(contract, "delivery_month", ""))
                code = str(_value(contract, "symbol", _value(contract, "code", "")))
                delivery_date = str(_value(contract, "delivery_date", ""))
                if len(month) != 6 or not code or code.endswith(("R1", "R2")):
                    continue
                if delivery_date:
                    try:
                        if pd.Timestamp(delivery_date) < pd.Timestamp(self._now()).normalize():
                            continue
                    except (TypeError, ValueError):
                        continue
                contracts.append({
                    "code": code,
                    "delivery_month": month,
                    "name": str(_value(contract, "name", code)),
                    "delivery_date": delivery_date,
                    "tick": float(_value(contract, "tick", 1) or 1),
                })
        # Keep the signal product first so adding a larger contract never
        # silently changes the existing default selection.
        contracts.sort(key=lambda item: (item['code'][:3] != self.code[:3], item['delivery_month'], item['code']))
        if contracts and subscribe_first:
            try:
                self.subscribe_contract(contracts[0]["code"])
            except Exception:
                pass
        return contracts

    def entry_contracts(self) -> list[dict]:
        return self.contracts()

    def _find_contract(self, contract_key: str):
        # Prefer the matching prefix, retaining legacy full_code aliases that
        # need not start with the product root. Search configured roots only.
        for root_name in sorted(self._contract_roots(), key=lambda name: name != contract_key[:3]):
            root = getattr(self._api.Contracts.Futures, root_name, None)
            if root is None:
                raise RuntimeError(f"找不到期貨商品類別 {root_name}")
            candidates = list(root)
            # A continuous alias can point at the requested month. Prefer the
            # exact month object so its code and metadata stay authoritative.
            for fields in (('code', 'symbol', 'full_code'), ('target_code',)):
                for contract in candidates:
                    if contract_key in {str(_value(contract, key, '')) for key in fields}:
                        return contract
        raise ValueError(f"找不到合約 {contract_key}")

    def subscribe_contract(self, contract_key: str) -> dict:
        self.ensure_connected()
        contract = self._find_contract(contract_key)
        with self._lock:
            self._subscribe(contract)
        return {"subscribed": str(contract.code), "symbol": str(_value(contract, "symbol", contract.code))}

    def margin(self) -> dict:
        api = self.ensure_connected()
        kwargs = {"timeout": self.health_settings.api_timeout_ms} if self.api_factory is None else {}
        result = api.margin(api.futopt_account, **kwargs)
        status = _value(result, "status", "Fetched")
        return {
            "status": _enum_text(status),
            "fetched_at": self._now().isoformat(sep=" "),
            "risk_indicator": _value(result, "risk_indicator"),
            "maintenance_margin": _value(result, "maintenance_margin"),
            "initial_margin": _value(result, "initial_margin"),
            "available_margin": _value(result, "available_margin"),
            "equity": _value(result, "equity"),
        }

    def _risk_context(self, code: str) -> tuple[float, pd.DataFrame]:
        with db.session(self.db_path) as conn:
            minutes = db.load_minute_bars(conn, code)
        if minutes.empty:
            raise RuntimeError("尚無可用行情，不能計算停損停利")
        minutes = minutes[minutes["minute_start"] + pd.Timedelta(minutes=1) <= pd.Timestamp(self._now())]
        if minutes.empty:
            raise RuntimeError("尚無已收盤行情，不能計算停損停利")
        hourly = sb.minute_bars_to_hourly(minutes)
        atr_series = snr.pine_atr(hourly, snr.DEFAULT_ATR_LENGTH)
        raw = atr_series.iloc[-1]
        if pd.isna(raw) or float(raw) <= 0:
            raise RuntimeError("1 小時 ATR 尚未就緒")
        return float(raw), hourly

    def _validate_order_market(self, contract_code: str):
        if self._health_enabled and not self._curve_data_ready():
            raise ValueError("行情回補尚未完成，暫停新倉")

    def _entry_atr(self):
        try:
            return self._risk_context(self.code)[0]
        except RuntimeError:
            if not getattr(self, 'allow_pending_indicators', False):
                raise
            return 0.0

    def _initialize_pending_atr(self):
        # Only new orders explicitly saved as pending are eligible. User risk
        # saves remove the marker; automatic tick locks must survive initialization.
        with db.read_session(self.db_path) as conn:
            rows = conn.execute('SELECT o.* FROM managed_orders o JOIN managed_pending_atr p ON p.order_id=o.id '
                'WHERE o.code=? AND o.simulation=? AND o.active=1 AND o.avg_fill_price>0',
                (self.code, int(self.simulation))).fetchall()
            revision = conn.execute('SELECT revision FROM market_data_versions WHERE code=?', (self.code,)).fetchone() if rows else None
        if not rows:
            return
        token = (revision[0] if revision else 0, pd.Timestamp(self._now()).floor('min'))
        cached = getattr(self, '_pending_atr_cache', None)
        if cached is None or cached[0] != token:
            self._pending_atr_cache = (token, self._entry_atr())
        atr = self._pending_atr_cache[1]
        if atr <= 0:
            return
        now = mh.iso(self._now())
        with db.session(self.db_path) as conn:
            for saved in rows:
                row = dict(saved)
                strategy = self.positions.lookup(row['id'])
                if strategy and not strategy.get('_core_position'):
                    row = strategy
                stop, target = order_stop_target_prices(row, atr=atr)
                for floor in (row['stop_price'], row['breakeven_price'], row['profit_lock_price']):
                    if floor is not None:
                        stop = max(stop, floor) if row['action'] == 'Buy' else min(stop, floor)
                conn.execute('INSERT OR REPLACE INTO managed_deferred_risk VALUES (?,?,?,?)',
                             (row['id'], now, row['stop_price'], row['target_price']))
                conn.execute('UPDATE managed_orders SET atr=?,stop_price=?,target_price=?,risk_revision=risk_revision+1,updated_at=? '
                    'WHERE id=? AND EXISTS(SELECT 1 FROM managed_pending_atr WHERE order_id=?)',
                    (atr, align_tick(stop, row['contract_tick']), None if row['curve_id'] else align_tick(target, row['contract_tick']), now, row['id'], row['id']))
                if strategy and not strategy.get('_core_position'):
                    from position_manager import save_core
                    save_core(conn, {**strategy, 'atr': atr, 'stop_price': align_tick(stop, row['contract_tick']),
                        'target_price': None if row['curve_id'] else align_tick(target, row['contract_tick']),
                        'risk_revision': strategy['risk_revision'] + 1, 'updated_at': now})
                conn.execute('DELETE FROM managed_pending_atr WHERE order_id=?', (row['id'],))
            conn.commit()

    @risk_locked
    def place_order(self, request: dict) -> dict:
        role = request.get('position_role', 'swing')
        if role not in {'swing', 'core'}:
            raise ValueError('部位類型必須是 swing 或 core')
        if self.positions.error or any(a['state'] in {'unknown','submitting'} for a in self.positions.attempts()):
            raise ValueError('部位平倉或承接結果待核對，暫停新倉')
        order_request = OrderRequest(**{
            key: value for key, value in request.items() if key in OrderRequest.__dataclass_fields__
        })
        validate_request(order_request, self.simulation)
        if any(row["entry_status"] in {"submitting", "unknown"} or row.get("exit_status") in {"unknown", "submitting"}
               for row in self._active_orders()):
            raise ValueError("既有進場送單結果不明，請先核對券商端")
        if self._health_enabled:
            self.ensure_connected()
            self._sync_managed_orders(force=True)
        elif self._position_checks_enabled():
            self._sync_managed_orders(force=True)
            if not self._broker_ready:
                raise ValueError('券商委託或部位核對尚未完成，暫停新倉')
        if self._health_enabled and not self._broker_ready:
            raise ValueError("券商委託核對尚未完成，暫停新倉")
        action, quantity = order_request.action, order_request.quantity
        price_type, order_type = order_request.price_type, order_request.order_type
        price, contract_code = order_request.price, order_request.contract_code
        contracts = {item["code"]: item for item in self.entry_contracts()}
        if contract_code not in contracts:
            raise ValueError("請選擇已配置且未到期的期貨月份合約")
        atr = 0. if role == 'core' else self._entry_atr()
        curve_id = request.get("curve_id")
        if curve_id is not None:
            with db.session(self.db_path) as conn:
                curve = conn.execute(
                    "SELECT id FROM trendlines WHERE id = ? AND code = ? AND kind IN ('line', 'curve') AND enabled = 1",
                    (int(curve_id), self.code),
                ).fetchone()
            if curve is None:
                raise ValueError("選用的停利曲線不存在或已刪除")
        api = self.ensure_connected()
        self._validate_connected_mode()
        contract = self._find_contract(contract_code)
        canonical_code = str(contract.code)
        if any((a['contract_code'],a['action']) == (canonical_code,action) for a in self.positions.attempts()):
            raise ValueError('同方向平倉尚未完成，請先核對剩餘部位再新增進場')
        tick = float(_value(contract, "tick", 1) or 1)
        with self._lock:
            self._subscribe(contract)
            if self._health_enabled and (not self._broker_ready or self._recovery.pending):
                raise ValueError("行情或券商狀態正在恢復，暫停新倉")
        if not math.isfinite(tick) or tick <= 0:
            raise ValueError("合約最小跳動單位無效")
        price = round(round(price / tick) * tick, 8) if price_type == "LMT" else 0
        if price_type == "LMT" and price <= 0:
            raise ValueError("依最小跳動單位調整後限價必須大於 0")
        self._validate_order_market(canonical_code)
        # Core ATR locks at the first confirmed fill; trend direction never
        # prevents entry. No unfilled limit price is used to invent protection.
        core_stop, core_st = None, None
        if role == 'core' and curve_id is not None:
            raise ValueError('底單使用 SuperTrend 與回撤保本，不接受停利曲線')
        preview_price = price if price_type == "LMT" else None
        atr_defaults = self.atr_settings()
        stop, target = ((core_stop,None) if role=='core' else
                        stop_target_prices(action, preview_price, atr, atr_defaults['stop_atr_multiplier'],
                            atr_defaults['target_atr_multiplier']) if preview_price and atr > 0 else (None, None))
        stop = None if stop is None else align_tick(stop, tick)
        target = None if target is None or curve_id is not None else align_tick(target, tick)
        row_id = str(uuid.uuid4())
        now = self._now().isoformat(sep=" ")
        with db.session(self.db_path) as conn:
            # Set new-order protections explicitly: existing DBs keep their
            # historical column defaults and saved per-order choices.
            conn.execute(
                """INSERT INTO managed_orders (
                    id, code, contract_code, action, quantity, price, price_type, order_type,
                    atr, stop_price, target_price, curve_id, curve_check_from, auto_exit, simulation, contract_tick,
                    entry_trade_id, entry_status, active, created_at, updated_at,
                    breakeven_enabled, profit_lock_enabled, profit_lock_started_at,
                    stop_atr_multiplier, target_atr_multiplier
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, 1, 1, ?, ?, ?)""",
                (row_id, self.code, canonical_code, action, quantity, price, price_type, order_type,
                 atr, stop, target, curve_id,
                 pd.Timestamp(self._now()).ceil("min").isoformat(sep=" ") if curve_id is not None else None,
                 int(self.auto_exit_enabled()), int(self.simulation), tick,
                 f"unresolved:{row_id}", "submitting", now, now, now,
                 atr_defaults['stop_atr_multiplier'], atr_defaults['target_atr_multiplier']),
            )
            if getattr(self, 'latency', None) is not None:
                link_order(conn, row_id)
            if role == 'swing' and atr == 0:
                conn.execute('INSERT INTO managed_pending_atr VALUES (?)', (row_id,))
            conn.commit()
        if role == 'core':
            with db.session(self.db_path) as conn:
                conn.execute('UPDATE managed_orders SET stop_price=?,target_price=NULL,breakeven_enabled=0,'
                             'profit_lock_enabled=0,levels_customized=1 WHERE id=?', (core_stop,row_id))
                conn.commit()
            self.positions.create_core(self._active_order(row_id),core_stop,core_st)
        # Persist intent BEFORE broker I/O. A crash, timeout or failed DB update
        # leaves this claim visible and blocks repeat entry across restarts.
        sdk_completed = False
        try:
            latency = getattr(self, 'latency', None)
            began = latency.record('sdk_order_started', order_id=row_id, phase='entry',
                                    generation=self._generation) if latency else None
            result = place_order(
                order_request, context=OrderContext(canonical_code, tick, self.simulation),
                broker=ShioajiOrderAdapter(api, contract, sdk=self._sdk,
                                           timeout_ms=self.health_settings.api_timeout_ms if self.api_factory is None else None),
            )
            sdk_completed = True
            if latency:
                latency.record('sdk_order_completed', started=began, order_id=row_id, phase='entry',
                                broker_trade_id=result.trade_id, state=result.status, generation=self._generation)
            with db.session(self.db_path) as conn:
                conn.execute("UPDATE managed_orders SET entry_trade_id = ?, entry_status = ?, price = ? WHERE id = ?",
                             (result.trade_id, result.status, result.price, row_id))
                conn.commit()
        except Exception as error:
            if getattr(self, 'latency', None) is not None:
                self.latency.record('order_result_persist_failed' if sdk_completed else 'sdk_order_failed', order_id=row_id, phase='entry',
                                    started=began, error_type=type(error).__name__, generation=self._generation)
            self._broker_ready = False
            self._reconcile_required = True
            self._reconcile_error = "進場送單結果待券商核對；不自動重送"
            with db.session(self.db_path) as conn:
                conn.execute("UPDATE managed_orders SET entry_status = 'unknown', error = ? WHERE id = ?",
                             (self._reconcile_error, row_id))
                conn.commit()
            raise
        self._start_worker()
        return self._public_order(self._active_order(row_id))

    def _editable_risk_order(self, row_id: str) -> dict:
        row = self.positions.lookup(row_id) or self._active_order(row_id)
        if not row or not row["active"]:
            raise KeyError("找不到有效的委託部位")
        if self.positions.has_pending(row):
            raise RiskConflict('此商品方向已有平倉處理中，不能修改出場設定')
        if int(row["filled_quantity"]) <= int(row["exit_filled_quantity"]):
            raise ValueError("需有已成交且未平倉的部位，才能變更出場設定")
        if row.get("triggered_at") or row.get("exit_trade_id") or row.get("exit_status"):
            raise RiskConflict("此部位已進入出場流程，不能變更出場設定")
        return row

    def _fresh_risk_quote(self, row: dict) -> float | None:
        quote = self._quotes.get(row["contract_code"])
        received = self._quote_received.get(row["contract_code"])
        if (quote and -5 <= (self._now() - quote["at"]).total_seconds() <= self.health_settings.tick_stale_seconds
                and (not self._health_enabled or received is not None
                     and self._monotonic() - received <= self.health_settings.tick_stale_seconds)):
            return float(quote["price"])
        return None

    def _monitor_risk_quote(self, row):
        return self._fresh_risk_quote(row)

    @risk_locked
    def update_risk_settings(self, row_id: str, *, curve_id: int | None, stop_price: float | None,
                             target_price: float | None, breakeven_enabled: bool,
                             risk_revision: int, confirmed: bool = False,
                             breakeven_trigger_points: float | None = None,
                             breakeven_offset_points: float | None = None,
                             profit_lock_enabled: bool | None = None,
                             core_profit_lock_trigger_points: float | None = None,
                             core_profit_lock_giveback_ratio: float | None = None,
                             core_supertrend_enabled: bool | None = None,
                             take_profit_mode: str | None = None,
                             box_exit: dict | None = None) -> dict:
        strategy=self.positions.lookup(row_id)
        if take_profit_mode == 'box' or strategy and strategy.get('take_profit_mode') == 'box':
            from box_exit import update_risk
            return update_risk(self,row_id,take_profit_mode=take_profit_mode,box_exit=box_exit,
                curve_id=curve_id,stop_price=stop_price,target_price=target_price,
                breakeven_enabled=breakeven_enabled,profit_lock_enabled=profit_lock_enabled,
                risk_revision=risk_revision,confirmed=confirmed,
                breakeven_trigger_points=breakeven_trigger_points,breakeven_offset_points=breakeven_offset_points,
                core_supertrend_enabled=core_supertrend_enabled,
                core_profit_lock_trigger_points=core_profit_lock_trigger_points,
                core_profit_lock_giveback_ratio=core_profit_lock_giveback_ratio)
        if strategy and strategy.get('_core_position'):
            return self.positions.update_risk(row_id,curve_id=curve_id,stop_price=stop_price,target_price=target_price,
                breakeven_enabled=breakeven_enabled,profit_lock_enabled=profit_lock_enabled,
                risk_revision=risk_revision,confirmed=confirmed,
                core_profit_lock_trigger_points=core_profit_lock_trigger_points,
                core_profit_lock_giveback_ratio=core_profit_lock_giveback_ratio,
                core_supertrend_enabled=core_supertrend_enabled)
        if any(value is not None for value in (core_profit_lock_trigger_points, core_profit_lock_giveback_ratio, core_supertrend_enabled)):
            raise ValueError('底單專用風控參數不能套用至波段單')
        row = self._editable_risk_order(row_id)
        if stop_price is None:
            raise ValueError('波段單須提供 Stop 價格')
        if profit_lock_enabled is None:
            profit_lock_enabled = bool(row.get('profit_lock_enabled'))
        elif not isinstance(profit_lock_enabled, bool):
            raise ValueError('獲利回撤保本啟用狀態必須是布林值')
        point_values = dict(breakeven_trigger_points=breakeven_trigger_points,
                            breakeven_offset_points=breakeven_offset_points)
        for key, value in point_values.items():
            if value is None:
                point_values[key] = row.get(key)
            elif isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
                raise ValueError('保本觸發與保留點數必須是有效的非負數')
        quote = self._fresh_risk_quote(row)
        if quote is not None:
            row = self._apply_breakeven(row, quote)
        if risk_revision != int(row["risk_revision"]):
            raise RiskConflict("此單的出場設定或成交狀態已更新，請還原並重新核對後儲存")
        direction = 1 if row["action"] == "Buy" else -1
        tick = float(row.get("contract_tick") or 1)
        stop = float(stop_price)
        target = None if curve_id is not None or target_price is None else float(target_price)
        for value in (stop, target):
            if value is not None and (not math.isfinite(value) or value <= 0):
                raise ValueError("停損停利價格必須是有效正數")
            if value is not None and not math.isclose(value, align_tick(value, tick), abs_tol=tick * 1e-7, rel_tol=0):
                raise ValueError(f"價格必須符合最小跳動單位 {tick:g}")
        stop = align_tick(stop, tick)
        target = None if target is None else align_tick(target, tick)
        if curve_id is None:
            if target is None:
                raise ValueError("固定停利模式必須提供 target")
            if direction * (target - stop) <= 0:
                raise ValueError("多單 stop 須低於 target；空單 stop 須高於 target")
        else:
            with db.session(self.db_path) as conn:
                curve = conn.execute("SELECT id FROM trendlines WHERE id = ? AND code = ? AND kind IN ('line', 'curve') AND enabled = 1",
                                     (curve_id, row["code"])).fetchone()
            if curve is None:
                raise ValueError("選用的停利曲線不存在或已刪除")
        # Disabling and loosening require separate saves. A stale editor can never
        # silently remove protection that was installed by a tick callback.
        if row.get("breakeven_enabled") and row.get("breakeven_triggered_at"):
            floor = row["stop_price"]
            if direction * (stop - floor) < -tick * 1e-7:
                raise ValueError("保本已觸發，請先關閉保本並儲存，再放寬 stop")
        if row.get('profit_lock_enabled') and row.get('profit_lock_triggered_at'):
            if direction * (stop - row['stop_price']) < -tick * 1e-7:
                raise ValueError('獲利回撤保本已觸發，請先關閉獲利回撤保本並儲存，再放寬 stop')
        triggered = row.get("breakeven_triggered_at") if breakeven_enabled else None
        protection = row.get("breakeven_price") if breakeven_enabled else None
        settings = self._order_breakeven_settings({**row, **point_values})
        if (breakeven_enabled and (triggered or quote is not None
                and direction * (quote - row["avg_fill_price"]) > settings["breakeven_trigger_points"])):
            new_protection = align_tick(row["avg_fill_price"] + direction * settings["breakeven_offset_points"], tick, direction)
            protection = new_protection if protection is None else max(protection, new_protection) if direction > 0 else min(protection, new_protection)
            stop = max(stop, protection) if direction > 0 else min(stop, protection)
            triggered = triggered or self._now().isoformat(sep=" ")
        lock_values = dict(profit_lock_enabled=int(profit_lock_enabled),
                           profit_lock_started_at=(row.get('profit_lock_started_at') or self._now().isoformat(sep=' ')) if profit_lock_enabled else None,
                           profit_lock_peak_points=float(row.get('profit_lock_peak_points') or 0) if profit_lock_enabled else 0.,
                           profit_lock_triggered_at=row.get('profit_lock_triggered_at') if profit_lock_enabled else None,
                           profit_lock_price=row.get('profit_lock_price') if profit_lock_enabled else None)
        lock_updates = self._profit_lock_updates({**row, **lock_values, 'stop_price': stop}, self._profit_lock_quote(row, quote))
        stop = lock_updates.pop('stop_price', stop)
        lock_updates.pop('levels_customized', None)
        lock_values.update(lock_updates)
        if curve_id is None and direction * (target - stop) <= 0:
            raise ValueError("套用保本後 stop 與 target 次序不符，請調整 target")
        confirmation_quote = (self._profit_lock_quote(row, quote)
                              if profit_lock_enabled and lock_values['profit_lock_price'] == stop else quote)
        if confirmation_quote is not None:
            reason = crossed_exit(row["action"], confirmation_quote, stop, target)
            if reason and not confirmed:
                raise RiskConfirmation(f"最新行情 {confirmation_quote:g} 已達新設定的{'停損' if reason == 'stop' else '停利'}價，儲存後可能立即出場。確認儲存？")
        changed_curve = curve_id != row.get("curve_id")
        baseline = (pd.Timestamp(self._now()).ceil("min").isoformat(sep=" ")
                    if curve_id is not None and changed_curve else row.get("curve_check_from") if curve_id is not None else None)
        desired = dict(curve_id=curve_id, stop_price=stop, target_price=target, curve_check_from=baseline,
                       breakeven_enabled=int(breakeven_enabled), breakeven_triggered_at=triggered,
                       breakeven_price=protection, levels_customized=1, **point_values, **lock_values)
        if row.get('order_origin') == 'external_position':
            desired['auto_exit'] = 1
        if all(row.get(key) == value for key, value in desired.items()):
            return self._public_order(row)
        now = self._now().isoformat(sep=" ")
        with db.session(self.db_path) as conn:
            if row.get('_strategy_position'):
                from position_manager import save_core
                stored=self.positions.lookup(row_id)
                if stored['risk_revision'] != risk_revision:
                    raise RiskConflict('策略出場設定已更新，請重新核對')
                save_core(conn,{**row,**desired,'risk_revision':risk_revision+1,'updated_at':now})
                self._risk_settings_saved(conn,row_id,now)
                conn.commit()
                return self._public_order(self.positions.resolve(row_id))
            cursor = conn.execute(
                "UPDATE managed_orders SET curve_id = ?, stop_price = ?, target_price = ?, curve_check_from = ?, "
                "breakeven_enabled = ?, breakeven_triggered_at = ?, breakeven_price = ?, levels_customized = 1, "
                "breakeven_trigger_points = ?, breakeven_offset_points = ?, auto_exit = ?, "
                "profit_lock_enabled = ?, profit_lock_peak_points = ?, profit_lock_triggered_at = ?, profit_lock_price = ?, profit_lock_started_at = ?, "
                "curve_armed = 0, risk_revision = risk_revision + 1, updated_at = ? WHERE id = ? AND risk_revision = ?",
                (curve_id, stop, target, baseline, int(breakeven_enabled), triggered, protection,
                 point_values['breakeven_trigger_points'], point_values['breakeven_offset_points'], desired.get('auto_exit', row['auto_exit']),
                 lock_values['profit_lock_enabled'], lock_values['profit_lock_peak_points'],
                 lock_values['profit_lock_triggered_at'], lock_values['profit_lock_price'], lock_values['profit_lock_started_at'], now, row_id, risk_revision))
            if not cursor.rowcount:
                raise RiskConflict("出場設定已更新，請重新核對")
            if not profit_lock_enabled or not row.get('profit_lock_enabled'):
                conn.execute('DELETE FROM managed_profit_lock_ticks WHERE order_id=?', (row_id,))
            self._risk_settings_saved(conn, row_id, now)
            conn.commit()
        self._curve_break_cache.clear()
        return self._public_order(self._active_order(row_id))

    def _risk_settings_saved(self, conn, row_id, now):
        """Independent tick exits reset their rule baseline in this transaction."""
        conn.execute('DELETE FROM managed_pending_atr WHERE order_id=?', (row_id,))
        conn.execute('DELETE FROM managed_deferred_risk WHERE order_id=?', (row_id,))

    @risk_locked
    def update_levels(self, row_id: str, stop: float, target: float | None) -> dict:
        row = self._editable_risk_order(row_id)
        return self.update_risk_settings(row_id, curve_id=row.get("curve_id"), stop_price=stop,
                                         target_price=target, breakeven_enabled=bool(row["breakeven_enabled"]),
                                         risk_revision=row["risk_revision"])

    @risk_locked
    def update_curve(self, row_id: str, target_price: float) -> dict:
        row = self._editable_risk_order(row_id)
        if row.get("curve_id") is None:
            raise KeyError("這筆委託沒有啟用曲線停利")
        target_price = float(target_price)
        if not math.isfinite(target_price):
            raise ValueError("曲線停利價格必須是有效數字")
        current = self._curve_value(row)
        if current is None:
            raise ValueError("選用曲線目前無法計算")
        with db.session(self.db_path) as conn:
            record = conn.execute(
                "SELECT anchors, timeframe, kind FROM trendlines WHERE id = ? AND code = ? AND kind IN ('line', 'curve') AND enabled = 1",
                (row["curve_id"], row["code"]),
            ).fetchone()
            if record is None:
                raise ValueError("選用曲線已刪除")
            anchors = json.loads(record["anchors"])
            shift = target_price - current
            for anchor in anchors:
                anchor["price"] = float(anchor["price"]) + shift
            if not db.update_trendline_anchors(conn, row["curve_id"], anchors):
                raise ValueError("曲線更新失敗")
        self._curve_cache.pop((int(row["curve_id"]), row["code"]), None)
        self._curve_break_cache.clear()
        with db.session(self.db_path) as conn:
            conn.execute("UPDATE managed_orders SET risk_revision = risk_revision + 1 WHERE curve_id = ?", (row["curve_id"],))
            for affected in conn.execute('SELECT id FROM managed_orders WHERE curve_id=?', (row['curve_id'],)).fetchall():
                self._risk_settings_saved(conn, affected['id'], self._now().isoformat(sep=' '))
            conn.commit()
        return self._public_order(self._active_order(row_id))

    @risk_locked
    def set_order_curve(self, row_id: str, curve_id: int | None) -> dict:
        """Legacy selection API retains the stop; the editor previews both ATR defaults."""
        row = self._editable_risk_order(row_id)
        target = None
        if curve_id is None:
            _, target = order_stop_target_prices(row)
            target = align_tick(target, float(row.get("contract_tick") or 1))
        return self.update_risk_settings(row_id, curve_id=curve_id, stop_price=row["stop_price"],
                                         target_price=target, breakeven_enabled=bool(row["breakeven_enabled"]),
                                         risk_revision=row["risk_revision"])

    @risk_locked
    def cancel_entry(self, row_id: str) -> dict:
        strategy=self.positions.lookup(row_id)
        if strategy and strategy['origin_order_id'] != row_id:
            core=self.positions.resolve(row_id)
            self.cancel_entry(core['origin_order_id'])
            self._sync_managed_orders(force=True)
            return self._public_order(self.positions.resolve(row_id))
        """Cancel the unfilled remainder of a managed entry order."""
        row = self._active_order(row_id)
        if not row or not int(row["active"]):
            raise KeyError("找不到可取消的有效委託")
        if row.get("exit_trade_id") or row.get("triggered_at"):
            raise ValueError("此委託已進入出場流程，請先核對委託狀態")
        if row.get("entry_status") in {"Filled", "Cancelled", "Failed", "Rejected"}:
            raise ValueError("進場委託已結束；若已有成交部位，請使用平倉功能")

        api = self.ensure_connected()
        self._validate_connected_mode()
        # Use the SDK's existing trade object first. A synchronous status query
        # can wait up to 30 seconds before the cancellation is even submitted.
        trade = next((item for item in api.list_trades()
                      if str(_trade_id(item)) == str(row["entry_trade_id"])), None)
        if trade is None:
            trade = self._trades_by_id().get(str(row["entry_trade_id"]))
        if trade is None:
            raise CancelNotSubmitted("目前券商 session 查無原委託，未送出撤單；請至委託與結案管理核對原委託終態")
        self._persist_trade_state(row_id, entry=trade)
        # A fill or external cancellation can arrive after the UI snapshot.
        terminal = {"Filled", "Cancelled", "Failed", "Rejected"}
        if _trade_status(trade) in terminal:
            return self._public_order(self._active_order(row_id))
        if self._position_checks_enabled() and self._reconcile_required:
            self._sync_managed_orders(force=True)
            if not self._broker_ready:
                raise ValueError('券商委託或部位核對尚未完成，暫停撤單')
        cancelled = api.cancel_order(trade)
        self._persist_trade_state(row_id, entry=cancelled or trade)
        # Some SDK responses still say Submitted until a later report arrives.
        # Query after sending the cancel, and only if confirmation is pending.
        if _trade_status(cancelled or trade) not in terminal:
            refreshed = self._trades_by_id().get(str(row["entry_trade_id"]))
            if refreshed is not None:
                self._persist_trade_state(row_id, entry=refreshed)
        if strategy:
            self._sync_managed_orders(force=True)
        return self._public_order(self.positions.lookup(row_id) or self._active_order(row_id))

    def orders(self, *, current_only: bool = False) -> list[dict]:
        with db.session(self.db_path) as conn:
            if current_only:
                # Include inactive quantity discrepancies for review, as well
                # as all active working/unknown orders. History remains in DB.
                rows = conn.execute('''SELECT m.* FROM managed_orders m WHERE m.code=? AND m.simulation=?
                    AND (m.active=1 OR (COALESCE(m.broker_octype,'')!='Cover'
                         AND m.filled_quantity>m.exit_filled_quantity))
                    AND NOT EXISTS (SELECT 1 FROM core_positions p WHERE p.origin_order_id=m.id
                                    AND p.code=m.code AND p.simulation=m.simulation)
                    ORDER BY m.created_at DESC''',
                    (self.code, int(self.simulation))).fetchall()
                origins = set()
            else:
                rows = conn.execute('''SELECT * FROM managed_orders WHERE code=? AND simulation=? AND active=1
                UNION SELECT * FROM (SELECT * FROM managed_orders WHERE code=? AND simulation=? ORDER BY created_at DESC LIMIT 30)
                ORDER BY created_at DESC''', (self.code,int(self.simulation),self.code,int(self.simulation))).fetchall()
        result = []
        strategies=self.positions.cores(include_closed=not current_only, include_remaining=current_only)
        if not current_only:
            origins={row['origin_order_id'] for row in strategies}
        for row in rows:
            if row['id'] in origins:
                continue
            item = self._public_order(dict(row))
            result.append(item)
        result.extend(self._public_order(row) for row in strategies)
        return result

    @risk_locked
    def close_position(self, position_id, **payload):
        return self.positions.close(position_id, **payload)

    @risk_locked
    def set_position_role(self, position_id, **payload):
        self._sync_managed_orders(force=True)
        return self.positions.convert(position_id, **payload)

    @risk_locked
    def set_position_swing(self, position_id, **payload):
        self._sync_managed_orders(force=True)
        return self.positions.convert_to_swing(position_id, **payload)

    def _public_order(self, row: dict) -> dict:
        row = self.positions.describe(row)
        item = {key: row.get(key) for key in (
            "id", "code", "contract_code", "action", "quantity", "filled_quantity",
            "avg_fill_price", "price", "price_type", "order_type", "atr", "stop_price",
            "stop_atr_multiplier", "target_atr_multiplier",
            "core_risk_version", "core_atr_locked_at", "core_atr_error", "core_fixed_entry_price",
            "core_stop_manual", "core_manual_stop_price", "core_target_manual", "core_supertrend_enabled",
            "core_base_stop_price",
            "core_profit_lock_trigger_points", "core_profit_lock_giveback_ratio",
            "target_price", "curve_id", "auto_exit", "simulation", "entry_trade_id",
            "curve_check_from", "contract_tick", "breakeven_enabled", "breakeven_triggered_at", "breakeven_price", "risk_revision",
            "profit_lock_enabled", "profit_lock_peak_points", "profit_lock_triggered_at", "profit_lock_price",
            "entry_status", "exit_trade_id", "exit_status", "exit_filled_quantity", "external_exit_quantity", "avg_exit_price",
            "broker_octype", "reconciled_order_id", "exit_status_code", "order_origin",
            "triggered_at", "trigger_reason", "last_quote", "last_quote_at", "active",
            "error", "created_at", "updated_at", "position_role", "manageable_quantity", "position_revision",
            "strategy_entry_price", "broker_backing_lots", "supertrend", "supertrend_error", "close_attempt", "core_position_id", "core_reserved_quantity", "origin_order_id", "strategy_managed",
            "take_profit_mode", "box_exit", "box_breakout_at", "box_exit_hit_at", "box_previous_exit",
        )}
        from box_exit import defaults as box_defaults, boundary as box_boundary
        item['take_profit_mode'] = row.get('take_profit_mode', 'standard')
        item['box_exit_default_percent'] = box_defaults(self)['retest_percent']
        item['box_exit_price'] = box_boundary(row) if row.get('take_profit_mode') == 'box' else None
        item['swing_conversion_preview'] = (self.positions.swing_preview(row)
            if row.get('_core_position') and row.get('avg_fill_price') else None)
        item['pending_swing_atr'] = bool(row.get('_strategy_position') and not row.get('_core_position')
            and not row.get('atr') and not row.get('levels_customized'))
        item.update(self._order_breakeven_settings(row))
        item.update(stop_atr_multiplier=row.get('stop_atr_multiplier', 0.5),
                    target_atr_multiplier=row.get('target_atr_multiplier', 2.0))
        policy = self.positions.order_policy(row) if row.get('_core_position') else self._profit_lock_policy()
        item.update(policy.public())
        item.update(policy.order_settings(float(row.get('profit_lock_peak_points') or 0)))
        item['profit_lock_config_error'] = self.positions.config_error if row.get('_core_position') else self._profit_lock_config_error
        item['curve_timeframe'] = None
        item['curve_kind'] = None
        if row.get('curve_id') is not None:
            with db.read_session(self.db_path) as conn:
                curve = conn.execute('SELECT timeframe, kind FROM trendlines WHERE id=? AND code=?',
                                     (row['curve_id'], row['code'])).fetchone()
            item['curve_timeframe'] = curve['timeframe'] if curve else None
            item['curve_kind'] = curve['kind'] if curve else None
        item["curve_price"] = self._curve_value(row) if row.get("curve_id") is not None else None
        entry = row.get("avg_fill_price") or row.get("price")
        item["default_stop_price"] = item["default_target_price"] = None
        if entry and row.get("atr"):
            stop, target = order_stop_target_prices(row, entry_price=float(entry))
            tick = float(row.get("contract_tick") or 1)
            item.update(default_stop_price=align_tick(stop, tick), default_target_price=align_tick(target, tick))
        quote = self._fresh_risk_quote(row)
        tick_ready = quote is not None
        broker_ready = self._broker_ready if self._position_checks_enabled() else self._api is not None
        bars_ready = self._curve_data_ready()
        exit_enabled = bool(row.get('active') and row.get('auto_exit') and self.auto_exit_enabled())
        item["protection"] = {"tick_fresh": tick_ready, "broker_ready": broker_ready,
                              "fixed_stop": tick_ready and broker_ready and exit_enabled,
                              "fixed_target": tick_ready and broker_ready and exit_enabled and not row.get("curve_id"),
                              "curve_exit": tick_ready and broker_ready and bars_ready and exit_enabled and bool(row.get("curve_id")),
                              "breakeven": tick_ready and broker_ready and bool(row.get('active')) and bool(row.get("breakeven_enabled")),
                              "profit_lock": tick_ready and broker_ready and bars_ready and exit_enabled and bool(row.get('profit_lock_enabled')),
                              "broker_protection": "unverified"}
        item['protection']['box_exit'] = tick_ready and broker_ready and exit_enabled and row.get('take_profit_mode') == 'box'
        if row.get('take_profit_mode') == 'box':
            item['protection']['fixed_target'] = False
        if quote is not None:
            item["last_quote"] = quote
        return item

    def close(self) -> None:
        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2)
        with self._lock:
            if self._api is not None:
                for code in list(self._subscribed):
                    try:
                        contract = self._find_contract(code)
                        self._api.quote.unsubscribe(
                            contract, quote_type=self._sdk.QuoteType.Tick, version=self._sdk.QuoteVersion.v1
                        )
                    except Exception:  # noqa: BLE001
                        pass
                self._close_api()
            self._subscribed.clear()
            if self._health is not None:
                self._health.close()
                self._health = None

