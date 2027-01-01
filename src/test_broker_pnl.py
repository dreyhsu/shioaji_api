"""Offline statement reconciliation without a broker login or a production DB."""
from collections import defaultdict
from datetime import datetime
from types import SimpleNamespace as NS

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

import broker_pnl
import db
from pnl_calendar import create_router


def detail(day, key, qty, gross, fee, tax, **changes):
    row = dict(date=day.replace('-', ''), entry_date=day, code='TMFL6', quantity=qty,
               pnl=gross, fee=fee, tax=tax, entry_seqno=f'open-{key}', dseq=f'close-{key}',
               direction='Buy', currency='NTD', entry_price=39000, cover_price=39100)
    return dict(row, **changes)


class AccountingBroker:
    def __init__(self, rows):
        self.futopt_account = NS(broker_id='test', account_id='primary')
        self.rows = defaultdict(list)
        for row in rows:
            self.rows[broker_pnl.date_text(row['date'])].append(row)
        self.calls = []
        self.ranges = []

    def list_profit_loss(self, account, *, begin_date, end_date, timeout):
        assert account is self.futopt_account and timeout <= 1000
        if begin_date == end_date:
            self.calls.append(end_date)
        else:
            self.ranges.append((begin_date, end_date))
        self.details = [row for day, rows in self.rows.items() if begin_date <= day <= end_date for row in rows]
        return [dict(row, id=index) for index, row in enumerate(self.details)]

    def list_profit_loss_detail(self, account, *, detail_id, timeout):
        assert account is self.futopt_account and timeout <= 1000
        return [self.details[detail_id]]


@pytest.fixture
def calendar(tmp_path):
    path = tmp_path / 'pnl.db'
    with db.session(path):
        pass
    app = FastAPI()
    now = datetime(2026, 12, 17, 15, 16)
    app.include_router(create_router(lambda: dict(db_path=path, mode='production', now=lambda: now)))
    clock = [0]
    service = NS(db_path=path, simulation=False, _broker_ready=True, _generation=1,
                 _recovery=NS(pending=False), _monotonic=lambda: clock[0], _now=lambda: now,
                 _wake=NS(is_set=lambda: False), _session_down=NS(is_set=lambda: False),
                 _active_orders=lambda: [], positions=NS(attempts=lambda: []), control=None,
                 session_window='day', window=lambda: 'day', event=lambda *args, **kwargs: None)
    return path, TestClient(app), service, clock


def test_statement_totals_from_broker_through_realized_calendar(calendar):
    path, client, service, clock = calendar
    # Replay groups using the supplied statement totals as oracles. The full
    # November execution list was unavailable, so the remainder is synthetic.
    service._api = AccountingBroker([
        detail('2026-11-11', 'legacy', 10, -30400, 300, 174),
        detail('2026-11-12', 'legacy2', 6, -15580, 180, 108),
        detail('2026-11-30', 'app', 1, 15170, 30, 16),
        detail('2026-11-30', 'remainder', 99, 41570, 2970, 1553),
        detail('2026-12-01', 'existing', 62, -12580, 2000, 1359),
        detail('2026-12-10', 'app', 1, 7410, 30, 16),
        detail('2026-12-16', 'cover', 2, 20940, 60, 28),
        detail('2026-12-16', 'month-roll', 1, 6420, 30, 14, code='TMFA7'),
        detail('2026-12-17', 'today', 5, -5070, 150, 78, code='TMFA7'),
        detail('2026-12-18', 'night', 1, -890, 30, 16, code='TMFA7'),
    ])
    with db.session(path) as conn:
        assert conn.execute('SELECT COUNT(*) FROM managed_orders').fetchone()[0] == 0
    sync = broker_pnl.BrokerPnlSync()
    missing = client.get('/api/pnl-calendar?month=2026-11').json()
    assert not missing['ledger_available'] and missing['summary']['net_pnl'] is None
    assert client.post('/api/pnl-calendar/sync?month=2026-11').status_code == 202
    assert client.post('/api/pnl-calendar/sync?month=2026-11').status_code == 202
    assert service._api.calls == []
    for _ in range(50):
        sync.step(service)
        clock[0] += 5

    for month, expected in [('2026-11', (5429, 3480, 116)), ('2026-12', (18653, 2120, 66))]:
        report = client.get(f'/api/pnl-calendar?month={month}').json()
        assert report['ledger_available']
        summary = report['summary']
        assert (summary['net_pnl'], summary['fee'], summary['quantity']) == expected
        assert sum(day['net_pnl'] or 0 for day in report['days']) == expected[0]
    assert len(service._api.calls) == len(set(service._api.calls)) == 46
    assert max(service._api.calls) == '2026-12-16'
    assert service._api.ranges == [('2026-11-01', '2026-11-30'), ('2026-12-01', '2026-12-16')]
    filtered = client.get('/api/pnl-calendar?month=2026-12&contract_code=TMFA7').json()['summary']
    assert filtered['net_pnl'] == 6376 and filtered['quantity'] == 1
    daily = client.get('/api/pnl-calendar/day?date=2026-12-16').json()
    assert daily['summary']['quantity'] == 3 and len(daily['fills']) == 2
    assert all(row['filled_at'] == '2026-12-16' for row in daily['fills'])


def test_incomplete_broker_group_is_not_published_and_activity_defers_queries(calendar):
    _, client, service, clock = calendar
    api = AccountingBroker([detail('2026-12-01', 'partial', 2, 200, 60, 20)])
    api.list_profit_loss_detail = lambda *args, **kwargs: []
    service._api = api
    service._active_orders = lambda: [object()]
    sync = broker_pnl.BrokerPnlSync()
    sync.step(service)
    assert not api.calls
    service._active_orders = lambda: []
    clock[0] += 5
    sync.step(service)
    assert api.calls == ['2026-12-01']
    assert client.get('/api/pnl-calendar/day?date=2026-12-01').json()['summary']['quantity'] is None
    clock[0] += 5
    sync.step(service)
    assert api.calls[-1] == '2026-12-02'  # failure does not block later dates
    service._generation += 1
    api.futopt_account = NS(broker_id='test', account_id='different')
    sync.step(service)
    assert client.get('/api/pnl-calendar/day?date=2026-12-02').json()['summary']['quantity'] is None


def test_equal_fills_are_preserved_but_repeated_groups_are_rejected():
    day = '2026-11-13'
    duplicate = detail(day, 'cover', 1, 100, 30, 16)
    group = dict(duplicate, id=0, quantity=2, pnl=200, fee=60, tax=32)
    api = NS(list_profit_loss=lambda *args, **kwargs: [group],
             list_profit_loss_detail=lambda *args, **kwargs: [duplicate, duplicate])
    assert len(broker_pnl.fetch_day(api, object(), day)) == 2
    api.list_profit_loss = lambda *args, **kwargs: [group, dict(group, id=1)]
    with pytest.raises(ValueError, match='overlapping'):
        broker_pnl.fetch_day(api, object(), day)


def test_month_range_detects_a_missing_daily_result(calendar):
    _, client, service, clock = calendar
    date = '2026-12-04'
    api = AccountingBroker([detail(date, 'late', 1, 250, 30, 16)])
    read = api.list_profit_loss

    def read_with_first_day_missing(account, **kwargs):
        result = read(account, **kwargs)
        if kwargs['begin_date'] == kwargs['end_date'] == date and api.calls.count(date) == 1:
            return []
        return result

    api.list_profit_loss = read_with_first_day_missing
    service._api = api
    sync = broker_pnl.BrokerPnlSync()
    for _ in range(17):
        sync.step(service)
        clock[0] += 5
    month = client.get('/api/pnl-calendar?month=2026-12').json()
    assert not month['ledger_available'] and date not in month['covered_dates']
    clock[0] += 60
    sync.step(service)
    clock[0] += 5
    sync.step(service)
    month = client.get('/api/pnl-calendar?month=2026-12').json()
    assert month['ledger_available'] and month['summary']['net_pnl'] == 204
