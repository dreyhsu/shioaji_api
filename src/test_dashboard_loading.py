"""Ensure fast hourly reads preserve the exact full-minute reference output."""
import json
import re

import pandas as pd
import pytest
from fastapi.testclient import TestClient

import dashboard
from dashboard_config import DashboardConfig
import db
import monitor
import session_bars as sb
from test_dashboard import minute_frame

pytestmark = pytest.mark.integration


@pytest.mark.parametrize('values, expected', [({}, 2), ({'default_entry_quantity': 3}, 3),
    ({'default_entry_quantity': 1}, 1), ({'default_entry_quantity': 100}, 100)])
def test_entry_quantity_config_reaches_both_forms(tmp_path, monkeypatch, values, expected):
    path = tmp_path / 'dashboard.json'
    path.write_text(json.dumps(values), encoding='utf-8')
    monkeypatch.setitem(dashboard.CONFIG, 'dashboard_settings', DashboardConfig.load(path))
    client = TestClient(dashboard.app)
    assert client.get('/api/dashboard-config').json()['default_entry_quantity'] == expected
    page = client.get('/')
    assert page.status_code == 200
    for field in ('trade-quantity', 'entry-quantity'):
        assert re.search(rf'<input id="{field}"[^>]*value="{expected}"', page.text)
    assert '{{default_entry_quantity}}' not in page.text


@pytest.fixture
def chart(tmp_path, monkeypatch):
    path = tmp_path / 'hourly.db'
    bars = minute_frame('2026-10-01 08:45', 60 * 24 * 10)
    with db.session(path) as conn:
        db.upsert_minute_bars(conn, 'TMFR1', bars)
    monkeypatch.setattr(dashboard.app.state, 'mock_runtime', None, raising=False)
    monkeypatch.setitem(dashboard.CONFIG, 'db_path', path)
    monkeypatch.setitem(dashboard.CONFIG, 'code', 'TMFR1')
    monkeypatch.setitem(dashboard.CONFIG, 'days', 30)
    monkeypatch.setitem(dashboard.CONFIG, 'dashboard_settings', DashboardConfig())
    dashboard._LOAD_CACHE.clear()
    yield path, bars, TestClient(dashboard.app)
    dashboard._LOAD_CACHE.clear()


def derive(path, bars):
    with db.session(path) as conn:
        revision = db.chart_versions(conn, 'TMFR1')[0]
        hourly = sb.minute_bars_to_hourly(bars)
        db.upsert_hourly_bars(conn, 'TMFR1', hourly, len(hourly) - 1)
        db.mark_dashboard_derived(conn, 'TMFR1', revision, bars, hourly)


def test_hourly_fast_path_matches_reference_without_loading_minutes(chart, monkeypatch):
    path, bars, client = chart
    reference = client.get('/api/chart?timeframe=1h').json()
    summary = client.get('/api/state').json()
    derive(path, bars)
    dashboard._LOAD_CACHE.clear()
    monkeypatch.setattr(db, 'load_minute_bars', lambda *args, **kwargs: pytest.fail('1h should not read all minutes'))
    result = client.get('/api/chart?timeframe=1h').json()
    assert result['bars'] == reference['bars']
    assert result['series'] == reference['series']
    state = client.get('/api/state').json()
    assert state['minute_bars'] == summary['minute_bars']
    assert state['hourly_atr'] == summary['hourly_atr']
    assert client.get('/api/trendlines').json() == []


def test_same_timestamp_revision_invalidates_cache_and_hourly_view(chart):
    path, bars, client = chart
    derive(path, bars)
    original = client.get('/api/chart').json()['bars'][-1]['close']
    with db.session(path) as conn:
        conn.execute('UPDATE minute_bars SET close=close+100, high=high+100 WHERE code=? AND minute_start=?',
                     ('TMFR1', db._text(bars.iloc[-1]['minute_start'])))
        conn.commit()
    result = client.get('/api/chart').json()
    assert result['bars'][-1]['close'] == original + 100


def test_hourly_curve_values_match_after_switching_to_fast_path(chart):
    path, bars, client = chart
    hourly = sb.minute_bars_to_hourly(bars)
    anchors = [dict(time=dashboard._epoch(row.timestamp), price=float(row.close))
               for row in hourly.iloc[[3, 12, 25]].itertuples()]
    with db.session(path) as conn:
        curve = db.insert_trendline(conn, 'TMFR1', anchors, kind='curve', timeframe='1h', label='測試曲線')
    before = client.get('/api/chart').json()['series']
    derive(path, bars)
    dashboard._LOAD_CACHE.clear()
    after = client.get('/api/chart').json()['series']
    assert before == after
    # A curve edit from another process also invalidates cached labels/geometry.
    with db.session(path) as conn:
        conn.execute('UPDATE trendlines SET label=? WHERE id=?', ('新名稱', curve))
        conn.commit()
    assert '新名稱' in client.get('/api/chart').json()['series'][-1]['label']


def test_smaller_timeframes_load_minutes_on_demand(chart, monkeypatch):
    path, bars, client = chart
    derive(path, bars)
    original = db.load_minute_bars
    calls = []
    def load(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)
    monkeypatch.setattr(db, 'load_minute_bars', load)
    client.get('/api/chart?timeframe=1h')
    assert not calls
    assert client.get('/api/chart?timeframe=5m').status_code == 200
    assert len(calls) == 1


def test_public_dashboard_config_is_safe_and_defaults_apply(chart, monkeypatch):
    _, _, client = chart
    monkeypatch.setitem(dashboard.CONFIG, 'dashboard_settings', DashboardConfig(default_timeframe='5m', initial_bars=80))
    public = client.get('/api/dashboard-config').json()
    assert public['initial_bars'] == 80 and public['history_days'] == 30
    assert not {'host', 'port', 'db_path', 'trade_url', 'cache_seconds'} & public.keys()
    assert client.get('/api/chart').json()['timeframe'] == '5m'
    assert client.get('/api/chart?timeframe=1h').json()['timeframe'] == '1h'


@pytest.mark.parametrize('timeframe', ['1m', '5m', '15m', '1h'])
def test_configured_window_matches_larger_history_and_can_expand(chart, monkeypatch, timeframe):
    path, minutes, client = chart
    source = sb.minute_bars_to_interval(minutes, {'1m': 1, '5m': 5, '15m': 15, '1h': 60}[timeframe])
    anchors = [dict(time=dashboard._epoch(row.timestamp), price=float(row.close))
               for row in source.iloc[[0, 1, 2]].itertuples()]
    with db.session(path) as conn:
        db.insert_trendline(conn, 'TMFR1', anchors, kind='curve', timeframe=timeframe)
    monkeypatch.setitem(dashboard.CONFIG, 'dashboard_settings', DashboardConfig(
        timeframes={timeframe: {'load_bars': 17, 'visible_bars': 9}}))
    query = '/api/chart?timeframe=' + timeframe
    small = client.get(query).json()
    reference = client.get(query + '&limit=10000').json()
    assert small['limit'] == 17 and small['has_more']
    assert len(small['bars']) == 17
    assert small['bars'] == reference['bars'][-17:]
    for series, full in zip(small['series'], reference['series']):
        assert series['name'] == full['name']
        assert series['data'] == full['data'][-17:]
    assert small['supertrend']['data'] == reference['supertrend']['data'][-17:]
    if timeframe == '15m':
        assert small['supertrend_ai']['data'] == reference['supertrend_ai']['data'][-17:]
    expanded = client.get(query + '&limit=34').json()
    assert len(expanded['bars']) == 34
    assert expanded['bars'][-17:] == small['bars']
    assert client.get(query).json()['bars'] == small['bars']  # cache is not truncated/mutated
    public = client.get('/api/dashboard-config').json()
    assert public['timeframes'][timeframe] == {'load_bars': 17, 'visible_bars': 9}
    assert client.get('/api/bars?timeframe=' + timeframe).json()['bars'] == small['bars']


@pytest.mark.parametrize('values', [
    {'load_bars': 0}, {'load_bars': 10001}, {'load_bars': True},
    {'load_bars': 20, 'visible_bars': 21}, {'visible_bars': 0},
])
def test_invalid_timeframe_window_is_rejected(values):
    with pytest.raises(ValueError):
        DashboardConfig(timeframes={'1m': values})


def test_window_fallback_and_query_validation(chart):
    assert DashboardConfig(initial_bars=450).window('5m').load_bars == 450
    assert DashboardConfig(initial_bars=80).window('5m').visible_bars == 80
    _, _, client = chart
    for limit in ('-1', '10001', 'bad'):
        assert client.get('/api/chart?limit=' + limit).status_code == 422
