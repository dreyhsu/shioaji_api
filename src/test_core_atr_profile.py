"""Locked core ATR profile, with offline broker and durable tick protection."""
import json

import pytest

import db
from position_manager import save_core
from test_independent_trade import rig
from test_core_positions import setup_core, place, current, command
from test_tick_exits import tape, history_missing


def test_optional_atr_preview_preserves_legacy_command_identity():
    from trade import Command
    original = Command(id='legacy-core', name='set_position_role', target='position',
                       payload={'position_revision':'revision', 'confirmed':True})
    assert 'expected_atr' not in original.validated()
    original.payload['expected_atr'] = 0
    assert original.validated()['expected_atr'] == 0


@pytest.mark.parametrize('side,direction', [('Buy', 1), ('Sell', -1)])
def test_locked_atr_and_buffer_survive_changes_and_restart(rig, monkeypatch, side, direction):
    r = rig
    st = setup_core(r, monkeypatch, side)
    source = place(r, role='core', side=side)
    identity = source['core_position_id']
    initial = current(r, identity)
    assert initial['atr'] == 120 and initial['core_atr_locked_at']
    assert initial['stop_price'] == 20000-direction*240
    assert initial['target_price'] == 20000+direction*1200
    monkeypatch.setattr(r.service, '_risk_context', lambda code: (500., None))
    st['value'] = 20000-direction*50
    r.update('2026-10-30 09:03:03')
    r.runtime.step()
    tightened = current(r, identity)
    assert tightened['atr'] == 120
    assert tightened['stop_price'] == 20000-direction*170
    assert tightened['target_price'] == initial['target_price']
    st['direction'] *= -1
    st['value'] = 20000+direction*500
    r.runtime.step()
    assert current(r, identity)['stop_price'] == tightened['stop_price']
    r.service.close()
    replacement = r.create()
    saved = replacement.positions.resolve(identity)
    monkeypatch.setattr(replacement, '_entry_atr', lambda: (_ for _ in ()).throw(AssertionError('locked ATR cannot be reread')))
    restored = replacement.positions.atr_core_levels(saved, lock_atr=True)
    assert restored['atr'] == 120 and restored['core_atr_locked_at'] == initial['core_atr_locked_at']
    assert restored['stop_price'] == tightened['stop_price']
    assert restored['target_price'] == initial['target_price']


def test_42092_short_conversion_preserves_tighter_stop_and_ignores_bullish_st(rig, monkeypatch):
    r = rig
    st = setup_core(r, monkeypatch, 'Sell')
    st.update(direction=1, value=41366.32)
    monkeypatch.setattr(r.service, '_risk_context', lambda code: (300., None))
    r.update('2026-10-30 09:02:04', close=42092)
    source = place(r, side='Sell')
    with db.session(r.path) as conn:
        conn.execute('UPDATE managed_orders SET stop_price=42577,target_price=40396,levels_customized=1 WHERE id=?', (source['id'],))
        conn.commit()
    result = command(r, current(r, source['id']), name='set_position_role', identity='convert-42092', expected_stop_price=42577)
    assert result['state'] == 'succeeded', result
    row = current(r, result['result']['id'])
    assert row['avg_fill_price'] == 42092 and row['position_role'] == 'core'
    assert row['atr'] == 300 and row['stop_price'] == 42577
    assert row['target_price'] == 39092
    assert row['profit_lock_peak_points'] == 0
    assert not row['breakeven_enabled'] and row['profit_lock_enabled']
    assert len(r.broker.trades) == 1
    replay = r.client.post('/api/commands', json={'id':'convert-42092', **json.loads(result['request'])})
    assert replay.status_code in {200, 202} and replay.json()['state'] == 'succeeded'
    assert len(r.service.positions.cores()) == 1


@pytest.mark.parametrize('side,direction', [('Buy', 1), ('Sell', -1)])
@pytest.mark.parametrize('reason,points', [('target', 1200), ('stop', -240)])
def test_each_core_tick_exit_works_without_historical_readiness(rig, monkeypatch, side, direction, reason, points):
    r = rig
    setup_core(r, monkeypatch, side)
    source = place(r, role='core', side=side)
    identity = source['core_position_id']
    r.service.settings_path.write_text(json.dumps({'auto_exit_enabled': True}), encoding='utf-8')
    r.update('2026-10-30 09:02:05', tick=20000+direction*points)
    history_missing(r)
    r.runtime.step(); r.runtime.step()
    row = current(r, identity)
    assert not row['active'] and row['close_attempt']['reason'] == reason
    assert len(r.broker.trades) == 2


@pytest.mark.parametrize('side,direction', [('Buy', 1), ('Sell', -1)])
def test_core_fifty_percent_retracement_exits_at_inclusive_threshold(rig, monkeypatch, side, direction):
    r = rig
    setup_core(r, monkeypatch, side)
    monkeypatch.setattr(r.service, '_risk_context', lambda code: (300., None))
    source = place(r, role='core', side=side)
    identity = source['core_position_id']
    r.service.settings_path.write_text('{"auto_exit_enabled":true}')
    r.update('2026-10-30 09:02:05', tick=20000+direction*500)
    tape(r, [20000+direction*1000, 20000+direction*500])
    history_missing(r)
    r.runtime.step(); r.runtime.step()
    row = current(r, identity)
    assert row['profit_lock_peak_points'] == 1000
    assert row['profit_lock_price'] == 20000+direction*500
    assert not row['active'] and len(r.broker.trades) == 2


@pytest.mark.parametrize('side,direction', [('Buy', 1), ('Sell', -1)])
def test_missing_atr_initializes_once_and_preserves_tick_protection(rig, monkeypatch, side, direction):
    r = rig
    setup_core(r, monkeypatch, side)
    monkeypatch.setattr(r.service, '_risk_context', lambda code: (_ for _ in ()).throw(RuntimeError('no ATR')))
    source = place(r, role='core', side=side)
    identity = source['core_position_id']
    row = current(r, identity)
    assert row['stop_price'] is None and row['target_price'] is None
    assert row['core_atr_error'] and not row['core_atr_locked_at']
    r.update('2026-10-30 09:03:03', tick=20000+direction*1000)
    r.runtime.step()
    assert current(r, identity)['stop_price'] == 20000+direction*500
    monkeypatch.setattr(r.service, '_risk_context', lambda code: (300., None))
    r.update('2026-10-30 09:04:03', tick=20000+direction*1000)
    r.runtime.step()
    row = current(r, identity)
    assert row['atr'] == 300 and row['core_atr_locked_at'] and row['core_atr_error'] is None
    assert row['stop_price'] == 20000+direction*500
    assert row['target_price'] == 20000+direction*3000


def test_existing_legacy_core_is_not_migrated(rig, monkeypatch):
    r = rig
    setup_core(r, monkeypatch)
    source = place(r, role='core')
    row = r.service.positions.resolve(source['core_position_id'])
    for field in ['core_risk_version', 'core_atr_locked_at', 'core_atr_error', 'core_fixed_entry_price']:
        row.pop(field, None)
    row.update(atr=0., stop_price=19000, target_price=None)
    with db.session(r.path) as conn:
        save_core(conn, row)
        conn.commit()
    r.runtime.step()
    saved = current(r, row['id'])
    assert saved['core_risk_version'] is None
    assert saved['stop_price'] == 19000 and saved['target_price'] is None


@pytest.mark.parametrize('side,direction', [('Buy', 1), ('Sell', -1)])
def test_same_direction_buffer_stop_exits_using_tick(rig, monkeypatch, side, direction):
    r = rig
    st = setup_core(r, monkeypatch, side)
    source = place(r, role='core', side=side)
    identity = source['core_position_id']
    st['value'] = 20000
    r.runtime.step()
    assert current(r, identity)['stop_price'] == 20000-direction*120
    r.service.settings_path.write_text('{"auto_exit_enabled":true}')
    r.update('2026-10-30 09:03:03', tick=20000-direction*120)
    r.runtime.step(); r.runtime.step()
    row = current(r, identity)
    assert not row['active'] and row['close_attempt']['reason'] == 'stop'
    assert len(r.broker.trades) == 2


def test_core_locks_at_first_fill_instead_of_limit_submission(rig, monkeypatch):
    r = rig
    setup_core(r, monkeypatch)
    response = r.client.post('/api/commands', json=dict(id='resting-atr', name='place_order', payload=dict(
        contract_code='TMF209912', action='Buy', quantity=1, price=19900,
        price_type='LMT', order_type='ROD', simulation=True, confirmed=True, position_role='core')))
    assert response.status_code == 202
    r.runtime.step(); r.runtime.step()
    core = r.service.positions.cores()[0]
    assert core['filled_quantity'] == 0 and core['stop_price'] is None and core['target_price'] is None
    assert core['core_atr_locked_at'] is None
    monkeypatch.setattr(r.service, '_risk_context', lambda code: (300., None))
    r.update('2026-10-30 09:03:03', tick=19900)
    r.broker.publish(19900)
    r.runtime.step(); r.runtime.step()
    row = current(r, core['id'])
    assert row['avg_fill_price'] == 19900 and row['atr'] == 300
    assert row['core_atr_locked_at'] and row['stop_price'] == 19300
    assert row['target_price'] == 22900


def test_conversion_rejects_changed_atr_even_when_original_stop_is_tighter(rig, monkeypatch):
    r = rig
    setup_core(r, monkeypatch)
    row = place(r)
    result = command(r, row, name='set_position_role', identity='stale-atr',
                     expected_stop_price=row['stop_price'], expected_atr=300)
    assert result['state'] == 'failed' and result['http_status'] == 409
    assert not r.service.positions.cores()


@pytest.mark.parametrize('side,direction', [('Buy', 1), ('Sell', -1)])
def test_manual_core_stop_tightening_keeps_the_fixed_target(rig, monkeypatch, side, direction):
    r = rig
    setup_core(r, monkeypatch, side)
    source = place(r, role='core', side=side)
    identity = source['core_position_id']
    row = current(r, identity)
    response = r.client.post('/api/commands', json=dict(id='tighten-core', name='update_risk', target=identity,
        payload=dict(risk_revision=row['risk_revision'], curve_id=None, stop_price=20000-direction*100,
                     target_price=row['target_price'], breakeven_enabled=False, profit_lock_enabled=True, confirmed=True)))
    assert response.status_code == 202
    r.runtime.step(); r.runtime.step()
    result = r.client.get('/api/commands/tighten-core').json()
    assert result['state'] == 'succeeded', result
    saved = current(r, identity)
    assert saved['stop_price'] == 20000-direction*100
    assert saved['target_price'] == row['target_price']
