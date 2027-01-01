"""Order-only Shioaji service using the monitor's unified database.

Legacy TradingService remains available to isolated replay drivers. This adapter
never subscribes to quotes or queries historical market data.
"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import uuid
import threading
from queue import Queue, Empty, Full

import pandas as pd
from dotenv import load_dotenv

import db
from order_reconciliation import pending_command
import external_positions as ep
import external_reconciliation as er
from position_reconciliation import position_totals, ReconciliationPending, TERMINAL
import market_health as mh
import shioaji_client as sc
import trendline as tl
from curve_entry import crossed_curve
from curve_entry_controller import CurveEntryController
from latency_trace import LatencyRecorder, trace_scope, trace_values, order_link, identity
from market_fetcher import FetcherSettings, SessionSchedule
from trading import TradingService, CancelNotSubmitted, _value, _enum_text, _fill_summary, _trade_status, align_tick, stop_target_prices
from broker_queries import BrokerQueryCounter

PROFIT_LOCK_TICK_BATCH = 256


def _accounting_trade_versions(trades):
    """Freeze SDK objects so in-place callbacks invalidate accounting evidence."""
    versions = []
    for key, trade in trades.items():
        order, status = trade.order, trade.status
        deals = _value(status, 'deals', []) or []
        if isinstance(deals, dict):
            deals = deals.values()
        fills = tuple(sorted(tuple(_enum_text(_value(deal, field)) for field in
            ('seq', 'quantity', 'price', 'ts', 'datetime')) for deal in deals))
        account = _value(order, 'account')
        versions.append((str(key), str(_value(_value(trade, 'contract'), 'code', '')),
            *(_enum_text(_value(account, field)) for field in ('broker_id', 'account_id', 'account_type')),
            *(_enum_text(_value(order, field)) for field in
              ('action', 'octype', 'quantity', 'price', 'seqno', 'ordno')),
            *(_enum_text(_value(status, field)) for field in
              ('status', 'status_code', 'deal_quantity', 'cancel_quantity', 'modified_price', 'order_quantity', 'order_datetime')),
            *(_enum_text(value) for value in _fill_summary(trade, confirmed_price_only=True)), fills))
    return tuple(sorted(versions))


class OrderSession:
    """Recheck the absolute cutoff immediately before every broker mutation."""
    def __init__(self, api, service):
        self.api, self.service = api, service

    def __getattr__(self, name):
        method = getattr(self.api, name)
        if not callable(method) or name not in BrokerQueryCounter.METHODS | {'update_status'}:
            return method
        def timed(*args, **kwargs):
            if name in BrokerQueryCounter.METHODS:
                self.service.accounting_queries.record(name)
            began = self.service.latency.record('broker_rpc_started', phase=name, generation=self.service._generation)
            try:
                result = method(*args, **kwargs)
                self.service.latency.record('broker_rpc_completed', phase=name, started=began, generation=self.service._generation)
                return result
            except Exception as error:
                self.service.latency.record('broker_rpc_failed', phase=name, started=began,
                    generation=self.service._generation, error_type=type(error).__name__)
                raise
        return timed

    def _check(self):
        if ((self.service.control and self.service.control.stop_requested)
                or self.service.window() is None
                or self.service._recovery.pending or not self.service._broker_ready):
            raise ValueError('交易窗口或券商核對狀態已改變，暫停送單')

    def place_order(self, *args, **kwargs):
        self._check()
        contract = args[0] if args else kwargs.get('contract')
        order = args[1] if len(args) > 1 else kwargs.get('order')
        if _enum_text(_value(order, 'octype')) != 'Cover':
            self.service._validate_entry_contract(contract)
        self.service.load_quotes()
        signal_code = getattr(self.service, '_exit_signal_quote_code', None) if _enum_text(
            _value(order, 'octype')) == 'Cover' else getattr(self.service, '_entry_signal_quote_code', None)
        for code in (str(contract.code), signal_code):
            if code and self.service._manual_order_market_error(code):
                raise ValueError('即時行情來源已失效，暫停送單')
        return self.api.place_order(*args, **kwargs)

    def cancel_order(self, *args, **kwargs):
        self._check()
        trade = args[0] if args else kwargs.get('trade')
        broker_id = _value(_value(trade, 'order'), 'id')
        began = self.service.latency.record('sdk_cancel_started', broker_trade_id=broker_id, generation=self.service._generation)
        try:
            result = self.api.cancel_order(*args, **kwargs)
            self.service.latency.record('sdk_cancel_completed', started=began, generation=self.service._generation)
            return result
        except Exception as error:
            self.service.latency.record('sdk_cancel_failed', started=began,
                generation=self.service._generation, error_type=type(error).__name__)
            raise

    def cancel_reconciled_order(self, trade):
        """Only a version-checked recovery proposal may cancel under a blocker."""
        service = self.service
        if ((service.control and service.control.stop_requested) or service.window() is None
                or service._recovery.pending):
            raise ValueError('交易 session 已改變，暫停撤單')
        service._validate_connected_mode()
        if er.account_key(_value(trade.order,'account')) != er.account_key(self.api.futopt_account):
            raise ValueError('撤單帳戶不符')
        broker_id = _value(trade.order,'id')
        began = service.latency.record('sdk_cancel_started',broker_trade_id=broker_id,generation=service._generation)
        try:
            result = self.api.cancel_order(trade)
            service.latency.record('sdk_cancel_completed',started=began,broker_trade_id=broker_id,generation=service._generation)
            return result
        except Exception as error:
            service.latency.record('sdk_cancel_failed',started=began,error_type=type(error).__name__,generation=service._generation)
            raise


def _pending_minute_indices(closed, check_from, watermark):
    """Select work without constructing a pandas Series for every old minute."""
    pending = closed['minute_start'] >= pd.Timestamp(check_from)
    if watermark:
        pending &= closed['minute_start'] > pd.Timestamp(watermark)
    return [index for index in closed.index[pending] if index > 0]


class ClosedMinuteEntry(CurveEntryController):
    """Consume adjacent completed minutes once; never replay expired entries."""
    @staticmethod
    def _signature(curve):
        # Preserve existing armed curve signatures across the upgrade.
        fields = [curve['anchors'], curve['timeframe']]
        if curve['kind'] != 'curve':
            fields.append(curve['kind'])
        return json.dumps(fields, sort_keys=True)

    def check(self):
        service = self.service
        entry = self.snapshot()
        if not entry or entry['state'] != 'armed' or not service._entry_data_ready(entry):
            return
        if not service.auto_entry_enabled():
            self._update(entry['id'], state='cancelled', error='自動進場已停用')
            return
        curve = self._curve(entry['curve_id'])
        if curve is None:
            self._update(entry['id'], state='failed', error='曲線已停用或刪除')
            return
        signature = self._signature(curve)
        with db.session(service.db_path) as conn:
            config = conn.execute('SELECT * FROM trade_curve_versions WHERE entry_id=?', (entry['id'],)).fetchone()
            if config is None:
                # An old armed entry has no version to verify: require re-arming.
                self._update(entry['id'], state='cancelled', error='請重新啟用以確認曲線版本')
                return
            if config['signature'] != signature:
                self._update(entry['id'], state='cancelled', error='曲線已修改，請重新啟用')
                return
        now = pd.Timestamp(service._now())
        closed, _ = service._curve_source(service.code, curve['timeframe'], closed=True)
        contract = service._find_contract(entry['contract_code'])
        if service._fresh_risk_quote({'contract_code': str(contract.code)}) is None:
            return
        watermark = entry.get('last_checked_minute')
        for index in _pending_minute_indices(closed, entry['check_from'], watermark):
            stamp = pd.Timestamp(closed.iloc[index]['minute_start'])
            with db.read_session(service.db_path) as conn:
                link = conn.execute('SELECT trace_id,command_id FROM latency_entry_links WHERE entry_id=?', (entry['id'],)).fetchone()
            timing = dict(trace_id=link[0] if link else f'signal:{entry["id"]}:{stamp.value}',
                          command_id=link[1] if link else None, signal_minute=mh.iso(stamp))
            began = service.latency.record('signal_check_started', **timing,
                closed_at=mh.iso(stamp + pd.Timedelta(minutes=1)), generation=service._generation)
            elapsed = (now - stamp - pd.Timedelta(minutes=1)).total_seconds()
            if elapsed > 60:
                service.latency.record('signal_check_completed', started=began, state='expired', **timing)
                self._update(entry['id'], last_checked_minute=mh.iso(stamp), error='訊號已超過收盤後 60 秒，略過')
                continue
            through = closed.iloc[:index + 1]
            self._update(entry['id'], last_checked_minute=mh.iso(stamp))
            if not crossed_curve(through, curve['anchors'], now, entry['action'], curve['timeframe'], curve['kind']):
                service.latency.record('signal_check_completed', started=began, state='no_crossing', **timing)
                continue
            service.latency.record('signal_check_completed', started=began, state='crossed', **timing)
            # Require the fresh signal quote to remain on the breakout side.
            signal_quote = service.signal_quote()
            source = tl.source_bars(through, curve['timeframe'])
            threshold = tl.values_at_times(source, curve['anchors'], [stamp], kind=curve['kind'], timeframe=curve['timeframe']).iloc[0]
            direction = 1 if entry['action'] == 'Buy' else -1
            if signal_quote is None or not math.isfinite(threshold) or direction * (signal_quote - threshold) <= 0:
                self._update(entry['id'], error='新鮮行情已離開突破側，略過訊號')
                continue
            with db.session(service.db_path) as conn:
                conn.execute('BEGIN IMMEDIATE')
                current = conn.execute('SELECT anchors, timeframe, kind, enabled FROM trendlines WHERE id=?',
                                       (entry['curve_id'],)).fetchone()
                if (current is None or not current['enabled'] or current['kind'] not in tl.KINDS
                        or self._signature({**dict(current), 'anchors': json.loads(current['anchors'])}) != signature):
                    conn.rollback()
                    self._update(entry['id'], state='cancelled', error='曲線版本已變更，請重新啟用')
                    return
                claimed = conn.execute("UPDATE curve_entries SET state='submitting' WHERE id=? AND state='armed'",
                                       (entry['id'],)).rowcount
                conn.commit()
            if not claimed:
                return
            try:
                service._entry_signal_quote_code = service.code
                with trace_scope(**timing):
                    result = service.place_order(dict(contract_code=entry['contract_code'], action=entry['action'],
                        quantity=entry['quantity'], price=0, price_type='MKT', order_type='IOC',
                        simulation=entry['simulation'], confirmed=True,
                        **({'position_role':'core'} if entry.get('position_role')=='core' else {})))
                self._update(entry['id'], state='triggered', order_id=result['id'], triggered_at=mh.iso(now), error=None)
            except Exception:
                # Keep the claim, even if the transport accepted then lost its response.
                self._update(entry['id'], state='submitting', error='送單結果待核對，不自動重送')
            finally:
                service._entry_signal_quote_code = None
            return

    def arm(self, *args, **kwargs):
        result = super().arm(*args, **kwargs)
        curve = self._curve(result['curve_id'])
        with db.session(self.service.db_path) as conn:
            conn.execute('INSERT INTO trade_curve_versions VALUES (?,?)',
                         (result['id'], self._signature(curve)))
            fields = trace_values()
            conn.execute('INSERT OR IGNORE INTO latency_entry_links VALUES (?,?,?)',
                         (result['id'], fields.get('trace_id') or uuid.uuid4().hex, fields.get('command_id')))
            conn.commit()
        return result


class IndependentTradingService(TradingService):
    allow_pending_indicators = True

    def __init__(self, *args, fetcher_settings=None, position_sync_codes=None, **kwargs):
        kwargs['start_worker'] = False
        kwargs['health_enabled'] = True
        super().__init__(*args, **kwargs)
        self.control = None
        self.fetcher_settings = fetcher_settings or FetcherSettings.load()
        self._window_calendar = mh.CalendarCache()
        self.schedule = SessionSchedule(self.fetcher_settings)
        self.session_started_at = None
        self.logout_unconfirmed = False
        self.session_window = None
        self.contract_cache = []
        self.position_sync_codes = set(position_sync_codes) if position_sync_codes is not None else None
        self.margin_cache = {'status': 'unavailable'}
        self.last_rpc_sync = float('-inf')
        self.last_position_attempt = float('-inf')
        self._accounting_trade_state = None
        self._accounting_change_pending = False
        self._force_accounting = False
        self.accounting_queries = BrokerQueryCounter(self.db_path,
            'simulation' if self.simulation else 'production', clock=self._now)
        self.latency = LatencyRecorder(self.db_path, 'trade', self.code,
            'simulation' if self.simulation else 'production', clock=self._now, monotonic=self._monotonic)
        self.entry_notifier.latency = self.latency
        self._wake = threading.Event()
        self._order_events = Queue(maxsize=1024)
        self._order_event_overflow = threading.Event()
        self._stale_order_events = 0
        self._report_repair_needed = False
        self._observed_trade_states = {}
        self._profit_lock_backlog = {}
        self._last_fast_token = None
        self._protection_revision = None
        self._health_write_error = None
        self._last_health_error_log = float('-inf')
        self._audit_error = None
        self.last_margin = float('-inf')
        self.bar_codes = {}
        self.curve_entry = ClosedMinuteEntry(self)
        with db.session(self.db_path) as conn:
            conn.execute('CREATE TABLE IF NOT EXISTS trade_curve_versions (entry_id INTEGER PRIMARY KEY, signature TEXT NOT NULL)')
            conn.execute('CREATE TABLE IF NOT EXISTS managed_tick_exit_hits (order_id TEXT PRIMARY KEY, reason TEXT NOT NULL, hit_at TEXT NOT NULL)')
            conn.execute('CREATE TABLE IF NOT EXISTS managed_curve_exit_ticks (order_id TEXT PRIMARY KEY, tick_seq INTEGER NOT NULL, quote_at TEXT NOT NULL)')
            conn.execute('CREATE TABLE IF NOT EXISTS managed_tick_risk_rules (order_id TEXT PRIMARY KEY, saved_at TEXT NOT NULL)')
            conn.commit()

    def _session_event(self, event):
        if self.control is not None:
            self.control.session(event)

    def _publish_health(self, **changes):
        # A locked output file is independent of the broker and input feeds.
        # Leave the last on-disk heartbeat to expire and retry on the next cycle.
        if changes.get('state') == 'healthy':
            changes.setdefault('error', None)
        try:
            super()._publish_health(audit_error=self._audit_error, **changes)
        except OSError as error:
            previous = self._health_write_error or {}
            self._health_write_error = dict(error_type=type(error).__name__, errno=error.errno,
                winerror=getattr(error, 'winerror', None), failures=previous.get('failures', 0) + 1)
            now = self._monotonic()
            if now - self._last_health_error_log >= 60:
                self._last_health_error_log = now
                self.event('health_write_failed', **self._health_write_error)
            return
        if self._health_write_error:
            self.event('health_write_recovered', failures=self._health_write_error['failures'])
            self._health_write_error = None
            self._last_health_error_log = float('-inf')

    def event(self, event, **details):
        record = dict(id=uuid.uuid4().hex, timestamp=mh.iso(self._now()), timezone='Asia/Taipei',
                      role='trade', mode='simulation' if self.simulation else 'production',
                      codes=[self.code], instance=self._health.document['instance'] if self._health else None,
                      generation=self._generation, event=event)
        record.update(details)
        try:
            path = self.db_path.resolve().parent / 'logs' / 'trade_events.jsonl'
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open('a', encoding='utf-8') as output:
                output.write(json.dumps(record, ensure_ascii=False) + '\n')
                output.flush()
                os.fsync(output.fileno())
            self._audit_error = None
        except OSError as error:
            self._audit_error = type(error).__name__

    def window(self):
        if not self._calendar_injected:
            self._calendar = self._window_calendar.load(self.fetcher_settings.calendar_path)
        return self.schedule.window(self._now(), self._calendar)

    def ensure_connected(self):
        if self._recovery.pending and self._api is not None:
            raise ValueError('交易連線恢復中，請先核對委託與部位')
        if self.window() is None:
            raise ValueError('目前不在已驗證的交易登入窗口')
        return super().ensure_connected()

    def _open_generation(self, generation):
        self.event('login_started')
        logged_in = False
        try:
            if self.api_factory is not None:
                self._session_event('login_started')
                self._api = self.api_factory(self.simulation)
                self._session_event('login_succeeded')
            else:
                self._api_context = sc.connect(simulation=self.simulation, strict_logout=True, session_observer=self._session_event)
                self._api = self._api_context.__enter__()
            self.event('login_succeeded')
            logged_in = True
            if not self.simulation and self.api_factory is None:
                load_dotenv(Path(__file__).resolve().parents[1] / '.env')
                activated = self._api.activate_ca(ca_path=os.environ['SHIOAJI_CA_PATH'],
                    ca_passwd=os.environ['SHIOAJI_CA_PASSWD'], person_id=os.environ['SHIOAJI_PERSON_ID'])
                if activated is False:
                    raise RuntimeError('正式環境憑證啟用失敗')
            sc.bind_session_down(self._api, lambda: self._session_down.set() if generation == self._generation else None)
            if hasattr(self._api, 'set_order_callback'):
                self._api.set_order_callback(lambda *args: self._capture_order_event(generation, *args))
            self._api = OrderSession(self._api, self)
            self._connected_simulation = self.simulation
            self.session_started_at = pd.Timestamp(self._now())
            self.session_window = self.window()
            self._broker_ready = False
            self._reconcile_required = True
            self._recovery.pending = False
            self.last_rpc_sync = float('-inf')
            self.last_position_attempt = float('-inf')
            self.last_margin = float('-inf')
            self.margin_cache = {'status': 'unavailable'}
            self._accounting_trade_state = None
            self._recover_subscriptions()  # registers DB quote aliases only
            self.contract_cache = super().contracts(subscribe_first=self.position_sync_codes is None)
            for code in self.position_sync_codes or ():
                if not code.endswith(('R1', 'R2')):
                    self._subscribe(self._find_contract(code))
            return self._api
        except Exception as error:
            self.event('session_setup_failed' if logged_in else 'login_failed', reason=type(error).__name__)
            raise

    def _close_api(self):
        api, context = self._api, self._api_context
        closing_generation = self._generation
        self._generation += 1
        try:
            if api is not None:
                if self.control and self._recovery.reason != 'rate_limit':
                    self.control.sample_usage(api)
                if self.api_factory is not None:
                    self._session_event('logout_started')
                self.event('logout_started', generation=closing_generation)
                if context is not None:
                    context.__exit__(None, None, None)
                elif api.logout() is False:
                    raise RuntimeError('logout returned false')
                if self.api_factory is not None:
                    self._session_event('logout_succeeded')
                self.event('logout_succeeded', generation=closing_generation)
        except Exception as error:
            self._session_event('logout_failed')
            self.logout_unconfirmed = True
            self.event('logout_failed', generation=closing_generation, reason=type(error).__name__)
        finally:
            self._api = self._api_context = self._connected_simulation = None
            self._broker_ready = self._sync_ok = False
            self._reconcile_required = True
            self._quotes.clear()
            self._quote_received.clear()
            self._subscribed.clear()
            self._quote_aliases.clear()

    def _subscribe(self, contract):
        code = str(contract.code)
        self._wanted.add(code)
        for key in ('code', 'symbol', 'target_code', 'full_code'):
            alias = str(_value(contract, key, '') or '')
            if alias:
                self._quote_aliases[alias] = code
                if alias != code:
                    self._wanted.discard(alias)
        self._subscribed.add(code)  # local watchlist only; no broker subscription
        self.load_quotes()

    def load_quotes(self):
        mode = 'simulation' if self.simulation else 'production'
        with db.read_session(self.db_path) as conn:
            exists = conn.execute("SELECT 1 FROM sqlite_master WHERE name='market_latest_quotes'").fetchone()
            rows = conn.execute('SELECT * FROM market_latest_quotes WHERE mode=?', (mode,)).fetchall() if exists else []
        self._adopt_quotes(rows)

    def _adopt_quotes(self, rows):
        self._quotes.clear()
        self._quote_received.clear()
        self._quote_sources = {}
        for row in rows:
            try:
                stamp, received = pd.Timestamp(row['quote_at']), pd.Timestamp(row['received_at'])
                price = float(row['price'])
                if (not math.isfinite(price) or price <= 0 or pd.isna(stamp) or pd.isna(received)
                        or received > pd.Timestamp(self._now()) + pd.Timedelta(seconds=5)):
                    continue
                if self.session_started_at is not None and received < self.session_started_at:
                    continue
                code = self._quote_aliases.get(row['code'], row['code'])
                previous = self._quotes.get(code)
                if previous and previous['at'] >= stamp:
                    continue
                self._quotes[code] = {'price': price, 'at': stamp}
                self._quote_sources[code] = (row['instance'], row['generation'])
                self._quote_received[code] = self._monotonic() - max(0, (pd.Timestamp(self._now()) - received).total_seconds())
                self.bar_codes[code] = row['code']
            except (TypeError, ValueError):
                continue

    def signal_quote(self):
        quote = self._quotes.get(self.code)
        if quote and -5 <= (pd.Timestamp(self._now()) - quote['at']).total_seconds() <= self.health_settings.tick_stale_seconds:
            return quote['price']
        return None

    def _maintain_connection(self):
        # Quote faults belong to fetchers; never reconnect the order session for stale data.
        if self._session_down.is_set():
            self._session_down.clear()
            self._broker_ready = False
            self._reconcile_required = True
            self._recovery.fail('session_down', immediate=True)
            self._connect_error = ('session_down；等待交易連線恢復' if self.health_settings.trading_reconnect_enabled
                                   else 'session_down；自動重連已停用，請人工核對後重啟')
        elif (self._recovery.pending and not self.health_settings.trading_reconnect_enabled
              and '自動重連已停用' not in (self._connect_error or '')):
            # A 401 can fail the status RPC without any SDK session-down callback.
            self._connect_error = f"{self._connect_error or '交易連線中斷'}；自動重連已停用，請人工核對後重啟"
        if self._recovery.due and self.health_settings.trading_reconnect_enabled:
            self._recovery.attempted()
            self._close_api()
            self._open()

    def _entry_data_ready(self, entry):
        with db.read_session(self.db_path) as conn:
            if pending_command(conn,self.code,'simulation' if self.simulation else 'production'):
                return False
        return (self._broker_ready and not self._recovery.pending
                and self._api is not None and self.window() is not None
                and self._manual_order_market_error(self.code) is None
                and (not entry.get('contract_code')
                     or self._manual_order_market_error(self._quote_aliases.get(
                         entry['contract_code'], entry['contract_code'])) is None))

    def _trades_by_id(self, *, force=False):
        terminal = {'Filled', 'Cancelled', 'Failed', 'Rejected'}
        rows = self._active_orders()
        pending = self._report_repair_needed or bool(getattr(self, '_external_working_orders', [])) or any(row['entry_status'] not in terminal or
                      row['entry_status'] == 'Filled' and not row['filled_quantity'] or
                      row.get('exit_trade_id') and row.get('exit_status') not in terminal
                      for row in rows)
        pending = pending or bool(self.positions.attempts())
        interval = (self.health_settings.pending_order_sync_seconds if pending
                    else self.health_settings.order_sync_seconds)
        if force or self._monotonic() - self.last_rpc_sync >= interval:
            self.last_rpc_sync = self._monotonic()
            began = self.latency.record('broker_status_query_started', generation=self._generation,
                                        reason='forced' if force else 'pending' if pending else 'periodic')
            required, ready = self._reconcile_required, self._broker_ready
            result = super()._trades_by_id(force=force)
            if self._sync_ok and not force:
                # A status repair does not invalidate unchanged accounting.
                # Real fills below still invalidate the gate before decisions.
                self._reconcile_required, self._broker_ready = required, ready
            self.latency.record('broker_status_query_completed' if self._sync_ok else 'broker_status_query_failed',
                                started=began, generation=self._generation)
            if not self._sync_ok:
                self._connect_error = '券商委託同步失敗，等待核對'
            else:
                self._report_repair_needed = False
            return self._observe_trades(result, rows)
        result = {str(_value(item.order, 'id', _value(item.status, 'id'))): item for item in self._api.list_trades()}
        return self._observe_trades(result, rows)

    def _observe_trades(self, trades, rows):
        # Copy primitive values: SDK Trade objects mutate in place on callbacks.
        # Include external orders and modified prices/quantities, not only our
        # managed fills. A same-size replacement must still trigger lot checks.
        state = _accounting_trade_versions(trades)
        if state != self._accounting_trade_state:
            self._accounting_trade_state = state
            self._accounting_change_pending = self._reconcile_required = True
            self._broker_ready = False
        if self._monotonic() - self.last_position_attempt >= self.health_settings.position_sync_seconds:
            self._reconcile_required = True
        # Confirm a missing post-close App order on the next distinct broker
        # poll, subject to the existing accounting retry interval.
        if any(first_poll != self._last_order_sync_at
               for _, _, first_poll in getattr(self, '_app_absent_after_close', {}).values()):
            self._reconcile_required = True
        observed = {}
        for row in rows:
            for phase, key in (('entry', 'entry_trade_id'), ('exit', 'exit_trade_id')):
                trade = trades.get(str(row.get(key)))
                if trade is None:
                    continue
                quantity, price = _fill_summary(trade, confirmed_price_only=True)
                version = (_trade_status(trade), quantity, price)
                identity_key = (row['id'], phase)
                observed[identity_key] = version
                if self._observed_trade_states.get(identity_key) != version:
                    self.latency.record('broker_cache_observed', order_id=row['id'], phase=phase,
                        broker_trade_id=row[key], state=version[0], cumulative_quantity=quantity,
                        generation=self._generation, **order_link(self.db_path, row['id']))
        self._observed_trade_states = observed
        return trades

    def _sync_managed_orders(self, *, force=False):
        previous = self._force_accounting
        self._force_accounting = previous or force
        try:
            return super()._sync_managed_orders(force=force)
        finally:
            self._force_accounting = previous

    def _reconcile_broker(self, trades):
        if not self._sync_ok:
            return
        changed = self._accounting_change_pending
        if (not self._force_accounting and not changed and self._monotonic() - self.last_position_attempt
                < self.health_settings.accounting_retry_seconds):
            return  # keep the failed/uncertain gate closed without a hot retry loop
        self.last_position_attempt = self._monotonic()
        self._accounting_change_pending = False
        super()._reconcile_broker(trades)
        if not self._broker_ready:
            diagnostic = self._reconcile_diagnostic or {}
            self.latency.record('broker_reconciliation_blocked', generation=self._generation,
                phase=diagnostic.get('stage'), error_type=diagnostic.get('error_type'),
                reason=self._reconcile_error)

    def _synchronize_broker_authority(self, trades, positions, actual, kwargs):
        from broker_sync import synchronize
        return synchronize(self, trades, positions, actual, kwargs)

    def _external_close_reserved(self, row):
        from broker_sync import pending_close
        return pending_close(self, row)

    def _persist_trade_state(self, row_id, *, entry=None, exit_trade=None):
        row = self._active_order(row_id)
        if row and row.get('order_origin') == 'external_order':
            # App Auto executions can contain both covers and new entries.
            # Their entry quantities come from verified open-position lots,
            # while all reported order fills remain in broker_external_orders.
            if entry is not None:
                with db.read_session(self.db_path) as conn:
                    saved=conn.execute('SELECT document FROM broker_external_orders WHERE order_id=?',
                        (row['id'],)).fetchone()
                document=json.loads(saved['document']) if saved else {}
                order,status=entry.order,entry.status
                if any(document.get(key)!=current for key,current in (
                    ('status',_trade_status(entry)),('filled_quantity',int(_value(status,'deal_quantity',0))),
                    ('quantity',int(_value(status,'order_quantity') or _value(order,'quantity',0))),
                    ('price',float(_value(status,'modified_price') or _value(order,'price',0))))):
                    self._reconcile_required = self._report_repair_needed = True
            entry = None
        if entry is not None or exit_trade is not None:
            return super()._persist_trade_state(row_id, entry=entry, exit_trade=exit_trade)

    def _capture_order_event(self, generation, *args):
        """SDK thread: no broker I/O, database access, locks on trading, or raw payload logs."""
        if generation != self._generation:
            self._stale_order_events += 1
            return
        message = args[-1] if args and isinstance(args[-1], dict) else {}
        order = message.get('order') if isinstance(message.get('order'), dict) else {}
        event = dict(callback_id=uuid.uuid4().hex, generation=generation,
                     at=mh.iso(self._now()), mono=self._monotonic(),
                     broker_trade_id=identity(order.get('id') or message.get('trade_id')),
                     seqno=identity(order.get('seqno') or message.get('seqno')),
                     ordno=identity(order.get('ordno') or message.get('ordno')))
        try:
            self._order_events.put_nowait(event)
        except Full:
            self._order_event_overflow.set()
        self._wake.set()

    def drain_order_events(self):
        if self._order_event_overflow.is_set():
            self._order_event_overflow.clear()
            self.latency.record('broker_callback_overflow', generation=self._generation)
            # The same worker will repair from the broker, never replay orders.
            self._report_repair_needed = True
        while True:
            try:
                event = self._order_events.get_nowait()
            except Empty:
                break
            if event['generation'] != self._generation:
                self._stale_order_events += 1
                self._order_events.task_done()
                continue
            fields = {key: value for key, value in event.items() if key not in {'at', 'mono'}}
            self._last_order_event_at = event['at']
            with db.read_session(self.db_path) as conn:
                matches = conn.execute('''SELECT id FROM managed_orders WHERE code=? AND entry_trade_id=?
                    UNION SELECT id FROM managed_orders WHERE code=? AND exit_trade_id=?
                    UNION SELECT o.id FROM broker_order_identities b JOIN managed_orders o ON o.id=b.order_id
                          WHERE b.seqno=? AND o.code=?
                    UNION SELECT o.id FROM broker_order_identities b JOIN managed_orders o ON o.id=b.order_id
                          WHERE b.ordno=? AND o.code=?''',
                    (self.code, event['broker_trade_id'], self.code, event['broker_trade_id'],
                     event['seqno'], self.code, event['ordno'], self.code)).fetchall()
                verified_ids = conn.execute('SELECT entry_trade_id,exit_trade_id FROM managed_orders WHERE id=?',
                                             (matches[0][0],)).fetchone() if len(matches) == 1 else None
            row_id = matches[0][0] if len(matches) == 1 else None
            fields['reported_trade_id'] = event['broker_trade_id']
            if verified_ids is None or event['broker_trade_id'] not in tuple(verified_ids):
                fields['broker_trade_id'] = None  # never label an unverified deal ID as an SDK order ID
            if row_id is None:
                self._report_repair_needed = self._reconcile_required = True
                self._broker_ready = False
            with trace_scope(**order_link(self.db_path, row_id), order_id=row_id):
                self.latency.record('broker_callback_received', at=event['at'], mono=event['mono'], **fields)
                self.latency.record('broker_callback_consumed', started=event['mono'],
                                    reason='matched' if row_id else 'unmatched', **fields)
            self._order_events.task_done()

    def closed_price(self, row):
        code = self.bar_codes.get(row['contract_code'], row['contract_code'])
        ready, _ = mh.monitor_ready(self.db_path, code, self._now(), self.health_settings,
                                   mode='simulation' if self.simulation else 'production')
        if not ready:
            return None
        cutoff = pd.Timestamp(self._now()).floor('min') - pd.Timedelta(minutes=1)
        with db.read_session(self.db_path) as conn:
            last = conn.execute('SELECT minute_start, close FROM minute_bars WHERE code=? AND minute_start<=? '
                                'ORDER BY minute_start DESC LIMIT 1', (code, mh.iso(cutoff))).fetchone()
        if last is None:
            return None
        minute = pd.Timestamp(last['minute_start'])
        # Share the monitor's freshness budget. A separate 60s cutoff falsely
        # rejects the previous complete bar during the configured close delay.
        if (pd.Timestamp(self._now()) - minute - pd.Timedelta(minutes=1)).total_seconds() > self.health_settings.bar_lag_seconds:
            return None
        # A position cannot react to a candle completed before it was entered.
        if row.get('created_at') and minute + pd.Timedelta(minutes=1) <= pd.Timestamp(row['created_at']):
            return None
        return float(last['close'])

    def _fresh_risk_quote(self, row):
        if self._manual_order_market_error(row['contract_code']):
            return None
        return super()._fresh_risk_quote(row)

    def _monitor_risk_quote(self, row):
        return self._fresh_risk_quote(row)

    def _apply_breakeven(self, row, price):
        return self._apply_tick_profit_lock(row)

    def _profit_lock_quote(self, row, price):
        if self._profit_lock_backlog.get(row['id']):
            return None
        return self._fresh_risk_quote(row)

    def _apply_tick_profit_lock(self, row):
        from tick_protection import apply_contract
        limit = PROFIT_LOCK_TICK_BATCH // 2 if row.get('curve_id') else PROFIT_LOCK_TICK_BATCH
        return apply_contract(self, row, limit)

    def _risk_settings_saved(self, conn, row_id, now):
        super()._risk_settings_saved(conn, row_id, now)
        conn.execute('INSERT OR REPLACE INTO managed_tick_risk_rules VALUES (?,?)', (row_id, now))
        conn.execute('DELETE FROM managed_tick_exit_hits WHERE order_id=?', (row_id,))
        conn.execute('DELETE FROM managed_curve_exit_ticks WHERE order_id=?', (row_id,))

    def _curve_source(self, code, timeframe, *, closed=False):
        """Share complete source geometry until the monitor's minute revision changes.

        A correction or deletion also changes the revision. Never trim history:
        chart anchors use indices in the full source-period bar sequence.
        """
        if not hasattr(self, '_curve_geometry'):
            self._curve_geometry = {}
        with db.read_session(self.db_path) as conn:
            conn.execute('BEGIN')
            version = conn.execute('SELECT revision FROM market_data_versions WHERE code=?', (code,)).fetchone()
            revision = version[0] if version else 0
            geometry = self._curve_geometry.get(code)
            if geometry is None or geometry['revision'] != revision:
                geometry = dict(revision=revision, minutes=db.load_minute_bars(conn, code), sources={},
                                closed_at=None, closed_sources={})
                self._curve_geometry[code] = geometry
        minutes, sources = geometry['minutes'], geometry['sources']
        if closed:
            cutoff = pd.Timestamp(self._now()).floor('min') - pd.Timedelta(minutes=1)
            if geometry['closed_at'] != cutoff:
                geometry['closed_at'] = cutoff
                geometry['closed_minutes'] = minutes[minutes['minute_start'] <= cutoff].reset_index(drop=True)
                geometry['closed_sources'] = {}
            minutes, sources = geometry['closed_minutes'], geometry['closed_sources']
        if timeframe not in sources:
            sources[timeframe] = tl.source_bars(minutes, timeframe)
        return minutes, sources[timeframe]

    def _curve_value(self, row):
        with db.read_session(self.db_path) as conn:
            curve = conn.execute("SELECT anchors,timeframe,kind FROM trendlines WHERE id=? AND code=? "
                                 "AND kind IN ('line','curve') AND enabled=1", (row['curve_id'], row['code'])).fetchone()
        if curve is None:
            return None
        from tick_protection import curve_values
        quote = self._quotes.get(self.code)
        return curve_values(self, curve, [quote['at'] if quote else self._now()])[0]

    def _exit_signal(self, row, price):
        if self._fresh_risk_quote(row) is None:
            return None
        with db.read_session(self.db_path) as conn:
            hit = conn.execute('SELECT reason FROM managed_tick_exit_hits WHERE order_id=?', (row['id'],)).fetchone()
            lock = conn.execute('SELECT hit_at FROM managed_profit_lock_ticks WHERE order_id=?', (row['id'],)).fetchone()
        if hit:
            if hit['reason'] != 'curve' or self._manual_order_market_error(self.code) is None:
                return hit['reason']
        if row.get('profit_lock_enabled') and lock and lock['hit_at']:
            return 'stop'
        # Each source keeps its own bounded tape cursor; neither inserts the
        # latest quote ahead of its unconsumed ticks.
        if row.get('curve_id'):
            from tick_protection import curve_signal
            return curve_signal(self, row, PROFIT_LOCK_TICK_BATCH // 2)
        return None

    def _manual_order_market_error(self, contract_code):
        """Validate the live quote path independently of historical bar readiness."""
        if super()._fresh_risk_quote({'contract_code': contract_code}) is None:
            return (f'月份合約 {contract_code} 的即時報價缺少或已過期（行情／接收時間須在 '
                    f'{self.health_settings.tick_stale_seconds:g} 秒內）')
        code = self.bar_codes.get(contract_code, contract_code)
        mode = 'simulation' if self.simulation else 'production'
        monitor = mh.read_health(mh.health_path(self.db_path, 'monitor', code))
        try:
            now = pd.Timestamp(self._now())
            budget = self.health_settings.tick_stale_seconds
            def recent(stamp):
                return -5 <= (now - pd.Timestamp(stamp)).total_seconds() <= budget
            if (monitor['db_path'] != str(Path(self.db_path).resolve()) or monitor['code'] != code
                    or monitor['mode'] != mode or monitor['state'] not in {'healthy', 'degraded'}
                    or monitor.get('error') or monitor.get('audit_error')
                    or not recent(monitor['heartbeat_at'])
                    or not recent(monitor['cycle_completed_at'])
                    or (monitor.get('operation') and not -5 <= (
                        now - pd.Timestamp(monitor['operation_started'])).total_seconds()
                        <= self.health_settings.operation_timeout_seconds)):
                return f'月份合約 {code} 的 monitor 即時資料同步尚未就緒'
            fetcher_db = Path(monitor['fetcher_db']).resolve()
            tick = mh.read_health(fetcher_db.parent / '.health' / fetcher_db.name / 'tick-fetcher.json')
            if (tick['db_path'] != str(fetcher_db) or tick['mode'] != mode or code not in tick['codes']
                    or tick.get('error') or tick.get('audit_error')
                    or tick.get('recovery', {}).get('pending') or not recent(tick['heartbeat_at'])
                    or self._quote_sources.get(contract_code) != (tick['instance'], tick['generation'])):
                return f'月份合約 {code} 的 tick 來源狀態或世代不符'
            if tick['state'] == 'stale':
                quiet = tick.get('quiet_codes') or []
                detail = f'，長時間未更新的商品有 {", ".join(quiet)}' if quiet else ''
                return f'共用 tick 行情過舊{detail}，暫停 {code} 送單'
            if tick['state'] != 'running':
                return f'月份合約 {code} 的 tick 來源尚未就緒'
        except (KeyError, TypeError, ValueError):
            return f'月份合約 {code} 的即時行情健康資料缺少或無效'
        return None

    def _validate_order_market(self, contract_code):
        self.load_quotes()
        error = self._manual_order_market_error(contract_code)
        if error:
            raise ValueError(error)

    def place_order(self, request):
        with db.session(self.db_path) as conn:
            if conn.execute("SELECT 1 FROM sqlite_master WHERE name='trade_commands'").fetchone():
                unknown = pending_command(conn, self.code, 'simulation' if self.simulation else 'production')
                if unknown:
                    raise ValueError('先前交易指令結果待核對，暫停新增委託')
        self.ensure_connected()
        self.load_quotes()
        contract = self._find_contract(request['contract_code'])
        self._subscribe(contract)
        self._validate_order_market(str(contract.code))
        return super().place_order(request)

    def _contract_roots(self):
        # Runtime contracts may contain several product families. The chart
        # remains the signal source; it does not select the execution product.
        roots = {code[:3] for code in self.position_sync_codes or ()}
        return (self.code[:3], *sorted(roots - {self.code[:3]}))

    def _validate_entry_contract(self, contract):
        code = str(contract.code)
        if not any(self._quote_aliases.get(item['code'], item['code']) == code
                   for item in self.entry_contracts()):
            raise ValueError('請選擇已配置且未到期的期貨月份合約')

    def contracts(self):
        return list(self.contract_cache)

    def entry_contracts(self):
        """Selectable entries only; keep the broker catalog for reconciliation."""
        now = pd.Timestamp(self._now())
        if now.tzinfo is not None:
            now = now.tz_convert('Asia/Taipei').tz_localize(None)
        allowed = None if self.position_sync_codes is None else {
            self._quote_aliases.get(code, code) for code in self.position_sync_codes
            if not code.endswith(('R1', 'R2'))}
        result = []
        for item in self.contract_cache:
            canonical = self._quote_aliases.get(item['code'], item['code'])
            if allowed is not None and canonical not in allowed:
                continue
            if item.get('delivery_date'):
                try:
                    day = pd.Timestamp(item['delivery_date']).normalize()
                    # Check the execution product, independently of the chart.
                    # TMF/MXF end at 13:30 on the broker-supplied delivery date.
                    cutoff = day + (pd.Timedelta(hours=13, minutes=30) if canonical[:3] in {'TMF', 'MXF'}
                                    else pd.Timedelta(days=1))
                    if pd.isna(cutoff) or now >= cutoff:
                        continue
                except (TypeError, ValueError):
                    continue
            result.append(dict(item))
        return result

    def _read_broker_lots(self, positions, actual, kwargs):
        result = {}
        account = self._api.futopt_account
        key = er.account_key(account)
        for (code, action), quantity in sorted(actual.items()):
            details = []
            for item in positions:
                raw = str(_value(item, 'code'))
                if (self._quote_aliases.get(raw, raw), _enum_text(_value(item, 'direction'))) != (code, action):
                    continue
                detail_id = _value(item, 'id')
                if detail_id is None:
                    raise ReconciliationPending('券商未提供部位明細 ID，等待重新核對')
                details.extend(self._api.list_position_detail(account, detail_id=detail_id, **kwargs))
            result[code, action] = ep.plan_lots(details, code, action, quantity, key,
                                               self._quote_aliases, allow_partial=True)
        return result

    def _prepare_broker_lots(self, rows, positions, actual, kwargs):
        if (getattr(self, '_broker_authority_snapshot_token', None) == self._last_position_sync_at
                and getattr(self, '_broker_lots_snapshot', None) is not None):
            return self._broker_lots_mismatch(rows)
        self._broker_lots_snapshot = self._broker_entry_lots = None
        if not callable(getattr(self._api, 'list_position_detail', None)):
            return False
        supported = {str(self._find_contract(item['code']).code) for item in self.contracts()}
        if any(code not in supported for code, _ in actual):
            return False
        self._broker_lots_snapshot = self._read_broker_lots(positions, actual, kwargs)
        self._broker_entry_lots = {(code, action, lot['entry_date'], lot['ordno']): lot
            for (code, action), lots in self._broker_lots_snapshot.items() for lot in lots}
        return self._broker_lots_mismatch(rows)

    def _broker_lots_mismatch(self, rows):
        lots = getattr(self, '_broker_entry_lots', None)
        if lots is None:
            return False
        with db.read_session(self.db_path) as conn:
            identities = {row['order_id']: dict(row) for row in conn.execute('SELECT * FROM broker_order_identities')}
        remaining = dict(lots)
        account = er.account_key(self._api.futopt_account)
        for row in rows:
            quantity = int(row['filled_quantity']) - int(row['exit_filled_quantity'])
            if quantity <= 0:
                continue
            identity = identities.get(row['id'])
            if not identity or not identity.get('ordno'):
                return True
            if identity['account_key'] != account or identity['broker_trade_id'] != row['entry_trade_id']:
                return True
            key = row['contract_code'], row['action'], identity['entry_date'], identity['ordno']
            lot = remaining.pop(key, None)
            if lot is None or lot['quantity'] != quantity:
                return True
        return bool(remaining)

    def _confirm_broker_lots(self, positions, actual, kwargs):
        previous = getattr(self, '_broker_lots_snapshot', None)
        if previous is not None and self._read_broker_lots(positions, actual, kwargs) != previous:
            raise ReconciliationPending('核對期間券商進場批次已變動，等待重新核對')

    def _reconcile_external_positions(self, rows, positions, actual, kwargs):
        """Import additional broker lots only after verifying both snapshots.

        Existing orders retain their risk settings. New lots wait for a risk save.
        A missing lot identity never permits allocation by aggregate quantity.
        """
        if not callable(getattr(self._api, 'list_position_detail', None)):
            return
        expected = position_totals(rows)
        if any(quantity > actual.get(pair, 0) for pair, quantity in expected.items()):
            return
        if any(row['entry_status'] in {'unknown','submitting'} or row.get('exit_trade_id')
               or row.get('exit_status') for row in rows):
            return
        account = self._api.futopt_account
        key = er.account_key(account)
        with db.read_session(self.db_path) as conn:
            if pending_command(conn, self.code, 'simulation' if self.simulation else 'production'):
                return
            identities = {row['order_id']: dict(row) for row in conn.execute('SELECT * FROM broker_order_identities')}
        contracts = {str(self._find_contract(item['code']).code): self._find_contract(item['code'])
                     for item in self.contracts()}
        if self.position_sync_codes is not None:
            allowed = {str(self._find_contract(code).code) for code in self.position_sync_codes
                       if not code.endswith(('R1', 'R2'))}
            contracts = {code: contract for code, contract in contracts.items() if code in allowed}
        if any(code not in contracts for code, _ in actual):
            return

        lots = getattr(self, '_broker_lots_snapshot', None)
        if lots is None:
            lots = self._read_broker_lots(positions, actual, kwargs)
        remaining = {(code, action, lot['entry_date'], lot['ordno']): lot
                     for (code, action), values in lots.items() for lot in values}
        for row in rows:
            if int(row['filled_quantity']) == int(row['exit_filled_quantity']):
                continue
            identity = identities.get(row['id'])
            if not identity or identity['account_key'] != key or identity['broker_trade_id'] != row['entry_trade_id']:
                return
            lot_key = row['contract_code'], row['action'], identity['entry_date'], identity['ordno']
            lot = remaining.pop(lot_key, None)
            if lot is None or lot['quantity'] != int(row['filled_quantity']) - int(row['exit_filled_quantity']):
                return
        if not remaining:
            return
        if any(record['entry_quantity'] != record['quantity'] for lot in remaining.values() for record in lot['details']):
            return  # pre-adoption closed fills need a complete historical ledger
        if getattr(self, '_broker_authority_snapshot_token', None) != self._last_position_sync_at:
            fresh = self._api.list_positions(account, **kwargs)
            if ep.position_totals(fresh, self._quote_aliases) != actual or self._read_broker_lots(fresh, actual, kwargs) != lots:
                raise ReconciliationPending('自動同步期間券商部位或進場明細已變動，等待重新核對')
        try:
            atr, _ = self._risk_context(self.code)
        except RuntimeError:
            atr = 0.0
        stamp = mh.iso(self._now())
        adopted = []
        with db.session(self.db_path) as conn:
            conn.execute('BEGIN IMMEDIATE')
            current = [dict(row) for row in conn.execute(
                'SELECT * FROM managed_orders WHERE code=? AND simulation=? AND active=1 ORDER BY id',
                (self.code, int(self.simulation)))]
            if sorted(rows, key=lambda row: row['id']) != current:
                raise ReconciliationPending('自動同步期間本機部位已變動，等待重新核對')
            for (code, action, _, _), lot in remaining.items():
                adopted.append(self._save_external_lot(conn, contracts[code], action, lot, key, stamp, atr, automatic=True))
            conn.commit()
        for code, _, _, _ in remaining:
            self._subscribe(contracts[code])
        self.event('external_positions_synchronized', order_ids=adopted, risk_enabled=True)

    def _save_external_lot(self, conn, contract, action, lot, key, stamp, atr, *, automatic=False):
        code = str(contract.code)
        tick = float(_value(contract, 'tick', 1) or 1)
        if not math.isfinite(tick) or tick <= 0:
            raise ValueError('合約最小跳動單位無效')
        if conn.execute('SELECT 1 FROM external_position_adoptions WHERE evidence_key=?', (lot['evidence_key'],)).fetchone():
            if automatic:
                raise ReconciliationPending('券商仍回報已接管的歷史進場批次，與本機結案紀錄衝突；等待部位及明細重新核對，不重複接管或重啟舊單')
            raise ValueError('此券商進場批次已接管，不能重複接管')
        # Also exclude a previously managed and closed order of this identity.
        if conn.execute('SELECT 1 FROM broker_order_identities WHERE account_key=? AND entry_date=? AND ordno=?',
                        (key, lot['entry_date'], lot['ordno'])).fetchone():
            if automatic:
                raise ReconciliationPending('券商仍回報本機歷史委託的進場批次，與本機剩餘部位不符；等待部位及明細重新核對，不重複接管或重啟舊單')
            raise ValueError('此券商委託已存在本機歷史，請核對')
        row_id = str(uuid.uuid4())
        external_id = 'external-position:' + lot['evidence_key']
        atr_defaults = self.atr_settings()
        stop, target = (stop_target_prices(action, lot['price'], atr, atr_defaults['stop_atr_multiplier'],
            atr_defaults['target_atr_multiplier']) if atr > 0 else (None, None))
        stop = align_tick(stop, tick) if stop is not None else None
        target = align_tick(target, tick) if target is not None else None
        enabled = int(automatic)
        conn.execute('''INSERT INTO managed_orders
            (id,code,contract_code,action,quantity,filled_quantity,avg_fill_price,price,price_type,order_type,
             atr,auto_exit,breakeven_enabled,profit_lock_enabled,profit_lock_started_at,simulation,entry_trade_id,entry_status,broker_octype,
             order_origin,levels_customized,contract_tick,created_at,updated_at,stop_price,target_price,
             stop_atr_multiplier,target_atr_multiplier)
            VALUES (?,?,?,?,?,?,?,0,'EXTERNAL','EXTERNAL',?,?,?,?,?,?,?,'Filled','New','external_position',?,?,?,?,?,?,?,?)''',
            (row_id,self.code,code,action,lot['quantity'],lot['quantity'],lot['price'],atr,enabled,enabled,enabled,
             stamp if enabled else None,int(self.simulation),external_id,int(not automatic),tick,stamp,stamp,stop,target,
             atr_defaults['stop_atr_multiplier'],atr_defaults['target_atr_multiplier']))
        conn.execute('INSERT INTO broker_order_identities (order_id,broker_trade_id,account_key,seqno,entry_date,ordno,updated_at) VALUES (?,?,?,?,?,?,?)',
            (row_id,external_id,key,'',lot['entry_date'],lot['ordno'],stamp))
        # Accounting provides a trading date only; do not invent entry time or SDK IDs.
        conn.executemany('INSERT INTO pnl_fills VALUES (?,?,?,?,?,?,?,?)',
            [(row_id,'entry',f'position:{index}',external_id,record['date'],record['date'],record['quantity'],record['price'])
             for index, record in enumerate(lot['details'])])
        conn.execute('INSERT INTO pnl_order_metadata (order_id,multiplier,currency,updated_at) VALUES (?,?,?,?)',
            (row_id,_value(contract,'multiplier'),'TWD',stamp))
        conn.execute('INSERT INTO external_position_adoptions VALUES (?,?,?,?)',
            (lot['evidence_key'],row_id,json.dumps(dict(account_key=key,contract_code=code,action=action,lot=lot,
                risk_defaults=dict(atr=atr,timeframe='1h',basis='adoption',observed_at=stamp)),ensure_ascii=False),stamp))
        if automatic:
            conn.execute('INSERT INTO position_sync_events VALUES (?,?,?,?)',
                (str(uuid.uuid4()), row_id, json.dumps(dict(kind='automatic_adoption', lot=lot,
                    account_key=key, risk_enabled=bool(enabled)), ensure_ascii=False), stamp))
        return row_id

    def adopt_external_position(self, *, contract_code, action, quantity, simulation, confirmed=False):
        """The command worker adopts verified full lots, without sending orders."""
        if simulation is not self.simulation or confirmed is not True:
            raise ValueError('請確認接管環境與部位')
        if self.window() is None or self._api is None or self._recovery.pending:
            raise ValueError('交易 session 尚未就緒，無法接管')
        with db.read_session(self.db_path) as conn:
            if pending_command(conn, self.code, 'simulation' if self.simulation else 'production'):
                raise ValueError('先前交易指令結果待核對，暫停接管')
        self._validate_connected_mode()
        contract = self._find_contract(contract_code)
        code = str(contract.code)
        if not any(str(self._find_contract(item['code']).code) == code for item in self.contracts()):
            raise ValueError('請選擇有效的月份合約')
        self._subscribe(contract)
        trades = self._sync_managed_orders(force=True)
        if not self._sync_ok:
            raise ValueError('券商委託同步失敗，無法接管')
        rows = self._active_orders()
        known_ids = {str(row[key]) for row in rows for key in ('entry_trade_id', 'exit_trade_id') if row.get(key)}
        if any(str(_value(trade.order, 'id', '')) not in known_ids
                and _enum_text(_value(trade.status, 'status')) not in {'Filled', 'Cancelled', 'Failed', 'Rejected'}
                for trade in trades.values()):
            raise ValueError('券商仍有未管理的未結束委託，請先核對')
        if any(row['entry_status'] not in {'Filled', 'Cancelled', 'Failed', 'Rejected'}
               or row.get('exit_trade_id') or row.get('exit_status') for row in rows):
            raise ValueError('既有委託或出場狀態待核對，無法接管')
        expected = position_totals(rows)
        if expected.get((code, action), 0):
            raise ValueError('同商品同方向已有本機持倉，請先核對逐單分配')
        kwargs = {'timeout': self.health_settings.api_timeout_ms} if self.api_factory is None else {}
        account = self._api.futopt_account
        key = er.account_key(account)
        positions = self._api.list_positions(account, **kwargs)
        actual = ep.position_totals(positions, self._quote_aliases)
        if actual != {**expected, (code, action): quantity}:
            raise ValueError('券商整戶部位與接管後口數不符，請重新核對')
        details = []
        for item in positions:
            raw_code = str(_value(item, 'code'))
            if (self._quote_aliases.get(raw_code, raw_code), _enum_text(_value(item, 'direction'))) == (code, action):
                detail_id = _value(item, 'id')
                if detail_id is None:
                    raise ValueError('券商未提供部位明細 ID')
                details.extend(self._api.list_position_detail(account, detail_id=detail_id, **kwargs))
        lots = ep.plan_lots(details, code, action, quantity, key, self._quote_aliases)
        fresh_positions = self._api.list_positions(account, **kwargs)
        fresh = ep.position_totals(fresh_positions, self._quote_aliases)
        if fresh != actual:
            raise ValueError('核對期間券商部位已改變，請重新核對')
        # Re-read lots as well: close-and-reopen can preserve aggregate quantity.
        confirmed_details = []
        for item in fresh_positions:
            raw_code = str(_value(item, 'code'))
            if (self._quote_aliases.get(raw_code, raw_code), _enum_text(_value(item, 'direction'))) == (code, action):
                confirmed_details.extend(self._api.list_position_detail(account, detail_id=_value(item, 'id'), **kwargs))
        if ep.plan_lots(confirmed_details, code, action, quantity, key, self._quote_aliases) != lots:
            raise ValueError('核對期間券商進場明細已改變，請重新核對')
        stamp = mh.iso(self._now())
        tick = float(_value(contract, 'tick', 1) or 1)
        if not math.isfinite(tick) or tick <= 0:
            raise ValueError('合約最小跳動單位無效')
        # External accounting has no intraday entry timestamp. Capture the
        # current shared-DB 1h ATR at adoption, never pretend it is entry-time ATR.
        try:
            atr, _ = self._risk_context(self.code)
        except RuntimeError:
            atr = 0.0  # adoption remains possible while default risk is unavailable
        adopted = []
        with db.session(self.db_path) as conn:
            conn.execute('BEGIN IMMEDIATE')
            current = [dict(row) for row in conn.execute(
                'SELECT * FROM managed_orders WHERE code=? AND simulation=? AND active=1 ORDER BY id',
                (self.code, int(self.simulation)))]
            if sorted(rows, key=lambda row: row['id']) != current:
                raise ValueError('接管期間本機部位已變動')
            for lot in lots:
                adopted.append(self._save_external_lot(conn, contract, action, lot, key, stamp, atr))
            conn.commit()
        self._broker_ready = False
        self._reconcile_required = True
        self._reconcile_broker(trades)
        self.event('external_position_adopted', order_ids=adopted, contract_code=code, action=action, quantity=quantity,
                   risk_enabled=False)
        return dict(order_ids=adopted, risk_enabled=False)

    def cancel_entry(self, row_id):
        if not self._broker_ready or self._recovery.pending:
            raise CancelNotSubmitted('委託與部位核對尚未完成，未送出撤單')
        return super().cancel_entry(row_id)

    def _try_auto_exit(self, row, reason):
        from broker_sync import pending_close
        if pending_close(self, row):
            self._record_exit_block(row, reason, 'app_cover_pending')
            return  # a verified App cover already reserves these contracts
        if self.window() is None or self._recovery.pending or self._fresh_risk_quote(row) is None:
            return
        if reason == 'curve' and self._manual_order_market_error(self.code):
            return
        self._exit_signal_quote_code = self.code if reason == 'curve' else None
        try:
            return super()._try_auto_exit(row, reason)
        finally:
            self._exit_signal_quote_code = None

    def _protection_version(self, conn):
        # New bars must go through the existing curve/indicator path first.
        return (pd.Timestamp(self._now()).floor('min'), tuple(map(tuple, conn.execute(
            'SELECT code,revision FROM market_data_versions ORDER BY code'))))

    def _defer_fast_exit(self, row):
        # Previously blocked exits retry only at the usual cycle frequency.
        if row.get('exit_trade_id') or row.get('exit_status') or row.get('triggered_at'):
            return True
        with db.read_session(self.db_path) as conn:
            return conn.execute('SELECT 1 FROM managed_tick_exit_hits WHERE order_id=?',
                                (row['id'],)).fetchone() is not None

    def protect_new_ticks(self):
        """Run only between full cycles, under the same lock and broker owner."""
        with self._lock:
            if (self._api is None or self._session_down.is_set() or self._recovery.pending
                    or self._wake.is_set() or not self._broker_ready or not self._sync_ok
                    or self._reconcile_required or not self._order_events.empty()):
                return
            mode = 'simulation' if self.simulation else 'production'
            with db.read_session(self.db_path) as conn:
                if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='market_risk_tick_heads'").fetchone():
                    return
                token = (self._generation, tuple(map(tuple, conn.execute('''
                    SELECT code,seq FROM market_risk_tick_heads WHERE mode=? ORDER BY code''', (mode,)))))
                if token == self._last_fast_token:
                    return
                if (self._protection_revision != self._protection_version(conn) or conn.execute(
                        "SELECT 1 FROM trade_commands WHERE code=? AND mode=? AND state='accepted' LIMIT 1",
                        (self.code, mode)).fetchone()):
                    self._wake.set()
                    return
            if not self.session_window or self.window() != self.session_window:
                self._wake.set()
                return
            self.load_quotes()
            active = self._active_orders()
            if self._wake.is_set() or self._session_down.is_set():
                return
            self._protect_orders(active, ticks_only=True)
            self._last_fast_token = token

    def process_market_update(self, *, before_protection=None):
        with self._lock:
            self.drain_order_events()
            self.load_quotes()
            self._maintain_connection()
            if self._api is not None and not self._recovery.pending and self.window() is not None:
                with db.read_session(self.db_path) as conn:
                    self._protection_revision = self._protection_version(conn)
                self._curve_cache.clear()
                self._curve_break_cache.clear()
                self._last_sync = float('-inf')  # consume callback cache once each cycle; RPC remains throttled
                self._monitor_once(before_protection=before_protection)  # exactly one reconciliation cycle
                return True
            return False

    def _save_pnl(self, conn, row, *, entry=None, exit_trade=None):
        # Historical fill recovery also sees reused cache IDs. Never replace an
        # old App order's fills with a different day's execution evidence.
        if entry is not None and row.get('order_origin') == 'external_order':
            from broker_sync import describe
            saved = conn.execute('SELECT identity_key FROM broker_external_orders WHERE order_id=?',
                                 (row['id'],)).fetchone()
            try:
                matches = saved is not None and saved['identity_key'] == describe(self, entry)['key']
            except (ReconciliationPending, ValueError, TypeError, OverflowError):
                matches = False
            if not matches:
                entry = None
        return super()._save_pnl(conn, row, entry=entry, exit_trade=exit_trade)

    def _public_order(self, row):
        result = super()._public_order(row)
        if row.get('order_origin')=='external_order':
            with db.read_session(self.db_path) as conn:
                imported=conn.execute('SELECT document FROM broker_external_orders WHERE order_id=?',
                    (row['id'],)).fetchone()
            if imported:
                result['broker_order_filled_quantity']=json.loads(imported['document'])['filled_quantity']
        ready = self._fresh_risk_quote(row) is not None
        enabled = bool(ready and self._broker_ready and not self._recovery.pending and row.get('active')
                       and row.get('auto_exit') and self.auto_exit_enabled() and self.window() is not None)
        protection = result['protection']
        protection.update(tick_fresh=ready, closed_1m_ready=self.closed_price(row) is not None,
                          fixed_stop=enabled and row.get('stop_price') is not None,
                          fixed_target=enabled and not row.get('curve_id') and row.get('target_price') is not None,
                          breakeven=enabled and bool(row.get('breakeven_enabled')),
                          profit_lock=enabled and bool(row.get('profit_lock_enabled')),
                          curve_exit=enabled and bool(row.get('curve_id')) and self._curve_tick_available(row),
                          exit_signal_mode='tick')
        return result

    def _curve_tick_available(self, row):
        if self._manual_order_market_error(self.code):
            return False
        with db.read_session(self.db_path) as conn:
            curve = conn.execute("SELECT anchors,timeframe,kind FROM trendlines WHERE id=? AND code=? "
                                 "AND enabled=1", (row['curve_id'], self.code)).fetchone()
        if curve is None:
            return False
        from tick_protection import curve_values
        return curve_values(self, curve, [self._quotes[self.code]['at']])[0] is not None

    def snapshot(self):
        orders = self.orders(current_only=True)
        # Rendering history can take time on a revision change. Refresh quotes
        # afterwards and build all status freshness fields from that same view.
        self.load_quotes()
        status = super().status(include_orders=False) if self._api is not None else dict(
            connected=False, session_present=False, simulation=self.simulation, error=self._connect_error,
            auto_entry_enabled=self.auto_entry_enabled(), auto_exit_enabled=self.auto_exit_enabled(),
            curve_entry=self.curve_entry.snapshot(), bars_ready=False, broker_ready=False)
        status.update(signal_mode='closed_1m', scheduled_open=self.window() is not None,
                      logout_unconfirmed=self.logout_unconfirmed, market_source='monitor_db',
                      profit_lock_signal_mode='tick', exit_signal_mode='tick')
        status['last_inspection_at'] = getattr(self,'_inspection_verified_at',None)
        status['accounting_queries'] = self.accounting_queries.snapshot()
        status['accounting_poll_seconds'] = dict(positions=self.health_settings.position_sync_seconds,
            margin=self.health_settings.margin_sync_seconds, realized=self.health_settings.realized_sync_seconds,
            retry=self.health_settings.accounting_retry_seconds)
        status['inspection_error'] = getattr(self,'_inspection_error',None)
        status['health_write_error'] = self._health_write_error
        status['audit_error'] = self._audit_error
        status['latency_health'] = {**self.latency.health(), 'callback_queue': self._order_events.qsize(),
                                   'stale_callbacks': self._stale_order_events}
        status.setdefault('mode', '模擬環境' if self.simulation else '正式環境')
        status.update(self.breakeven_settings())
        status.update(self.profit_lock_settings())
        status.update(core_supertrends=self.positions.preview(),core_entry_atr=self.positions.core_entry_atr(),core_position=self.positions.policy().public(),
                      core_config_error=self.positions.config_error,position_error=self.positions.error)
        contract_bars = {code: self.closed_price({'contract_code': code}) is not None for code in self._wanted}
        manual_errors = {code: self._manual_order_market_error(code) for code in self._wanted}
        market_quotes = {code: dict(price=quote['price'], at=mh.iso(quote['at']),
            fresh=-5 <= (pd.Timestamp(self._now()) - quote['at']).total_seconds() <= self.health_settings.tick_stale_seconds)
            for code, quote in self._quotes.items()}
        for alias, canonical in self._quote_aliases.items():
            if canonical in market_quotes:
                market_quotes[alias] = market_quotes[canonical]
            if canonical in contract_bars:
                contract_bars[alias] = contract_bars[canonical]
            if canonical in manual_errors:
                manual_errors[alias] = manual_errors[canonical]
        status['market_quotes'] = market_quotes
        status['contract_bars_ready'] = contract_bars
        status['manual_order_ready'] = {code: error is None and bool(status.get('connected'))
            and status.get('broker_ready', False) and self.window() is not None and not self._recovery.pending
            for code, error in manual_errors.items()}
        with db.read_session(self.db_path) as conn:
            unknown_command = pending_command(conn,self.code,'simulation' if self.simulation else 'production')
            pending_atr = {r[0] for r in conn.execute('SELECT p.order_id FROM managed_pending_atr p '
                'JOIN managed_orders o ON o.id=p.order_id WHERE o.code=? AND o.simulation=?',
                (self.code, int(self.simulation)))}
        if unknown_command:
            status['manual_order_ready'] = {code:False for code in manual_errors}
            manual_errors = {code:'先前交易指令結果待核對，請至委託與結案管理處理' for code in manual_errors}
        status['manual_order_errors'] = manual_errors
        status['curve_entry_ready'] = {code: ready and self._manual_order_market_error(self.code) is None
            for code, ready in status['manual_order_ready'].items()}
        if 'protection' in status:
            status['protection']['curve_entry'] = (any(status['curve_entry_ready'].values())
                                                  and self.auto_entry_enabled())
        status['entry_contracts'] = self.entry_contracts()
        active = [order for order in orders if order.get('active')]
        if 'protection' in status:
            for key, field in (('fixed_exit', 'fixed_stop'), ('breakeven', 'breakeven'), ('curve_exit', 'curve_exit')):
                status['protection'][key] = bool(active) and all(order['protection'][field] for order in active)
            curves = [order for order in active if order.get('curve_id')]
            if curves:
                status['protection']['curve_exit'] = all(order['protection']['curve_exit'] for order in curves)
        status['orders'] = orders
        status['pending_external_risk'] = sum(bool(row['active'] and row.get('order_origin') == 'external_position'
                                                   and not row['auto_exit']) for row in orders)
        status['broker_external_orders'] = list(getattr(self, '_external_working_orders', []))
        status['pending_default_atr'] = sum(bool(row['active'] and row.get('position_role') != 'core'
            and row['auto_exit'] and (row.get('pending_swing_atr') or row['id'] in pending_atr or (not row['atr']
                and row.get('order_origin') in {'external_order','external_position'}))) for row in orders)
        status['pending_default_atr'] += sum(bool(row['active'] and row.get('position_role') == 'core' and row.get('core_risk_version') == 2
            and row.get('filled_quantity') and not row.get('core_atr_locked_at')) for row in orders)
        return dict(status=status, orders=orders, contracts=status['entry_contracts'], margin=self.margin_cache)
