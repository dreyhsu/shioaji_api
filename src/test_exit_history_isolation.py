"""Historical realized-P&L evidence must not hold open-position exits."""
import json
from types import SimpleNamespace as NS

import pytest

import db
from test_broker_sync import app, fill, sync
from test_core_positions import command
from test_external_reconciliation import install
from test_independent_trade import rig

pytestmark = pytest.mark.integration


def closed_lot(r, identity, qty):
    trade = app(r, identity=identity, quantity=qty)
    fill(r, trade, qty, status='Filled')
    sync(r)
    row = r.service._active_orders()[0]
    r.lots.clear()
    sync(r)
    report = NS(code=r.broker.contract.code, direction='Buy', date='20261030',
                entry_date='20261030', entry_seqno=trade.order.ordno, entry_quantity=qty,
                quantity=1, entry_price=20000, cover_price=19900, dseq='cover-' + identity,
                currency='TWD', pnl=-1000, fee=30, tax=10)
    return row['id'], report


def old_reports(r):
    incomplete, first = closed_lot(r, 'old-two', 2)
    complete, second = closed_lot(r, 'old-one', 1)
    return incomplete, complete, [first, second]


def events(r, name):
    r.service.latency.flush()
    with db.read_session(r.path) as conn:
        return [json.loads(row[0]) for row in conn.execute(
            'SELECT document FROM latency_events WHERE event=?', (name,))]


def test_flat_history_timeout_does_not_suppress_live_inventory_check(rig):
    r = rig
    incomplete, _, reports = old_reports(r)
    calls = install(r, reports)
    def timeout(*args, **kwargs):
        raise TimeoutError('private payload')
    r.broker.list_profit_loss_detail = timeout
    sync(r)
    sync(r)
    assert len(calls) == 1
    assert not r.service._active_order(incomplete)['active']
    log = (r.path.parent / 'logs/trade_events.jsonl').read_text(encoding='utf8')
    assert 'realized_backfill_deferred' in log and 'private payload' not in log
    trade = app(r, quantity=1, identity='live')
    fill(r, trade, 1, status='Filled')
    sync(r)
    r.lots.clear()
    r.service._sync_managed_orders(force=True)
    assert len(calls) == 2 and not r.service._broker_ready
    failure = events(r, 'broker_reconciliation_blocked')[-1]
    assert failure['error_type'] == 'TimeoutError' and 'private payload' not in str(failure)
    assert failure['phase'] == 'app_order_sync'
    row = r.service._active_orders()[0]
    for _ in range(3):
        r.service.positions.try_auto_close(row, 'stop')
    assert events(r, 'auto_exit_blocked') == [dict(phase='stop', reason='broker_not_ready')]
    assert not any(t.order.octype == 'Cover' for t in r.broker.trades)


def test_flat_backfill_enriches_only_exactly_matched_closed_lots(rig):
    r = rig
    incomplete, complete, reports = old_reports(r)
    before = r.service._active_order(incomplete)
    install(r, reports)
    sync(r)
    assert r.service._active_order(incomplete) == before
    assert r.service._active_order(complete)['avg_exit_price'] == 19900
    with db.read_session(r.path) as conn:
        pending = conn.execute('SELECT exit_error FROM pnl_order_metadata WHERE order_id=?', (incomplete,)).fetchone()
        assert pending[0] == 'broker_position_sync_pending_realized_detail'
        assert not conn.execute("SELECT 1 FROM pnl_fills WHERE order_id=? AND phase='exit'", (incomplete,)).fetchone()
    reports.append(NS(**{**vars(reports[0]), 'dseq': 'second-fill', 'cover_price': 19800}))
    r.mono[0] += r.service.health_settings.realized_sync_seconds
    sync(r)
    closed = r.service._active_order(incomplete)
    assert not closed['active'] and closed['avg_exit_price'] == 19850
    assert closed['external_exit_quantity'] == closed['exit_filled_quantity'] == 2


@pytest.mark.parametrize('route', ['manual', 'swing', 'strategy'])
def test_first_exit_does_not_query_old_reports_or_wait_for_retry(rig, route):
    r = rig
    incomplete, complete, reports = old_reports(r)
    trade = app(r, action='Sell', quantity=2, identity='live')
    fill(r, trade, 2, status='Filled')
    r.broker.position = -2
    sync(r)
    row = r.service._active_orders()[0]
    if route == 'strategy':
        r.service.positions.ensure_waves({(row['contract_code'], 'Sell')})
    r.service.settings_path.write_text(json.dumps(dict(auto_exit_enabled=True,
        breakeven_trigger_points=100, breakeven_offset_points=30, profit_lock_trigger_points=500)), encoding='utf8')
    r.update('2026-10-30 09:02:04', close=19880)
    r.runtime.step()
    order = next(o for o in r.service.orders() if o['id'] == row['id'])
    assert order['breakeven_price'] == 19970
    calls = install(r, reports)
    r.update('2026-10-30 09:02:05', close=19969 if route == 'manual' else 19970)
    if route == 'manual':
        result = command(r, order)
        assert result['state'] == 'succeeded', result
    else:
        r.runtime.step()
    assert calls == []
    covers = [t for t in r.broker.trades if t.order.octype == 'Cover']
    assert len(covers) == 1 and covers[0].order.quantity == 2
    assert covers[0].order.order_type == 'IOC' and covers[0].order.price_type == 'MKT'
    assert all(not r.service._active_order(oid)['active'] for oid in (incomplete, complete))
    if route != 'manual':
        hits = events(r, 'exit_tick_detected')
        assert len(hits) == 1 and '09:02:05' in hits[0]['hit_at']
