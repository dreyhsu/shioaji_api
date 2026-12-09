"""Opt-in box mode, real monthly tick tapes, persisted rules and safe exits."""
import json

import pandas as pd
import pytest

import db
from box_exit import advance, boundary, defaults
from test_independent_trade import rig
from test_tick_exits import position, tape, history_missing
from test_core_positions import place, setup_core
from trading import RiskConflict
from trading_models import BoxExitIn


@pytest.mark.parametrize('saved_trade', ['entry-1', 'other', None])
def test_box_strategy_account_after_scheduled_logout(monkeypatch, saved_trade):
    from contextlib import contextmanager
    from types import SimpleNamespace
    from position_manager import PositionManager

    class Connection:
        def execute(self, sql, params):
            assert 'broker_order_identities' in sql and params == ('order-1',)
            return self

        def fetchone(self):
            return dict(account_key='original-account', broker_trade_id=saved_trade) if saved_trade else None

    @contextmanager
    def read_session(path):
        yield Connection()

    monkeypatch.setattr(db, 'read_session', read_session)
    manager = PositionManager(SimpleNamespace(_api=None, db_path='unused'))
    source = dict(id='order-1', entry_trade_id='entry-1')
    if saved_trade == 'entry-1':
        assert manager.source_account_key(source) == 'original-account'
    else:
        with pytest.raises(RiskConflict, match='帳戶證據'):
            manager.source_account_key(source)


def geometry(side='Sell', **extra):
    return dict(contract_code='TMF_MOCK', top=20080 if side=='Sell' else 20050,
        bottom=19950 if side=='Sell' else 19920, start_time=1793347200, end_time=1793348100,
        timeframe='15m', retest_percent=None, **extra)


def test_box_save_after_logout_uses_saved_identity_without_login(rig):
    r = rig
    original = position(r, 'Sell')
    account = r.service.positions.account_key()
    with db.session(r.path) as conn:
        conn.execute('INSERT OR REPLACE INTO broker_order_identities VALUES (?,?,?,?,?,?,?)',
            (original['id'], original['entry_trade_id'], account, 'saved-seq',
             '2026-10-30', str(r.now[0]), 'saved-ord'))
        conn.commit()
    r.service._api = None
    saved = save(r, original)
    assert saved['take_profit_mode'] == 'box'
    assert saved['risk_revision'] == original['risk_revision'] + 1
    assert r.service._api is None
    assert len(r.broker.trades) == 1


def save(r, order, box=None, **extra):
    return r.service.update_risk_settings(order['id'], curve_id=None, stop_price=order['stop_price'],
        target_price=None, breakeven_enabled=True, profit_lock_enabled=True,
        risk_revision=order['risk_revision'], take_profit_mode='box',
        box_exit=box or geometry(order['action']), **extra)


@pytest.mark.parametrize('side,price', [('Sell',40571),('Buy',40687)])
def test_box_height_percent_and_contract_tick_rounding(side, price):
    row=dict(action=side,contract_tick=1,box_exit=dict(top=40800,bottom=40458,retest_percent=33))
    assert boundary(row)==price


@pytest.mark.parametrize('bad', [dict(top=100,bottom=100),dict(top=99,bottom=100),
    dict(retest_percent=-1),dict(retest_percent=101),dict(retest_percent=float('nan')),
    dict(start_time=2,end_time=1)])
def test_invalid_geometry_is_rejected(bad):
    with pytest.raises(ValueError): BoxExitIn.model_validate({**geometry(),**bad})


def test_default_percent_fallback_and_no_default_mode_change(rig):
    r=rig
    order=position(r,'Sell')
    assert order['take_profit_mode']=='standard' and order['box_exit'] is None
    original=(order['target_price'],order['breakeven_enabled'],order['profit_lock_enabled'])
    r.service.settings_path.write_text(json.dumps({'box_exit':{'retest_percent':40}}))
    assert defaults(r.service)['retest_percent']==40
    r.service.settings_path.write_text(json.dumps({'box_exit':{'retest_percent':101}}))
    assert defaults(r.service)==dict(retest_percent=40.,config_error='invalid_config')
    after=r.service.orders()[0]
    assert (after['target_price'],after['breakeven_enabled'],after['profit_lock_enabled'])==original


@pytest.mark.parametrize('side', ['Buy','Sell'])
def test_box_mode_waits_for_breakout_and_exits_on_intermediate_retest_without_history(rig,side):
    r=rig
    order=position(r,side)
    saved=save(r,order)
    assert saved['box_exit']['retest_percent']==33
    assert not saved['breakeven_enabled'] and not saved['profit_lock_enabled']
    assert saved['stop_price']==order['stop_price'] and saved['target_price'] is None
    assert saved['curve_id'] is None
    r.update('2026-10-30 09:02:05',tick=20000)
    r.runtime.step()
    assert len(r.broker.trades)==1 and not r.service.positions.resolve(order['id'])['box_breakout_at']
    history_missing(r)
    beyond=19900 if side=='Sell' else 20100
    r.update('2026-10-30 09:02:06',tick=beyond)
    tape(r,[beyond,saved['box_exit_price'],beyond])
    r.runtime.step(); r.runtime.step()
    closed=r.service.positions.resolve(order['id'])
    assert len(r.broker.trades)==2 and closed['manageable_quantity']==0
    assert closed['box_breakout_at'] and closed['box_exit_hit_at']
    assert closed['avg_exit_price']==beyond  # broker price, never the trigger
    r.runtime.step()
    assert len(r.broker.trades)==2
    with db.read_session(r.path) as conn:
        event=json.loads(conn.execute('SELECT document FROM position_exit_attempts').fetchone()[0])
    assert event['reason']=='box'


def test_box_does_not_replay_pre_save_breakout_and_preserves_other_order(rig):
    r=rig
    first=position(r,'Sell')
    second=r.service.place_order(dict(contract_code='TMF209912',action='Sell',quantity=1,price=0,
        price_type='MKT',order_type='IOC',simulation=True,confirmed=True))
    r.runtime.step()
    tape(r,[19900,19993])  # older than the saved mode baseline
    r.now[0]+=pd.Timedelta(seconds=1)
    first=next(o for o in r.service.orders() if o['id']==first['id'])
    saved=save(r,first)
    r.update('2026-10-30 09:02:06',tick=20000)
    r.runtime.step()
    assert len(r.broker.trades)==2
    assert r.service.positions.lookup(saved['id'])['box_breakout_at'] is None
    other=r.service.positions.resolve(second['id'])
    assert other.get('take_profit_mode','standard')=='standard'
    assert other['breakeven_enabled'] and other['profit_lock_enabled']


@pytest.mark.parametrize('failure',['generation','stale'])
def test_box_mode_keeps_live_tick_health_gates(rig,failure):
    import market_health as mh
    r=rig
    saved=save(r,position(r,'Sell'))
    r.update('2026-10-30 09:02:05',tick=19900)
    tape(r,[19900,saved['box_exit_price'],19900])
    path=r.path.parent/'.health'/r.path.name/'tick-fetcher.json'
    health=mh.read_health(path)
    mh.atomic_json(path,{**health,**({'generation':99} if failure=='generation' else {'heartbeat_at':'2026-10-30 09:00:00'})})
    r.runtime.step()
    assert len(r.broker.trades)==1
    assert r.service.positions.lookup(saved['id'])['box_exit_hit_at'] is None


def test_original_stop_still_exits_before_box_breakout(rig):
    r=rig
    saved=save(r,position(r,'Sell'))
    r.update('2026-10-30 09:02:05',tick=saved['stop_price'])
    r.runtime.step();r.runtime.step()
    assert len(r.broker.trades)==2
    with db.read_session(r.path) as conn:
        assert json.loads(conn.execute('SELECT document FROM position_exit_attempts').fetchone()[0])['reason']=='stop'


def test_box_save_rejects_wrong_contract_looser_stop_and_stale_revision(rig):
    r=rig
    order=position(r,'Sell')
    with pytest.raises(ValueError,match='月份'):
        save(r,order,{**geometry(),'contract_code':'TMFR1'})
    with pytest.raises(ValueError,match='放寬'):
        r.service.update_risk_settings(order['id'],curve_id=None,stop_price=order['stop_price']+1,
            target_price=None,breakeven_enabled=False,risk_revision=order['risk_revision'],
            take_profit_mode='box',box_exit=geometry())
    saved=save(r,order)
    with pytest.raises(RiskConflict): save(r,order)
    assert saved['stop_price']==order['stop_price'] and len(r.broker.trades)==1


def test_box_config_armed_state_and_policy_survive_restart(rig):
    r=rig
    saved=save(r,position(r,'Sell'))
    r.update('2026-10-30 09:02:05',tick=19900)
    r.runtime.step()
    before=r.service.positions.lookup(saved['id'])
    assert before['box_breakout_at'] and not before['box_exit_hit_at']
    r.service.close()
    replacement=r.create()
    after=replacement.positions.lookup(saved['id'])
    for key in ('box_exit','box_breakout_at','stop_price','breakeven_enabled','profit_lock_enabled'):
        assert after[key]==before[key]


def test_core_can_explicitly_choose_box_without_atr_replacing_it(rig,monkeypatch):
    r=rig
    setup_core(r,monkeypatch,'Sell')
    source=place(r,role='core',side='Sell')
    core=r.service.positions.resolve(source['core_position_id'])
    saved=save(r,core)
    r.update('2026-10-30 09:02:05',tick=19900)
    r.runtime.step()
    after=r.service.positions.lookup(saved['id'])
    assert after['take_profit_mode']=='box' and after['target_price'] is None
    assert not after['profit_lock_enabled'] and after['stop_price']==core['stop_price']


def test_switch_back_restores_explicit_standard_mode_with_fresh_tick_baseline(rig):
    r=rig
    original=position(r,'Sell')
    saved=save(r,original)
    restored=r.service.update_risk_settings(saved['id'],curve_id=None,stop_price=saved['stop_price'],
        target_price=original['target_price'],breakeven_enabled=True,profit_lock_enabled=True,
        risk_revision=saved['risk_revision'],take_profit_mode='standard',
        breakeven_trigger_points=150,breakeven_offset_points=10)
    assert restored['take_profit_mode']=='standard' and restored['box_exit'] is None
    assert restored['target_price']==original['target_price']
    assert restored['breakeven_enabled'] and restored['profit_lock_enabled']
    assert restored['breakeven_trigger_points']==150 and restored['breakeven_offset_points']==10


def test_wave_to_core_conversion_preserves_explicit_box_mode(rig,monkeypatch):
    r=rig
    setup_core(r,monkeypatch,'Sell')
    source=place(r,side='Sell')
    saved=save(r,source)
    converted=r.service.set_position_role(saved['id'],position_revision=saved['position_revision'],confirmed=True)
    assert converted['position_role']=='core'
    assert converted['box_exit']==saved['box_exit']
    assert converted['take_profit_mode']=='box' and converted['target_price'] is None
    assert not converted['profit_lock_enabled'] and not converted['breakeven_enabled']


def test_box_command_is_durable_and_defaults_do_not_rewrite_saved_orders(rig):
    from trade import Command
    r=rig
    original=position(r,'Sell')
    payload=dict(curve_id=None,stop_price=original['stop_price'],target_price=None,
        breakeven_enabled=False,profit_lock_enabled=False,risk_revision=original['risk_revision'],
        take_profit_mode='box',box_exit=geometry())
    document=dict(id='box-save',name='update_risk',target=original['id'],payload=payload)
    assert r.client.post('/api/commands',json=document).status_code==202
    r.runtime.step()
    result=r.client.get('/api/commands/box-save').json()
    assert result['state']=='succeeded',result
    saved=r.service.positions.lookup(original['id'])
    assert saved['box_exit']['retest_percent']==33
    r.service.settings_path.write_text(json.dumps({'box_exit':{'retest_percent':80}}))
    replay=r.client.post('/api/commands',json=document)
    assert replay.status_code in {200,202} and replay.json()['state']=='succeeded'
    assert r.service.positions.lookup(original['id'])['risk_revision']==saved['risk_revision']
    assert r.service.positions.lookup(original['id'])['box_exit']['retest_percent']==33
    document['payload']['box_exit']['retest_percent']=80
    assert r.client.post('/api/commands',json=document).status_code==409
    old=dict(payload)
    old.pop('take_profit_mode');old.pop('box_exit')
    canonical=Command(id='old-save',name='update_risk',target=original['id'],payload=old).validated()
    assert 'take_profit_mode' not in canonical and 'box_exit' not in canonical
