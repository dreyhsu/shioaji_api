"""Causality and execution tests for the isolated offline research CLI."""
from dataclasses import replace
import hashlib
import importlib
import sqlite3

import numpy as np
import pandas as pd
import pytest

import backtest_supertrend_bollinger as bt


def bars_at(stamps, code='TMFK6', price=1000):
    return pd.DataFrame(dict(code=code, minute_start=stamps, open=float(price), high=float(price),
                             low=float(price), close=float(price), volume=1., source='broker'))


def fixture_run(side=1, closes=None, flat='09:15'):
    window = bt.Window('2026-11-02 day', '2026-11-02', 'day',
                       pd.Timestamp('2026-11-02 08:45'), pd.Timestamp(f'2026-11-02 {flat}'))
    frame = bars_at(pd.date_range(window.start, window.flat_at, freq='min'))
    stamps = pd.date_range(window.start, window.flat_at, freq='5min', inclusive='left')
    if closes is None:
        closes = [1000, 1010] + [1010] * (len(stamps)-2) if side == 1 else [1000, 990] + [990] * (len(stamps)-2)
    five = pd.DataFrame(dict(timestamp=stamps, available_at=stamps + pd.Timedelta(minutes=5),
                             close=closes, upper=1005., lower=995., middle=1000., std=2.5,
                             direction=float(side), atr20=20., minutes=5,
                             hour_available_at=pd.Timestamp('2026-11-02 08:45')))
    hourly = pd.DataFrame(dict(available_at=[window.start], direction=[float(side)]))
    return frame, five, hourly, [window]


def run(parts, settings=None, candidate='breakout'):
    return bt.run_backtest(*parts, settings or bt.Settings(), candidate, 'test_run')


@pytest.mark.parametrize('side,entry,stop,target', [(1, 1002, 992, 1022), (-1, 998, 1008, 978)])
def test_actual_contract_fill_slippage_fixed_risk_and_flatten(side, entry, stop, target):
    trades, equity = run(fixture_run(side))
    assert len(trades) == 1
    trade = trades.iloc[0]
    assert trade.entry_at == '2026-11-02 08:55:00'
    assert trade.entry_price == entry and trade.stop == stop and trade.target == target
    assert trade.exit_reason == 'window_end' and trade.exit_minute == '2026-11-02 09:15:00'
    assert trade.gross_ntd == -40  # two points adverse slippage on each side
    assert trade.net_ntd == -82  # commission 40 + tax 2; no duplicate slippage charge
    assert equity.iloc[-1].equity_ntd == trade.net_ntd


@pytest.mark.parametrize('side,high,low,exit_price', [(1, 1050, 950, 990), (-1, 1050, 950, 1010)])
def test_stop_first_when_both_levels_touched_in_entry_minute(side, high, low, exit_price):
    parts = fixture_run(side)
    parts[0].loc[parts[0].minute_start.eq(pd.Timestamp('2026-11-02 08:55')), ['high', 'low']] = [high, low]
    trades, _ = run(parts)
    trade = trades.iloc[0]
    assert trade.exit_reason == 'stop'
    assert trade.exit_price == exit_price and trade.exit_precision == 'within_minute'


@pytest.mark.parametrize('side,opening,reason,fill', [
    (1, 980, 'stop_gap', 978), (-1, 1020, 'stop_gap', 1022),
    (1, 1040, 'target_gap', 1020), (-1, 960, 'target_gap', 980),
])
def test_opening_gaps(side, opening, reason, fill):
    parts = fixture_run(side)
    parts[0].loc[parts[0].minute_start.eq(pd.Timestamp('2026-11-02 08:56')),
                 ['open', 'high', 'low', 'close']] = float(opening)
    trades, _ = run(parts)
    assert trades.iloc[0].exit_reason == reason
    assert trades.iloc[0].exit_price == fill
    assert trades.iloc[0].exit_precision == 'minute_open'


def test_reversal_available_at_open_exits_before_later_minute_touches():
    frame, five, _, windows = fixture_run()
    hourly = pd.DataFrame(dict(available_at=[windows[0].start, pd.Timestamp('2026-11-02 09:00')],
                               direction=[1., -1.]))
    frame.loc[frame.minute_start.eq(pd.Timestamp('2026-11-02 09:00')), ['high', 'low']] = [1100., 900.]
    trades, _ = run((frame, five, hourly, windows))
    assert trades.iloc[0].exit_reason == 'supertrend_reversal'
    assert trades.iloc[0].exit_price == 998


def test_reentry_requires_fresh_cross_and_cannot_use_exit_minute_signal():
    parts = fixture_run(closes=[1000, 1010, 1000, 1010, 1000, 1010])
    # First stop and a fresh qualifying cross coincide at 09:05. It must not re-enter there.
    parts[0].loc[parts[0].minute_start.eq(pd.Timestamp('2026-11-02 09:05')), 'low'] = 980.
    trades, _ = run(parts)
    assert len(trades) == 1
    assert trades.iloc[0].exit_minute == '2026-11-02 09:05:00'
    # A new cross at 09:05 after an earlier stop is eligible.
    parts = fixture_run(closes=[1000, 1010, 1000, 1010, 1010, 1010])
    parts[0].loc[parts[0].minute_start.eq(pd.Timestamp('2026-11-02 08:57')), 'low'] = 980.
    trades, _ = run(parts)
    assert list(trades.entry_at) == ['2026-11-02 08:55:00', '2026-11-02 09:05:00']


@pytest.mark.parametrize('side,closes', [(1, [990, 1000, 1000, 1000, 1000, 1000]),
                                       (-1, [1010, 1000, 1000, 1000, 1000, 1000])])
def test_pullback_recovery_is_mirrored(side, closes):
    trades, _ = run(fixture_run(side, closes), candidate='pullback')
    assert len(trades) == 1
    assert trades.iloc[0].side == ('long' if side == 1 else 'short')


def test_signals_do_not_bridge_window_start_or_forming_or_missing_five_minute_bar():
    _, five, _, windows = fixture_run()
    windows[0] = replace(windows[0], start=pd.Timestamp('2026-11-02 08:50'))
    assert bt.entry_signals(five, windows, 'breakout') == {}
    windows[0] = replace(windows[0], start=pd.Timestamp('2026-11-02 08:45'))
    five.loc[0, 'minutes'] = 4
    assert bt.entry_signals(five, windows, 'breakout') == {}
    five.loc[0, 'minutes'] = 5
    five.loc[1, 'timestamp'] += pd.Timedelta(minutes=5)
    assert bt.entry_signals(five, windows, 'breakout') == {}


def test_missing_execution_minute_is_a_hard_error_even_when_flat():
    frame, five, hourly, windows = fixture_run()
    frame = frame[frame.minute_start.ne(pd.Timestamp('2026-11-02 08:46'))]
    with pytest.raises(bt.DataIntegrityError, match='Missing execution minute'):
        run((frame, five, hourly, windows))


def test_tax_rounding_risk_rounding_and_rollover_boundary():
    settings = bt.Settings()
    assert bt.tax_for(40000, settings) == 8
    assert bt.tax_for(40001, settings) == 9
    assert bt.initial_levels(1002, 1, 20.1, settings) == (991, 1024, 11)
    assert bt.initial_levels(998, -1, 20.1, settings) == (1009, 976, 11)
    assert bt.contract_at(pd.Timestamp('2026-11-18 08:44'), settings) == 'TMFK6'
    assert bt.contract_at(pd.Timestamp('2026-11-18 08:45'), settings) == 'TMFL6'


def test_rollover_fills_use_new_contract_not_continuous_or_old_price():
    frame, five, hourly, windows = fixture_run()
    delta = pd.Timedelta(days=16)
    for df, columns in [(frame, ['minute_start']), (five, ['timestamp', 'available_at', 'hour_available_at']),
                        (hourly, ['available_at'])]:
        for col in columns:
            df[col] += delta
    windows = [replace(windows[0], start=windows[0].start+delta, flat_at=windows[0].flat_at+delta,
                       opening_date='2026-11-18', id='2026-11-18 day')]
    december = frame.copy()
    december['code'] = 'TMFL6'
    december[['open', 'high', 'low', 'close']] = 2000.
    trades, _ = run((pd.concat([frame, december]), five, hourly, windows))
    assert trades.iloc[0].entry_price == 2002
    assert trades.iloc[0].contract == 'TMFL6'


def synthetic_history():
    sessions, parts = [], []
    for date in pd.bdate_range('2026-10-19', '2026-11-04'):
        start, end = date + pd.Timedelta(hours=8, minutes=45), date + pd.Timedelta(hours=13, minutes=45)
        sessions.append(dict(start=str(start), end=str(end)))
        part = bars_at(pd.date_range(start, end, freq='min', inclusive='left'), 'TMFR1')
        close = 1000 + np.arange(len(part)) * .1 + (date.day-19) * 3
        part['open'], part['close'] = close, close
        part['high'], part['low'] = close+2, close-2
        parts.append(part)
    return pd.concat(parts, ignore_index=True), dict(
        sessions=sessions, coverage_start='2026-10-19', coverage_end='2026-11-05 05:00:00')


def test_no_future_or_unfinished_hour_or_five_minute_leakage():
    frame, calendar = synthetic_history()
    settings = replace(bt.Settings(), end='2026-11-04')
    cutoff = pd.Timestamp('2026-11-02 10:01')
    five, hourly = bt.build_features(frame, calendar, settings)
    changed = frame.copy()
    changed.loc[changed.minute_start.ge(cutoff), ['open', 'high', 'low', 'close']] += 5000
    five_changed, hourly_changed = bt.build_features(changed, calendar, settings)
    five_prefix, hourly_prefix = bt.build_features(frame[frame.minute_start.lt(cutoff)], calendar, settings)
    for original, future, prefix in [(five, five_changed, five_prefix), (hourly, hourly_changed, hourly_prefix)]:
        pd.testing.assert_frame_equal(original[original.available_at.le(cutoff)].reset_index(drop=True),
                                      future[future.available_at.le(cutoff)].reset_index(drop=True))
        pd.testing.assert_frame_equal(original[original.available_at.le(cutoff)].reset_index(drop=True),
                                      prefix.reset_index(drop=True))
    current = five.loc[five.available_at.eq(pd.Timestamp('2026-11-02 10:00'))].iloc[0]
    assert current.hour_available_at == pd.Timestamp('2026-11-02 09:45')


@pytest.mark.parametrize('whole_hour', [False, True])
def test_indicator_history_restarts_after_missing_data_not_normal_closures(whole_hour):
    frame, calendar = synthetic_history()
    start = pd.Timestamp('2026-10-26 09:45')
    end = start + pd.Timedelta(minutes=60 if whole_hour else 1)
    clean_five, clean_hourly = bt.build_features(frame, calendar, bt.Settings())
    # Normal overnight closure preserves enough history for the next day's ATR20.
    assert pd.notna(clean_hourly.loc[clean_hourly.timestamp.eq(start), 'atr20'].iloc[0])
    altered = frame[~frame.minute_start.between(start, end, inclusive='left')]
    five, hourly = bt.build_features(altered, calendar, bt.Settings())
    bad = hourly.loc[hourly.timestamp.eq(start)].iloc[0]
    assert bad.minutes == (0 if whole_hour else 59)
    assert pd.isna(bad.direction) and pd.isna(bad.atr20)
    assert pd.isna(hourly.loc[hourly.timestamp.eq(end.ceil('h') + pd.Timedelta(minutes=45)),'atr20']).all()
    assert five.loc[five.timestamp.eq(start), 'middle'].isna().all()


def test_windows_exclude_15_to_21_flatten_before_close_and_keep_friday_night():
    calendar = dict(sessions=[
        dict(start='2026-11-20 08:45', end='2026-11-20 13:45'),
        dict(start='2026-11-20 15:00', end='2026-11-21 05:00')])
    day, night = bt.windows_for(calendar, bt.Settings())
    assert day.flat_at == pd.Timestamp('2026-11-20 13:40')
    assert night.start == pd.Timestamp('2026-11-20 21:00')
    assert night.flat_at == pd.Timestamp('2026-11-21 04:55')
    assert night.opening_date == '2026-11-20'


def test_read_snapshot_is_read_only_and_does_not_import_broker(tmp_path, monkeypatch):
    path = tmp_path / 'prices.db'
    with sqlite3.connect(path) as conn:
        conn.execute('CREATE TABLE minute_bars(code TEXT,minute_start TEXT,open REAL,high REAL,low REAL,close REAL,volume REAL)')
        conn.execute("INSERT INTO minute_bars VALUES('TMFR1','2026-11-02 08:45:00',1000,1001,999,1000,1)")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    original = sqlite3.connect
    traces = []
    def connect(database, **kwargs):
        assert database.endswith('?mode=ro') and kwargs['uri']
        conn = original(database, **kwargs)
        conn.set_trace_callback(traces.append)
        return conn
    monkeypatch.setattr(bt.sqlite3, 'connect', connect)
    result = bt.read_snapshot(path, bt.Settings())
    assert len(result) == 1 and result.iloc[0].source == 'unknown'
    assert hashlib.sha256(path.read_bytes()).hexdigest() == digest
    assert all(sql.lstrip().split()[0].upper() in {'SELECT', 'BEGIN', 'ROLLBACK', 'PRAGMA'} for sql in traces)
    import builtins
    original_import = builtins.__import__
    def no_broker(name, *args, **kwargs):
        assert name not in {'shioaji', 'shioaji_client', 'trading', 'trade_service', 'db'}
        return original_import(name, *args, **kwargs)
    monkeypatch.setattr(builtins, '__import__', no_broker)
    importlib.reload(bt)


def test_invalid_or_duplicate_bars_are_rejected():
    frame = bars_at(pd.date_range('2026-11-02 08:45', periods=2, freq='min'))
    with pytest.raises(bt.DataIntegrityError, match='Duplicate'):
        bt.normalize_bars(pd.concat([frame, frame]))
    frame.loc[0, 'high'] = 999
    with pytest.raises(bt.DataIntegrityError, match='Invalid'):
        bt.normalize_bars(frame)


def summary(net, count=10, drawdown=100):
    return dict(blocks=dict(development=dict(net_ntd=net, trades=count, maximum_drawdown_ntd=drawdown),
                           validation=dict(net_ntd=100, trades=5), test=dict(net_ntd=100, trades=5)))


def test_selection_uses_development_only_and_fixed_ties():
    summaries = dict(breakout=summary(200), pullback=summary(100))
    summaries['pullback']['blocks']['test']['net_ntd'] = 1000000
    assert bt.select_candidate(summaries) == 'breakout'
    summaries['pullback'] = summary(200)
    assert bt.select_candidate(summaries) == 'breakout'
    summaries['pullback'] = summary(200, count=9)
    assert bt.select_candidate(summaries) == 'breakout'
    summaries['breakout'] = summary(-1)
    assert bt.select_candidate(summaries) is None


def test_verdict_requires_both_later_blocks_and_stress_and_sample_size():
    summaries = dict(breakout=summary(100), breakout_stress=summary(100))
    assert bt.verdict('breakout', summaries).startswith('Provisionally promising')
    summaries['breakout']['blocks']['test']['net_ntd'] = -1
    assert bt.verdict('breakout', summaries).startswith('Not validated')
    summaries['breakout']['blocks']['test']['trades'] = 4
    assert bt.verdict('breakout', summaries).startswith('Insufficient evidence')
    assert bt.verdict(None, summaries).startswith('No qualifying candidate')


def test_drawdown_includes_open_unrealized_loss_and_all_costs():
    parts = fixture_run()
    # Entry survives; closing liquidation drops by 5 points then recovers.
    parts[0].loc[parts[0].minute_start.eq(pd.Timestamp('2026-11-02 08:56')), ['low', 'close']] = 995.
    trades, equity = run(parts)
    m = bt.metrics(trades, equity)
    assert m['maximum_drawdown_ntd'] == 132
    assert m['net_ntd'] == -82
    assert m['longest_losing_streak'] == 1


def test_integrity_failure_is_persisted_and_not_scored(tmp_path):
    calendar = dict(coverage_start='2026-10-01', coverage_end='2026-12-01', sessions=[
        dict(start='2026-11-02 08:45', end='2026-11-02 13:45')])
    frame = bars_at(pd.date_range('2026-11-02 08:45', '2026-11-02 13:44', freq='min'), 'TMFR1')
    with pytest.raises(bt.DataIntegrityError, match='Input integrity failed'):
        bt.analyze(frame, calendar, bt.Settings(), tmp_path)
    assert (tmp_path / 'audit.json').exists()
    assert not (tmp_path / 'metrics.json').exists()
