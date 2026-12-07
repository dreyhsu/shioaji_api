"""Per-core manual prices and slider policy, against the offline command API."""
import json

import pytest

import db
from position_manager import save_core
from test_independent_trade import rig
from test_core_positions import setup_core, place, current
from test_tick_exits import tape, history_missing


def edit(r, identity, command_id, *, confirmed=True, **changes):
    row = current(r, identity)
    payload = dict(curve_id=None, stop_price=row['stop_price'], target_price=row['target_price'],
                   breakeven_enabled=False, profit_lock_enabled=True,
                   risk_revision=row['risk_revision'], confirmed=confirmed)
    payload.update(changes)
    response = r.client.post('/api/commands', json=dict(id=command_id, name='update_risk', target=identity, payload=payload))
    assert response.status_code in {200, 202}, response.text
    r.runtime.step(); r.runtime.step()
    return r.client.get('/api/commands/' + command_id).json()


@pytest.mark.parametrize('side,direction', [('Buy',1), ('Sell',-1)])
@pytest.mark.parametrize('ratio', [.3, .7, .8])
def test_slider_policy_controls_actual_tick_exit_and_isolates_other_core(rig, monkeypatch, side, direction, ratio):
    r = rig
    setup_core(r, monkeypatch, side)
    monkeypatch.setattr(r.service, '_risk_context', lambda code: (300., None))
    a = place(r, role='core', side=side)['core_position_id']
    b = place(r, identity='other-core', role='core', side=side)['core_position_id']
    assert current(r,a)['profit_lock_giveback_ratio'] == .5
    result = edit(r,a,'slider',core_profit_lock_giveback_ratio=ratio)
    assert result['state'] == 'succeeded', result
    assert current(r,a)['profit_lock_giveback_ratio'] == ratio
    assert current(r,b)['profit_lock_giveback_ratio'] == .5
    r.update('2026-10-30 09:02:05', tick=20000+direction*1000)
    tape(r,[20000+direction*1000])
    r.runtime.step()
    lock = 20000+direction*1000*(1-ratio)
    assert current(r,a)['profit_lock_price'] == pytest.approx(lock)
    r.service.settings_path.write_text('{"auto_exit_enabled":true}')
    r.update('2026-10-30 09:02:06', tick=lock)
    history_missing(r)
    r.runtime.step(); r.runtime.step()
    assert not current(r,a)['active']
    assert current(r,a)['close_attempt']['reason'] == 'stop'


@pytest.mark.parametrize('side,direction', [('Buy',1), ('Sell',-1)])
def test_edit_active_retracement_rebases_only_after_confirmation_and_retains_peak(rig, monkeypatch, side, direction):
    r = rig
    setup_core(r, monkeypatch, side)
    monkeypatch.setattr(r.service, '_risk_context', lambda code: (300., None))
    identity = place(r,role='core',side=side)['core_position_id']
    r.update('2026-10-30 09:02:05', tick=20000+direction*1000)
    tape(r,[20000+direction*1000])
    r.runtime.step()
    old = current(r,identity)
    assert old['profit_lock_price'] == 20000+direction*500
    result = edit(r,identity,'needs-confirmation',confirmed=False,core_profit_lock_giveback_ratio=.8)
    assert result['state'] == 'failed' and result['http_status'] == 409
    assert result['result']['detail']['code'] == 'confirmation_required'
    assert current(r,identity)['profit_lock_giveback_ratio'] == .5
    result = edit(r,identity,'confirm-slider',core_profit_lock_giveback_ratio=.8)
    assert result['state'] == 'succeeded', result
    saved = current(r,identity)
    assert saved['profit_lock_peak_points'] == 1000
    assert saved['profit_lock_price'] == 20000+direction*200
    assert saved['stop_price'] == 20000+direction*200
    r.update('2026-10-30 09:02:06',tick=20000+direction*400)
    r.runtime.step()
    assert current(r,identity)['stop_price'] == 20000+direction*200
    r.service.close()
    restored = r.create().positions.resolve(identity)
    assert restored['core_profit_lock_giveback_ratio'] == .8
    assert restored['profit_lock_peak_points'] == 1000
    with db.read_session(r.path) as conn:
        events = [json.loads(v[0]) for v in conn.execute(
            "SELECT document FROM position_events WHERE position_id=? AND event='core_risk_settings_updated'",(identity,))]
    assert len(events) == 1 and events[0]['loosened'] and events[0]['confirmed']


@pytest.mark.parametrize('side,direction', [('Buy',1), ('Sell',-1)])
def test_manual_prices_survive_atr_and_supertrend_updates_and_restart(rig, monkeypatch, side, direction):
    r = rig
    st = setup_core(r,monkeypatch,side)
    identity = place(r,role='core',side=side)['core_position_id']
    stop,target = 20000-direction*500,20000+direction*1600
    result = edit(r,identity,'manual',stop_price=stop,target_price=target)
    assert result['state'] == 'succeeded', result
    st['value'] = 20000
    r.update('2026-10-30 09:03:03')
    r.runtime.step()
    saved = current(r,identity)
    assert saved['stop_price'] == stop and saved['target_price'] == target
    assert saved['core_stop_manual'] and saved['core_target_manual']
    assert saved['core_supertrend_enabled'] is False
    r.service.close()
    restored = r.create().positions.resolve(identity)
    assert restored['stop_price'] == stop and restored['target_price'] == target


def test_new_request_fields_preserve_old_command_identity_and_reject_invalid_numbers():
    from trade import Command
    from pydantic import ValidationError
    payload = dict(curve_id=None,stop_price=19000,target_price=21200,breakeven_enabled=False,risk_revision=1)
    legacy = Command(id='legacy',name='update_risk',target='position',payload=payload).validated()
    assert not any(key.startswith('core_') for key in legacy)
    for value in [-.1,1.1,float('inf'),float('nan'),True,'0.8']:
        with pytest.raises((ValueError,ValidationError)):
            Command(id='invalid',name='update_risk',target='position',payload=dict(
                payload,core_profit_lock_giveback_ratio=value)).validated()


def test_existing_core_without_separate_base_can_rebase_using_its_saved_stop_history(rig, monkeypatch):
    r = rig
    setup_core(r,monkeypatch)
    monkeypatch.setattr(r.service,'_risk_context',lambda code:(300.,None))
    identity = place(r,role='core')['core_position_id']
    r.update('2026-10-30 09:02:05',tick=21000)
    r.runtime.step()
    row = r.service.positions.resolve(identity)
    row.pop('core_base_stop_price',None)
    with db.session(r.path) as conn:
        save_core(conn,row)
        conn.commit()
    result = edit(r,identity,'old-core-slider',core_profit_lock_giveback_ratio=.8)
    assert result['state'] == 'succeeded', result
    assert current(r,identity)['stop_price'] == 20200


def test_slider_can_be_saved_while_atr_and_fixed_prices_are_pending(rig,monkeypatch):
    r = rig
    setup_core(r,monkeypatch)
    monkeypatch.setattr(r.service,'_risk_context',lambda code:(_ for _ in ()).throw(RuntimeError('pending ATR')))
    identity = place(r,role='core')['core_position_id']
    assert current(r,identity)['stop_price'] is None
    result = edit(r,identity,'pending-slider',core_profit_lock_giveback_ratio=.7)
    assert result['state'] == 'succeeded', result
    row = current(r,identity)
    assert row['profit_lock_giveback_ratio'] == .7
    assert row['stop_price'] is None and row['target_price'] is None


def test_slider_command_replay_conflict_and_stale_revision(rig,monkeypatch):
    r = rig
    setup_core(r,monkeypatch)
    identity = place(r,role='core')['core_position_id']
    original = current(r,identity)
    result = edit(r,identity,'durable-slider',core_profit_lock_giveback_ratio=.7)
    assert result['state'] == 'succeeded', result
    saved = current(r,identity)
    document = dict(id='durable-slider',**json.loads(result['request']))
    replay = r.client.post('/api/commands',json=document)
    assert replay.status_code in {200,202} and replay.json()['state'] == 'succeeded'
    assert current(r,identity)['risk_revision'] == saved['risk_revision']
    document['payload']['core_profit_lock_giveback_ratio'] = .8
    assert r.client.post('/api/commands',json=document).status_code == 409
    stale = edit(r,identity,'stale-slider',risk_revision=original['risk_revision'],core_profit_lock_giveback_ratio=.3)
    assert stale['state'] == 'failed' and stale['http_status'] == 409
    assert current(r,identity)['profit_lock_giveback_ratio'] == .7


@pytest.mark.parametrize('ratio', [0.,1.])
def test_slider_endpoints_are_valid_per_core_settings(rig,monkeypatch,ratio):
    r = rig
    setup_core(r,monkeypatch)
    identity = place(r,role='core')['core_position_id']
    result = edit(r,identity,'endpoint',core_profit_lock_giveback_ratio=ratio)
    assert result['state'] == 'succeeded', result
    assert current(r,identity)['profit_lock_giveback_ratio'] == ratio
