"""INI ATR defaults persist with an order across edits, fills and restarts."""
from types import SimpleNamespace as NS
import json

import pytest

import db
from config_io import dumps_config
from trading import TradingService
from test_trading import fake_service
from test_independent_trade import rig, request, arm_curve


def configure(service, stop=1.0, target=3.0, **extra):
    service.settings_path = service.settings_path.with_suffix('.ini')
    service.settings_path.write_text(dumps_config(dict(stop_atr_multiplier=stop,
        target_atr_multiplier=target, **extra)), encoding='utf-8')


@pytest.mark.parametrize('key', ['stop_atr_multiplier', 'target_atr_multiplier'])
@pytest.mark.parametrize('invalid', [0, -1, True, '2', None, float('nan'), float('inf')])
def test_invalid_pair_retains_both_last_valid_values(tmp_path, key, invalid):
    service = object.__new__(TradingService)
    service.settings_path = tmp_path / 'trading.ini'
    configure(service)
    assert service.atr_settings() == dict(stop_atr_multiplier=1., target_atr_multiplier=3., atr_config_error=None)
    config = dict(stop_atr_multiplier=4., target_atr_multiplier=5.)
    config[key] = invalid
    # Hand edits can contain nonfinite tokens that the safe INI writer rejects.
    service.settings_path.write_text('[settings]\n' + '\n'.join(
        f'{name} = {json.dumps(value)}' for name, value in config.items()), encoding='utf-8')
    assert service.atr_settings() == dict(stop_atr_multiplier=1., target_atr_multiplier=3., atr_config_error='invalid_config')
    fresh = object.__new__(TradingService)
    fresh.settings_path = service.settings_path
    assert fresh.atr_settings() == dict(stop_atr_multiplier=.5, target_atr_multiplier=2., atr_config_error='invalid_config')
    configure(service, .75, 2.5)
    assert service.atr_settings() == dict(stop_atr_multiplier=.75, target_atr_multiplier=2.5, atr_config_error=None)


@pytest.mark.parametrize('action,direction', [('Buy', 1), ('Sell', -1)])
def test_new_defaults_follow_ini_but_resting_orders_keep_saved_pair(fake_service, action, direction):
    service, api, _ = fake_service
    configure(service)
    payload = dict(confirmed=True, simulation=True, contract_code='TMF202611', action=action,
                   quantity=2, price=20000, price_type='LMT', order_type='ROD')
    first = service.place_order(payload)
    assert (first['stop_price'], first['target_price']) == (20000-direction*120, 20000+direction*360)
    configure(service, 2., 4.)
    entry = api.trades[0]
    entry.status.deal_quantity = 1
    entry.status.deals = [NS(quantity=1, price=20010)]
    service._persist_trade_state(first['id'], entry=entry)
    row = service._public_order(service._active_order(first['id']))
    assert (row['stop_price'], row['target_price']) == (20010-direction*120, 20010+direction*360)
    assert (row['default_stop_price'], row['default_target_price']) == (row['stop_price'], row['target_price'])
    assert (row['stop_atr_multiplier'], row['target_atr_multiplier']) == (1., 3.)
    second = service.place_order(payload)
    assert (second['stop_price'], second['target_price']) == (20000-direction*240, 20000+direction*480)


@pytest.mark.integration
@pytest.mark.parametrize('action,direction', [('Buy', 1), ('Sell', -1)])
def test_pending_atr_uses_saved_pair_after_restart_and_keeps_tick_floor(rig, monkeypatch, action, direction):
    r = rig
    configure(r.service, auto_exit_enabled=False)
    monkeypatch.setattr(r.service, '_risk_context', lambda code: (_ for _ in ()).throw(RuntimeError('no ATR')))
    request(r, payload=dict(contract_code='TMF209912', action=action, quantity=1, price=0,
        price_type='MKT', order_type='IOC', simulation=True, confirmed=True))
    r.runtime.step()
    r.runtime.step()
    row = r.service.orders()[0]
    assert row['atr'] == 0 and row['stop_price'] is None and row['target_price'] is None
    configure(r.service, 2., 4., auto_exit_enabled=False)
    r.service.close()
    replacement = r.create()
    replacement.settings_path = r.service.settings_path
    replacement._entry_atr = lambda: 120.
    floor = 20000 + direction*40
    with db.session(r.path) as conn:
        conn.execute('UPDATE managed_orders SET stop_price=?,profit_lock_price=? WHERE id=?', (floor, floor, row['id']))
        conn.commit()
    replacement._initialize_pending_atr()
    with db.read_session(r.path) as conn:
        saved = dict(conn.execute('SELECT * FROM managed_orders WHERE id=?', (row['id'],)).fetchone())
    assert saved['stop_price'] == floor
    assert saved['target_price'] == 20000+direction*360
    assert (saved['stop_atr_multiplier'], saved['target_atr_multiplier']) == (1., 3.)


@pytest.mark.integration
def test_curve_entry_captures_config_when_it_creates_the_order(rig):
    r = rig
    configure(r.service)
    arm_curve(r)
    r.update('2026-10-30 09:03:03', close=19999)
    r.runtime.step()
    r.update('2026-10-30 09:04:03', close=20001)
    r.runtime.step()
    r.runtime.step()
    row = r.service.orders()[0]
    assert r.service.curve_entry.snapshot()['state'] == 'triggered'
    assert row['stop_price'] == row['avg_fill_price']-120
    assert row['target_price'] == row['avg_fill_price']+360


@pytest.mark.integration
def test_app_resting_order_captures_pair_before_fill(rig):
    from test_broker_sync import app, fill, sync
    r = rig
    configure(r.service)
    trade = app(r)
    sync(r)
    configure(r.service, 2., 4.)
    fill(r, trade, 1)
    sync(r)
    row = r.service.orders()[0]
    assert (row['stop_price'], row['target_price']) == (19880, 20360)


@pytest.mark.integration
def test_external_lot_captures_atr_defaults(rig):
    from test_external_positions import external
    r = rig
    configure(r.service, auto_exit_enabled=False)
    external(r, automatic=True)
    row = r.service.orders()[0]
    assert row['stop_atr_multiplier'] == 1 and row['target_atr_multiplier'] == 3
    assert row['stop_price'] == round(row['avg_fill_price']-120)
    assert row['target_price'] == round(row['avg_fill_price']+360)


@pytest.mark.integration
def test_core_supertrend_is_independent_of_swing_atr_multipliers(rig, monkeypatch):
    from test_core_positions import setup_core, place, current
    r = rig
    setup_core(r, monkeypatch)
    configure(r.service, 4., 5., auto_exit_enabled=False)
    physical = place(r, role='core')
    core = current(r, physical['core_position_id'])
    assert core['stop_price'] == 19760 and core['target_price'] == 21200
    assert (core['stop_atr_multiplier'], core['target_atr_multiplier']) == (2, 10)


def test_legacy_schema_migration_keeps_prices_and_original_atr_defaults(tmp_path):
    path = tmp_path / 'legacy.db'
    conn = db.connect(path)
    try:
        legacy = db.SCHEMA.replace('  stop_atr_multiplier REAL NOT NULL DEFAULT 0.5,\n', '').replace(
            '  target_atr_multiplier REAL NOT NULL DEFAULT 2.0,\n', '')
        conn.executescript(legacy)
        conn.execute('''INSERT INTO managed_orders
            (id,code,contract_code,action,quantity,price,price_type,order_type,atr,
             simulation,entry_trade_id,entry_status,created_at,updated_at,stop_price,target_price)
            VALUES ('old','TMFR1','TMF209912','Buy',1,20000,'LMT','ROD',120,
                    1,'old-broker-id','Filled','2026-10-30','2026-10-30',19950,20400)''')
        conn.commit()
        db.init_schema(conn)
        row = dict(conn.execute("SELECT * FROM managed_orders WHERE id='old'").fetchone())
        assert (row['stop_atr_multiplier'], row['target_atr_multiplier']) == (.5, 2.)
        assert (row['stop_price'], row['target_price']) == (19950, 20400)
    finally:
        conn.close()


@pytest.mark.parametrize('text', [
    '[profit_lock_tiers.1]\nfrom_points=500\ngiveback_ratio=0.4',
    '[profit_lock_tiers.0]\nfrom_points=500\ngiveback_ratio=0.4',
])
def test_removing_base_tier_rejects_policy_and_keeps_last_valid(tmp_path, text):
    service = object.__new__(TradingService)
    service.settings_path = tmp_path / 'trading.ini'
    service.settings_path.write_text(dumps_config(dict(profit_lock_trigger_points=500,
        profit_lock_tiers=[dict(from_points=0, giveback_ratio=.4)])), encoding='utf-8')
    previous = service.profit_lock_settings()
    service.settings_path.write_text(text, encoding='utf-8')
    assert service.profit_lock_settings() == {**previous, 'profit_lock_config_error': 'invalid_config'}
