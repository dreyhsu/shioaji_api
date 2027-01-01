"""Offline tests for the intervals between full market/command cycles."""
import json
import sys
import threading
import time
from dataclasses import replace
from types import SimpleNamespace

import pandas as pd
import pytest

import db
import market_health as mh
from market_fetcher import FetcherSettings
from monitor_ticks import MonitorTickWorker
from test_market_fetchers import FakeApi, rig as fetcher_rig
from test_monitor_recovery import runtime
from test_independent_trade import rig, request
from test_tick_exits import position
from test_core_positions import setup_core, place

pytestmark = pytest.mark.integration


def publish(r, prices, *, generation=1):
    r.now[0] += pd.Timedelta(milliseconds=100)
    r.mono[0] += .1
    ticks = [dict(tick_id=f'fast:{r.now[0]}:{i}', code='TMF209912', mode='simulation', price=price,
                  quote_at=str(r.now[0] - pd.Timedelta(microseconds=len(prices)-i-1)),
                  received_at=str(r.now[0]), instance='offline-monitor', generation=generation)
             for i, price in enumerate(prices)]
    r.store.quotes([dict(ticks[-1], volume=1)], ticks)


def test_short_core_stop_survives_trade_health_write_denial(rig, monkeypatch):
    r = rig
    setup_core(r, monkeypatch, side='Sell')
    r.update(close=38138)
    physical = place(r, role='core', side='Sell')
    core = r.service.positions.lookup(physical['core_position_id'])
    r.service.update_risk_settings(core['id'], curve_id=None, stop_price=38395,
        target_price=core['target_price'], breakeven_enabled=False, confirmed=True,
        risk_revision=core['risk_revision'])
    r.service.settings_path.write_text(json.dumps({'auto_exit_enabled': True}), encoding='utf8')
    health = r.service._health.path
    previous = health.read_bytes()
    original = mh.atomic_json

    def denied(path, document):
        if path == health:
            raise PermissionError(13, 'private detail')
        return original(path, document)

    with monkeypatch.context() as patch:
        patch.setattr(mh, 'atomic_json', denied)
        publish(r, [38289])
        r.runtime.step()
        status = r.client.get('/api/snapshot').json()['status']
        assert status['broker_ready'] and not status['recovery']['pending']
        assert status['health_write_error']['error_type'] == 'PermissionError'
        assert health.read_bytes() == previous
        r.update('2026-10-30 09:20:26', close=38361)
        r.runtime.step()
        stale = r.client.get('/api/snapshot').json()
        assert not stale['status']['connected']
        for orders in (stale['orders'], stale['status']['orders']):
            protection = next(row['protection'] for row in orders if row['id'] == core['id'])
            assert protection['status_unverified'] and not protection['fixed_stop']
        publish(r, [38395, 38498, 38361])
        r.runtime.step()
        r.runtime.step()
        assert len(r.broker.trades) == 2 and r.broker.position == 0
        assert not r.client.get('/api/snapshot').json()['status']['connected']
    r.runtime.step()
    assert len(r.apis) == 1 and len(r.broker.trades) == 2
    assert r.client.get('/api/snapshot').json()['status']['health_write_error'] is None
    with db.read_session(r.path) as conn:
        hit = conn.execute('SELECT reason,hit_at FROM managed_tick_exit_hits WHERE order_id=?',
                           (core['id'],)).fetchone()
        assert hit['reason'] == 'stop'
        assert pd.Timestamp(hit['hit_at']) == r.now[0] - pd.Timedelta(microseconds=2)
    log = (r.path.parent / 'logs' / 'trade_events.jsonl').read_text(encoding='utf8')
    # The fixture advances the monotonic clock 61 seconds at the second publish.
    assert log.count('"health_write_failed"') == 2
    assert log.count('"health_write_recovered"') == 1
    assert 'private detail' not in log and 'trade_cycle_failed' not in log


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows denies replacement of a shared reader')
def test_windows_open_heartbeat_reader_keeps_fast_stop_live(rig):
    r = rig
    order = position(r, action='Sell')
    with r.service._health.path.open('rb') as reader:
        r.runtime.step()
        assert reader.read()
        assert r.service._health_write_error['error_type'] == 'PermissionError'
        assert not r.service._recovery.pending and r.service._broker_ready
        r.service._wake.clear()
        publish(r, [order['stop_price'], 20000])
        r.service.protect_new_ticks()
        assert len(r.broker.trades) == 2
    r.runtime.step()
    assert r.service._health_write_error is None
    assert len(r.apis) == 1 and len(r.broker.trades) == 2


def test_audit_write_failure_cannot_mask_session_failure(rig, monkeypatch):
    r = rig
    r.runtime.step()
    path = r.path.parent / 'logs' / 'trade_events.jsonl'
    original = type(path).open

    def denied(file, *args, **kwargs):
        if file == path:
            raise PermissionError(13, 'private detail')
        return original(file, *args, **kwargs)

    def disconnected():
        raise ConnectionError('private detail')

    with monkeypatch.context() as patch:
        patch.setattr(type(path), 'open', denied)
        patch.setattr(r.service, 'drain_order_events', disconnected)
        r.runtime.step()
    health = mh.read_health(r.service._health.path)
    assert health['audit_error'] == 'PermissionError'
    assert health['error'] == {'kind': 'transport', 'type': 'ConnectionError'}
    assert r.service._recovery.pending and not r.service._broker_ready
    assert 'private detail' not in json.dumps(health)


@pytest.mark.parametrize('stage', ['market_update', 'tick_protection'])
def test_unattributed_permission_failure_requires_fresh_broker_verification(rig, monkeypatch, stage):
    r = rig
    order = position(r, action='Sell')

    def denied():
        raise PermissionError(13, 'private detail')

    with monkeypatch.context() as patch:
        if stage == 'tick_protection':
            patch.setattr(r.service, 'protect_new_ticks', denied)
            r.service._wake.clear()
            r.runtime._wait_for_cycle()
        else:
            patch.setattr(r.service, 'drain_order_events', denied)
            r.runtime.step()
    assert not r.service._broker_ready and not r.service._sync_ok
    assert r.service._reconcile_required and not r.service._recovery.pending
    publish(r, [order['stop_price']])
    with monkeypatch.context() as patch:
        patch.setattr(r.broker, 'list_positions', lambda *args, **kwargs: denied())
        r.runtime.step()
    assert not r.service._broker_ready and len(r.broker.trades) == 1
    r.update('2026-10-30 09:03:06', close=20000)
    publish(r, [order['stop_price'], 20000])
    r.runtime.step()
    r.runtime.step()
    assert r.service._broker_ready and len(r.apis) == 1
    assert len(r.broker.trades) == 2 and r.broker.position == 0
    log = (r.path.parent / 'logs' / 'trade_events.jsonl').read_text(encoding='utf8')
    failure = next(item for item in map(json.loads, log.splitlines()) if item['event'] == 'trade_cycle_failed')
    assert failure['reason'] == 'permission' and failure['stage'] == stage
    assert failure['module'] == 'test_fast_protection' and failure['function'] == 'denied'
    assert failure['errno'] == 13 and 'private detail' not in log


@pytest.mark.parametrize('failure, reason', [
    (TimeoutError(), 'transport'),
    (RuntimeError('SessionNotEstablished'), 'session'),
    (PermissionError('Response Code: 401'), 'authentication'),
    (RuntimeError('Response Code: 429'), 'rate_limit'),
])
def test_broker_failure_still_suspends_stops_when_health_write_fails(rig, monkeypatch, failure, reason):
    r = rig
    order = position(r, action='Sell')

    def fail():
        raise failure

    def denied(**changes):
        raise PermissionError(13, 'health file locked')

    with monkeypatch.context() as patch:
        patch.setattr(r.service, 'drain_order_events', fail)
        patch.setattr(r.service._health, 'publish', denied)
        r.runtime.step()
    publish(r, [order['stop_price']])
    r.runtime.step()
    assert not r.service._broker_ready and r.service._recovery.pending
    assert r.service._recovery.reason == reason
    assert len(r.apis) == len(r.broker.trades) == 1


def test_fetcher_real_config_publishes_whole_tape_before_one_second(fetcher_rig):
    r = fetcher_rig
    settings = replace(FetcherSettings(), tick_publish_seconds=FetcherSettings.load().tick_publish_seconds)
    service = r.create(settings=settings)
    service.step()
    r.apis[0].tick(r.now[0], 20000)
    service.step()
    r.advance('2026-10-30 09:00:00.020', .02)
    r.apis[0].tick(r.now[0], 19800)
    service.step()
    r.advance('2026-10-30 09:00:00.055', .035)
    r.apis[0].tick(r.now[0], 20001)
    service.step()
    assert [t[0] for t in service.store.conn.execute(
        'SELECT price FROM market_risk_ticks ORDER BY seq')] == [20000, 19800, 20001]


def test_monitor_moves_tape_without_indicator_step_and_never_rolls_back_head(runtime):
    r = runtime
    r.live()
    r.put()
    r.item.step()
    r.item.start_tick_worker()
    worker = r.item._tick_worker
    for size in (1, 600):
        ticks = [dict(tick_id=f'new:{size}:{i}', code='TMFR1', mode='simulation', price=20100+i,
                      quote_at=str(r.now[0]), received_at=str(r.now[0]), instance='offline', generation=1)
                 for i in range(size)]
        r.store.quotes([dict(ticks[-1], volume=1)], ticks)
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            row = r.conn.execute('''SELECT q.price,h.seq,t.price FROM market_latest_quotes q
                JOIN market_risk_tick_heads h USING(code,mode) JOIN market_risk_ticks t ON t.seq=h.seq''').fetchone()
            if row:
                assert row[0] == row[2]
                if row[0] == ticks[-1]['price']:
                    break
            time.sleep(.005)
        else:
            pytest.fail(f'tick transfer timed out: {worker.error}')
        assert worker.healthy()
        r.mono[0] += 2
        r.item.step()
        assert r.conn.execute('SELECT seq FROM market_risk_tick_heads').fetchone()[0] == row[1]
    r.item.close()
    assert not worker.thread.is_alive()
    assert r.conn.execute('SELECT COUNT(*) FROM market_risk_ticks').fetchone()[0] == 601


@pytest.mark.parametrize('kind', ['stop', 'target', 'breakeven', 'core', 'wave'])
def test_fast_exit_before_next_cycle_with_intrabatch_reversal(rig, kind, monkeypatch):
    r = rig
    if kind == 'core':
        setup_core(r, monkeypatch)
        place(r, role='core')
    else:
        position(r)
        if kind == 'wave':
            r.service.positions.ensure_waves({('TMF209912', 'Buy')})
    r.service.settings_path.write_text(json.dumps(dict(auto_exit_enabled=True,
        breakeven_trigger_points=100, breakeven_offset_points=30)), encoding='utf8')
    r.service._wake.clear()
    with db.worker_sessions(r.path):
        publish(r, [20001])
        r.service.protect_new_ticks()
        assert len(r.broker.trades) == 1
        publish(r, {'target': [20500, 20010], 'breakeven': [20150, 20030, 20150]}.get(kind, [19000, 20010]))
        r.service.protect_new_ticks()
        assert len(r.broker.trades) == 2, (r.service._broker_ready, r.service._reconcile_error)
        r.service.protect_new_ticks()
    r.runtime.step()
    assert len(r.broker.trades) == 2 and r.broker.position == 0 and len(r.apis) == 1
    with db.read_session(r.path) as conn:
        hit = conn.execute('SELECT reason FROM managed_tick_exit_hits').fetchone()
        assert hit[0] == ('target' if kind == 'target' else 'stop')


@pytest.mark.parametrize('block', ['generation', 'monitor', 'broker', 'command', 'session', 'closed'])
def test_fast_cycle_obeys_original_gates_and_command_priority(rig, block):
    r = rig
    position(r)
    publish(r, [19000], generation=2 if block == 'generation' else 1)
    if block == 'monitor':
        r.health['TMF209912'].publish(state='failed')
    if block == 'broker':
        r.service._broker_ready = False
    if block == 'command':
        request(r, identity='waiting')
    if block == 'session':
        r.service._session_down.set()
    if block == 'closed':
        r.now[0] = pd.Timestamp('2026-10-30 14:00')
    r.service._wake.clear()
    r.service.protect_new_ticks()
    assert len(r.broker.trades) == 1
    if block == 'command':
        assert r.service._wake.is_set()
    with db.read_session(r.path) as conn:
        assert not conn.execute('SELECT 1 FROM managed_tick_exit_hits').fetchone()


def test_worker_sessions_isolate_uncommitted_writes_and_release_read_snapshots(tmp_path, monkeypatch):
    path = tmp_path / 'test.db'
    with db.session(path) as conn:
        conn.execute('CREATE TABLE sample(id INTEGER)')
    monkeypatch.setattr(db, 'init_schema', lambda *args: pytest.fail('repeated schema setup'))
    with db.worker_sessions(path):
        with db.session(path) as writer:
            writer.execute('INSERT INTO sample VALUES (1)')
            with db.read_session(path) as reader:
                reader.execute('BEGIN')
                assert not reader.execute('SELECT * FROM sample').fetchall()
        with db.transaction(path) as again:
            assert again is writer and not again.in_transaction
            again.execute('INSERT INTO sample VALUES (2)')
        with db.read_session(path) as reused:
            assert reader is reused and not reused.in_transaction
            assert [r[0] for r in reused.execute('SELECT * FROM sample')] == [2]


@pytest.mark.parametrize('route', ['curve', 'box', 'giveback'])
def test_special_exits_in_fast_cycle(rig, route):
    r = rig
    if route == 'giveback':
        from test_profit_lock import enable_tick_lock
        enable_tick_lock(r)
        publish(r, [20800, 20500, 20700])
    else:
        order = position(r)
        if route == 'box':
            from test_box_exit import save
            saved = save(r, order)
            publish(r, [20100, saved['box_exit_price'], 20100])
        else:
            from test_tick_exits import tape
            anchors = [dict(time=int(pd.Timestamp(t).value // 10**9), price=20000)
                       for t in ('2026-10-30 08:55', '2026-10-30 08:56')]
            with db.transaction(r.path) as conn:
                curve = db.insert_trendline(conn, 'TMFR1', anchors, kind='line', timeframe='1m')
                conn.execute('UPDATE managed_orders SET curve_id=?,target_price=NULL WHERE id=?',
                             (curve, order['id']))
            publish(r, [20001])
            tape(r, [19999, 20001], code='TMFR1')
    r.service._wake.clear()
    with db.worker_sessions(r.path):
        r.service.protect_new_ticks()
    assert len(r.broker.trades) == 2
    with db.read_session(r.path) as conn:
        reason = conn.execute('SELECT reason FROM managed_tick_exit_hits').fetchone()[0]
        assert reason == ('stop' if route == 'giveback' else route)


@pytest.mark.parametrize('prices', [(19000, 20000), (20500, 20000),
                                   (20000,) * 190 + (19000, 20000)])
def test_real_worker_loops_exit_on_intermediate_tick(rig, fetcher_rig, monkeypatch, prices):
    """Wall-clock smoke measurement, no network or live SDK; avoid flaky timing assertions."""
    r, f = rig, fetcher_rig
    position(r)
    code = 'TMF209912'
    init = FakeApi.__init__
    def contracts(api):
        init(api)
        api.Contracts.Futures.TMF[code] = SimpleNamespace(code=code, symbol=code)
    monkeypatch.setattr(FakeApi, '__init__', contracts)
    f.now[0] = r.now[0]
    source = f.create(codes=[code], settings=replace(FetcherSettings(), tick_publish_seconds=.05))
    source.monotonic = time.monotonic
    source.step()
    f.apis[0].tick(f.now[0], 20000, code=code)
    source.step()
    r.health[code].publish(fetcher_db=str(source.db_path))
    config = SimpleNamespace(code=code, db_path=r.path, fetcher_db=source.db_path, mode='simulation')
    worker = MonitorTickWorker(config, r.service.health_settings, lambda: r.now[0])
    waiting, submitted = threading.Event(), threading.Event()
    marks = {}
    wait = r.runtime._wait_for_cycle
    def observe_wait():
        waiting.set()
        wait()
    protect = r.service.protect_new_ticks
    def observe_protection():
        marks['fast'] = True
        try:
            protect()
        finally:
            marks['fast'] = False
    send = r.broker.place_order
    def observe_send(*args, **kwargs):
        marks['send'] = time.perf_counter()
        marks['sent_fast'] = marks.get('fast')
        marks['thread'] = threading.current_thread()
        result = send(*args, **kwargs)
        submitted.set()
        return result
    monkeypatch.setattr(r.runtime, '_wait_for_cycle', observe_wait)
    monkeypatch.setattr(r.service, 'protect_new_ticks', observe_protection)
    monkeypatch.setattr(r.broker, 'place_order', observe_send)
    worker.start()
    try:
        r.runtime.start()
        assert waiting.wait(10)
        f.now[0] = r.now[0] = r.now[0] + pd.Timedelta(milliseconds=100)
        # Make the first publish ineligible until the configured interval expires.
        source.last_publish = time.monotonic()
        start = time.perf_counter()
        for price in prices:
            f.apis[0].tick(f.now[0], price, code=code)
        while time.perf_counter() - start < 3:
            source.step()
            if not source.pending_ticks:
                break
            time.sleep(.025)
        published = time.perf_counter()
        assert submitted.wait(10), worker.error
        assert marks['thread'] is r.runtime.thread and marks['sent_fast']
        print(f"{len(prices)} ticks: offline callback to store {(published-start)*1000:.1f} ms, "
              f"callback to fake SDK {(marks['send']-start)*1000:.1f} ms")
    finally:
        r.runtime.close()
        worker.close()
    assert len(r.broker.trades) == 2 and len(r.apis) == 1


def test_new_quote_during_cycle_rebinds_to_published_tape(rig):
    r = rig
    order = position(r)
    r.service.load_quotes()
    publish(r, [19000, 20010])
    with db.worker_sessions(r.path):
        r.service._apply_tick_profit_lock(r.service._active_order(order['id']))
    with db.read_session(r.path) as conn:
        assert conn.execute('SELECT reason FROM managed_tick_exit_hits').fetchone()[0] == 'stop'
    # The broker contract code can differ from the symbolic DB alias.
    assert r.service._quotes[order['contract_code']]['price'] == 20010


def test_fast_burst_wakes_full_cycle_without_jumping_cursor(rig):
    r = rig
    position(r)
    publish(r, [20010] * 256 + [19000, 20010])
    r.service._wake.clear()
    with db.worker_sessions(r.path):
        r.service.protect_new_ticks()
        assert r.service._wake.is_set() and len(r.broker.trades) == 1
        with db.read_session(r.path) as conn:
            assert conn.execute('SELECT tick_seq FROM managed_profit_lock_ticks').fetchone()[0] == 256
        r.runtime.step()
        assert len(r.broker.trades) == 2
