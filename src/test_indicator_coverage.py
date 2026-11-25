"""Shared no-trade coverage: chart fast paths, AI and core stop inputs."""
import json

import numpy as np
import pandas as pd
import pytest

import dashboard
import db
import indicator_coverage as coverage
import market_health as mh
import monitor
import session_bars as sb
from supertrend import confirmed_supertrend, calculate_supertrend
from supertrend_ai import confirmed_supertrend_ai, calculate_supertrend_ai
from test_pullback_alerts import rig


def calendar_document(code='TMFR1'):
    return dict(source='offline no-trade evidence', coverage_start='2026-11-18',
        coverage_end='2026-11-21', sessions=[
            dict(start='2026-11-18 15:00', end='2026-11-19 05:00'),
            dict(start='2026-11-19 08:45', end='2026-11-19 13:45')],
        confirmed_empty_minutes=[dict(code=code, minute_start='2026-11-19 09:02', evidence='offline fixture')])


def varying(frame):
    frame = frame.copy()
    prices = 10000 + 600 * np.sin(np.arange(len(frame)) / 80)
    frame['open'], frame['close'] = prices, prices + 1
    frame['high'], frame['low'] = prices + 4, prices - 4
    return frame


@pytest.mark.parametrize('interval,calculate', [(60, confirmed_supertrend), (15, confirmed_supertrend_ai)])
def test_confirmed_empty_preserves_indicator_history_and_actual_prices(rig, interval, calculate):
    r = rig
    bars = varying(r.bars)
    bars = bars.loc[bars.minute_start != pd.Timestamp('2026-11-19 09:02')].copy()
    intervals = sb.minute_bars_to_interval(bars, interval)
    original = intervals.copy(deep=True)
    cal = mh.SessionCalendar(calendar_document()).for_code('TMFR1')
    covered = coverage.annotate(intervals, interval, cal, minute_bars=bars)
    actual = calculate(covered, r.now)
    raw_closed = intervals[intervals.timestamp + pd.Timedelta(minutes=interval) <= r.now]
    baseline = (calculate_supertrend if interval == 60 else calculate_supertrend_ai)(raw_closed)
    np.testing.assert_allclose(actual.supertrend, baseline.supertrend, equal_nan=True)
    pd.testing.assert_frame_equal(covered.drop(columns='coverage_minutes'), original)
    pd.testing.assert_frame_equal(intervals, original)
    affected = (covered.timestamp <= pd.Timestamp('2026-11-19 09:02')) & (
        covered.timestamp + pd.Timedelta(minutes=interval) > pd.Timestamp('2026-11-19 09:02'))
    assert covered.loc[affected, 'minutes'].iloc[0] == interval - 1
    assert covered.loc[affected, 'coverage_minutes'].iloc[0] == interval
    other = coverage.annotate(intervals, interval, cal.for_code('OTHER'), minute_bars=bars)
    assert other.loc[affected, 'coverage_minutes'].iloc[0] == interval - 1


@pytest.mark.parametrize('kind', ['unknown', 'duplicate', 'observed_empty'])
def test_evidence_never_hides_other_missing_or_duplicate_minutes(rig, kind):
    missing = pd.Timestamp('2026-11-19 09:02' if kind != 'observed_empty' else '2026-11-19 09:03')
    bars = rig.bars.loc[rig.bars.minute_start != missing].copy()
    cal = mh.SessionCalendar(calendar_document()).for_code('TMFR1')
    if kind == 'unknown':
        cal = cal.for_code('OTHER')
    if kind == 'duplicate':
        bars = pd.concat([bars, bars[bars.minute_start == pd.Timestamp('2026-11-19 09:04')]])
    intervals = sb.minute_bars_to_interval(bars, 60)
    covered = coverage.annotate(intervals, 60, cal, minute_bars=bars)
    assert covered.loc[covered.timestamp.eq(pd.Timestamp('2026-11-19 08:45')), 'coverage_minutes'].iloc[0] == (0 if kind == 'duplicate' else 59)


@pytest.mark.parametrize('fast', [False, True])
def test_dashboard_hourly_and_ai_accept_no_trade_on_both_load_paths(rig, tmp_path, monkeypatch, fast):
    r = rig
    bars = varying(r.bars)
    bars = bars.loc[(bars.minute_start != pd.Timestamp('2026-11-19 09:02'))
                     & (bars.minute_start + pd.Timedelta(minutes=1) <= r.now)].copy()
    path = tmp_path/'unified.db'
    cal_path = tmp_path/'calendar.json'
    cal_path.write_text(json.dumps(calendar_document()), encoding='utf-8')
    settings = tmp_path/'health.json'
    settings.write_text(json.dumps(dict(calendar_path=str(cal_path))), encoding='utf-8')
    monkeypatch.setitem(dashboard.CONFIG, 'db_path', path)
    monkeypatch.setitem(dashboard.CONFIG, 'health_config', settings)
    monkeypatch.setattr(dashboard, '_dashboard_now', lambda: r.now)
    with db.session(path) as conn:
        db.upsert_minute_bars(conn, 'TMFR1', bars)
        if fast:
            hours = sb.minute_bars_to_hourly(bars)
            db.upsert_hourly_bars(conn, 'TMFR1', hours, monitor.last_closed_index(hours, r.now))
            db.mark_dashboard_derived(conn, 'TMFR1', db.chart_versions(conn, 'TMFR1')[0], bars, hours)
    if fast:
        monkeypatch.setattr(db, 'load_minute_bars', lambda *a, **kw: pytest.fail('fast path loaded full history'))
    data = dashboard._load('TMFR1', 30)
    assert data['hourly'].minutes.min() < 60
    assert any('value' in point for point in dashboard._supertrend_payload(data, '1h')['data'][-2:])
    if not fast:
        quarters = coverage.annotate(sb.minute_bars_to_interval(bars, 15), 15,
            data['indicator_calendar'], minute_bars=bars)
        data.update(chart_bars=quarters, visible=quarters.copy())
        assert 'value' in dashboard._supertrend_ai_payload(data, '15m')['data'][-1]


def test_db_coverage_reads_only_affected_interval(rig, tmp_path):
    bars = rig.bars.loc[rig.bars.minute_start != pd.Timestamp('2026-11-19 09:02')].copy()
    hours = sb.minute_bars_to_hourly(bars)
    with db.session(tmp_path/'unified.db') as conn:
        db.upsert_minute_bars(conn, 'TMFR1', bars)
        queries = []
        conn.set_trace_callback(queries.append)
        covered = coverage.annotate(hours, 60, mh.SessionCalendar(calendar_document()).for_code('TMFR1'),
                                    conn=conn, code='TMFR1')
        assert covered.loc[covered.timestamp.eq(pd.Timestamp('2026-11-19 08:45')), 'coverage_minutes'].iloc[0] == 60
        reads = [q for q in queries if q.startswith('SELECT minute_start')]
        assert len(reads) == 1 and 'minute_start>=' in reads[0] and 'minute_start<' in reads[0]


def test_monitor_shares_injected_calendar_without_changing_stored_counts(rig, tmp_path):
    bars = rig.bars.loc[rig.bars.minute_start != pd.Timestamp('2026-11-19 09:02')].copy()
    cfg = monitor.MonitorConfig(db_path=tmp_path/'unified.db', mode='production')
    with db.session(cfg.db_path) as conn:
        db.upsert_minute_bars(conn, 'TMFR1', bars)
        state = monitor.build_state(conn, cfg, rig.now,
            calendar=mh.SessionCalendar(calendar_document()))
        affected = state.hourly[state.hourly.timestamp == pd.Timestamp('2026-11-19 08:45')].iloc[0]
        assert affected.minutes == 59 and affected.coverage_minutes == 60
        assert pd.notna(confirmed_supertrend(state.hourly, rig.now).iloc[-1].supertrend)
