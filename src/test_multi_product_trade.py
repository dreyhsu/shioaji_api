"""Configured micro/mini contracts share one offline order session and signal."""
import json
from contextlib import nullcontext
from types import SimpleNamespace as NS

import pandas as pd
import pytest

import db
import market_health as mh
import session_bars as sb
from mock_broker import MockBroker
from runtime_config import RuntimeConfig
from service_launcher import service_plan
from dashboard_config import DashboardConfig
from test_independent_trade import rig, request
from test_tick_exits import tape
from trade_service import IndependentTradingService

pytestmark = pytest.mark.integration
CODES = ['TMFR1', 'TMFL6', 'TMFA7', 'MXFL6', 'MXFA7']


class MultiBroker:
    """Separate physical positions and fills for each contract, no network."""
    sdk = MockBroker.sdk

    def __init__(self, clock):
        self.legs, self.trades = {}, []
        roots = {'TMF': [], 'MXF': []}
        for root in roots:
            for suffix, month, day in [('L6', '202612', '2026-12-16'),
                                       ('A7', '202701', '2027-01-20'),
                                       ('B7', '202702', '2027-02-17')]:
                leg = MockBroker(clock=clock, root=root)
                leg.contract.code = root + suffix
                leg.contract.symbol = root + month
                leg.contract.target_code = root + suffix
                leg.contract.delivery_month = month
                leg.contract.delivery_date = day
                leg.contract.multiplier = 10 if root == 'TMF' else 50
                leg.price = 20000
                self.legs[leg.contract.code] = leg
                roots[root].append(leg.contract)
        self.Contracts = NS(Futures=NS(**roots))
        self.futopt_account = NS(account_id='OFFLINE-MOCK')
        self.quote = NS(subscribe=self.forbidden)
        self.set_on_tick_fop_v1_callback = self.forbidden

    @staticmethod
    def forbidden(*args, **kwargs):
        raise AssertionError('order service must not subscribe or fetch market data')

    def place_order(self, contract, order):
        trade = self.legs[contract.code].place_order(contract, order)
        identity = f'{contract.code}:{trade.order.id}'
        trade.order.id = trade.order.seqno = trade.order.ordno = identity
        trade.status.id = identity
        for deal in trade.status.deals:
            deal.seq = identity + ':fill'
        self.trades.append(trade)
        return trade

    def list_positions(self, account=None):
        return [position for leg in self.legs.values() for position in leg.list_positions(account)]

    def list_trades(self):
        return list(self.trades)

    def update_status(self, account):
        pass

    def margin(self, account):
        return next(iter(self.legs.values())).margin(account)

    def cancel_order(self, trade):
        return self.legs[trade.contract.code].cancel_order(trade)

    def logout(self):
        pass


@pytest.fixture
def mixed(rig):
    r = rig
    broker = MultiBroker(lambda: r.now[0])
    original_update, original_create = r.update, r.create

    def factory(simulation):
        assert simulation is True
        r.apis.append(simulation)
        return broker

    def configure(service):
        service.api_factory = factory
        service.position_sync_codes = set(CODES)
        return service

    def create():
        return configure(original_create())

    configure(r.service)
    r.create, r.broker = create, broker
    for code in CODES[1:]:
        publisher = mh.HealthPublisher(r.path, 'monitor', code, 'simulation', clock=lambda: r.now[0])
        publisher.acquire()
        r.health[code] = publisher
        with db.session(r.path) as conn:
            db.upsert_minute_bars(conn, code, db.load_minute_bars(conn, 'TMFR1'))

    def update(stamp=None, close=20000, signal_close=None, tick=None, prices=None):
        original_update(stamp, close=close, signal_close=signal_close, tick=tick)
        latest = r.now[0].floor('min') - pd.Timedelta(minutes=1)
        for code in CODES[1:]:
            price = (prices or {}).get(code, close if tick is None else tick)
            broker.legs[code].price = price
            frame = pd.DataFrame([dict(minute_start=latest, open=price, high=price,
                                      low=price, close=price, volume=1, amount=price)])
            with db.session(r.path) as conn:
                db.upsert_minute_bars(conn, code, sb.add_sessions(frame))
            r.health[code].publish(state='healthy', ready_since='2026-10-30 08:45',
                fetcher_db=str(r.path.resolve()), cycle_completed_at=mh.iso(r.now[0]),
                bars=dict(ready=True, last_minute_start=mh.iso(latest)))
            r.store.quotes([dict(code=code, mode='simulation', price=price, volume=1,
                quote_at=mh.iso(r.now[0]), received_at=mh.iso(r.now[0]),
                instance='offline-monitor', generation=1)])
        path = r.path.parent / '.health' / r.path.name / 'tick-fetcher.json'
        health = mh.read_health(path)
        health['codes'] = [*CODES, 'TMF209912']
        mh.atomic_json(path, health)

    r.update = update
    update()
    return r


def place(r, symbol='MXF202612', role='swing', side='Buy', identity='mini'):
    response = request(r, identity=identity, payload=dict(contract_code=symbol, action=side,
        quantity=1, price=0, price_type='MKT', order_type='IOC', simulation=True,
        confirmed=True, position_role=role))
    assert response.status_code == 202
    r.runtime.step()
    r.runtime.step()
    result = r.client.get('/api/commands/' + identity).json()
    assert result['state'] == 'succeeded', result
    return next((row for row in r.service.orders() if row['id'] == result['result']['id']), result['result'])


def test_requested_config_builds_five_monitors_and_one_order_service():
    # Exercise the full mixed catalog independently of the current live month.
    config = RuntimeConfig(mode='simulation', signal_code='TMFR1', contracts=CODES)
    plan = service_plan(config, DashboardConfig(), 'config/runtime.ini')
    assert [item.name for item in plan] == [
        'tick', 'kbar', *['monitor-' + code for code in CODES], 'trade', 'dashboard']


def test_january_rollover_distinguishes_stale_feed_from_generation_change(mixed):
    r = mixed
    codes = RuntimeConfig.load().contracts
    r.service.position_sync_codes = set(codes)
    r.runtime.step()
    path = r.path.parent / '.health' / r.path.name / 'tick-fetcher.json'
    health = mh.read_health(path)
    health.update(codes=[*codes, 'TMFL6'], state='stale', quiet_codes=['TMFL6'])
    mh.atomic_json(path, health)
    status = r.service.snapshot()['status']
    assert status['market_quotes']['TMFA7']['fresh']
    assert not status['manual_order_ready']['TMFA7']
    assert 'TMFL6' in status['manual_order_errors']['TMFA7']

    health.update(codes=codes, state='running', quiet_codes=[])
    mh.atomic_json(path, health)
    assert r.service.snapshot()['status']['manual_order_ready']['TMFA7']
    mh.atomic_json(path, dict(health, generation=2))
    status = r.service.snapshot()['status']
    assert not status['manual_order_ready']['TMFA7']
    assert '世代不符' in status['manual_order_errors']['TMFA7']
    assert not r.broker.trades


def test_month_lookup_prefers_exact_contract_over_continuous_target():
    service = object.__new__(IndependentTradingService)
    service.code, service.position_sync_codes = 'TMFR1', set(CODES)
    actual = NS(code='MXFL6', symbol='MXF202612', full_code='legacy-mini-december')
    continuous = NS(code='MXFR1', symbol='MXFR1', target_code='MXFL6')
    service._api = NS(Contracts=NS(Futures=NS(TMF=[], MXF=[continuous, actual])))
    assert service._find_contract('MXFL6') is actual
    assert service._find_contract('MXF202612') is actual
    assert service._find_contract('legacy-mini-december') is actual
    with pytest.raises(ValueError, match='找不到合約'):
        service._find_contract('TXFL6')


def test_mixed_catalog_only_offers_configured_months_and_keeps_micro_first(mixed):
    r = mixed
    r.runtime.step()
    snapshot = r.client.get('/api/snapshot').json()
    assert [item['code'] for item in snapshot['contracts']] == [
        'TMF202612', 'TMF202701', 'MXF202612', 'MXF202701']
    assert r.service._wanted == set(CODES[1:])
    assert len(r.apis) == 1 and not r.broker.trades
    assert r.service._find_contract('MXF202612').code == 'MXFL6'
    assert r.service._find_contract('MXFL6').symbol == 'MXF202612'


@pytest.mark.parametrize('side', ['Buy', 'Sell'])
@pytest.mark.parametrize('symbol', ['MXF202612', 'MXF202701'])
def test_mini_manual_entry_and_restart_keep_contract_and_saved_risk(mixed, symbol, side):
    r = mixed
    row = place(r, symbol=symbol, side=side)
    expected = 'MXFL6' if symbol.endswith('202612') else 'MXFA7'
    assert row['code'] == 'TMFR1' and row['contract_code'] == expected
    assert row['avg_fill_price'] == 20000
    assert r.broker.legs[expected].position == (1 if side == 'Buy' else -1)
    assert r.broker.legs['TMFL6'].position == 0
    with db.read_session(r.path) as conn:
        assert conn.execute('SELECT multiplier FROM pnl_order_metadata WHERE order_id=?',
                            (row['id'],)).fetchone()[0] == 50
    r.service.close()
    restored = r.create()
    restored.ensure_connected()
    recovered = next(o for o in restored.orders() if o['id'] == row['id'])
    assert recovered['contract_code'] == expected
    assert recovered['stop_price'] == row['stop_price']
    assert recovered['target_price'] == row['target_price']
    assert len(r.broker.trades) == 1


@pytest.mark.parametrize('side,direction', [('Buy', 1), ('Sell', -1)])
@pytest.mark.parametrize('reason', ['stop', 'target'])
def test_mini_fixed_tick_exit_does_not_close_micro_position(mixed, side, direction, reason):
    r = mixed
    micro = place(r, symbol='TMF202612', side=side, identity='micro')
    mini = place(r, side=side)
    level = mini['stop_price'] if reason == 'stop' else mini['target_price']
    r.update('2026-10-30 09:02:05', prices={'MXFL6': level})
    tape(r, [level, 20000], code='MXFL6')
    r.runtime.step()
    r.runtime.step()
    closed = next(o for o in r.service.orders() if o['id'] == mini['id'])
    assert closed['trigger_reason'] == reason and closed['exit_status'] == 'Filled'
    assert r.broker.legs['MXFL6'].position == 0
    assert r.broker.legs['TMFL6'].position == direction
    assert next(o for o in r.service.orders() if o['id'] == micro['id'])['active']
    assert len(r.broker.trades) == 3


@pytest.mark.parametrize('side,direction', [('Buy', 1), ('Sell', -1)])
def test_mini_core_keeps_locked_atr_and_uses_its_own_supertrend(mixed, monkeypatch, side, direction):
    r = mixed
    r.service.settings_path.write_text(json.dumps({'auto_exit_enabled': False}))
    r.service.positions._core_atr_cache = None
    seen = []
    def supertrend(code):
        seen.append(code)
        return dict(value=20000 - direction * (1000 if code == 'MXFL6' else 50), direction=direction,
                    source_time='2026-10-30 07:45', available_at='2026-10-30 08:45', code=code)
    monkeypatch.setattr(r.service.positions, 'supertrend', supertrend)
    physical = place(r, role='core', side=side)
    core = next(o for o in r.service.orders() if o['id'] == physical['core_position_id'])
    assert core['stop_price'] == 20000 - direction * 240
    assert core['target_price'] == 20000 + direction * 1200
    assert core['core_risk_version'] == 2 and core['core_atr_locked_at']
    assert core['atr'] == 120 and 'MXFL6' in seen
    assert core['supertrend']['code'] == 'MXFL6'
    r.service._risk_context = lambda code: (240., pd.DataFrame())
    r.runtime.step()
    after = next(o for o in r.service.orders() if o['id'] == core['id'])
    assert after['atr'] == 120 and after['stop_price'] == core['stop_price']
    r.service.settings_path.write_text(json.dumps({'auto_exit_enabled': True}))
    r.update('2026-10-30 09:02:05', prices={'MXFL6': core['stop_price']})
    tape(r, [core['stop_price']], code='MXFL6')
    r.runtime.step()
    r.runtime.step()
    assert r.broker.legs['MXFL6'].position == 0
    assert len(r.broker.trades) == 2


@pytest.mark.parametrize('role', ['swing', 'core'])
def test_micro_signal_curve_enters_selected_mini_month_once(mixed, role):
    r = mixed
    with db.session(r.path) as conn:
        bars = db.load_minute_bars(conn, 'TMFR1')
        anchors = [dict(time=int(at.timestamp()), price=20000)
                   for at in bars.minute_start.iloc[[-5, -3, -1]]]
        curve = db.insert_trendline(conn, 'TMFR1', anchors, kind='curve', timeframe='1m')
    response = request(r, identity='arm-mini', name='arm_curve', payload=dict(
        curve_id=curve, contract_code='MXF202701', quantity=1, action='Buy',
        simulation=True, confirmed=True, position_role=role))
    assert response.status_code == 202
    r.runtime.step()
    result = r.client.get('/api/commands/arm-mini').json()
    assert result['state'] == 'succeeded', result
    r.update('2026-10-30 09:03:03', close=19999, tick=21000)
    r.runtime.step()
    assert not r.broker.trades  # a tick crossing never replaces the closed-minute signal
    r.update('2026-10-30 09:04:03', close=20001)
    r.runtime.step()
    r.runtime.step()
    entry = r.service.curve_entry.snapshot()
    assert entry['state'] == 'triggered'
    assert len(r.broker.trades) == 1
    assert r.broker.trades[0].contract.code == 'MXFA7'
    assert r.broker.legs['TMFA7'].position == 0


@pytest.mark.parametrize('stamp,expected', [
    ('2026-12-16 13:29:59', ['TMF202612', 'TMF202701', 'MXF202612', 'MXF202701']),
    ('2026-12-16 13:30:00', ['TMF202701', 'MXF202701']),
    ('2026-12-16 05:30:00+00:00', ['TMF202701', 'MXF202701']),
])
def test_expiry_uses_each_execution_contract_with_micro_signal(mixed, stamp, expected):
    r = mixed
    r.runtime.step()
    r.now[0] = pd.Timestamp(stamp)
    assert [item['code'] for item in r.service.entry_contracts()] == expected
    assert r.service._find_contract('MXFL6').code == 'MXFL6'
    with pytest.raises(ValueError, match='未到期') if len(expected) == 2 else nullcontext():
        r.service._validate_entry_contract(r.broker.legs['MXFL6'].contract)


def test_unconfigured_month_rejected_even_when_broker_catalog_contains_it(mixed):
    r = mixed
    code = 'MXFB7'
    publisher = mh.HealthPublisher(r.path, 'monitor', code, 'simulation', clock=lambda: r.now[0])
    publisher.acquire()
    r.health[code] = publisher
    publisher.publish(state='healthy', fetcher_db=str(r.path.resolve()),
                      cycle_completed_at=mh.iso(r.now[0]), bars=dict(ready=True))
    r.store.quotes([dict(code=code, mode='simulation', price=20000, volume=1,
        quote_at=mh.iso(r.now[0]), received_at=mh.iso(r.now[0]), instance='offline-monitor', generation=1)])
    path = r.path.parent / '.health' / r.path.name / 'tick-fetcher.json'
    health = mh.read_health(path)
    health['codes'].append(code)
    mh.atomic_json(path, health)
    request(r, payload=dict(contract_code='MXF202702', action='Buy', quantity=1, price=0,
        price_type='MKT', order_type='IOC', simulation=True, confirmed=True))
    r.runtime.step()
    result = r.client.get('/api/commands/order-1').json()
    assert result['state'] == 'failed' and '未到期' in result['result']['detail']
    assert not r.broker.trades


@pytest.mark.parametrize('side,direction', [('Buy', 1), ('Sell', -1)])
@pytest.mark.parametrize('protection', ['breakeven', 'profit_lock'])
def test_mini_breakeven_and_profit_lock_retain_intermediate_monthly_ticks(mixed, side, direction, protection):
    r = mixed
    row = place(r, side=side)
    r.service.update_risk_settings(row['id'], curve_id=None, stop_price=row['stop_price'],
        target_price=20000 + direction * 2000, risk_revision=row['risk_revision'],
        breakeven_enabled=protection == 'breakeven', profit_lock_enabled=protection == 'profit_lock',
        breakeven_trigger_points=100, breakeven_offset_points=5)
    r.update('2026-10-30 09:02:05', prices={'MXFL6': 20000 + direction * 700})
    points = [120, 5] if protection == 'breakeven' else [800, 500]
    tape(r, [20000 + direction * point for point in points], code='MXFL6')
    r.runtime.step()
    r.runtime.step()
    closed = next(o for o in r.service.orders() if o['id'] == row['id'])
    assert closed['exit_status'] == 'Filled'
    assert closed['avg_exit_price'] == 20000 + direction * 700
    if protection == 'breakeven':
        assert closed['breakeven_price'] == 20000 + direction * 5
    else:
        assert closed['profit_lock_peak_points'] == 800
        assert closed['profit_lock_price'] == 20000 + direction * 600
    assert r.broker.legs['MXFL6'].position == 0 and len(r.broker.trades) == 2


def test_mini_curve_exit_uses_signal_tick_but_executes_actual_mini_contract(mixed):
    r = mixed
    row = place(r)
    with db.session(r.path) as conn:
        bars = db.load_minute_bars(conn, 'TMFR1')
        anchors = [dict(time=int(at.timestamp()), price=20000) for at in bars.minute_start.iloc[[-5, -1]]]
        curve = db.insert_trendline(conn, 'TMFR1', anchors, kind='line', timeframe='1m')
    r.service.update_risk_settings(row['id'], curve_id=curve, stop_price=row['stop_price'],
        target_price=None, breakeven_enabled=False, profit_lock_enabled=False, risk_revision=row['risk_revision'])
    r.update('2026-10-30 09:02:05', signal_close=19999, prices={'MXFL6': 20010})
    tape(r, [19999], code='TMFR1')
    r.runtime.step()
    r.runtime.step()
    closed = next(o for o in r.service.orders() if o['id'] == row['id'])
    assert closed['trigger_reason'] == 'curve' and closed['exit_status'] == 'Filled'
    assert r.broker.trades[-1].contract.code == 'MXFL6' and closed['avg_exit_price'] == 20010


def test_mini_box_uses_selected_month_and_saved_percent(mixed):
    r = mixed
    row = place(r, side='Sell')
    box = dict(contract_code='MXFL6', top=20080, bottom=19950,
               start_time=1793347200, end_time=1793348100, timeframe='15m', retest_percent=33)
    saved = r.service.update_risk_settings(row['id'], curve_id=None, stop_price=row['stop_price'],
        target_price=None, breakeven_enabled=True, profit_lock_enabled=True, risk_revision=row['risk_revision'],
        take_profit_mode='box', box_exit=box)
    assert saved['box_exit_price'] == 19993
    r.update('2026-10-30 09:02:05', prices={'MXFL6': 20000})
    tape(r, [19900, 19993], code='MXFL6')
    r.runtime.step()
    r.runtime.step()
    assert r.broker.legs['MXFL6'].position == 0 and len(r.broker.trades) == 2
    with db.read_session(r.path) as conn:
        assert json.loads(conn.execute('SELECT document FROM position_exit_attempts').fetchone()[0])['reason'] == 'box'


@pytest.mark.parametrize('failure', ['generation', 'missing_quote', 'monitor'])
def test_mini_keeps_its_live_market_gates(mixed, failure):
    r = mixed
    if failure == 'monitor':
        r.health['MXFL6'].publish(state='checking')
    else:
        with db.session(r.path) as conn:
            if failure == 'generation':
                conn.execute("UPDATE market_latest_quotes SET generation=2 WHERE code='MXFL6'")
            else:
                conn.execute("DELETE FROM market_latest_quotes WHERE code='MXFL6'")
            conn.commit()
    request(r, payload=dict(contract_code='MXF202612', action='Buy', quantity=1, price=0,
        price_type='MKT', order_type='IOC', simulation=True, confirmed=True))
    r.runtime.step()
    result = r.client.get('/api/commands/order-1').json()
    assert result['state'] == 'failed' and not r.broker.trades
