"""Offline end-to-end core ownership and explicit manual-close regressions."""
import json
from types import SimpleNamespace as NS

import pandas as pd
import pytest

import db
import session_bars as sb
from test_independent_trade import rig
from test_mock_runtime import replay
from trading import RiskConflict
from position_manager import remaining, save_core


def setup_core(r, monkeypatch, side='Buy'):
    # The initial published snapshot may have cached the fixture's ATR before
    # a test replaces its indicator source. Start the mocked profile afresh.
    r.service.positions._core_atr_cache = None
    direction=1 if side=='Buy' else -1
    stop=19000 if direction==1 else 21000
    state={'value':stop,'direction':direction,'source_time':'2026-10-30 07:45:00',
           'available_at':'2026-10-30 08:45:00','code':'TMF209912'}
    monkeypatch.setattr(r.service.positions,'supertrend',lambda code:dict(state,code=code))
    r.service.settings_path.write_text(json.dumps({'auto_exit_enabled':False,
        'core_position':{'profit_lock_trigger_points':1000,'profit_lock_giveback_ratio':.5}}),encoding='utf-8')
    return state


def place(r, identity='entry', role='swing', side='Buy', quantity=1):
    response=r.client.post('/api/commands',json={'id':identity,'name':'place_order','payload':{
        'contract_code':'TMF209912','action':side,'quantity':quantity,'price':0,
        'price_type':'MKT','order_type':'IOC','simulation':True,'confirmed':True,'position_role':role}})
    assert response.status_code in {200,202},response.text
    r.runtime.step();r.runtime.step()
    command=r.client.get('/api/commands/'+identity).json()
    assert command['state']=='succeeded',command
    row=next((o for o in r.service.orders() if o['id']==command['result']['id']),command['result'])
    return row


def command(r, row, identity='close', name='close_position', **extra):
    payload={'position_revision':row['position_revision'],'confirmed':True,**extra}
    response=r.client.post('/api/commands',json={'id':identity,'name':name,'target':row['id'],'payload':payload})
    assert response.status_code in {200,202},response.text
    r.runtime.step();r.runtime.step()
    return r.client.get('/api/commands/'+identity).json()


def current(r, identity):
    return next(o for o in r.service.orders() if o['id']==identity)


@pytest.mark.parametrize('side',['Buy','Sell'])
def test_manual_wave_close_works_when_automatic_exit_disabled(rig,monkeypatch,side):
    r=rig;setup_core(r,monkeypatch,side)
    order=place(r,side=side)
    count=len(r.broker.trades)
    result=command(r,order)
    assert result['state']=='succeeded',result
    assert len(r.broker.trades)==count+1
    assert r.broker.position==0
    assert current(r,order['id'])['manageable_quantity']==0
    # Same persistent command ID is a read of the original result.
    assert command(r,order)['state']=='succeeded'
    assert len(r.broker.trades)==count+1


def test_new_core_has_own_stop_policy_and_can_be_manually_closed(rig,monkeypatch):
    r=rig;setup_core(r,monkeypatch)
    physical=place(r,role='core')
    core=current(r,physical['core_position_id'])
    assert core['stop_price']==19760 and core['target_price']==21200
    assert not core['breakeven_enabled'] and core['profit_lock_enabled']
    assert core['manageable_quantity']==1 and physical['manageable_quantity']==0
    assert core['profit_lock_trigger_points']==1000
    assert core['profit_lock_giveback_ratio']==.5
    result=command(r,core)
    assert result['state']=='succeeded',result
    assert r.broker.position==0
    assert current(r,core['id'])['manageable_quantity']==0
    assert r.service.positions.allocated()=={}


@pytest.mark.parametrize('side', ['Buy', 'Sell'])
@pytest.mark.parametrize('convert', [False, True])
def test_core_creation_and_conversion_ignore_supertrend_direction(rig, monkeypatch, side, convert):
    r = rig
    st = setup_core(r, monkeypatch, side)
    st['direction'] *= -1
    source = place(r, side=side, role='swing' if convert else 'core')
    if convert:
        result = command(r, source, name='set_position_role', identity='convert-opposite-trend',
                         supertrend_source_time=st['source_time'])
        assert result['state'] == 'succeeded', result
        identity = result['result']['id']
    else:
        identity = source['core_position_id']
    core = current(r, identity)
    assert core['position_role'] == 'core'
    assert core['stop_price'] == (source['stop_price'] if convert else 20000-(1 if side=='Buy' else -1)*240)
    assert core['supertrend']['direction'] == st['direction']
    assert core['target_price'] == 20000+(1 if side=='Buy' else -1)*1200
    assert len(r.broker.trades) == 1


@pytest.mark.parametrize('side', ['Buy', 'Sell'])
def test_pending_core_initializes_with_opposite_supertrend_direction(rig, monkeypatch, side):
    r = rig
    st = setup_core(r, monkeypatch, side)
    st['direction'] *= -1
    def unavailable(code):
        raise ValueError('no closed hour')
    monkeypatch.setattr(r.service.positions, 'supertrend', unavailable)
    source = place(r, role='core', side=side)
    identity = source['core_position_id']
    assert current(r, identity)['supertrend'] is None
    saved_stop = current(r, identity)['stop_price']
    monkeypatch.setattr(r.service.positions, 'supertrend', lambda code: dict(st, code=code))
    r.runtime.step()
    core = current(r, identity)
    assert core['supertrend']['direction'] == st['direction']
    assert '方向不同' in core['supertrend_error']
    assert core['stop_price'] == saved_stop


@pytest.mark.parametrize('side',['Buy','Sell'])
@pytest.mark.parametrize('opposite_trend', [False, True])
def test_core_initial_stop_still_rejects_crossed_price(rig, monkeypatch, side, opposite_trend):
    r = rig
    st = setup_core(r, monkeypatch, side)
    if opposite_trend:
        st['direction'] *= -1
    st['value'] = 21000 if side == 'Buy' else 19000
    place(r, side=side)
    with pytest.raises(ValueError, match='行情已越過 SuperTrend 停損'):
        r.service.positions.initial_stop('TMF_MOCK', side)
    assert len(r.broker.trades) == 1


@pytest.mark.parametrize('side',['Buy','Sell'])
def test_core_threshold_and_fifty_percent_peak_are_tick_driven(rig,monkeypatch,side):
    r=rig;setup_core(r,monkeypatch,side)
    physical=place(r,role='core',side=side)
    identity=physical['core_position_id'];direction=1 if side=='Buy' else -1
    for number,peak in enumerate([999,1000,1600]):
        r.update(str(r.now[0]+pd.Timedelta(seconds=1)),close=20000+direction*peak)
        r.runtime.step()
        core=current(r,identity)
        assert core['profit_lock_peak_points']==peak
        if number==0:
            assert core['profit_lock_price'] is None
        else:
            assert core['profit_lock_price']==20000+direction*peak*.5
    # A tighter SuperTrend cannot loosen an already installed tick lock.
    assert core['stop_price']==20000+direction*800


def test_core_policy_error_keeps_last_complete_valid_configuration(rig,monkeypatch):
    r=rig;setup_core(r,monkeypatch)
    p=r.service.positions
    assert p.policy().trigger_points==1000
    r.service.settings_path.write_text('{"core_position":{"profit_lock_trigger_points":900,"profit_lock_giveback_ratio":2}}')
    assert p.policy().trigger_points==1000 and p.config_error=='invalid_config'
    r.service.settings_path.write_text('{"core_position":{"profit_lock_trigger_points":1200,"profit_lock_giveback_ratio":0.4}}')
    assert p.policy().trigger_points==1200 and p.policy().retained_points(2000)==1200
    assert p.config_error is None


def test_existing_order_conversion_starts_new_peak_preserves_active_protection(rig,monkeypatch):
    r=rig;setup_core(r,monkeypatch)
    order=place(r)
    with db.session(r.path) as c:
        c.execute('UPDATE managed_orders SET profit_lock_peak_points=1600,profit_lock_price=20100,stop_price=20100 WHERE id=?',(order['id'],))
        c.commit()
    result=command(r,current(r,order['id']),name='set_position_role',identity='convert')
    assert result['state']=='succeeded',result
    core=current(r,result['result']['id'])
    assert core['stop_price']>=20100
    assert core['profit_lock_peak_points']==0
    assert core['target_price'] == 21200


def test_core_trailing_freezes_on_missing_history_without_disabling_tick_lock(rig,monkeypatch):
    r=rig;st=setup_core(r,monkeypatch)
    p=place(r,role='core');identity=p['core_position_id']
    st['value']=20000
    r.runtime.step()
    assert current(r,identity)['stop_price']==19880
    st['value']=19200
    r.runtime.step()
    assert current(r,identity)['stop_price']==19880
    def unavailable(code): raise ValueError('closed hour missing')
    monkeypatch.setattr(r.service.positions,'supertrend',unavailable)
    r.update(str(r.now[0]+pd.Timedelta(seconds=1)),close=21000)
    r.runtime.step()
    core=current(r,identity)
    assert core['supertrend_error']=='closed hour missing'
    assert core['stop_price']==20500


def test_manual_close_unknown_blocks_repeated_and_other_same_side_closes(rig,monkeypatch):
    r=rig;setup_core(r,monkeypatch)
    a=place(r);b=place(r,identity='entry-b')
    def lost(*args,**kwargs): raise TimeoutError('sensitive transport detail')
    monkeypatch.setattr(r.service._api,'place_order',lost)
    result=command(r,a)
    assert result['state']=='unknown',result
    count=len(r.broker.trades)
    again=command(r,current(r,b['id']),identity='close-b')
    assert again['state']!='succeeded'
    assert len(r.broker.trades)==count
    assert r.service.positions.attempts()[0]['state']=='unknown'


def test_stale_quantity_confirmation_is_rejected_without_a_cover(rig,monkeypatch):
    r=rig;setup_core(r,monkeypatch)
    row=place(r)
    result=command(r,row,position_revision='outdated')
    assert result['state']=='failed' and result['http_status']==409
    assert len(r.broker.trades)==1


def test_partial_ioc_needs_new_explicit_operation(rig,monkeypatch):
    r=rig;setup_core(r,monkeypatch)
    row=place(r,quantity=2)
    original=r.broker._match
    def partial(trade):
        if str(trade.order.octype)=='Cover':
            trade.status.status='Cancelled';trade.status.deal_quantity=1
            trade.status.deals=[NS(seq='partial',quantity=1,price=r.broker.price,datetime=r.now[0])]
            trade.status.average_price=r.broker.price;r.broker.position-=1
        else: original(trade)
    monkeypatch.setattr(r.broker,'_match',partial)
    result=command(r,row)
    assert result['state']=='succeeded',result
    assert r.broker.position==1 and len(r.broker.trades)==2
    for _ in range(3):r.runtime.step()
    assert len(r.broker.trades)==2
    assert current(r,row['id'])['manageable_quantity']==1
    monkeypatch.setattr(r.broker,'_match',original)
    assert command(r,current(r,row['id']),identity='close-rest')['state']=='succeeded'
    assert r.broker.position==0 and len(r.broker.trades)==3


def test_confirmed_wave_close_reallocates_core_but_external_close_does_not(rig,monkeypatch):
    r=rig;setup_core(r,monkeypatch)
    a=place(r,role='core');b=place(r,identity='wave')
    p=r.service.positions;core=p.cores()[0]
    # Emulate verified broker authority: the wave exit actually consumed the
    # original core lot. This is NOT the SDK/mocked order selection assumption.
    monkeypatch.setattr(p,'offline_book',lambda:False)
    with db.session(r.path) as c:
        c.execute('UPDATE managed_orders SET exit_filled_quantity=1,active=0 WHERE id=?',(a['id'],));c.commit()
    attempt=dict(id='verified-wave-exit',position_id=b['id'],code=r.service.code,simulation=1,
        contract_code=core['contract_code'],action='Buy',position_role='swing',reason='manual',quantity=1,
        state='Filled',broker_trade_id='known-cover',filled_quantity=1,settled_quantity=0,average_price=20010,
        before={a['id']:1,b['id']:1},source_filled={a['id']:1,b['id']:1},source_ids=[b['id']],
        account_key=p.account_key(),created_at=str(r.now[0]),avg_fill_price=20000)
    p._save_attempt(attempt,insert=True)
    p.reconcile({},authoritative=True)
    after=p.resolve(core['id'])
    assert after['manageable_quantity']==1 and after['avg_fill_price']==20000
    assert after['broker_backing_lots'][0]['order_id']==b['id']
    assert p.wave_quantity(r.service._active_order(b['id']))==0
    # A later App close must not reuse the old wave-reallocation permission.
    with db.session(r.path) as c:
        c.execute('UPDATE managed_orders SET exit_filled_quantity=1,active=0 WHERE id=?',(b['id'],));c.commit()
    p.reconcile({},authoritative=True)
    assert p.resolve(core['id'])['manageable_quantity']==0
    assert p.allocated()=={}


def test_core_batch_does_not_lose_intermediate_retracement_or_invent_exit_price(rig,monkeypatch):
    from test_tick_exits import tape,history_missing
    r=rig;setup_core(r,monkeypatch)
    original=place(r,role='core');identity=original['core_position_id']
    r.service.settings_path.write_text('{"auto_exit_enabled":true}')
    r.update('2026-10-30 09:02:05',tick=21100)
    history_missing(r)
    tape(r,[21000,21600,20799,21100])
    r.runtime.step();r.runtime.step()
    core=current(r,identity)
    assert not core['active'] and len(r.broker.trades)==2
    assert core['profit_lock_peak_points']==1600
    assert core['profit_lock_price']==20800
    assert core['avg_exit_price']==21100  # actual broker fill, not 20799 trigger


def test_core_tick_backlog_consumes_256_then_continues_without_jumping_latest(rig,monkeypatch):
    from test_tick_exits import tape
    r=rig;setup_core(r,monkeypatch)
    original=place(r,role='core');identity=original['core_position_id']
    r.service.settings_path.write_text('{"auto_exit_enabled":true}')
    r.update('2026-10-30 09:02:05',tick=21100)
    tape(r,[21000]*256+[21600,20799])
    r.runtime.step()
    assert len(r.broker.trades)==1
    assert current(r,identity)['profit_lock_peak_points']==1000
    r.runtime.step();r.runtime.step()
    assert len(r.broker.trades)==2 and not current(r,identity)['active']


def test_manual_close_ignores_historical_readiness_but_not_generation(rig,monkeypatch):
    from test_tick_exits import history_missing
    import market_health as mh
    r=rig;setup_core(r,monkeypatch)
    row=place(r)
    history_missing(r)
    path=r.path.parent/'.health'/r.path.name/'tick-fetcher.json'
    good=mh.read_health(path)
    mh.atomic_json(path,{**good,'generation':99})
    bad=command(r,row,identity='stale-generation')
    assert bad['state']!='succeeded' and len(r.broker.trades)==1
    mh.atomic_json(path,good)
    result=command(r,current(r,row['id']),identity='fresh-generation')
    assert result['state']=='succeeded' and r.broker.position==0


def test_logical_exit_and_allocation_roll_back_together_and_replay_once(rig,monkeypatch):
    import position_manager as pm
    r=rig;setup_core(r,monkeypatch)
    physical=place(r,role='core',quantity=2)
    p=r.service.positions;identity=physical['core_position_id']
    monkeypatch.setattr(p,'offline_book',lambda:False)
    with db.session(r.path) as c:
        c.execute('UPDATE managed_orders SET exit_filled_quantity=1 WHERE id=?',(physical['id'],));c.commit()
    core=p.resolve(identity)
    a=dict(id='atomic-exit',position_id=identity,code=r.service.code,simulation=1,
        contract_code=core['contract_code'],action='Buy',position_role='core',reason='manual',quantity=2,
        state='Cancelled',broker_trade_id='confirmed-partial',filled_quantity=1,settled_quantity=0,average_price=20100,
        before={physical['id']:2},source_filled={physical['id']:2},source_ids=[physical['id']],
        account_key=p.account_key(),created_at=str(r.now[0]),avg_fill_price=20000)
    p._save_attempt(a,insert=True)
    original=pm.save_core
    def fail(conn,row):
        if row['exit_filled_quantity']:
            raise OSError('simulated interrupted transaction')
        return original(conn,row)
    monkeypatch.setattr(pm,'save_core',fail)
    with pytest.raises(OSError):p.reconcile({},authoritative=True)
    assert p.resolve(identity)['manageable_quantity']==2
    assert p.attempts()[0]['settled_quantity']==0
    assert p.allocated()[physical['id']]==2
    monkeypatch.setattr(pm,'save_core',original)
    p.reconcile({},authoritative=True)
    p.reconcile({},authoritative=True)
    assert p.resolve(identity)['manageable_quantity']==1
    assert p.allocated()[physical['id']]==1 and not p.attempts()


def test_pending_core_entry_can_be_cancelled_by_its_strategy_id(rig,monkeypatch):
    r=rig;setup_core(r,monkeypatch)
    response=r.client.post('/api/commands',json={'id':'resting-core','name':'place_order','payload':{
        'contract_code':'TMF209912','action':'Buy','quantity':1,'price':19900,
        'price_type':'LMT','order_type':'ROD','simulation':True,'confirmed':True,'position_role':'core'}})
    assert response.status_code==202
    r.runtime.step();r.runtime.step()
    core=r.service.positions.cores()[0]
    assert core['filled_quantity']==0
    response=r.client.post('/api/commands',json={'id':'cancel-core','name':'cancel_entry','target':core['id']})
    r.runtime.step();r.runtime.step()
    result=r.client.get('/api/commands/cancel-core').json()
    assert result['state']=='succeeded',result
    assert not current(r,core['id'])['active'] and r.broker.position==0


def test_real_supertrend_uses_month_history_and_never_an_unclosed_hour(rig,monkeypatch):
    r=rig;r.runtime.step()
    stamps=pd.date_range('2026-10-29 15:00',periods=840,freq='min')
    frame=pd.DataFrame({'minute_start':stamps,'open':range(10000,10840),'high':range(10001,10841),
        'low':range(9999,10839),'close':range(10000,10840),'volume':1,'amount':1})
    with db.session(r.path) as c:db.upsert_minute_bars(c,'TMF209912',sb.add_sessions(frame))
    st=r.service.positions.supertrend('TMF_MOCK')
    assert st['code']=='TMF209912' and st['value']<12000
    assert st['source_time']=='2026-10-30 04:00:00'
    day=frame.iloc[:60].copy();day['minute_start']=pd.date_range('2026-10-30 08:45',periods=60,freq='min')
    with db.session(r.path) as c:db.upsert_minute_bars(c,'TMF209912',sb.add_sessions(day))
    r.now[0]=pd.Timestamp('2026-10-30 09:44:59')
    assert r.service.positions.supertrend('TMF_MOCK')['source_time']==st['source_time']
    r.now[0]=pd.Timestamp('2026-10-30 09:45:03')
    assert r.service.positions.supertrend('TMF_MOCK')['source_time']=='2026-10-30 08:45:00'
    with db.session(r.path) as c:
        c.execute("DELETE FROM minute_bars WHERE code='TMF209912' AND minute_start='2026-10-30 09:00:00'");c.commit()
    with pytest.raises(ValueError,match='不完整'):
        r.service.positions.supertrend('TMF_MOCK')


@pytest.mark.parametrize('fast', [False, True])
def test_month_supertrend_uses_confirmed_no_trade_coverage_and_invalidates_evidence(rig, monkeypatch, fast):
    from test_indicator_coverage import calendar_document
    import market_health as mh
    r = rig
    r.runtime.step()  # establish the configured month-contract alias
    r.now[0] = pd.Timestamp('2026-11-19 11:30:17')
    r.service._calendar = mh.SessionCalendar(calendar_document('TMF209912'))
    stamps = pd.date_range('2026-11-18 15:00', '2026-11-19 04:59', freq='min').append(
        pd.date_range('2026-11-19 08:45', '2026-11-19 11:29', freq='min'))
    frame = sb.add_sessions(pd.DataFrame(dict(minute_start=stamps, open=10000., high=10100.,
        low=9900., close=10000., volume=1., amount=10000.)))
    frame = frame[frame.minute_start != pd.Timestamp('2026-11-19 09:02')].copy()
    with db.session(r.path) as conn:
        conn.execute("DELETE FROM minute_bars WHERE code='TMF209912'")
        conn.execute("DELETE FROM hourly_bars WHERE code='TMF209912'")
        db.upsert_minute_bars(conn, 'TMF209912', frame)
        if fast:
            import monitor
            hours = sb.minute_bars_to_hourly(frame)
            db.upsert_hourly_bars(conn, 'TMF209912', hours, monitor.last_closed_index(hours, r.now[0]))
            db.mark_dashboard_derived(conn, 'TMF209912', db.chart_versions(conn, 'TMF209912')[0], frame, hours)
    if fast:
        monkeypatch.setattr(db, 'load_minute_bars', lambda *a, **kw: pytest.fail('fast path loaded full history'))
    st = r.service.positions.supertrend('TMF_MOCK')
    assert st['code'] == 'TMF209912' and st['source_time'] == '2026-11-19 09:45:00'
    # Removing the evidence invalidates the cached success without a price edit.
    document = calendar_document('OTHER')
    r.service._calendar = mh.SessionCalendar(document)
    with pytest.raises(ValueError, match='暖機或缺口'):
        r.service.positions.supertrend('TMF_MOCK')


def test_closing_core_preserves_companion_wave_economics_and_manual_target(rig,monkeypatch):
    r=rig;setup_core(r,monkeypatch)
    a=place(r,role='core')
    r.update('2026-10-30 09:02:04',close=20100)
    b=place(r,identity='wave')
    p=r.service.positions;core=p.resolve(a['core_position_id'])
    saved=(b['avg_fill_price'],b['stop_price'],b['target_price'])
    monkeypatch.setattr(p,'offline_book',lambda:False)
    with db.session(r.path) as c:
        c.execute('UPDATE managed_orders SET exit_filled_quantity=1,active=0 WHERE id=?',(b['id'],));c.commit()
    aexit=dict(id='confirmed-core-exit',position_id=core['id'],code=r.service.code,simulation=1,
        contract_code=core['contract_code'],action='Buy',position_role='core',reason='manual',quantity=1,
        state='Filled',broker_trade_id='broker-core-cover',filled_quantity=1,settled_quantity=0,average_price=20100,
        before={a['id']:1,b['id']:1},source_filled={a['id']:1,b['id']:1},source_ids=[a['id']],
        account_key=p.account_key(),created_at=str(r.now[0]),avg_fill_price=20000)
    p._save_attempt(aexit,insert=True);p.reconcile({},authoritative=True)
    wave=p.resolve(b['id'])
    assert (wave['avg_fill_price'],wave['stop_price'],wave['target_price'])==saved
    assert wave['manageable_quantity']==1 and wave['broker_backing_lots'][0]['order_id']==a['id']
    assert p.resolve(core['id'])['manageable_quantity']==0
    result=r.service.update_risk_settings(b['id'],curve_id=None,stop_price=20050,target_price=20400,
        breakeven_enabled=True,profit_lock_enabled=True,risk_revision=wave['risk_revision'])
    assert result['stop_price']==20050
    assert r.service._active_order(a['id'])['stop_price']!=20050  # broker book is not rewritten


def test_partial_entry_cancellation_includes_late_core_fills_before_cover(rig,monkeypatch):
    r=rig;setup_core(r,monkeypatch)
    a=place(r,role='core',quantity=2);p=r.service.positions
    core=p.lookup(a['core_position_id'])
    trade=r.broker.trades[0]
    trade.status.status='PartFilled';trade.status.deal_quantity=1
    trade.status.deals=[NS(seq='first-fill',quantity=1,price=20000,datetime=r.now[0])]
    r.broker.position=1
    with db.session(r.path) as c:
        c.execute('UPDATE managed_orders SET filled_quantity=1,entry_status=? WHERE id=?',('PartFilled',a['id']))
        core.update(filled_quantity=1,source_filled_seen=1,entry_status='PartFilled')
        save_core(c,core)
        c.execute('UPDATE core_allocations SET quantity=1 WHERE core_id=?',(core['id'],));c.commit()
    def late_cancel(trade):
        trade.status.status='Filled';trade.status.deal_quantity=2
        trade.status.deals=[NS(seq='both-fills',quantity=2,price=20000,datetime=r.now[0])]
        r.broker.position=2
        return trade
    monkeypatch.setattr(r.service._api,'cancel_order',late_cancel)
    result=command(r,current(r,core['id']))
    assert result['state']=='succeeded',result
    r.runtime.step();r.runtime.step()
    assert len(r.broker.trades)==2
    assert r.broker.trades[-1].order.quantity==2
    assert r.broker.position==0 and current(r,core['id'])['manageable_quantity']==0


@pytest.mark.parametrize('role',['swing','core'])
def test_dashboard_mock_close_is_durable_confirmed_and_updates_paused_replay(replay,monkeypatch,role):
    runtime,client=replay
    runtime.settings_path.write_text('{"auto_exit_enabled":false}')
    price=runtime.broker.price
    monkeypatch.setattr(runtime.service.positions,'supertrend',lambda code:dict(
        code=code,value=price-500,direction=1,source_time='2026-10-05 08:45:00',available_at='2026-10-05 09:45:00'))
    response=client.post('/api/trading/orders',json=dict(contract_code=runtime.broker.contract.symbol,
        action='Buy',quantity=1,price=0,price_type='MKT',order_type='IOC',simulation=True,confirmed=True,position_role=role))
    assert response.status_code==200,response.text
    order=next(o for o in client.get('/api/trading/orders').json() if o['position_role']==role and o['manageable_quantity']==1)
    path='/api/trading/positions/'+order['id']+'/close'
    payload=dict(position_revision=order['position_revision'],confirmed=True)
    assert client.post(path,json=payload).status_code==400
    response=client.post(path,json=payload,headers={'Idempotency-Key':'ui-close'})
    assert response.status_code==200,response.text
    assert runtime.broker.position==0 and not runtime.playing
    assert len(runtime.broker.trades)==2
    assert client.post(path,json=payload,headers={'Idempotency-Key':'ui-close'}).status_code==200
    assert len(runtime.broker.trades)==2
    assert client.get('/api/trading/commands/ui-close').json()['state']=='succeeded'


def test_conversion_preview_change_conflicts_before_altering_position(rig,monkeypatch):
    r=rig;setup_core(r,monkeypatch)
    row=place(r)
    result=command(r,row,name='set_position_role',identity='preview-changed',
        expected_stop_price=19001,supertrend_source_time='2026-10-30 07:45:00')
    assert result['state']=='failed' and result['http_status']==409
    assert not r.service.positions.cores()
    assert current(r,row['id'])['position_role']=='swing'


def test_companion_wave_can_be_upgraded_without_changing_its_stable_id(rig,monkeypatch):
    r=rig;setup_core(r,monkeypatch)
    place(r,role='core')
    row=place(r,identity='wave-to-convert')
    assert row['strategy_managed'] and row['position_role']=='swing'
    result=command(r,row,name='set_position_role',identity='upgrade-wave')
    assert result['state']=='succeeded',result
    changed=current(r,row['id'])
    assert changed['position_role']=='core' and changed['profit_lock_trigger_points']==1000
    assert changed['target_price']==21200 and changed['manageable_quantity']==1


@pytest.mark.parametrize('role',['swing','core'])
def test_pending_close_disables_risk_changes_for_both_roles(rig,monkeypatch,role):
    r=rig;setup_core(r,monkeypatch)
    source=place(r,role=role)
    identity=source.get('core_position_id') or source['id']
    original=r.broker._match
    def pending(trade):
        if str(trade.order.octype)!='Cover':original(trade)
    monkeypatch.setattr(r.broker,'_match',pending)
    result=command(r,current(r,identity))
    assert result['state']=='succeeded',result
    order=current(r,identity)
    with pytest.raises(RiskConflict):
        r.service.update_risk_settings(identity,curve_id=None,stop_price=order['stop_price'],
            target_price=order['target_price'],breakeven_enabled=bool(order['breakeven_enabled']),
            profit_lock_enabled=True,risk_revision=order['risk_revision'])
    assert len(r.broker.trades)==2 and r.broker.position==1


def test_remaining_wave_conversion_does_not_copy_previous_exit_average(rig,monkeypatch):
    r=rig;setup_core(r,monkeypatch)
    wave=place(r,quantity=2)
    original=r.broker._match
    def partial(trade):
        if str(trade.order.octype)=='Cover':
            trade.status.status='Cancelled';trade.status.deal_quantity=1
            trade.status.deals=[NS(seq='first-exit',quantity=1,price=20020,datetime=r.now[0])]
            r.broker.position-=1
        else:original(trade)
    monkeypatch.setattr(r.broker,'_match',partial)
    assert command(r,wave)['state']=='succeeded'
    wave=current(r,wave['id'])
    assert wave['manageable_quantity']==1 and wave['avg_exit_price']==20020
    result=command(r,wave,name='set_position_role',identity='convert-remaining')
    assert result['state']=='succeeded',result
    core=current(r,result['result']['id'])
    assert core['manageable_quantity']==1 and core['exit_filled_quantity']==0
    assert core['avg_exit_price'] is None


@pytest.mark.parametrize('side,direction',[('Buy',1),('Sell',-1)])
@pytest.mark.parametrize('opposite_trend', [False, True])
def test_curve_core_role_survives_arming_and_waits_for_closed_minute(rig,monkeypatch,side,direction,opposite_trend):
    r=rig;st=setup_core(r,monkeypatch,side)
    if opposite_trend:
        st['direction'] *= -1
    with db.session(r.path) as conn:
        bars=db.load_minute_bars(conn,'TMFR1')
        anchors=[dict(time=int(at.timestamp()),price=20000) for at in bars['minute_start'].iloc[[-5,-3,-1]]]
        curve=db.insert_trendline(conn,'TMFR1',anchors,kind='curve',timeframe='1m')
    response=r.client.post('/api/commands',json=dict(id='arm-core',name='arm_curve',payload=dict(
        curve_id=curve,contract_code='TMF209912',quantity=1,simulation=True,confirmed=True,
        action=side,position_role='core')))
    assert response.status_code==202,response.text
    r.runtime.step()
    assert r.client.get('/api/commands/arm-core').json()['state']=='succeeded'
    assert r.service.curve_entry.snapshot()['position_role']=='core'
    r.update('2026-10-30 09:03:03',close=20000-direction,tick=20000+direction*500)
    r.runtime.step()
    assert not r.broker.trades
    r.update('2026-10-30 09:04:03',close=20000+direction)
    r.runtime.step();r.runtime.step()
    assert len(r.broker.trades)==1
    assert r.service.curve_entry.snapshot()['state']=='triggered'
    core=next(row for row in r.service.orders() if row['position_role']=='core')
    assert core['manageable_quantity']==1 and core['target_price']==core['avg_fill_price']+direction*1200
    assert core['profit_lock_trigger_points']==1000 and not core['breakeven_enabled']
