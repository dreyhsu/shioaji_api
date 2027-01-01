import pandas as pd
import pytest

import backtest_five_minute_flip as bt


def pattern(anchor, colors, code=bt.SIGNAL_CODE):
    index = pd.date_range(anchor, periods=len(colors) * 5, freq=bt.MINUTE, name='minute_start')
    return pd.DataFrame(dict(code=code, open=100, high=105, low=95, volume=1,
                             close=[100 + color for color in colors for _ in range(5)]),
                        index=index)


@pytest.mark.parametrize('side', [1, -1])
def test_only_complete_strictly_colored_candles_flip(side):
    anchor = pd.Timestamp('2026-12-03 08:45')
    bars = pattern(anchor, [-side, -side, -side, side])
    expected = [(anchor, anchor + 20 * bt.MINUTE, side)]
    assert bt.find_flips(bars, bars.index, set(), anchor) == expected

    minute = bars.index[7]
    assert not bt.find_flips(bars.drop(minute), bars.index, set(), anchor)
    assert bt.find_flips(bars.drop(minute), bars.index, {minute}, anchor) == expected
    no_trade_candle = bars.index[5:10]
    assert not bt.find_flips(bars.drop(no_trade_candle), bars.index, set(no_trade_candle), anchor)

    doji = pattern(anchor, [-side, 0, -side, side])
    assert not bt.find_flips(doji, doji.index, set(), anchor)


def test_patterns_do_not_cross_sessions_or_range_edges_and_roll_at_day_open():
    old_open = pd.Timestamp('2026-12-15 15:00')
    new_open = pd.Timestamp('2026-12-16 08:45')
    old_end = old_open + 15 * bt.MINUTE
    new_end = new_open + 30 * bt.MINUTE
    calendar = dict(coverage_start='2026-12-01', coverage_end='2026-12-31',
                    sessions=[dict(start=old_open, end=old_end), dict(start=new_open, end=new_end)])
    frame = pd.concat([
        pattern(old_open, [-1, -1, -1]),
        pattern(new_open, [1, 1, 1, -1, 0, 0]),
        pattern(old_open, [0, 0, 0], 'TMFL6'),
        pattern(new_open, [0, 0, 0, 0, 0, 0], 'TMFA7'),
    ]).reset_index()
    coverage, decisions, trades = bt.replay(frame, calendar)
    assert set(coverage.loc[coverage.role.eq('execution'), 'code']) == set(bt.MONTHS)
    assert set(decisions['range']) == {'range_2'}
    assert set(decisions.side) == {-1}
    assert set(trades.contract) == {'TMFA7'}
    assert set(trades.entry_at) == {new_open + 20 * bt.MINUTE}
    assert set(trades.exit_reason) == {'session_cutoff'}


@pytest.mark.parametrize('side', [1, -1])
def test_stop_has_priority_and_stop_gap_uses_open(side):
    at = pd.Timestamp('2026-12-03 09:05')
    bars = pd.DataFrame(dict(open=[100], high=[120], low=[80], close=[100]), index=[at])
    stop, target = 100 - side * 5, 100 + side * 10
    assert bt.replay_exit(bars, at, at + bt.MINUTE, at + bt.FIVE, side, stop, target)[2:] == (
        'within_minute', 'stop', stop)
    bars.loc[at, 'open'] = gap = 100 - side * 7
    assert bt.replay_exit(bars, at, at + bt.MINUTE, at + bt.FIVE, side, stop, target)[2:] == (
        'minute_open', 'stop_gap', gap)


def test_clipped_range_exits_at_last_minute_close():
    at = pd.Timestamp('2026-12-03 09:05')
    end = at + bt.FIVE
    index = pd.date_range(at, end, freq=bt.MINUTE, inclusive='left')
    bars = pd.DataFrame(dict(open=100, high=103, low=97, close=102), index=index)
    assert bt.replay_exit(bars, at, end, at + 30 * bt.MINUTE, 1, 90, 110) == (
        end, end - bt.MINUTE, 'minute_close', 'range_cutoff', 102)


def test_combined_run_skips_same_minute_exit_and_applies_costs():
    anchor = pd.Timestamp('2026-12-03 08:45')
    entry = anchor + 20 * bt.MINUTE
    index = pd.date_range(anchor, periods=30, freq=bt.MINUTE)
    bars = pd.DataFrame(dict(open=23000, high=23005, low=22995, close=23000), index=index)
    bars.loc[entry + bt.FIVE, 'high'] = 23030
    first = dict(range='range_1', session=anchor, contract='TMFL6', pattern_start=anchor,
                 signal_at=entry, side=1)
    following = dict(first, pattern_start=anchor + bt.FIVE, signal_at=entry + bt.FIVE, side=-1)
    decisions, trades = bt.replay_session([first, following], bars, anchor + 30 * bt.MINUTE,
                                          anchor + 29 * bt.MINUTE, True, 'combined')
    assert [row['status'] for row in decisions] == ['filled', 'position_open_or_exited_this_minute']
    trade, = trades
    assert (trade['entry_price'], trade['stop'], trade['target'], trade['exit_price']) == (
        23002, 22994, 23018, 23016)
    assert (trade['commission_ntd'], trade['tax_ntd'], trade['net_ntd']) == (40, 10, 90)
