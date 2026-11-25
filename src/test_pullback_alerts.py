"""Offline indicator, quote health, and durable monitor notification checks."""
import json
from types import SimpleNamespace as NS

import pandas as pd
import pytest

import alert_rules as ar
import db
import market_health as mh
import monitor
from pullback_alerts import PullbackAlerts, RULE
import session_bars as sb


@pytest.fixture
def rig(tmp_path):
    calendar = mh.SessionCalendar(dict(source='offline verified fixture',
        coverage_start='2026-11-18', coverage_end='2026-11-21', sessions=[
            dict(start='2026-11-18 15:00', end='2026-11-19 05:00'),
            dict(start='2026-11-19 08:45', end='2026-11-19 13:45'),
            dict(start='2026-11-19 15:00', end='2026-11-20 05:00')]))
    stamps = pd.date_range('2026-11-18 15:00', '2026-11-19 04:59', freq='min').append(
        pd.date_range('2026-11-19 08:45', '2026-11-19 11:59', freq='min'))
    bars = sb.add_sessions(pd.DataFrame(dict(minute_start=stamps, open=10000.,
        high=10100., low=9900., close=10000., volume=1.)))
    path = tmp_path / 'alerts.json'
    path.write_text(json.dumps({RULE: dict(enabled=True, cooldown_minutes=30)}), encoding='utf-8')
    config = ar.AlertConfig(path)
    now = pd.Timestamp('2026-11-19 11:30:17')
    source = str((tmp_path / 'source.db').resolve())
    quote = dict(code='TMFR1', mode='production', price=10001., quote_at=str(now),
                 received_at=str(now), instance='tick-owner', generation=2)
    health = dict(mode='production', db_path=source, codes=['TMFR1'], state='running',
                  instance='tick-owner', generation=2, heartbeat_at=str(now))
    return NS(bars=bars, hours=sb.minute_bars_to_hourly(bars), calendar=calendar, now=now,
              config=config, quote=quote, health=health, source=source, evaluator=PullbackAlerts())


def hits(r, **changes):
    args = dict(bars=r.bars, hourly=r.hours, quote=r.quote, health=r.health,
        calendar=r.calendar, now=r.now, config=r.config, code='TMFR1', mode='production',
        source_db=r.source, stale_seconds=30)
    args.update(changes)
    return r.evaluator.candidates(**args)


@pytest.mark.parametrize('direction', [-1, 1])
@pytest.mark.parametrize('offset,expected', [(-1, True), (0, False), (1, False)])
def test_symmetric_strict_middle_condition(rig, direction, offset, expected):
    r = rig
    if direction == 1:
        # A full prior hourly close flips standard ST, then remains bullish.
        r.hours.loc[r.hours.timestamp == pd.Timestamp('2026-11-19 08:45'),
                    ['high', 'close']] = [11100., 11000.]
    r.quote['price'] = 10000 + direction * offset
    result = hits(r)
    assert bool(result) == expected
    if result:
        assert ('偏多' if direction == 1 else '偏空') in result[0].message
        assert '20 根完整收定 K' in result[0].message


@pytest.mark.parametrize('field,value', [
    ('price', float('nan')), ('price', float('inf')), ('price', 0),
    ('instance', 'old-owner'), ('generation', 1), ('mode', 'simulation'), ('code', 'TMFL6'),
    ('quote_at', '2026-11-19 11:29:46'), ('received_at', '2026-11-19 11:29:46'),
    ('quote_at', '2026-11-19 11:30:18'), ('quote_at', None)])
def test_invalid_quote_rejected(rig, field, value):
    rig.quote[field] = value
    assert not hits(rig)


@pytest.mark.parametrize('field,value', [
    ('heartbeat_at', '2026-11-19 11:29:46'), ('state', 'disconnected'),
    ('mode', 'simulation'), ('db_path', 'other.db'), ('codes', ['OTHER']),
    ('generation', 3), ('instance', 'old'), ('audit_error', True), ('error', 'session_down'),
    ('recovery', {'pending': True})])
def test_unhealthy_source_rejected(rig, field, value):
    rig.health[field] = value
    assert not hits(rig)


def test_closed_five_sma_is_twenty_closes_and_forming_five_ignored(rig):
    r = rig
    # Last complete five-minute candle closes at 11:29; a wick does not enter SMA.
    r.bars.loc[r.bars.minute_start == pd.Timestamp('2026-11-19 11:29'), 'close'] = 10020.
    r.bars.loc[r.bars.minute_start >= pd.Timestamp('2026-11-19 11:30'), 'close'] = 20000.
    r.quote['price'] = 10001.
    assert not hits(r)  # middle = 10001 exactly
    r.quote['price'] = 10002.
    assert hits(r)
    assert r.evaluator._middle == 10001.


def test_missing_duplicate_unwarmed_and_corrected_history(rig):
    r = rig
    assert hits(r)
    original = r.bars
    r.bars = original[original.minute_start != pd.Timestamp('2026-11-19 10:32')].copy()
    assert not hits(r)
    r.bars = pd.concat([original, original[original.minute_start == pd.Timestamp('2026-11-19 10:32')]])
    assert not hits(r)
    r.bars = original.tail(50).copy()
    assert not hits(r)
    r.bars = original.copy()
    assert hits(r)
    r.hours = r.hours[r.hours.timestamp != pd.Timestamp('2026-11-19 09:45')]
    assert not hits(r)  # never carry an obsolete hourly regime over missing hour


def test_partial_hour_and_insufficient_atr(rig):
    r = rig
    r.hours.loc[r.hours.timestamp == pd.Timestamp('2026-11-19 09:45'), 'minutes'] = 59
    assert not hits(r)
    r.hours = r.hours.tail(5).copy()
    assert not hits(r)


def test_session_open_uses_previous_complete_indicators_and_current_quote(rig):
    r = rig
    r.now = pd.Timestamp('2026-11-19 15:00:01')
    r.quote.update(quote_at=str(r.now), received_at=str(r.now))
    r.health['heartbeat_at'] = str(r.now)
    # Current-session opening needs the prior session's full final hour/five.
    assert not hits(r)
    more = sb.add_sessions(pd.DataFrame(dict(
        minute_start=pd.date_range('2026-11-19 12:00', '2026-11-19 13:44', freq='min'),
        open=10000., high=10100., low=9900., close=10000., volume=1.)))
    r.bars = pd.concat([r.bars, more], ignore_index=True)
    r.hours = sb.minute_bars_to_hourly(r.bars)
    assert hits(r)
    r.quote['quote_at'] = '2026-11-19 14:59:59'
    assert not hits(r)
    assert not hits(r, now=pd.Timestamp('2026-11-19 14:00'))


def test_switches(rig):
    r = rig
    assert not hits(r, mode='mock')
    r.config.data[RULE]['enabled'] = False
    assert not hits(r)
    r.config.data[RULE]['enabled'] = True
    r.config.data['telegram_enabled'] = False
    assert not hits(r)


@pytest.mark.parametrize('field,value', [('cooldown_minutes', -1), ('cooldown_minutes', float('inf')),
    ('cooldown_minutes', True), ('cooldown_minutes', '30'), ('enabled', 'true')])
def test_config_reload_preserves_previous_valid_settings(rig, field, value):
    r = rig
    before = json.loads(json.dumps(r.config.data))
    r.config.path.write_text(json.dumps({RULE: {field: value}}), encoding='utf-8')
    assert not r.config.reload()
    assert r.config.data == before
    r.config.path.write_text(json.dumps({RULE: dict(cooldown_minutes=45)}), encoding='utf-8')
    assert r.config.reload()
    assert r.config.cooldown_minutes(RULE) == 45


def test_monitor_persistent_cooldown_exact_seconds_restart_and_direction_flip(rig, tmp_path):
    r = rig
    cfg = monitor.MonitorConfig(db_path=tmp_path/'unified.db', fetcher_db=r.source, mode='production')
    queued = []
    notifier = NS(submit=lambda alert_id, message: queued.append(message) or True)
    first = hits(r)[0]
    # Key deliberately excludes direction: changing regimes cannot reset cooldown.
    r.hours.loc[r.hours.timestamp == pd.Timestamp('2026-11-19 08:45'), ['high', 'close']] = [11100., 11000.]
    r.quote['price'] = 9999.
    opposite = hits(r)[0]
    assert first.key == opposite.key
    for offset, expected in [(0, True), (0, False), (1799, False), (1800, True), (1801, False)]:
        # New connection at each step models a restarted monitor.
        with db.session(cfg.db_path) as conn:
            assert monitor.send_rule(conn, cfg, r.config, first if offset == 0 else opposite,
                r.now + pd.Timedelta(seconds=offset), notifier=notifier) == expected
    assert len(queued) == 2


def test_monitor_wiring_checks_quote_only_cycles_and_gates(rig, tmp_path, monkeypatch):
    r = rig
    cfg = monitor.MonitorConfig(db_path=tmp_path/'unified.db', fetcher_db=r.source, mode='production')
    from fetcher_storage import SCHEMA
    queued = []
    with db.session(cfg.db_path) as conn:
        conn.executescript(SCHEMA)
        conn.execute('INSERT INTO market_latest_quotes VALUES (?,?,?,?,?,?,?,?)',
            ('TMFR1', 'production', 10001., 1., str(r.now), str(r.now), 'tick-owner', 2))
        conn.commit()
        runtime = object.__new__(monitor.MonitorRuntime)
        runtime.conn, runtime.config, runtime.alerts = conn, cfg, r.config
        runtime.last_state = NS(minute_bars=r.bars, hourly=r.hours)
        runtime.pullback_alerts, runtime.settings = PullbackAlerts(), mh.HealthSettings()
        runtime.notifier = NS(submit=lambda *args: queued.append(args) or True)
        monkeypatch.setattr(monitor.mh, 'read_health', lambda *args: r.health)
        cfg.code = 'TMFL6'
        assert runtime._check_pullback_alerts(r.calendar, r.now) == 0
        cfg.code = 'TMFR1'
        cfg.enable_telegram = False
        assert runtime._check_pullback_alerts(r.calendar, r.now) == 0
        cfg.enable_telegram = True
        assert runtime._check_pullback_alerts(r.calendar, r.now) == 1
        assert runtime._check_pullback_alerts(r.calendar, r.now + pd.Timedelta(seconds=1)) == 0
        assert len(queued) == 1


def test_confirmed_no_trade_minutes_complete_indicators_without_price_fill(rig):
    r = rig
    # Last minute of a five-minute candle and an earlier hour's minute had no
    # trades. Their prices/volume stay absent; close is the last actual trade.
    empty = {pd.Timestamp('2026-11-19 11:29'), pd.Timestamp('2026-11-19 09:02')}
    r.calendar.empty_minutes.update(empty)
    r.bars = r.bars.loc[~r.bars.minute_start.isin(empty)].copy()
    r.hours = sb.minute_bars_to_hourly(r.bars)
    before_bars, before_hours = r.bars.copy(deep=True), r.hours.copy(deep=True)
    assert hits(r)
    assert r.evaluator._middle == 10000.
    pd.testing.assert_frame_equal(r.bars, before_bars)
    pd.testing.assert_frame_equal(r.hours, before_hours)
    # An unresolved gap still resets hourly ATR; no stale regime is reused.
    r.calendar.empty_minutes.remove(pd.Timestamp('2026-11-19 09:02'))
    r.calendar = r.calendar.for_code('TMFR1')
    assert not hits(r)


def test_fully_empty_five_minute_bucket_has_no_close_even_when_confirmed(rig):
    r = rig
    empty = set(pd.date_range('2026-11-19 11:25', periods=5, freq='min'))
    r.calendar.empty_minutes.update(empty)
    r.bars = r.bars.loc[~r.bars.minute_start.isin(empty)].copy()
    r.hours = sb.minute_bars_to_hourly(r.bars)
    assert not hits(r)


def test_monitor_history_gap_outside_required_indicators_does_not_block(rig, tmp_path, monkeypatch):
    from fetcher_storage import FetcherStore
    r = rig
    # Older gap is outside the SMA window; ST has >10 complete hours since it.
    missing = pd.Timestamp('2026-11-18 15:02')
    bars = r.bars.loc[(r.bars.minute_start != missing)
                      & (r.bars.minute_start + pd.Timedelta(minutes=1) <= r.now)].copy()
    bars['amount'] = bars.close * bars.volume
    cfg = monitor.MonitorConfig(db_path=tmp_path/'unified.db', fetcher_db=r.source,
                               mode='production', alerts_config=r.config.path)
    queued = []
    notifier = NS(submit=lambda *args: queued.append(args) or True,
                  set_enabled=lambda *args: None, close=lambda: None,
                  snapshot=lambda: {}, record_error=lambda *args: None)
    monkeypatch.setattr(monitor, 'MonitorNotifier', lambda *args, **kwargs: notifier)
    store = FetcherStore(r.source)
    try:
        store.bars('TMFR1', 'production', [dict(row, complete=True) for row in bars.to_dict('records')],
                   'broker', 'broker-owner', 1)
        store.quotes([dict(r.quote, volume=1.)])
        mh.atomic_json(tmp_path/'.health'/'source.db'/'tick-fetcher.json', r.health)
        with db.session(cfg.db_path) as conn:
            db.upsert_minute_bars(conn, 'TMFR1', bars.head(1))
            runtime = monitor.MonitorRuntime(conn, cfg, settings=mh.HealthSettings(),
                calendar=r.calendar, clock=lambda: r.now, monotonic=lambda: 0.)
            try:
                runtime.step()
                health = mh.read_health(runtime.publisher.path)
                assert health['bars']['ready'] is False
                assert health['bars']['blocking_missing_count'] == 1
                assert health['state'] == 'degraded'
                assert len(queued) == 1
                assert conn.execute('SELECT kind FROM telegram_alerts').fetchone()[0] == RULE
            finally:
                runtime.close()
    finally:
        store.close()
