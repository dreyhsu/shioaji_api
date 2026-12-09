"""Broker-lot/report ordering must not close a second logical strategy."""
import json
from types import SimpleNamespace as NS

import pytest

import db
from position_manager import PositionManager, save_core
from test_core_positions import place, setup_core
from test_independent_trade import rig


def paired(r, monkeypatch, side='Sell', quantity=1):
    setup_core(r, monkeypatch, side)
    source = place(r, identity='core-entry', role='core', side=side, quantity=quantity)
    r.update('2026-10-30 09:02:04', close=20100 if side == 'Buy' else 19900)
    wave = place(r, identity='wave-entry', side=side, quantity=quantity)
    p = r.service.positions
    core = p.lookup(source['core_position_id'])
    # Preserve independently saved policy and peaks across broker lot moves.
    core.update(core_supertrend_enabled=False, core_profit_lock_giveback_ratio=.7,
                profit_lock_peak_points=1500, core_stop_manual=True,
                core_manual_stop_price=core['stop_price'])
    with db.session(r.path) as conn:
        save_core(conn, core)
        conn.commit()
    monkeypatch.setattr(p, 'offline_book', lambda: False)
    return p, source, core, wave


def attempt(r, p, target, *, state='Submitted', quantity=1, filled=0, price=None):
    physical = r.service._active_orders()
    row = p.resolve(target['id'])
    document = dict(id='system-exit', position_id=row['id'], code=r.service.code, simulation=1,
        contract_code=row['contract_code'], action=row['action'], position_role=row['position_role'],
        reason='stop', quantity=quantity, state=state, broker_trade_id='known-system-cover',
        filled_quantity=filled, settled_quantity=0, average_price=price,
        before={r['id']: r['filled_quantity']-r['exit_filled_quantity'] for r in physical},
        source_filled={r['id']: r['filled_quantity'] for r in physical},
        source_ids=[lot['order_id'] for lot in row['broker_backing_lots']],
        account_key=p.account_key(), created_at=str(r.now[0]), avg_fill_price=row['avg_fill_price'])
    p._save_attempt(document, insert=True)
    return document


def broker_reduction(r, source, quantity):
    with db.session(r.path) as conn:
        conn.execute('UPDATE managed_orders SET exit_filled_quantity=?,external_exit_quantity=?,active=? '
                     'WHERE id=?', (quantity, quantity, int(quantity < source['filled_quantity']), source['id']))
        conn.commit()


@pytest.mark.parametrize('side', ['Buy', 'Sell'])
@pytest.mark.parametrize('state', ['PendingSubmit', 'Submitted', 'PartFilled', 'Cancelled'])
@pytest.mark.parametrize('exit_role', ['swing', 'core'])
def test_broker_lot_reduction_before_execution_report_preserves_both_strategies(
        rig, monkeypatch, side, state, exit_role):
    r = rig
    p, source, core, wave = paired(r, monkeypatch, side)
    target, survivor = (wave, core) if exit_role == 'swing' else (core, wave)
    # The broker consumes the *other* strategy's original lot first.
    consumed = source if exit_role == 'swing' else wave
    other = wave if exit_role == 'swing' else source
    saved = p.lookup(survivor['id'])
    allocations = p.allocated()
    with db.read_session(r.path) as conn:
        event_head = conn.execute('SELECT COALESCE(MAX(rowid),0) FROM position_events').fetchone()[0]
    pending = attempt(r, p, target, state=state)
    broker_reduction(r, consumed, 1)
    for _ in range(2):
        p.reconcile({}, authoritative=True)
        assert p.resolve(core['id'])['manageable_quantity'] == 1
        assert p.resolve(wave['id'])['manageable_quantity'] == 1
        assert p.allocated() == allocations
        assert p.attempts()[0]['settled_quantity'] == 0
        assert p.error is not None
    # Reload the manager from persisted state while the report is still late.
    p = r.service.positions = PositionManager(r.service)
    monkeypatch.setattr(p, 'offline_book', lambda: False)
    p.reconcile({}, authoritative=True)
    assert p.resolve(survivor['id'])['manageable_quantity'] == 1
    pending.update(state='Filled', filled_quantity=1, average_price=20010)
    p._save_attempt(pending)
    p.reconcile({}, authoritative=True)
    p.reconcile({}, authoritative=True)
    after = p.resolve(survivor['id'])
    assert after['manageable_quantity'] == 1 and after['active']
    for field in ('avg_fill_price', 'stop_price', 'target_price', 'profit_lock_peak_points',
                  'profit_lock_price', 'core_profit_lock_giveback_ratio', 'atr', 'risk_revision'):
        assert after.get(field) == saved.get(field)
    assert after['external_exit_quantity'] == saved['external_exit_quantity']
    assert after['broker_backing_lots'][0]['order_id'] == other['id']
    assert p.resolve(target['id'])['manageable_quantity'] == 0
    assert not p.attempts() and p.error is None
    with db.read_session(r.path) as conn:
        events = [json.loads(row[0]) for row in conn.execute(
            "SELECT document FROM position_events WHERE event='core_allocation_changed' AND rowid>?", (event_head,))]
    assert events
    assert all(event['reason'] == 'system_wave_exit' for event in events)


@pytest.mark.parametrize('side', ['Buy', 'Sell'])
def test_partial_execution_reallocates_once_and_retains_claim_until_terminal(rig, monkeypatch, side):
    r = rig
    p, source, core, wave = paired(r, monkeypatch, side, quantity=2)
    pending = attempt(r, p, wave, quantity=2, state='PartFilled', filled=1, price=20010)
    broker_reduction(r, source, 1)
    p.reconcile({}, authoritative=True)
    assert p.resolve(core['id'])['manageable_quantity'] == 2
    assert p.resolve(wave['id'])['manageable_quantity'] == 1
    assert p.attempts()[0]['settled_quantity'] == 1
    saved = p.allocated()
    p.reconcile({}, authoritative=True)
    assert p.allocated() == saved
    assert p.resolve(wave['id'])['manageable_quantity'] == 1
    # The second physical reduction arrives before the second execution report.
    broker_reduction(r, source, 2)
    p.reconcile({}, authoritative=True)
    assert p.resolve(core['id'])['manageable_quantity'] == 2
    assert p.resolve(wave['id'])['manageable_quantity'] == 1
    assert p.allocated() == saved
    pending = p.attempts()[0]
    pending.update(state='Filled', filled_quantity=2, average_price=20015)
    p._save_attempt(pending)
    p.reconcile({}, authoritative=True)
    assert p.resolve(core['id'])['manageable_quantity'] == 2
    assert p.resolve(core['id'])['broker_backing_lots'] == [dict(
        order_id=wave['id'], quantity=2, broker_entry_price=wave['avg_fill_price'])]
    assert p.resolve(wave['id'])['manageable_quantity'] == 0
    assert not p.attempts()


@pytest.mark.parametrize('quantity', [0, 1])
def test_unverified_reduction_or_missing_execution_price_cannot_settle(rig, monkeypatch, quantity):
    r = rig
    p, source, core, wave = paired(r, monkeypatch)
    attempt(r, p, wave, state='Filled', filled=1, price=None)
    broker_reduction(r, source, quantity)
    p.reconcile({}, authoritative=True)
    assert p.resolve(core['id'])['manageable_quantity'] == 1
    assert p.resolve(wave['id'])['manageable_quantity'] == 1
    assert p.attempts()[0]['settled_quantity'] == 0
    assert p.error is not None


@pytest.mark.parametrize('raw_role', ['core', 'swing'])
def test_closed_strategy_source_never_falls_back_to_legacy_auto_exit(rig, monkeypatch, raw_role):
    r = rig
    p, source, core, wave = paired(r, monkeypatch)
    with db.session(r.path) as conn:
        for strategy in (core, p.lookup(wave['id'])):
            save_core(conn, dict(strategy, active=0, exit_filled_quantity=1))
        conn.execute('DELETE FROM core_allocations')
        conn.execute('INSERT OR REPLACE INTO managed_tick_exit_hits VALUES (?,?,?)',
                     (wave['id'], 'stop', str(r.now[0])))
        conn.commit()
    r.service.settings_path.write_text('{"auto_exit_enabled":true}', encoding='utf-8')
    monkeypatch.setattr(r.service, '_sync_managed_orders', lambda **kw: {})
    r.service._broker_ready = True
    raw = r.service._active_order((source if raw_role == 'core' else wave)['id'])
    count = len(r.broker.trades)
    for _ in range(2):
        r.service._try_auto_exit(raw, 'stop')
    assert len(r.broker.trades) == count
    assert r.service._active_order(raw['id'])['exit_trade_id'] is None
    # A later monitor pass must not even apply the old raw-order risk rules.
    monkeypatch.setattr(p, 'protect', lambda: None)
    monkeypatch.setattr(r.service, '_apply_breakeven', lambda *a: pytest.fail('legacy strategy risk'))
    r.service._monitor_once()
    assert len(r.broker.trades) == count


def test_broker_inventory_precedes_trade_report_then_wave_exits_only_once(rig, monkeypatch):
    r = rig
    setup_core(r, monkeypatch, 'Sell')
    source = place(r, identity='core-entry', role='core', side='Sell')
    r.update('2026-10-30 09:02:04',close=19900)
    wave = place(r, identity='wave-entry', side='Sell')
    p = r.service.positions
    lots = [NS(code=r.broker.contract.code,direction='Sell',date='20261030',quantity=1,
               entry_quantity=1,price=r.service._active_order(order['id'])['avg_fill_price'],currency='TWD',dseq=trade.order.ordno)
            for order,trade in zip((source,wave),r.broker.trades)]
    monkeypatch.setattr(r.broker,'list_position_detail',lambda *a,**kw:list(lots),raising=False)
    monkeypatch.setattr(r.broker,'list_positions',lambda *a,**kw:[NS(id=0,code=r.broker.contract.code,
        direction='Sell',quantity=sum(lot.quantity for lot in lots))] if lots else [])
    r.service._sync_managed_orders(force=True)
    assert r.service._broker_ready, (r.service._reconcile_error, r.service._reconcile_diagnostic)
    monkeypatch.setattr(r.broker,'_match',lambda trade:None)
    with db.session(r.path) as conn:
        conn.execute('INSERT OR REPLACE INTO managed_tick_exit_hits VALUES (?,?,?)',
                     (wave['id'],'stop',str(r.now[0])))
        conn.commit()
    p.close(wave['id'],confirmed=True,reason='stop')
    cover = r.broker.trades[-1]
    assert cover.status.status=='Submitted' and len(r.broker.trades)==3
    lots.pop(0)  # verified accounting reports the original core lot gone first
    r.broker.position=-1
    r.service._sync_managed_orders(force=True)
    assert not r.service._broker_ready
    assert p.resolve(source['core_position_id'])['manageable_quantity']==1
    assert p.resolve(wave['id'])['manageable_quantity']==1
    assert p.attempts()[0]['settled_quantity']==0
    cover.status.status='Filled'
    cover.status.deal_quantity=1
    cover.status.deals=[NS(seq='confirmed-cover',quantity=1,price=19910,datetime=r.now[0])]
    r.service._sync_managed_orders(force=True)
    assert r.service._broker_ready, r.service._reconcile_error
    assert p.resolve(wave['id'])['manageable_quantity']==0
    survivor=p.resolve(source['core_position_id'])
    assert survivor['manageable_quantity']==1
    assert survivor['avg_fill_price']==20000
    assert survivor['broker_backing_lots'][0]['order_id']==wave['id']
    r.service.settings_path.write_text('{"auto_exit_enabled":true}',encoding='utf-8')
    for _ in range(3):
        r.runtime.step()
    assert len(r.broker.trades)==3
    assert p.resolve(source['core_position_id'])['manageable_quantity']==1
    # The surviving core can later close explicitly. Its already-closed origin
    # is historical evidence, not a newly added entry in this second attempt.
    p.close(survivor['id'],confirmed=True,reason='manual')
    final_cover=r.broker.trades[-1]
    assert len(r.broker.trades)==4
    lots.clear();r.broker.position=0
    final_cover.status.status='Filled';final_cover.status.deal_quantity=1
    final_cover.status.deals=[NS(seq='core-cover',quantity=1,price=19800,datetime=r.now[0])]
    r.service._sync_managed_orders(force=True)
    assert r.service._broker_ready,r.service._reconcile_error
    assert p.resolve(survivor['id'])['manageable_quantity']==0
    assert not p.attempts()
