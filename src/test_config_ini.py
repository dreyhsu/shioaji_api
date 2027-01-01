"""Typed INI migration, reload semantics and legacy-input compatibility."""
from datetime import date, timedelta
from pathlib import Path

import pytest

from config_io import dumps_config, loads_config, read_config
from dashboard_config import DashboardConfig
from external_reconciliation import trading_day
from runtime_config import RuntimeConfig, DEFAULT_RUNTIME
from mock_config import load_mock_config
import market_health as mh
from market_fetcher import FetcherSettings
from alert_rules import AlertConfig
from trading import TradingService
from position_manager import PositionManager
from test_independent_trade import rig

CONFIG = Path(__file__).resolve().parents[1] / 'config'
NAMES = ('runtime', 'dashboard', 'trading', 'alerts', 'mock', 'market_services',
         'market_health', 'market_calendar', 'market_calendar.example')


def normalized(value):
    if isinstance(value, dict):
        return {key: normalized(item) for key, item in value.items()
                if key not in {'_comment', '_telegram_enabled_comment', '_utc_offset_comment'}
                and not key.startswith('_comment_')}
    if isinstance(value, list):
        return [normalized(item) for item in value]
    if isinstance(value, str) and value in {name + '.json' for name in NAMES}:
        return value[:-5] + '.ini'
    return value


@pytest.mark.parametrize('name', NAMES)
def test_shipped_ini_preserves_every_value_and_calendar_evidence(name):
    old = read_config(CONFIG / (name + '.json'))
    new = read_config(CONFIG / (name + '.ini'))
    expected = normalized(old)
    if name == 'runtime':
        expected['contracts'] = ['TMFR1', 'TMFA7']
    if name == 'market_calendar':
        # The frozen JSON ends after the Dec 31 night session.
        assert new['source'].startswith(expected['source'])
        assert new['coverage_end'] > expected['coverage_end']
        for key in ('sessions', 'sources'):
            assert new[key][:len(expected[key])] == expected[key]
        assert '2027/1/1' in ' '.join(new['notes'])
        for key in ('source', 'sources', 'coverage_end', 'sessions', 'notes'):
            del new[key], expected[key]
    if name == 'market_health':
        # Enabled on 2026-12-31 after repeated 401 disconnects; the JSON is frozen.
        assert new.pop('trading_reconnect_enabled') is True
        assert expected.pop('trading_reconnect_enabled') is False
    if name == 'trading':
        # New INI-only defaults were added after the format migration. Legacy
        # files remain untouched for running older processes.
        expected.update(stop_atr_multiplier=0.5, target_atr_multiplier=2.0)
    if name == 'market_health':
        expected.update(position_sync_seconds=600, accounting_retry_seconds=60,
                        margin_sync_seconds=900, realized_sync_seconds=900)
    if name == 'market_services':
        expected.update(tick_publish_seconds=.05)
    assert new == expected
    text = (CONFIG / (name + '.ini')).read_text(encoding='utf-8')
    assert text.startswith('; ') and any('\u4e00' <= char <= '\u9fff' for char in text)


def test_all_production_config_readers_accept_new_files_without_connecting():
    runtime = RuntimeConfig.load()
    old = RuntimeConfig.load(CONFIG / 'runtime.json')
    assert DEFAULT_RUNTIME.suffix == '.ini'
    assert runtime.mode == old.mode and runtime.signal_code == old.signal_code
    assert runtime.contracts == ['TMFR1', 'TMFA7']
    assert runtime.acquisition_db == old.acquisition_db and runtime.unified_db == old.unified_db
    assert all(getattr(runtime, name).suffix == '.ini' for name in
               ('market_config', 'health_config', 'trading_config', 'dashboard_config', 'mock_config'))
    assert DashboardConfig.load(runtime.dashboard_config).window('1m').load_bars == 300
    assert load_mock_config(runtime.mock_config).replay.start_bar == load_mock_config(CONFIG / 'mock.json').replay.start_bar
    health = mh.load_settings(runtime.health_config)
    market = FetcherSettings.load(runtime.market_config)
    assert health.calendar_path == market.calendar_path == str(CONFIG / 'market_calendar.ini')
    old_cal = mh.SessionCalendar.load(CONFIG / 'market_calendar.json')
    new_cal = mh.SessionCalendar.load(health.calendar_path)
    assert not new_cal.error and new_cal.sessions[:len(old_cal.sessions)] == old_cal.sessions
    assert new_cal.empty_minutes_by_code == old_cal.empty_minutes_by_code
    assert AlertConfig(CONFIG / 'alerts.ini').last_error is None
    assert mh.SessionCalendar.load(CONFIG / 'market_calendar.example.ini').error


def test_2027_january_february_calendar_and_night_business_dates():
    cal = mh.SessionCalendar.load(CONFIG / 'market_calendar.ini')
    assert not cal.error and cal.covered('2027-02-28 23:59')
    expected = []
    day = date(2027, 1, 1)
    while day < date(2027, 3, 1):
        closed = day == date(2027, 1, 1) or date(2027, 2, 2) <= day <= date(2027, 2, 10)
        if day.weekday() < 5 and not closed:
            expected.extend([(f'{day} 08:45:00', f'{day} 13:45:00'),
                             (f'{day} 15:00:00', f'{day + timedelta(days=1)} 05:00:00')])
        day += timedelta(days=1)
    assert [(str(a), str(b)) for a, b in cal.sessions if date(2027, 1, 1) <= a.date() < day] == expected
    assert trading_day('2027-01-01 04:59', cal) == '2027-01-04'
    assert trading_day('2027-02-02 04:59', cal) == '2027-02-11'
    assert trading_day('2027-02-26 15:00', cal) == '2027-03-02'


@pytest.mark.parametrize('value', [True, False, 2, 2.5, None, '', '2', 'true', 'null',
    ' leading ', '中文 % # ;', ';not a comment', '#not a comment', 'line1\nline2',
    r'C:\Users\中文\config.ini', 'https://example.test/?a=1;b=2#part', [], {},
    ['one'], ['true', 'two'], [';a', '#b', ''], [1, 2.0, False, None],
    [{'from_points': 0, 'giveback_ratio': .5}, {'from_points': 500, 'giveback_ratio': .4}]])
def test_roundtrip_preserves_types_and_literal_text(value):
    original = {'test': value}
    result = loads_config(dumps_config(original), 'settings.ini')
    assert result == original
    assert type(result['test']) is type(value)


@pytest.mark.parametrize('text', ['', 'mode=production', '[settings]\na=1\na=2',
    '[a]\nb=1\n[a]\nc=2', '[settings]\na=true\n[a]\nb=2',
    '[DEFAULT]\na=1\n[settings]\nb=2', '[rows.1]\na=2',
    '[rows.0]\na=2\n[rows.name]\na=3', '[settings]\na.b=2',
    '[settings]\nrows=[1,2]', '[settings]\na={"b":1}'])
def test_invalid_or_ambiguous_ini_is_rejected(text):
    with pytest.raises(ValueError):
        loads_config(text, 'bad.ini')


def test_legacy_json_is_only_read_when_explicitly_selected(tmp_path):
    path = tmp_path / 'settings.json'
    path.write_text('{"enabled":false}', encoding='utf-8-sig')
    assert read_config(path) == {'enabled': False}
    ini = path.with_suffix('.ini')
    ini.write_text(path.read_text(encoding='utf-8-sig'), encoding='utf-8')
    with pytest.raises(ValueError):
        read_config(ini)


def test_ini_risk_hot_reload_and_whole_policy_fallback(tmp_path):
    path = tmp_path / 'trading.ini'
    service = object.__new__(TradingService)
    service.settings_path = path
    positions = PositionManager(service)
    valid = dict(auto_entry_enabled=False, auto_exit_enabled=False,
        breakeven_trigger_points=200, breakeven_offset_points=15,
        profit_lock_trigger_points=500, profit_lock_tiers=[dict(from_points=0, giveback_ratio=.4)],
        core_position=dict(profit_lock_trigger_points=1000, profit_lock_giveback_ratio=.5))
    path.write_text(dumps_config(valid), encoding='utf-8-sig')
    assert not service.auto_entry_enabled() and not service.auto_exit_enabled()
    assert service.breakeven_settings()['breakeven_offset_points'] == 15
    assert service._profit_lock_policy().trigger_points == 500
    assert positions.policy().trigger_points == 1000
    path.write_text('[settings]\nprofit_lock_trigger_points=1\nprofit_lock_trigger_points=2', encoding='utf-8')
    assert service._profit_lock_policy().trigger_points == 500
    assert service._profit_lock_config_error == 'invalid_config'
    assert positions.policy().trigger_points == 1000 and positions.config_error == 'invalid_config'
    valid['profit_lock_trigger_points'] = 600
    valid['core_position']['profit_lock_trigger_points'] = 1200
    path.write_text(dumps_config(valid), encoding='utf-8')
    assert service._profit_lock_policy().trigger_points == 600
    assert positions.policy().trigger_points == 1200
    assert not positions.config_error and not service._profit_lock_config_error


def test_ini_alert_hot_reload_keeps_last_valid_configuration(tmp_path):
    path = tmp_path / 'alerts.ini'
    path.write_text(dumps_config(dict(telegram_enabled=False, cooldown_minutes=7)), encoding='utf-8')
    alerts = AlertConfig(path)
    assert not alerts.telegram_enabled and not alerts.last_error
    path.write_text('[settings]\ntelegram_enabled=1\n', encoding='utf-8')
    assert not alerts.reload() and not alerts.telegram_enabled and alerts.last_error
    path.write_text(dumps_config(dict(telegram_enabled=True, cooldown_minutes=9)), encoding='utf-8')
    assert alerts.reload() and alerts.telegram_enabled and not alerts.last_error


@pytest.mark.integration
def test_independent_trade_uses_ini_policy_with_offline_broker(rig):
    from test_independent_trade import request
    r = rig
    settings = r.path.parent / 'trading.ini'
    config = dict(auto_entry_enabled=True, auto_exit_enabled=False,
        breakeven_trigger_points=200, breakeven_offset_points=15,
        profit_lock_trigger_points=500,
        profit_lock_tiers=[dict(from_points=0, giveback_ratio=.5)])
    settings.write_text(dumps_config(config), encoding='utf-8')
    r.service.settings_path = settings
    assert request(r).status_code == 202
    r.runtime.step()
    r.runtime.step()
    result = r.client.get('/api/commands/order-1').json()
    assert result['state'] == 'succeeded'
    snapshot = r.client.get('/api/snapshot').json()
    assert len(snapshot['orders']) == 1
    assert snapshot['orders'][0]['profit_lock_trigger_points'] == 500
    assert not snapshot['status']['auto_exit_enabled']
    config['profit_lock_trigger_points'] = 600
    settings.write_text(dumps_config(config), encoding='utf-8')
    r.runtime.step()
    assert r.client.get('/api/snapshot').json()['orders'][0]['profit_lock_trigger_points'] == 600
