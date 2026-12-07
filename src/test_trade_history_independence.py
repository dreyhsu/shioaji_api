"""Historical repair never acts as the live order gate (offline broker only)."""
import json

import pandas as pd
import pytest

import db
from test_independent_trade import rig, request, arm_curve
from test_core_positions import setup_core, place, current, command


def pending_history(r):
    for publisher in r.health.values():
        publisher.publish(state='degraded', bars=dict(ready=False, blocking_missing_count=29),
                          validation_pending=True, stream_error='history_not_bridged')


@pytest.mark.parametrize('action,direction', [('Buy', 1), ('Sell', -1)])
def test_curve_entry_ignores_old_gaps_and_absent_month_bars(rig, action, direction):
    r = rig
    arm_curve(r)
    with db.session(r.path) as conn:
        conn.execute('UPDATE curve_entries SET action=?', (action,))
        conn.execute("DELETE FROM minute_bars WHERE minute_start='2026-10-30 08:56:00'")
        conn.commit()
    r.update('2026-10-30 09:03:03', close=20000-direction)
    pending_history(r)
    r.runtime.step()
    assert not r.broker.trades
    r.update('2026-10-30 09:04:03', close=20000+direction)
    with db.session(r.path) as conn:
        conn.execute("DELETE FROM minute_bars WHERE code='TMF209912'")
        conn.commit()
    pending_history(r)
    r.runtime.step()
    assert len(r.broker.trades) == 1
    assert r.service.curve_entry.snapshot()['state'] == 'triggered'
    status = r.service.snapshot()['status']
    assert not status['bars_ready'] and not status['contract_bars_ready']['TMF209912']
    assert status['curve_entry_ready']['TMF209912']
    r.runtime.step()
    assert len(r.broker.trades) == 1


def test_curve_waits_for_adjacent_signal_minutes_without_waiting_for_full_repair(rig):
    r = rig
    arm_curve(r)
    r.update('2026-10-30 09:04:03', close=20001)
    # Last old minute is 09:01. The gap to 09:03 is not a breakout.
    pending_history(r)
    r.runtime.step()
    assert not r.broker.trades
    r.update('2026-10-30 09:05:03', close=19999)
    pending_history(r)
    r.runtime.step()
    r.update('2026-10-30 09:06:03', close=20001)
    pending_history(r)
    r.runtime.step()
    assert len(r.broker.trades) == 1


@pytest.mark.parametrize('failure', ['signal_generation', 'contract_generation', 'stale', 'unknown_command'])
def test_curve_keeps_live_and_idempotency_gates_during_repair(rig, failure):
    r = rig
    arm_curve(r)
    r.update('2026-10-30 09:03:03', close=19999)
    r.runtime.step()
    r.update('2026-10-30 09:04:03', close=20001)
    pending_history(r)
    with db.session(r.path) as conn:
        if failure.endswith('_generation'):
            code = 'TMFR1' if failure.startswith('signal') else 'TMF209912'
            conn.execute('UPDATE market_latest_quotes SET generation=2 WHERE code=?', (code,))
        elif failure == 'unknown_command':
            request(r, identity='uncertain')
            conn.execute("UPDATE trade_commands SET state='unknown' WHERE id='uncertain'")
        conn.commit()
    if failure == 'stale':
        r.now[0] += pd.Timedelta(seconds=11)
        r.mono[0] += 11
    r.runtime.step()
    assert not r.broker.trades
    assert r.service.curve_entry.snapshot()['state'] == 'armed'


@pytest.mark.parametrize('action,direction', [('Buy', 1), ('Sell', -1)])
@pytest.mark.parametrize('price_type', ['MKT', 'LMT'])
def test_missing_atr_allows_entry_then_initializes_without_loosening_tick_protection(rig, monkeypatch, action, direction, price_type):
    r = rig
    r.service.settings_path.write_text(json.dumps({'auto_exit_enabled': False}))
    def unavailable(code):
        raise RuntimeError('1 小時 ATR 尚未就緒')
    monkeypatch.setattr(r.service, '_risk_context', unavailable)
    payload = dict(contract_code='TMF209912', action=action, quantity=1, price=20000 if price_type=='LMT' else 0,
                   price_type=price_type, order_type='IOC', simulation=True, confirmed=True)
    request(r, payload=payload)
    r.runtime.step()
    r.runtime.step()
    result = r.client.get('/api/commands/order-1').json()
    assert result['state'] == 'succeeded', result
    row = r.service.orders()[0]
    assert row['avg_fill_price'] == 20000
    assert row['atr'] == 0 and row['stop_price'] is None and row['target_price'] is None
    assert row['breakeven_enabled'] and row['profit_lock_enabled']
    r.update('2026-10-30 09:03:03', tick=20000+direction*300)
    pending_history(r)
    r.runtime.step()
    protected = r.service.orders()[0]['stop_price']
    assert protected is not None
    monkeypatch.setattr(r.service, '_risk_context', lambda code: (120., pd.DataFrame()))
    r.update('2026-10-30 09:04:03', tick=20000+direction*300)
    pending_history(r)
    r.runtime.step()
    row = r.service.orders()[0]
    assert row['atr'] == 120
    assert direction*(row['stop_price']-protected) >= 0
    assert row['target_price'] == 20000+direction*240
    assert not row['protection']['closed_1m_ready']
    with db.read_session(r.path) as conn:
        assert conn.execute('SELECT count(*) FROM managed_pending_atr').fetchone()[0] == 0


def test_saved_risk_is_not_replaced_when_atr_arrives(rig, monkeypatch):
    r = rig
    monkeypatch.setattr(r.service, '_risk_context', lambda code: (_ for _ in ()).throw(RuntimeError('no ATR')))
    request(r)
    r.runtime.step(); r.runtime.step()
    row = r.service.orders()[0]
    r.service.update_risk_settings(row['id'], curve_id=None, stop_price=19900, target_price=20500,
        breakeven_enabled=True, profit_lock_enabled=True, risk_revision=row['risk_revision'])
    monkeypatch.setattr(r.service, '_risk_context', lambda code: (120., pd.DataFrame()))
    r.update('2026-10-30 09:03:03')
    r.runtime.step()
    row = r.service.orders()[0]
    assert (row['stop_price'], row['target_price']) == (19900, 20500)


def test_deferred_atr_does_not_retroactively_stop_an_older_tick(rig, monkeypatch):
    from test_tick_exits import tape
    r = rig
    monkeypatch.setattr(r.service, '_risk_context', lambda code: (_ for _ in ()).throw(RuntimeError('no ATR')))
    request(r)
    r.runtime.step(); r.runtime.step()
    r.update('2026-10-30 09:03:05', tick=20000)
    tape(r, [19900, 20000])
    monkeypatch.setattr(r.service, '_risk_context', lambda code: (120., pd.DataFrame()))
    r.runtime.step()
    row = r.service.orders()[0]
    assert row['atr'] == 120 and row['stop_price'] == 19940
    assert len(r.broker.trades) == 1 and row['trigger_reason'] is None
    # Only a touch after the default stop becomes effective may exit.
    r.update('2026-10-30 09:03:06', tick=19940)
    r.runtime.step()
    assert len(r.broker.trades) == 2


def test_pending_atr_survives_restart(rig, monkeypatch):
    r = rig
    monkeypatch.setattr(r.service, '_risk_context', lambda code: (_ for _ in ()).throw(RuntimeError('no ATR')))
    request(r)
    r.runtime.step(); r.runtime.step()
    row = r.service.orders()[0]
    r.service.close()
    replacement = r.create()
    replacement._entry_atr = lambda: 120.
    replacement._initialize_pending_atr()
    with db.read_session(r.path) as conn:
        saved = conn.execute('SELECT * FROM managed_orders WHERE id=?', (row['id'],)).fetchone()
        assert saved['atr'] == 120 and saved['stop_price'] == 19940
        assert conn.execute('SELECT count(*) FROM managed_pending_atr').fetchone()[0] == 0


@pytest.mark.parametrize('side,direction', [('Buy',1), ('Sell',-1)])
def test_core_can_open_and_protect_before_supertrend_initialization(rig, monkeypatch, side, direction):
    r = rig
    st = setup_core(r, monkeypatch, side)
    def unavailable(code):
        raise ValueError('月份合約最新收定 1h 缺少')
    monkeypatch.setattr(r.service.positions, 'supertrend', unavailable)
    source = place(r, role='core', side=side)
    identity = source['core_position_id']
    row = current(r, identity)
    assert row['stop_price'] == 20000-direction*240 and row['supertrend_error']
    assert row['target_price'] == 20000+direction*1200
    r.update('2026-10-30 09:03:03', tick=20000+direction*1000)
    pending_history(r)
    r.runtime.step()
    row = current(r, identity)
    assert row['profit_lock_price'] == 20000+direction*500
    monkeypatch.setattr(r.service.positions, 'supertrend', lambda code: dict(st, code=code))
    r.runtime.step()
    row = current(r, identity)
    assert row['supertrend'] and row['supertrend_error'] is None
    assert row['stop_price'] == 20000+direction*500
    result = command(r, row)
    assert result['state'] == 'succeeded', result


def test_core_without_any_stop_can_be_closed_manually(rig, monkeypatch):
    r = rig
    setup_core(r, monkeypatch)
    monkeypatch.setattr(r.service, '_risk_context', lambda code: (_ for _ in ()).throw(RuntimeError('no ATR')))
    monkeypatch.setattr(r.service.positions, 'supertrend', lambda code: (_ for _ in ()).throw(ValueError('no hour')))
    source = place(r, role='core')
    row = current(r, source['core_position_id'])
    assert row['stop_price'] is None
    pending_history(r)
    assert command(r, row)['state'] == 'succeeded'

