"""App orders and authoritative broker positions, with no extra broker session."""
import json
from types import SimpleNamespace as NS

import pandas as pd
import pytest

import db
from test_independent_trade import rig

pytestmark = pytest.mark.integration


def app(r, *, action='Buy', octype='New', quantity=3, identity='app-1'):
    r.runtime.step()
    order = NS(id=identity,seqno=identity+'-seq',ordno=identity+'-ord',account=r.broker.futopt_account,
        action=action,octype=octype,quantity=quantity,price=19000 if action=='Buy' else 21000,
        price_type='LMT',order_type='ROD')
    trade = NS(contract=r.broker.contract,order=order,status=NS(id=identity,status='Submitted',
        deal_quantity=0,cancel_quantity=0,deals=[],order_datetime=r.now[0]))
    r.broker.trades.append(trade)
    r.lots = []
    r.broker.list_positions = lambda *a,**k: ([] if not r.lots else [NS(id=0,code=r.broker.contract.code,
        direction=r.lots[0].direction,quantity=sum(item.quantity for item in r.lots))])
    r.broker.list_position_detail = lambda *a,**k: r.lots
    return trade


def sync(r):
    r.service._sync_managed_orders(force=True)
    assert r.service._broker_ready, r.service._reconcile_error


def test_reused_cache_id_with_only_a_new_order_date_invalidates_accounting_snapshot():
    from trade_service import _accounting_trade_versions
    trade = NS(contract=NS(code='TMFL6'), order=NS(id='same', quantity=1, price=20000),
               status=NS(status='Submitted', deal_quantity=0, deals=[], order_datetime='2026-10-30 09:00'))
    before = _accounting_trade_versions({'same': trade})
    trade.status.order_datetime = '2026-11-02 09:00'
    assert _accounting_trade_versions({'same': trade}) != before


@pytest.mark.parametrize('stamp', ['2026-10-30 08:42:59', '2026-10-30T00:42:59+00:00'])
def test_preopening_app_order_is_adopted_once_and_keeps_broker_timestamp(rig, stamp):
    from order_reconciliation import describe_trade
    r = rig
    trade = app(r)
    trade.status.order_datetime = pd.Timestamp(stamp)
    observation = describe_trade(r.service, trade)
    assert observation['entry_date'] == '2026-10-30'
    assert pd.Timestamp(observation['ordered_at']) == pd.Timestamp('2026-10-30 08:42:59+08:00')
    sync(r)
    sync(r)
    row = r.service._active_orders()[0]
    assert len(r.service.orders()) == len(r.broker.trades) == len(r.apis) == 1
    assert row['entry_trade_id'] == trade.order.id and row['filled_quantity'] == 0
    with db.read_session(r.path) as conn:
        saved = conn.execute('SELECT entry_date FROM broker_order_identities WHERE order_id=?', (row['id'],)).fetchone()
        assert saved['entry_date'] == '2026-10-30'
    fill(r, trade, 1)
    sync(r)
    assert r.service._active_order(row['id'])['filled_quantity'] == 1


@pytest.mark.parametrize('stamp', ['2026-10-30 08:29:59', '2026-10-30 09:02:09'])
def test_unverified_or_future_app_order_timestamp_keeps_gate_closed(rig, stamp):
    r = rig
    trade = app(r)
    trade.status.order_datetime = pd.Timestamp(stamp)
    r.service._sync_managed_orders(force=True)
    assert not r.service._broker_ready and not r.service.orders()
    assert '交易日尚未確認' in r.service._reconcile_error
    trade.status.order_datetime = pd.Timestamp('2026-10-30 08:42:59')
    sync(r)
    assert len(r.broker.trades) == 1


def fill(r, trade, quantity, *, remaining=None, status='PartFilled'):
    trade.status.status = status
    trade.status.deal_quantity = quantity
    r.lots[:] = [NS(code=r.broker.contract.code,direction=trade.order.action,date='20261030',
        quantity=quantity if remaining is None else remaining,entry_quantity=quantity,
        price=20000,currency='TWD',dseq=trade.order.ordno)] if (quantity if remaining is None else remaining) else []


def test_app_unfilled_night_rod_closes_after_two_post_session_polls(rig, monkeypatch):
    import order_reconciliation as rec

    r = rig
    r.update('2026-10-30 21:56:39')
    old = app(r, quantity=1)
    sync(r)
    saved, = r.service._active_orders()
    oid = saved['id']
    r.service.positions.ensure_waves({(saved['contract_code'], saved['action'])})
    assert r.service.positions.lookup(oid)['active'] == 1

    def forbidden(*args, **kwargs):
        pytest.fail('expiry may only change the local record')

    monkeypatch.setattr(r.broker, 'cancel_order', forbidden)
    monkeypatch.setattr(r.broker, 'place_order', forbidden)
    r.broker.trades.clear()
    r.update('2026-10-30 22:00:00')
    sync(r)
    r.update('2026-10-30 22:01:00')
    sync(r)
    assert r.service._active_order(oid)['active']

    r.update('2026-11-02 09:01:00')
    r.runtime.step()
    assert r.service._broker_ready, r.service._reconcile_error
    sync(r)  # Reading the same snapshot twice is insufficient.
    assert r.service._active_order(oid)['active']
    r.update('2026-11-02 09:02:00')
    r.runtime.step()
    assert r.service._broker_ready, r.service._reconcile_error
    assert not r.service.orders(current_only=True)
    assert r.service.positions.lookup(oid)['active'] == 0
    row, = rec.list_records(r.path, 'TMFR1', 'simulation', tab='positions', closed='1')['items']
    assert row['local_status'] == 'close_expired' and row['broker_status'] == 'Submitted'
    event, = rec.list_records(r.path, 'TMFR1', 'simulation', tab='events')['items']
    assert event['document']['confirmation_source'] == 'rod_session_expiry'
    assert event['document']['evidence']['session_end'] == '2026-10-31T05:00:00+08:00'
    assert len(event['document']['evidence']['order_queries']) == 2
    reply = rec.close_expired(r.service, dict(target_id=oid, confirmed=True), 'manual-after-auto')
    assert reply['event_id'] == event['id']
    assert event['document']['wave']['remaining_quantity'] == 0

    # A positively identified late broker fill brings the original wave
    # back into management with its original protection settings.
    r.broker.trades.append(old)
    fill(r, old, 1, status='Filled')
    r.lots[0].date = '20261102'
    r.update('2026-11-02 09:03:00')
    sync(r)
    live, = r.service.orders(current_only=True)
    assert live['id'] == oid and live['manageable_quantity'] == 1 and live['auto_exit']


def test_app_short_id_reuse_after_automatic_expiry(rig):
    r = rig
    old = app(r, quantity=1)
    sync(r)
    original, = r.service._active_orders()
    r.broker.trades.clear()
    r.update('2026-10-30 15:02:00')
    sync(r)
    r.update('2026-10-30 15:03:00')
    sync(r)
    assert not r.service._active_orders()

    new = app(r, quantity=1, identity=old.order.id)
    new.order.ordno += '-new'
    new.order.seqno += '-new'
    sync(r)
    active, = r.service._active_orders()
    assert active['id'] != original['id'] and active['entry_trade_id'] == new.order.id
    assert r.service._active_order(original['id'])['entry_status'] == 'Submitted'


@pytest.mark.parametrize('case', ['returns', 'filled', 'matching_lot', 'different_lot'])
def test_app_rod_expiry_distinguishes_fills_and_other_lots(rig, case):
    import order_reconciliation as rec

    r = rig
    old = app(r, quantity=1)
    sync(r)
    original, = r.service._active_orders()
    if case == 'filled':
        fill(r, old, 1)
        sync(r)
    r.broker.trades.clear()
    r.update('2026-10-30 15:02:00')
    if case == 'different_lot':
        other = app(r, quantity=1, identity='other-order')
        sync(r)
        fill(r, other, 1, status='Filled')
        r.lots[0].date = '20261102'
    elif case == 'matching_lot':
        fill(r, old, 1)
    r.service._sync_managed_orders(force=True)
    if case == 'different_lot':
        kept, = [row for row in r.service._active_orders() if row['id'] != original['id']]
    if case == 'returns':
        r.broker.trades.append(old)
    r.update('2026-10-30 15:03:00')
    r.service._sync_managed_orders(force=True)
    events = rec.list_records(r.path, 'TMFR1', 'simulation', tab='events')['items']
    if case == 'different_lot':
        assert len(events) == 1
        assert kept['entry_trade_id'] == other.order.id and kept['auto_exit']
        assert r.service._active_orders() == [kept]
    else:
        assert not events
        assert r.service._active_order(original['id'])['active']


@pytest.mark.parametrize('action', ['Buy','Sell'])
def test_app_resting_order_is_adopted_then_partial_fills_and_cancel_stay_synchronized(rig, action):
    r = rig
    trade = app(r,action=action)
    sync(r)
    order = r.service._active_orders()[0]
    assert order['order_origin']=='external_order' and order['entry_trade_id']==trade.order.id
    assert order['filled_quantity']==0 and order['entry_status']=='Submitted'
    assert order['auto_exit']==order['breakeven_enabled']==order['profit_lock_enabled']==1
    for _ in range(2): sync(r)
    assert len(r.service.orders())==1 and len(r.broker.trades)==1
    fill(r,trade,1)
    sync(r)
    row = r.service._active_order(order['id'])
    assert row['filled_quantity']==1 and row['avg_fill_price']==20000
    assert row['stop_price']==(19940 if action=='Buy' else 20060)
    assert row['target_price']==(20240 if action=='Buy' else 19760)
    # App edits apply without a Dashboard confirmation operation.
    trade.status.modified_price=trade.order.price+10
    sync(r)
    assert r.service._active_order(order['id'])['price']==trade.status.modified_price
    trade.status.status='Cancelled'
    trade.status.cancel_quantity=2
    sync(r)
    row=r.service._active_order(order['id'])
    assert row['entry_status']=='Cancelled' and row['active'] and row['filled_quantity']==1
    # The App closes that last contract before realized P&L details arrive.
    r.lots.clear()
    sync(r)
    row=r.service._active_order(order['id'])
    assert row['external_exit_quantity']==row['exit_filled_quantity']==1 and not row['active']
    assert row['filled_quantity']==1 and row['avg_exit_price'] is None
    with db.read_session(r.path) as conn:
        assert conn.execute('SELECT COUNT(*) FROM broker_external_orders').fetchone()[0]==1
        assert conn.execute('SELECT COUNT(*) FROM position_sync_events').fetchone()[0]>=3
        assert conn.execute("SELECT COUNT(*) FROM pnl_fills WHERE phase='exit'").fetchone()[0]==0
    assert len(r.apis)==1 and len(r.broker.trades)==1


def test_app_order_cancel_without_fills_never_creates_position_or_replays(rig):
    r=rig
    trade=app(r)
    sync(r)
    trade.status.status='Cancelled';trade.status.cancel_quantity=3
    sync(r)
    row=r.service.orders()[0]
    assert not row['active'] and row['filled_quantity']==0
    for _ in range(2): sync(r)
    assert len(r.broker.trades)==1 and len(r.service.orders())==1


@pytest.mark.parametrize('filled', [0, 1])
def test_broker_cancel_resolves_old_unknown_cancel_without_blocking_sync(rig, filled):
    r=rig
    trade=app(r)
    sync(r)
    row=r.service._active_orders()[0]
    if filled:
        fill(r,trade,filled)
        trade.status.deals=[NS(seq='fill-1',quantity=1,price=20000,ts=r.now[0].timestamp())]
        sync(r)
    request=json.dumps(dict(name='cancel_entry',target=row['id'],payload={}))
    with db.session(r.path) as conn:
        conn.execute('INSERT INTO trade_commands VALUES (?,?,?,?,?,?,?,?,?)',
            ('old-cancel','TMFR1','simulation',request,'unknown',str(r.now[0]),str(r.now[0]),'{}',409))
        conn.commit()
    trade.status.status='Cancelled';trade.status.cancel_quantity=3-filled
    sync(r)
    current=r.service._active_order(row['id'])
    assert current['entry_status']=='Cancelled' and current['filled_quantity']==filled
    assert bool(current['active'])==bool(filled)
    assert current['auto_exit']==bool(filled)
    original=r.runtime.command('old-cancel')
    assert original['state']=='unknown' and original['resolution']['conclusion']=='broker_entry_terminal'
    sync(r)
    with db.read_session(r.path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM trade_reconciliation_resolutions WHERE target_id='old-cancel'").fetchone()[0]==1
    assert len(r.broker.trades)==1 and len(r.apis)==1


@pytest.mark.parametrize('case', ['missing', 'working', 'identity', 'other_command'])
def test_cancel_resolution_requires_matching_positive_broker_terminal_evidence(rig, case):
    r=rig
    trade=app(r)
    sync(r)
    row=r.service._active_orders()[0]
    request=json.dumps(dict(name='place_order' if case=='other_command' else 'cancel_entry',target=row['id'],payload={}))
    with db.session(r.path) as conn:
        conn.execute('INSERT INTO trade_commands VALUES (?,?,?,?,?,?,?,?,?)',
            ('unresolved','TMFR1','simulation',request,'unknown',str(r.now[0]),str(r.now[0]),'{}',409))
        conn.commit()
    if case=='missing':r.broker.trades.clear()
    elif case!='working':
        trade.status.status='Cancelled';trade.status.cancel_quantity=3
        if case=='identity':trade.order.ordno='different-order'
    r.service._sync_managed_orders(force=True)
    assert not r.service._broker_ready
    assert r.runtime.command('unresolved').get('resolution') is None


def test_app_cover_is_tracked_without_phantom_entry_or_duplicate_sdk_exit(rig):
    r=rig
    entry=app(r,quantity=2)
    fill(r,entry,2,status='Filled')
    sync(r)
    row=r.service._active_orders()[0]
    cover=NS(contract=r.broker.contract,order=NS(**vars(entry.order)),status=NS(**vars(entry.status)))
    cover.order.id='app-cover';cover.order.seqno='cover-seq';cover.order.ordno='cover-ord'
    cover.order.action='Sell';cover.order.octype='Cover';cover.order.price=21000
    cover.status.status='Submitted';cover.status.deal_quantity=0
    r.broker.trades.append(cover)
    sync(r)
    assert len(r.service.orders())==2
    r.service._try_auto_exit(row,'stop')
    assert len(r.broker.trades)==2 and r.service._active_order(row['id'])['exit_trade_id'] is None
    cover.status.status='Filled';cover.status.deal_quantity=2;r.lots.clear()
    sync(r)
    assert not r.service._active_order(row['id'])['active']
    assert len(r.service.orders())==2 and len(r.broker.trades)==2
    covered=next(item for item in r.service.orders() if item['broker_octype']=='Cover')
    assert covered['filled_quantity']==0 and covered['broker_order_filled_quantity']==2


def test_auto_cover_and_new_fill_only_books_the_actual_new_broker_lot(rig):
    r=rig
    trade=app(r,octype='Auto')
    sync(r)
    fill(r,trade,3,status='Filled')
    r.lots[0].quantity=r.lots[0].entry_quantity=1
    sync(r)
    row=r.service._active_orders()[0]
    assert row['filled_quantity']==1 and row['quantity']==3
    with db.read_session(r.path) as conn:
        document=json.loads(conn.execute('SELECT document FROM broker_external_orders').fetchone()[0])
        assert document['filled_quantity']==3
        assert conn.execute("SELECT SUM(quantity) FROM pnl_fills WHERE phase='entry'").fetchone()[0]==1


def test_closed_local_lot_is_corrected_from_broker_without_reimporting_entry(rig):
    r=rig
    trade=app(r,quantity=1)
    fill(r,trade,1,status='Filled')
    sync(r)
    row=r.service._active_orders()[0]
    with db.session(r.path) as conn:
        conn.execute("UPDATE managed_orders SET active=0,exit_filled_quantity=1,exit_trade_id='old-cover',"
            "exit_status='Filled',auto_exit=0 WHERE id=?",(row['id'],))
        conn.commit()
    sync(r)
    corrected=r.service._active_order(row['id'])
    assert corrected['active'] and corrected['exit_filled_quantity']==0
    assert corrected['exit_trade_id'] is None and corrected['auto_exit']
    assert len(r.service.orders())==1 and len(r.broker.trades)==1
    with db.read_session(r.path) as conn:
        assert conn.execute("SELECT SUM(quantity) FROM pnl_fills WHERE phase='entry'").fetchone()[0]==1


def test_incomplete_or_wrong_account_app_order_is_not_guessed(rig):
    r=rig
    trade=app(r)
    trade.order.account=NS(account_id='OTHER')
    r.service._sync_managed_orders(force=True)
    assert not r.service._broker_ready and not r.service.orders()
    assert '帳戶' in r.service._reconcile_error and len(r.broker.trades)==1


def test_order_changing_during_broker_snapshot_is_retried_without_partial_adoption(rig):
    r=rig
    trade=app(r)
    # Positions are empty, so use the second positions call as the change boundary.
    positions=r.broker.list_positions
    count=[0]
    def moved(*a,**k):
        count[0]+=1
        if count[0]==2: trade.order.price+=1
        return positions(*a,**k)
    r.broker.list_positions=moved
    r.service._sync_managed_orders(force=True)
    assert not r.service._broker_ready and not r.service.orders()
    assert '委託正在變動' in r.service._reconcile_error


def test_partial_app_close_preserves_original_entry_cost_and_user_risk(rig):
    r=rig
    trade=app(r)
    fill(r,trade,3,status='Filled')
    sync(r)
    row=r.service._active_orders()[0]
    saved=r.service.update_risk_settings(row['id'],curve_id=None,stop_price=19000,target_price=22000,
        breakeven_enabled=True,breakeven_trigger_points=200,breakeven_offset_points=10,
        profit_lock_enabled=True,risk_revision=row['risk_revision'])
    r.lots[0].quantity=2
    sync(r)
    row=r.service._active_order(row['id'])
    assert row['filled_quantity']==3 and row['external_exit_quantity']==1
    assert row['avg_fill_price']==20000 and row['active']
    for key in ('stop_price','target_price','breakeven_trigger_points','breakeven_offset_points'):
        assert row[key]==saved[key]
    r.lots[0].quantity=1
    sync(r)
    row=r.service._active_order(row['id'])
    assert row['filled_quantity']==3 and row['external_exit_quantity']==2
    assert row['stop_price']==19000 and len(r.broker.trades)==1


def test_restart_keeps_the_same_app_order_without_new_submission(rig):
    from trade import TradeRuntime
    r=rig
    app(r)
    sync(r)
    original=r.service.orders()[0]['id']
    r.runtime.close()
    service=r.create()
    service.bar_codes[r.broker.contract.code]='TMF209912'
    runtime=TradeRuntime(service)
    try:
        runtime.step()
        assert service._broker_ready,service._reconcile_error
        assert service.orders()[0]['id']==original and len(service.orders())==1
        assert len(r.broker.trades)==1 and len(r.apis)==2
    finally:
        runtime.close()


def test_new_sdk_cache_id_for_the_same_broker_order_rebinds_without_duplication(rig):
    r=rig
    trade=app(r)
    sync(r)
    original=r.service.orders()[0]['id']
    trade.order.id='new-sdk-cache-id'
    sync(r)
    assert len(r.service.orders())==1 and r.service.orders()[0]['id']==original
    assert r.service.orders()[0]['entry_trade_id']=='new-sdk-cache-id'
    with db.read_session(r.path) as conn:
        assert conn.execute('SELECT COUNT(*) FROM broker_external_orders').fetchone()[0]==1


def test_missing_atr_never_fabricates_fixed_target_and_fills_defaults_when_ready(rig):
    import pandas as pd
    r=rig
    trade=app(r,quantity=1)
    def missing(code): raise RuntimeError('no hourly history')
    r.service._risk_context=missing
    sync(r)
    fill(r,trade,1,status='Filled')
    sync(r)
    row=r.service._active_orders()[0]
    assert row['auto_exit']==row['breakeven_enabled']==row['profit_lock_enabled']==1
    assert row['atr']==0 and row['target_price'] is None
    assert r.service.snapshot()['status']['pending_default_atr']==1
    r.service._risk_context=lambda code:(120.,pd.DataFrame())
    sync(r)
    row=r.service._active_order(row['id'])
    assert row['atr']==120 and row['target_price']==20240 and row['stop_price']==19940
    assert r.service.snapshot()['status']['pending_default_atr']==0


@pytest.mark.parametrize('rebind', [False, True])
def test_later_trading_day_can_reuse_closed_app_id_without_rewriting_history(rig, rebind):
    import copy
    import external_reconciliation as er
    r = rig
    old = app(r, quantity=1)
    sync(r)
    fill(r, old, 1, status='Filled')
    old.status.deals = [NS(seq='old-fill', quantity=1, price=20000, ts=r.now[0].timestamp())]
    sync(r)
    original = r.service._active_orders()[0]
    r.lots.clear()
    sync(r)
    with db.read_session(r.path) as conn:
        before = dict(conn.execute('SELECT * FROM managed_orders WHERE id=?', (original['id'],)).fetchone())
        imported = dict(conn.execute('SELECT * FROM broker_external_orders WHERE order_id=?', (original['id'],)).fetchone())
        fills = [tuple(row) for row in conn.execute('SELECT * FROM pnl_fills WHERE order_id=?', (original['id'],))]
    r.update('2026-10-30 15:02:03')
    new = copy.deepcopy(old)
    new.order.id = 'new-cache-id' if rebind else old.order.id
    new.order.ordno = 'new-day-ordno'
    new.order.action = 'Sell'
    new.status.order_datetime = r.now[0]
    if not rebind:
        # Reproduce reuse across both product and direction, as seen in the
        # broker cache, while keeping the original TMF history untouched.
        new.contract.code = new.contract.symbol = 'MXFL6'
        r.broker.Contracts.Futures.MXF = [new.contract]
        r.service.position_sync_codes = {'TMFR1', 'TMF209912', 'MXFL6'}
        r.service.contract_cache.append(dict(code='MXFL6', delivery_month='202612',
            delivery_date='2026-12-16', name='mini', tick=1))
        r.broker.contract = new.contract
    if rebind:
        new.status.status = 'Submitted'; new.status.deal_quantity = 0; new.status.deals = []
        r.broker.trades[:] = [new]
        sync(r)
        new.status.status = 'Filled'; new.status.deal_quantity = 1
    new.status.deals = [NS(seq='new-fill', quantity=1, price=20100, ts=r.now[0].timestamp())]
    r.broker.trades[:] = [new]
    day = er.order_trading_day(r.now[0], r.service._calendar)
    r.lots[:] = [NS(code=r.broker.contract.code, direction='Sell', date=day,
        quantity=1, entry_quantity=1, price=20100, currency='TWD', dseq=new.order.ordno)]
    sync(r)
    current = r.service._active_orders()[0]
    if rebind:
        new.order.id = old.order.id
        sync(r)  # the full identity wins even when its new cache ID collides
    sync(r)
    assert current['id'] != original['id'] and current['action'] == 'Sell'
    assert current['avg_fill_price'] == 20100 and len(r.service.orders()) == 2
    assert r.service._active_order(current['id'])['entry_trade_id'] == old.order.id
    # The historical P&L recovery path must not consume the new day's fills.
    r.service._sync_pnl_history({old.order.id: new})
    with db.read_session(r.path) as conn:
        assert dict(conn.execute('SELECT * FROM managed_orders WHERE id=?', (original['id'],)).fetchone()) == before
        assert dict(conn.execute('SELECT * FROM broker_external_orders WHERE order_id=?', (original['id'],)).fetchone()) == imported
        assert [tuple(row) for row in conn.execute('SELECT * FROM pnl_fills WHERE order_id=?', (original['id'],))] == fills
        assert conn.execute('SELECT COUNT(*) FROM broker_external_orders WHERE broker_trade_id=?', (old.order.id,)).fetchone()[0] == 2
        events = [json.loads(row[0]) for row in conn.execute('SELECT document FROM position_sync_events WHERE order_id=?', (current['id'],))]
        assert sum(event['kind'] == 'broker_short_id_reused' for event in events) == 1
        assert next(event for event in events if event['kind'] == 'broker_short_id_reused')['broker_operation'] == 'none'
    assert len(r.apis) == 1 and len(r.broker.trades) == 1
    assert r.service._public_order(before)['broker_order_filled_quantity'] == 1
    # A historical row must never authorize cancelling the current cache ID.
    import order_reconciliation as rec
    pending = copy.deepcopy(new)
    pending.status.status = 'Submitted'; pending.status.deal_quantity = 0; pending.status.deals = []
    with db.read_session(r.path) as conn:
        identities = [dict(row) for row in conn.execute('SELECT * FROM broker_order_identities WHERE order_id=?', (before['id'],))]
    with pytest.raises(rec.Conflict, match='完整身分不符'):
        rec._validate_action(r.service, dict(kind='order', action='cancel_working', target_id=before['id']),
            dict(target=before, account_key=er.account_key(r.broker.futopt_account), identities=identities,
                 broker=dict(rejected_orders=0, truncated=False, orders=[rec.describe_trade(r.service, pending)])))


@pytest.mark.parametrize('case', ['working', 'remaining', 'broker_remaining', 'same_day', 'unknown_command', 'pending_exit'])
def test_short_id_collision_keeps_ambiguous_and_unresolved_gates_closed(rig, case):
    import copy
    r = rig
    old = app(r, quantity=1)
    sync(r)
    if case == 'remaining':
        fill(r, old, 1, status='Filled')
    sync(r)
    original = r.service._active_orders()[0]
    if case != 'working' and case != 'remaining':
        old.status.status = 'Cancelled'; old.status.cancel_quantity = 1
        sync(r)
    new = copy.deepcopy(old)
    if case != 'same_day':
        r.update('2026-10-30 15:02:03')
    new.status.order_datetime = r.now[0]
    new.order.ordno = 'other-ordno'
    new.status.status = 'Submitted'; new.status.cancel_quantity = 0
    r.broker.trades[:] = [new]
    if case == 'broker_remaining':
        r.lots[:] = [NS(code=r.broker.contract.code, direction='Buy', date='20261030',
            quantity=1, entry_quantity=1, price=20000, currency='TWD', dseq=old.order.ordno)]
    with db.session(r.path) as conn:
        if case == 'unknown_command':
            conn.execute('INSERT INTO trade_commands VALUES (?,?,?,?,?,?,?,?,?)',
                ('unknown-order','TMFR1','simulation',json.dumps(dict(name='place_order',payload={})),
                 'unknown',str(r.now[0]),str(r.now[0]),'{}',409))
        if case == 'pending_exit':
            conn.execute("UPDATE managed_orders SET exit_status='unknown' WHERE id=?", (original['id'],))
        conn.commit()
        before = dict(conn.execute('SELECT * FROM managed_orders WHERE id=?', (original['id'],)).fetchone())
    r.service._sync_managed_orders(force=True)
    assert not r.service._broker_ready
    with db.read_session(r.path) as conn:
        assert dict(conn.execute('SELECT * FROM managed_orders WHERE id=?', (original['id'],)).fetchone()) == before
        assert conn.execute('SELECT COUNT(*) FROM broker_external_orders').fetchone()[0] == 1
    assert len(r.service.orders()) == 1 and len(r.apis) == 1 and len(r.broker.trades) == 1


def test_realized_report_arriving_later_enriches_the_already_synchronized_close(rig):
    from test_external_reconciliation import install
    r=rig
    trade=app(r,quantity=2)
    fill(r,trade,2,status='Filled')
    sync(r)
    order=r.service._active_orders()[0]
    r.lots.clear()
    sync(r)
    closed=r.service._active_order(order['id'])
    assert not closed['active'] and closed['avg_exit_price'] is None
    reports=[NS(code=r.broker.contract.code,direction='Buy',date='20261030',entry_date='20261030',
        entry_seqno=trade.order.ordno,entry_quantity=2,quantity=2,entry_price=20000,cover_price=19900,
        dseq='app-realized-close',currency='TWD',pnl=-2000,fee=30,tax=10)]
    calls=install(r,reports)
    r.mono[0]+=61
    sync(r)
    closed=r.service._active_order(order['id'])
    assert closed['external_exit_quantity']==2 and closed['avg_exit_price']==19900 and not closed['active']
    with db.read_session(r.path) as conn:
        assert conn.execute('SELECT exit_error FROM pnl_order_metadata WHERE order_id=?',(order['id'],)).fetchone()[0] is None
        assert conn.execute("SELECT SUM(quantity) FROM pnl_fills WHERE order_id=? AND phase='exit'",(order['id'],)).fetchone()[0]==2
    r.mono[0]+=61
    sync(r)
    assert len(calls)==2 and len(r.broker.trades)==1


def test_completed_app_order_returns_to_normal_query_interval(rig):
    r=rig
    trade=app(r,quantity=1)
    sync(r)
    fill(r,trade,1,status='Filled')
    sync(r)
    r.service._persist_trade_state(r.service._active_orders()[0]['id'],entry=trade)
    r.service._report_repair_needed=False
    calls=[]
    r.broker.update_status=lambda *a,**k:calls.append(1)
    r.mono[0]+=3
    r.service._trades_by_id()
    assert calls==[] and not r.service._external_working_orders


def test_existing_app_order_sync_does_not_reload_historical_strategy_bars(rig):
    r=rig
    app(r)
    sync(r)
    def forbidden(code): raise AssertionError('unchanged App order must not rescan history')
    r.service._risk_context=forbidden
    sync(r)
    assert len(r.service.orders())==1 and len(r.broker.trades)==1


def test_prior_automatic_import_arms_defaults_only_if_risk_was_never_edited(rig):
    from test_external_positions import external
    r=rig
    external(r,automatic=True)
    row=r.service._active_orders()[0]
    with db.session(r.path) as conn:
        conn.execute('UPDATE managed_orders SET auto_exit=0,breakeven_enabled=0,profit_lock_enabled=0,'
            'levels_customized=1,risk_revision=0 WHERE id=?',(row['id'],))
        conn.commit()
    sync(r)
    armed=r.service._active_order(row['id'])
    assert armed['auto_exit']==armed['breakeven_enabled']==armed['profit_lock_enabled']==1
    with db.session(r.path) as conn:
        conn.execute('UPDATE managed_orders SET auto_exit=0,breakeven_enabled=0,profit_lock_enabled=0,'
            'levels_customized=1,risk_revision=risk_revision+1 WHERE id=?',(row['id'],))
        conn.commit()
    sync(r)
    unchanged=r.service._active_order(row['id'])
    assert unchanged['auto_exit']==unchanged['breakeven_enabled']==unchanged['profit_lock_enabled']==0


def test_existing_sdk_cover_repair_precedes_position_authority_with_real_lot_details(rig):
    from test_position_reconciliation import enter
    import pandas as pd
    r=rig
    original=r.broker.place_order
    def identified(*a,**k):
        trade=original(*a,**k)
        trade.order.seqno=trade.order.id+'-seq';trade.order.ordno=trade.order.id+'-ord'
        return trade
    r.broker.place_order=identified
    positions=r.broker.list_positions
    def indexed(*a,**k):
        result=positions(*a,**k)
        for item in result: item.id=0
        return result
    r.broker.list_positions=indexed
    r.broker.list_position_detail=lambda *a,**k: [NS(code=r.broker.contract.code,direction='Buy',
        date='20261030',quantity=2,entry_quantity=2,price=20000,currency='TWD',
        dseq=r.broker.trades[0].order.ordno)] if r.broker.position else []
    opened=enter(r,'sdk-open')
    r.runtime.step()
    assert r.service._broker_ready,(r.service._reconcile_error,r.service._reconcile_diagnostic)
    r.now[0]+=pd.Timedelta(seconds=1)
    from test_independent_trade import request
    request(r,'sdk-cover',payload=dict(contract_code='TMF209912',action='Sell',quantity=2,
        price=0,price_type='MKT',order_type='IOC',simulation=True,confirmed=True))
    r.runtime.step()
    result=r.client.get('/api/commands/sdk-cover').json()
    assert result['state']=='succeeded',result.get('result')
    covered=result['result']['id']
    r.runtime.step()
    assert r.service._broker_ready,r.service._reconcile_error
    assert not r.service._active_order(opened)['active']
    assert not r.service._active_order(covered)['active']
    assert r.service._active_order(opened)['exit_trade_id']==r.service._active_order(covered)['entry_trade_id']
