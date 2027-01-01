"""Read-only broker accounting through the existing trade worker."""
from calendar import monthrange
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
import json

import db
from external_reconciliation import account_key, date_text, text
from pnl_calendar import value


SCHEMA = '''
CREATE TABLE IF NOT EXISTS pnl_broker_account (
    mode TEXT PRIMARY KEY, account_key TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS pnl_broker_days (
    mode TEXT NOT NULL, account_key TEXT NOT NULL, day TEXT NOT NULL,
    observed_at TEXT NOT NULL, document TEXT NOT NULL,
    PRIMARY KEY (mode, account_key, day));
CREATE TABLE IF NOT EXISTS pnl_broker_requests (
    mode TEXT NOT NULL, month TEXT NOT NULL, PRIMARY KEY (mode, month));
CREATE TABLE IF NOT EXISTS pnl_broker_months (
    mode TEXT NOT NULL, account_key TEXT NOT NULL, month TEXT NOT NULL,
    through_day TEXT NOT NULL, PRIMARY KEY (mode, account_key, month));
'''


def days_through(month, today):
    start = date.fromisoformat(month + '-01')
    if start >= today:
        return []
    last = start.replace(day=monthrange(start.year, start.month)[1])
    end = min(last, today - timedelta(days=1))
    return [(start + timedelta(days=i)).isoformat() for i in range((end - start).days + 1)]


def request_month(conn, mode, month):
    conn.execute('INSERT OR IGNORE INTO pnl_broker_requests VALUES (?,?)', (mode, month))


def _value(record, key):
    return record[key] if isinstance(record, dict) else getattr(record, key)


def _amount(record, key):
    result = Decimal(str(_value(record, key)))
    if not result.is_finite():
        raise ValueError('invalid realized amount')
    return result


def _totals(record):
    quantity, pnl, fee, tax = (_amount(record, field) for field in ('quantity', 'pnl', 'fee', 'tax'))
    if quantity <= 0 or quantity != int(quantity) or fee < 0 or tax < 0:
        raise ValueError('invalid realized quantity or costs')
    return int(quantity), pnl, fee, tax


def fetch_day(api, account, day, *, timeout=750, can_continue=lambda: True):
    """Validate broker details against the quantities and costs of the original groups.

    Detail IDs live in the SDK cache for the last list call. Keep the day together
    on the broker worker. Distinct equal-price fills within a group stay distinct.
    """
    groups = api.list_profit_loss(account, begin_date=day, end_date=day, timeout=timeout)
    if groups is None:
        raise ValueError('missing realized report')
    rows, group_ids, detail_owners = [], set(), {}
    for group in groups:
        if date_text(_value(group, 'date')) != day:
            continue
        code, group_id = str(_value(group, 'code')), _value(group, 'id')
        if not code or group_id is None or group_id in group_ids:
            raise ValueError('invalid realized report group')
        group_ids.add(group_id)
        if not can_continue():
            return None
        amounts = [0, Decimal(0), Decimal(0), Decimal(0)]
        for detail in api.list_profit_loss_detail(account, detail_id=group_id, timeout=timeout):
            quantity, gross, fee, tax = _totals(detail)
            direction = text(_value(detail, 'direction'))
            entry_day = date_text(_value(detail, 'entry_date'))
            entry_id, close_id = (str(value(detail, key, '')) for key in ('entry_seqno', 'dseq'))
            currency = text(_value(detail, 'currency')).upper()
            entry_price, exit_price = (_amount(detail, key) for key in ('entry_price', 'cover_price'))
            if (date_text(_value(detail, 'date')) != day or str(_value(detail, 'code')) != code
                    or direction not in {'Buy', 'Sell'} or entry_day > day
                    or not currency or entry_price < 0 or exit_price < 0):
                raise ValueError('invalid realized detail')
            identity = (code, entry_day, entry_id, close_id, direction, entry_price, exit_price)
            if (entry_id or close_id) and detail_owners.setdefault(identity, group_id) != group_id:
                raise ValueError('overlapping realized report groups')
            amounts = [x + y for x, y in zip(amounts, (quantity, gross, fee, tax))]
            rows.append(dict(date=day, filled_at=day, contract_code=code, action=direction,
                             order_id=close_id, entry_order_id=entry_id, entry_date=entry_day,
                             quantity=quantity, entry_price=str(entry_price), exit_price=str(exit_price),
                             currency='TWD' if currency == 'NTD' else currency,
                             gross_pnl=str(gross), fee=str(fee), tax=str(tax)))
        if tuple(amounts) != _totals(group):
            raise ValueError('incomplete realized report group')
    return rows


def report(conn, mode, month, today, contract_code):
    expected = days_through(month, today)
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='pnl_broker_months'").fetchone():
        return [], [], {}, expected, not expected
    days = conn.execute('''SELECT d.* FROM pnl_broker_days d JOIN pnl_broker_account a
        ON a.mode=d.mode AND a.account_key=d.account_key
        WHERE d.mode=? AND d.day BETWEEN ? AND ? ORDER BY d.day''',
        (mode, month + '-01', expected[-1] if expected else ''))
    as_of, contracts, rows = {}, set(), []
    for batch in days:
        as_of[batch['day']] = batch['observed_at']
        for row in json.loads(batch['document']):
            if row['currency'] != 'TWD':
                continue
            contracts.add(row['contract_code'])
            if contract_code is None or row['contract_code'] == contract_code:
                row['net_pnl'] = float(Decimal(row['gross_pnl']) - Decimal(row['fee']) - Decimal(row['tax']))
                rows.append(row)
    checked = not expected or bool(conn.execute('''SELECT 1 FROM pnl_broker_months m JOIN pnl_broker_account a
        ON a.mode=m.mode AND a.account_key=m.account_key WHERE m.mode=? AND m.month=? AND m.through_day=?''',
        (mode, month, expected[-1])).fetchone())
    return rows, sorted(contracts), as_of, expected, checked and len(as_of) == len(expected)


def _group_totals(rows):
    amounts = defaultdict(lambda: (0, Decimal(0), Decimal(0), Decimal(0)))
    for day, code, values in rows:
        amounts[day, code] = tuple(a + b for a, b in zip(amounts[day, code], values))
    return amounts


class BrokerPnlSync:
    def __init__(self):
        self.account_key = None
        self.generation = None
        self.next_query = float('-inf')
        self.retry_after = {}

    def step(self, service):
        api = service._api
        if service.simulation or api is None:
            return
        clock = service._monotonic()
        now = service._now()
        try:
            if self.generation != service._generation:
                key = account_key(api.futopt_account)
                if key != self.account_key:
                    with db.transaction(service.db_path) as conn:
                        conn.execute('INSERT OR REPLACE INTO pnl_broker_account VALUES (?,?)', ('production', key))
                    self.account_key = key
                    self.retry_after.clear()
                self.generation = service._generation
            if (not service._broker_ready or service._recovery.pending or clock < self.next_query
                    or service._wake.is_set() or service._session_down.is_set()
                    or not all(callable(getattr(api, name, None)) for name in ('list_profit_loss', 'list_profit_loss_detail'))):
                return
            if service._active_orders() or service.positions.attempts():
                self.next_query = clock + 5
                return
            self.next_query = clock + 5
            today = now.date()
            previous_month = today.replace(day=1) - timedelta(days=1)
            with db.read_session(service.db_path) as conn:
                requested = [r[0] for r in conn.execute('SELECT month FROM pnl_broker_requests WHERE mode=? ORDER BY month DESC', ('production',))]
                done = {r[0] for r in conn.execute('SELECT day FROM pnl_broker_days WHERE mode=? AND account_key=?',
                                                  ('production', self.account_key))}
                checked = dict(conn.execute('SELECT month,through_day FROM pnl_broker_months WHERE mode=? AND account_key=?',
                                            ('production', self.account_key)))
            for month in dict.fromkeys([*requested, today.isoformat()[:7], previous_month.isoformat()[:7]]):
                expected = days_through(month, today)
                missing = [day for day in expected if day not in done]
                complete = not expected or (not missing and checked.get(month) == expected[-1])
                if complete and month in requested:
                    with db.transaction(service.db_path) as conn:
                        conn.execute('DELETE FROM pnl_broker_requests WHERE mode=? AND month=?', ('production', month))
                day = next((day for day in missing if self.retry_after.get(day, float('-inf')) <= clock), None)
                if day is not None:
                    self._sync_day(service, api, now, day, clock)
                    return
                if not complete and not missing and self.retry_after.get(month, float('-inf')) <= clock:
                    self._check_month(service, api, month, expected, clock)
                    return
        except Exception as error:
            self.next_query = clock + 60
            service.event('pnl_sync_failed', error_type=type(error).__name__)

    @staticmethod
    def _can_continue(service):
        return (not service._wake.is_set() and not service._session_down.is_set()
                and service.window() == service.session_window
                and not (service.control and service.control.stop_requested))

    def _sync_day(self, service, api, now, day, clock):
        def can_continue():
            return self._can_continue(service)

        try:
            if not can_continue():
                return
            rows = fetch_day(api, api.futopt_account, day, can_continue=can_continue)
            if rows is None or not can_continue():
                return
            with db.transaction(service.db_path) as conn:
                conn.execute('INSERT OR REPLACE INTO pnl_broker_days VALUES (?,?,?,?,?)',
                             ('production', self.account_key, day, now.isoformat(), json.dumps(rows)))
            self.retry_after.pop(day, None)
        except Exception as error:
            self.retry_after[day] = clock + 60
            service.event('pnl_sync_failed', day=day, error_type=type(error).__name__)

    def _check_month(self, service, api, month, expected, clock):
        """Check the range as a whole before treating independently fetched days as final."""
        args = ('production', self.account_key, expected[0], expected[-1])
        try:
            if not self._can_continue(service):
                return
            remote = api.list_profit_loss(api.futopt_account, begin_date=expected[0], end_date=expected[-1], timeout=750)
            if not self._can_continue(service):
                return
            if remote is None:
                raise ValueError('missing realized report')
            coverage = set(expected)
            summaries = [(date_text(_value(row, 'date')), str(_value(row, 'code')), _totals(row)) for row in remote]
            broker = _group_totals(row for row in summaries if row[0] in coverage)
            with db.read_session(service.db_path) as conn:
                local = _group_totals((day, row['contract_code'], _totals(dict(row, pnl=row['gross_pnl'])))
                    for day, doc in conn.execute('''SELECT day,document FROM pnl_broker_days
                        WHERE mode=? AND account_key=? AND day BETWEEN ? AND ?''', args)
                    for row in json.loads(doc))
            if local != broker:
                service.event('pnl_sync_failed', month=month, error_type='MonthlyTotalsMismatch')
                # Retry these days in case the original day requests were incomplete.
                # Keep the month pending until an independent range query agrees.
                changed = {key[0] for key in local.keys() | broker.keys() if local.get(key) != broker.get(key)}
                with db.transaction(service.db_path) as conn:
                    conn.executemany('DELETE FROM pnl_broker_days WHERE mode=? AND account_key=? AND day=?',
                                     [(args[0], args[1], day) for day in changed])
                self.retry_after[month] = clock + 60
                for day in changed:
                    self.retry_after[day] = clock + 60
                return
            with db.transaction(service.db_path) as conn:
                conn.execute('INSERT OR REPLACE INTO pnl_broker_months VALUES (?,?,?,?)', (*args[:2], month, args[-1]))
            self.retry_after.pop(month, None)
        except Exception as error:
            self.retry_after[month] = clock + 60
            service.event('pnl_sync_failed', month=month, error_type=type(error).__name__)
