from dataclasses import replace
from types import SimpleNamespace

import pandas as pd
import pytest

import backtest_liquidity_sweep as bt


OPEN = pd.Timestamp('2026-12-03 08:45')
RULES = bt.Rules()


def test_pivot_is_known_only_at_second_right_close_and_breaks_on_unknown_gap():
    close = pd.date_range(OPEN + bt.FIVE, periods=6, freq=bt.FIVE)
    candles = pd.DataFrame(dict(high=[100, 110, 120, 110, 100, 99], close_at=close, segment=0))
    assert bt.pivots(candles.iloc[:4], 'high', 2).confirmed_at.isna().all()
    signals = bt.pivots(candles.iloc[:5], 'high', 2)
    assert signals.confirmed_at.dropna().tolist() == [close[4]]
    candles.loc[4:, 'segment'] = 1
    assert bt.pivots(candles, 'high', 2).confirmed_at.isna().all()


def test_sweep_uses_only_pivots_confirmed_before_sweep_open():
    fifteen = pd.DataFrame([
        dict(session=OPEN, start=OPEN - bt.FIFTEEN, close_at=OPEN, low=100, close=105,
             atr=float('nan'), prior_low=float('nan'), prior_high=float('nan'), rsi14=30,
             prior_two_heavy_bear=False, relative_volume=1),
        dict(session=OPEN, start=OPEN, close_at=OPEN + bt.FIFTEEN, low=98, close=103,
             atr=10, prior_low=100, prior_high=128, rsi14=35,
             prior_two_heavy_bear=True, relative_volume=1.5),
    ])
    supports = pd.DataFrame(dict(start=[OPEN - 180 * bt.MINUTE, OPEN - 120 * bt.MINUTE],
                                 close_at=[OPEN - 120 * bt.MINUTE, OPEN - 60 * bt.MINUTE],
                                 confirmed_at=[OPEN, OPEN + 60 * bt.MINUTE], low=[97, 100], segment=0))
    swings = supports.rename(columns={'low': 'high'}).assign(high=[115, 105])
    event = bt.screen_sweeps(fifteen, supports, swings, replace(RULES, prior_low_bars=1))[-1]
    assert event['screen_status'] == 'eligible'
    assert event['support_price'] == 97 and event['pivot_price'] == 115
    assert event['support_confirmed_at'] == event['pivot_confirmed_at'] == OPEN


def five(minutes, low, close, volume):
    at = OPEN + minutes * bt.MINUTE
    return SimpleNamespace(start=at - bt.FIVE, close_at=at, low=low, close=close,
                           volume=volume, high=close + 4, unknown=False)


def activated_pattern():
    return dict(sweep_at=OPEN + bt.FIFTEEN, sweep_low=95, prior_low=100, atr15=10,
                pivot_price=110, below_floor_closes=1)


@pytest.mark.parametrize(('retest_volume', 'result'), [(69, 'setup'), (70, 'retest_volume_too_high')])
def test_first_retest_volume_is_strict_and_uses_all_pullback_bars(retest_volume, result):
    episode = activated_pattern()
    reclaim = SimpleNamespace(close=101, relative_volume=0.8)
    assert bt.follow_pattern(episode, five(45, 98, 101, 90), 98, reclaim, RULES) is None
    assert episode['reclaim_at'] == OPEN + 45 * bt.MINUTE
    assert bt.follow_pattern(episode, five(50, 102, 108, 100), 101, None, RULES) is None
    assert bt.follow_pattern(episode, five(55, 108, 118, 100), 108, None, RULES) is None
    assert episode['breakout_at'] == OPEN + 55 * bt.MINUTE
    assert bt.follow_pattern(episode, five(60, 113, 116, 70), 118, None, RULES) is None
    assert bt.follow_pattern(episode, five(65, 109, 112, retest_volume), 116, None, RULES) == result
    if result == 'setup':
        assert episode['setup_at'] == OPEN + 65 * bt.MINUTE
        assert episode['trigger'] == 117 and episode['stop'] == 107
    else:
        assert 'setup_at' not in episode


def test_expired_reclaim_and_new_sweep_low_cancel():
    episode = activated_pattern()
    below = SimpleNamespace(close=98, relative_volume=1)
    assert bt.follow_pattern(episode, five(45, 97, 98, 50), 99, below, RULES) == 'reclaim_expired'
    episode.update(reclaim_at=OPEN + bt.FIFTEEN)
    assert bt.follow_pattern(episode, five(20, 94, 108, 50), 101, None, RULES) == 'new_sweep_low'


def test_gap_at_open_and_ambiguous_intraminute_entry():
    setup = dict(setup_at=OPEN, trigger=106, stop=96)
    bars = pd.DataFrame(dict(open=[100], high=[130], low=[95], close=[110]), index=[OPEN])
    flat_at = OPEN + 50 * bt.MINUTE
    at, raw, reason = bt.seek_entry(setup, bars, flat_at, RULES)
    assert (at, raw, reason) == (OPEN, 106, 'intraminute')
    trade = bt.close_trade(bars, at, False, raw, 96, flat_at, 2, RULES)
    assert trade['exit_at'] == OPEN and trade['exit_reason'] == 'stop'
    assert trade['entry_price'] == 108 and trade['exit_price'] == 94
    bars.loc[OPEN, 'open'] = 95
    assert bt.seek_entry(setup, bars, flat_at, RULES) == (OPEN, None, 'invalidated_at_open')
    bars.loc[OPEN, 'open'] = 110
    assert bt.seek_entry(setup, bars, flat_at, RULES) == (OPEN, 110, 'open')


def test_entry_expiry_holding_deadline_and_session_cutoff():
    index = pd.date_range(OPEN, periods=130, freq=bt.MINUTE)
    bars = pd.DataFrame(dict(open=100, high=102, low=98, close=101), index=index)
    expiry = OPEN + 15 * bt.MINUTE
    bars.loc[expiry, 'high'] = 106
    assert bt.seek_entry(dict(setup_at=OPEN, trigger=106, stop=90), bars, index[-1], RULES) == (
        expiry, None, 'entry_expired')
    for flat, end, reason in [(index[-1], index[120], 'time_limit'),
                              (index[60], index[60], 'session_cutoff')]:
        trade = bt.close_trade(bars, OPEN, True, 100, 90, flat, 3, RULES)
        assert (trade['exit_at'], trade['exit_reason'], trade['net_ntd']) == (end, reason, -80)


def test_target_runs_have_independent_positions():
    times = pd.date_range(OPEN, periods=30, freq=bt.MINUTE)
    bars = pd.DataFrame(dict(open=100, high=105, low=98, close=101), index=times)
    bars.loc[times[1], 'high'] = 123
    bars.loc[times[6], 'high'] = 136
    setup = dict(session=OPEN, kind='day', sweep_at=OPEN, reclaim_at=OPEN, breakout_at=OPEN,
                 setup_at=OPEN, trigger=100, stop=92, pattern_status='setup')
    later = dict(setup, setup_at=times[4])
    decisions, trades = bt.fill_setups([setup, later], {OPEN: (bars, times[-1])}, RULES)
    assert decisions.order_status.tolist() == [
        'filled', 'filled', 'filled', 'position_open_or_exited_this_minute',
    ]
    assert trades.loc[trades.target_r.eq(2), 'exit_at'].tolist() == [times[1], times[6]]
    assert trades.loc[trades.target_r.eq(3), 'exit_at'].tolist() == [times[6]]


def test_unknown_gap_resets_candle_coverage_and_confirmed_empty_does_not():
    index = pd.date_range(OPEN, periods=300, freq=bt.MINUTE)
    missing = index[71]
    frame = pd.DataFrame(dict(minute_start=index.drop(missing), open=100, high=105, low=95,
                              close=100, volume=1))
    calendar = dict(coverage_start='2026-12-01', coverage_end='2026-12-31',
                    sessions=[dict(start=OPEN, end=OPEN + 300 * bt.MINUTE)])
    audit, paths, candles = bt.build_market(frame, calendar, RULES)
    assert not paths and audit.status.tolist() == ['unknown_minutes']
    valid = bt.valid_bars(candles[60])
    assert len(valid) == 4 and valid.segment.tolist() == [0, 1, 1, 1]
    calendar['confirmed_empty_minutes'] = [
        dict(code=bt.CODE, minute_start=missing, evidence='test observation'),
    ]
    audit, paths, candles = bt.build_market(frame, calendar, RULES)
    assert OPEN in paths and audit.confirmed_empty.tolist() == [1]
    assert len(bt.valid_bars(candles[60])) == 5
