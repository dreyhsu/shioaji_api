"""Explicit core-to-swing conversion keeps strategy ownership and tick protection."""
import json
from types import SimpleNamespace as NS

import pandas as pd
import pytest

import db
from position_manager import save_core
from test_independent_trade import rig
from test_mock_runtime import replay
from test_core_positions import setup_core, place, current, command
from test_tick_exits import tape, history_missing
from test_box_exit import geometry, save as save_box
from trading import RiskConflict, RiskConfirmation

pytestmark = pytest.mark.integration


def convert(r, row, **extra):
    return r.service.set_position_swing(row['id'], position_revision=row['position_revision'],
                                       risk_revision=row['risk_revision'], confirmed=True, **extra)


@pytest.mark.parametrize('side,direction', [('Buy', 1), ('Sell', -1)])
def test_conversion_keeps_prices_ownership_peak_and_uses_swing_ticks(rig, monkeypatch, side, direction):
    r = rig
    st = setup_core(r, monkeypatch, side)
    source = place(r, role='core', side=side)
    other = place(r, identity='other-core', role='core', side=side)['core_position_id']
    row = r.service.positions.resolve(source['core_position_id'])
    with db.session(r.path) as conn:
        save_core(conn, dict(row, stop_price=20000+direction*400,
                            profit_lock_peak_points=800., profit_lock_price=20000+direction*400,
                            profit_lock_triggered_at=str(r.now[0])))
        conn.commit()
    r.update('2026-10-30 09:02:05', tick=20000+direction*750)
    history_missing(r)
    monkeypatch.setattr(r.service, '_risk_context', lambda code: (1000., None))
    r.service.positions._core_atr_cache = None
    row = current(r, row['id'])
    before_other = r.service.positions.lookup(other)
    changed = convert(r, row)
    for key in ('id', 'avg_fill_price', 'manageable_quantity', 'broker_backing_lots',
                'stop_price', 'profit_lock_peak_points', 'profit_lock_price'):
        assert changed[key] == row[key], key
    assert changed['atr'] == 1000 and changed['target_price'] == 20000+direction*2000
    assert changed['stop_atr_multiplier'] == .5 and changed['target_atr_multiplier'] == 2
    assert changed['position_role'] == 'swing' and changed['strategy_managed']
    assert changed['risk_revision'] == row['risk_revision']+1
    assert changed['position_revision'] != row['position_revision']
    assert changed['breakeven_enabled'] and changed['profit_lock_enabled']
    assert changed['profit_lock_trigger_points'] == 300
    assert not changed['core_supertrend_enabled']
    assert r.service.positions.lookup(other) == before_other
    assert len(r.broker.trades) == 2 and len(r.apis) == 1
    # Keep the control strategy's own ST from independently hitting on the
    # later pullback used to exercise this wave's exit.
    with db.session(r.path) as conn:
        save_core(conn, dict(before_other, core_supertrend_enabled=False))
        conn.commit()
    # A subsequent sync must never reapply the old 10-ATR core target or ST.
    st['value'] = 20000+direction*820
    r.runtime.step()
    wave = current(r, row['id'])
    assert wave['stop_price'] == 20000+direction*600
    assert wave['target_price'] == changed['target_price']
    assert wave['profit_lock_peak_points'] == 800
    r.service.settings_path.write_text('{"auto_exit_enabled":true}', encoding='utf-8')
    r.update('2026-10-30 09:02:06', tick=20000+direction*600)
    r.runtime.step(); r.runtime.step()
    assert current(r, row['id'])['manageable_quantity'] == 0
    assert current(r, other)['manageable_quantity'] == 1
    assert len(r.broker.trades) == 3
    r.runtime.step()
    assert len(r.broker.trades) == 3


def test_durable_conversion_is_idempotent_and_survives_restart(rig, monkeypatch):
    r = rig
    setup_core(r, monkeypatch)
    row = current(r, place(r, role='core')['core_position_id'])
    saved = command(r, row, name='set_position_swing', identity='to-wave', risk_revision=row['risk_revision'])
    assert saved['state'] == 'succeeded', saved
    assert saved['result']['stop_price'] == 19940 and saved['result']['target_price'] == 20240
    again = r.client.post('/api/commands', json=dict(id='to-wave', **json.loads(saved['request'])))
    assert again.json()['state'] == 'succeeded'
    assert len(r.broker.trades) == 1
    with db.read_session(r.path) as conn:
        events = conn.execute("SELECT document FROM position_events WHERE event='position_role_changed'").fetchall()
    assert len(events) == 1
    event = json.loads(events[0][0])
    assert event['before']['position_role'] == 'core' and event['after']['position_role'] == 'swing'
    assert event['before']['avg_fill_price'] == event['after']['avg_fill_price']
    assert event['broker_backing_lots'] == row['broker_backing_lots']
    assert event['role'] == 'trade' and event['mode'] == 'simulation'
    r.service.close()
    replacement = r.create()
    restored = replacement.positions.resolve(row['id'])
    assert restored['position_role'] == 'swing' and restored['broker_backing_lots'] == row['broker_backing_lots']
    assert restored['profit_lock_started_at'] == event['before']['profit_lock_started_at']


@pytest.mark.parametrize('failure', ['position_revision', 'risk_revision', 'expected_atr', 'unconfirmed', 'stale_tick', 'pending_close', 'hit'])
def test_conversion_rejects_stale_unconfirmed_and_inflight_exits(rig, monkeypatch, failure):
    r = rig
    setup_core(r, monkeypatch)
    row = current(r, place(r, role='core')['core_position_id'])
    payload = dict(position_revision=row['position_revision'], risk_revision=row['risk_revision'], confirmed=True)
    if failure == 'position_revision':
        payload['position_revision'] = 'stale'
    elif failure == 'risk_revision':
        payload['risk_revision'] += 1
    elif failure == 'expected_atr':
        payload['expected_atr'] = 121
    elif failure == 'unconfirmed':
        payload['confirmed'] = False
    elif failure == 'stale_tick':
        r.now[0] += pd.Timedelta(minutes=2)
    elif failure == 'pending_close':
        original = r.broker._match
        monkeypatch.setattr(r.broker, '_match', lambda trade: original(trade) if str(trade.order.octype)!='Cover' else None)
        assert command(r, row)['state'] == 'succeeded'
        row = current(r, row['id'])
        payload.update(position_revision=row['position_revision'], risk_revision=row['risk_revision'])
    else:
        with db.session(r.path) as conn:
            conn.execute('INSERT INTO managed_tick_exit_hits VALUES (?,?,?)', (row['id'], 'stop', str(r.now[0])))
            conn.commit()
    with pytest.raises((RiskConflict, RiskConfirmation, ValueError)):
        r.service.set_position_swing(row['id'], **payload)
    assert r.service.positions.lookup(row['id'])['position_role'] == 'core'
    with db.read_session(r.path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM position_events WHERE event='position_role_changed'").fetchone()[0] == 0


def test_conversion_never_replays_ticks_before_role_save(rig, monkeypatch):
    r = rig
    setup_core(r, monkeypatch)
    row = current(r, place(r, role='core')['core_position_id'])
    tape(r, [20900, 20100])  # old tape would raise swing protection and hit it
    r.update('2026-10-30 09:02:05', tick=20000)
    changed = convert(r, row)
    r.runtime.step()
    wave = current(r, row['id'])
    assert wave['profit_lock_peak_points'] == changed['profit_lock_peak_points'] == 0
    assert wave['stop_price'] == changed['stop_price'] == 19940
    assert not wave['profit_lock_triggered_at'] and len(r.broker.trades) == 1


def test_partial_close_conversion_keeps_remaining_cost_and_exit_history(rig, monkeypatch):
    r = rig
    setup_core(r, monkeypatch)
    row = current(r, place(r, role='core', quantity=2)['core_position_id'])
    original = r.broker._match
    def partial(trade):
        if str(trade.order.octype) != 'Cover':
            return original(trade)
        trade.status.status = 'Cancelled'
        trade.status.deal_quantity = 1
        trade.status.deals = [NS(seq='partial-cover', quantity=1, price=20020, datetime=r.now[0])]
        r.broker.position -= 1
    monkeypatch.setattr(r.broker, '_match', partial)
    assert command(r, row)['state'] == 'succeeded'
    row = current(r, row['id'])
    assert row['manageable_quantity'] == 1
    wave = convert(r, row)
    for key in ('manageable_quantity', 'avg_fill_price', 'filled_quantity', 'exit_filled_quantity',
                'external_exit_quantity', 'avg_exit_price', 'broker_backing_lots'):
        assert wave[key] == row[key], key
    assert len(r.broker.trades) == 2


def test_missing_atr_initializes_swing_defaults_without_restoring_core_prices(rig, monkeypatch):
    r = rig
    setup_core(r, monkeypatch)
    monkeypatch.setattr(r.service, '_risk_context', lambda code: (0., None))
    row = current(r, place(r, role='core')['core_position_id'])
    assert row['stop_price'] is None and row['target_price'] is None
    wave = convert(r, row)
    assert wave['pending_swing_atr'] and wave['stop_price'] is None and wave['target_price'] is None
    r.runtime.step()  # zero ATR stays pending without fabricating prices
    assert current(r, wave['id'])['pending_swing_atr']
    assert r.service.snapshot()['status']['pending_default_atr'] == 1
    monkeypatch.setattr(r.service, '_risk_context', lambda code: (120., None))
    r.update('2026-10-30 09:03:03')
    r.runtime.step()
    restored = current(r, wave['id'])
    assert restored['stop_price'] == 19940 and restored['target_price'] == 20240
    assert not restored['pending_swing_atr']
    assert not restored['core_atr_locked_at']
    assert restored['breakeven_enabled'] and restored['profit_lock_enabled']
    assert r.service.snapshot()['status']['pending_default_atr'] == 0


def test_box_conversion_keeps_saved_geometry_and_breakout_state(rig, monkeypatch):
    r = rig
    setup_core(r, monkeypatch)
    row = current(r, place(r, role='core')['core_position_id'])
    row = save_box(r, row, box=geometry('Buy'))
    r.update('2026-10-30 09:02:05', tick=20100)
    r.runtime.step()
    row = current(r, row['id'])
    assert row['box_breakout_at']
    changed = convert(r, row)
    assert changed['box_exit'] == row['box_exit'] and changed['box_breakout_at'] == row['box_breakout_at']
    assert changed['box_exit_price'] == row['box_exit_price']
    assert not changed['breakeven_enabled'] and not changed['profit_lock_enabled']
    assert changed['target_price'] is None and changed['stop_price'] == 19940
    r.service.settings_path.write_text('{"auto_exit_enabled":true}', encoding='utf-8')
    r.update('2026-10-30 09:02:06', tick=20100)
    tape(r, [changed['box_exit_price'], 20100])
    r.runtime.step(); r.runtime.step()
    assert current(r, row['id'])['manageable_quantity'] == 0
    assert len(r.broker.trades) == 2


def test_dashboard_mock_conversion_requires_id_and_keeps_paused_replay(replay):
    runtime, client = replay
    runtime.settings_path.write_text('{"auto_exit_enabled":false}')
    response = client.post('/api/trading/orders', json=dict(contract_code=runtime.broker.contract.symbol,
        action='Buy', quantity=1, price=0, price_type='MKT', order_type='IOC', simulation=True,
        confirmed=True, position_role='core'))
    assert response.status_code == 200, response.text
    row = next(o for o in client.get('/api/trading/orders').json() if o['position_role']=='core')
    path = '/api/trading/positions/'+row['id']+'/swing'
    payload = dict(position_revision=row['position_revision'], risk_revision=row['risk_revision'], confirmed=True)
    assert client.put(path, json=payload).status_code == 400
    result = client.put(path, json=payload, headers={'Idempotency-Key':'ui-swing'})
    assert result.status_code == 200, result.text
    assert result.json()['position_role'] == 'swing' and result.json()['id'] == row['id']
    assert len(runtime.broker.trades) == 1 and not runtime.playing
    assert client.put(path, json=payload, headers={'Idempotency-Key':'ui-swing'}).json() == result.json()
    assert client.put(path, json={**payload, 'confirmed':False}, headers={'Idempotency-Key':'ui-swing'}).status_code == 409
    assert client.get('/api/trading/commands/ui-swing').json()['state'] == 'succeeded'


def test_conversion_and_audit_failure_roll_back_together(rig, monkeypatch):
    r = rig
    setup_core(r, monkeypatch)
    row = current(r, place(r, role='core')['core_position_id'])
    before = r.service.positions.lookup(row['id'])
    with db.read_session(r.path) as conn:
        baseline = tuple(conn.execute('SELECT * FROM managed_tick_risk_rules WHERE order_id=?', (row['id'],)).fetchone())
    def failed_audit(*args, **kwargs):
        raise RuntimeError('injected audit failure')
    monkeypatch.setattr(r.service.positions, '_event', failed_audit)
    with pytest.raises(RuntimeError, match='injected audit failure'):
        convert(r, row)
    assert r.service.positions.lookup(row['id']) == before
    with db.read_session(r.path) as conn:
        assert tuple(conn.execute('SELECT * FROM managed_tick_risk_rules WHERE order_id=?', (row['id'],)).fetchone()) == baseline
    assert len(r.broker.trades) == 1


def test_converted_wave_accepts_regular_exit_edits_and_core_overrides_do_not_apply(rig, monkeypatch):
    r = rig
    setup_core(r, monkeypatch)
    row = current(r, place(r, role='core')['core_position_id'])
    with db.session(r.path) as conn:
        save_core(conn, dict(r.service.positions.lookup(row['id']), core_profit_lock_trigger_points=2000.,
                            core_profit_lock_giveback_ratio=.9))
        conn.commit()
    wave = convert(r, row)
    assert wave['profit_lock_trigger_points'] == 300
    assert wave['profit_lock_giveback_ratio'] == .5
    saved = r.service.update_risk_settings(wave['id'], curve_id=None, stop_price=19900, target_price=21000,
        breakeven_enabled=True, profit_lock_enabled=True, breakeven_trigger_points=200.,
        breakeven_offset_points=10., risk_revision=wave['risk_revision'], confirmed=True)
    assert saved['position_role'] == 'swing' and saved['target_price'] == 21000
    assert saved['breakeven_trigger_points'] == 200 and saved['breakeven_offset_points'] == 10
    r.runtime.step()
    assert current(r, wave['id'])['stop_price'] == 19900
    assert current(r, wave['id'])['target_price'] == 21000


@pytest.mark.parametrize('side,direction', [('Buy', 1), ('Sell', -1)])
def test_new_wave_target_uses_latest_atr_and_exits_on_next_valid_tick(rig, monkeypatch, side, direction):
    r = rig
    setup_core(r, monkeypatch, side)
    row = current(r, place(r, role='core', side=side)['core_position_id'])
    monkeypatch.setattr(r.service, '_risk_context', lambda code: (60., None))
    r.service.positions._core_atr_cache = None
    r.update('2026-10-30 09:02:05', tick=20000+direction*150)
    r.service.settings_path.write_text('{"auto_exit_enabled":true}', encoding='utf-8')
    wave = convert(r, row, expected_atr=60.)
    assert wave['atr'] == 60 and wave['target_price'] == 20000+direction*120
    assert wave['stop_price'] == 20000-direction*30
    assert len(r.broker.trades) == 1  # conversion itself sends no cover
    r.runtime.step(); r.runtime.step()
    assert current(r, wave['id'])['manageable_quantity'] == 0
    assert len(r.broker.trades) == 2
    r.runtime.step()
    assert len(r.broker.trades) == 2


def test_pending_wave_atr_never_overwrites_explicit_manual_exit_save(rig, monkeypatch):
    r = rig
    setup_core(r, monkeypatch)
    monkeypatch.setattr(r.service, '_risk_context', lambda code: (0., None))
    row = current(r, place(r, role='core')['core_position_id'])
    wave = convert(r, row)
    saved = r.service.update_risk_settings(wave['id'], curve_id=None, stop_price=19500, target_price=21000,
        breakeven_enabled=True, profit_lock_enabled=True, risk_revision=wave['risk_revision'], confirmed=True)
    assert not saved['pending_swing_atr']
    monkeypatch.setattr(r.service, '_risk_context', lambda code: (120., None))
    r.update('2026-10-30 09:03:03')
    r.runtime.step()
    saved = current(r, wave['id'])
    assert saved['stop_price'] == 19500 and saved['target_price'] == 21000
    assert not saved['pending_swing_atr']
