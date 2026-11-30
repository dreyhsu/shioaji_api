"""Causality, reference lifetime, gap safety, fills and accounting for offline research."""
from dataclasses import replace
import importlib

import numpy as np
import pandas as pd
import pytest

import backtest_selloff_reclaim as bt


def feature_fixture(count=9):
    stamps = pd.date_range('2026-11-02 10:00', periods=count, freq='5min')
    five = pd.DataFrame(dict(timestamp=stamps, session_id='2026-11-02 08:45:00',
                             complete=True, reference_eligible=False, open=990., high=1000.,
                             low=970., close=980., body=-10., body_ratio=.8, atr_before=20.))
    five.loc[0, 'reference_eligible'] = True
    return five


def set_red(five, i, close=1010., body=20., ratio=.8):
    five.loc[i, ['open', 'high', 'low', 'close', 'body', 'body_ratio']] = [
        close-body, close+2, close-body-2, close, body, ratio]


def test_one_red_close_confirms_only_after_close_and_uses_frozen_reference_atr():
    five = feature_fixture()
    five.loc[1, ['high', 'close']] = [1015., 995.]  # intrabar touch never triggers
    set_red(five, 2)
    five.loc[2, 'atr_before'] = 1000.  # current ATR cannot replace reference's 20
    signals, _ = bt.find_signals(five, bt.Settings())
    assert len(signals) == 1
    assert signals.iloc[0].signal_at == pd.Timestamp('2026-11-02 10:10')
    assert signals.iloc[0].entry_at == pd.Timestamp('2026-11-02 10:15')
    assert signals.iloc[0].reference_atr == 20


@pytest.mark.parametrize('index,expected', [(6, 1), (7, 0)])
def test_sixth_wait_bar_included_seventh_expired(index, expected):
    five = feature_fixture()
    set_red(five, index)
    signals, _ = bt.find_signals(five, bt.Settings())
    assert len(signals) == expected


def test_first_close_through_level_consumes_reference_even_when_red_body_rejected():
    five = feature_fixture()
    set_red(five, 1, body=5.)  # below 0.5 ATR
    set_red(five, 2, close=1020.)
    signals, events = bt.find_signals(five, bt.Settings())
    assert signals.empty
    assert any(e['event'] == 'first_breakout_red_rejected' for e in events)


def test_new_reference_replaces_old_and_cannot_be_selected_using_future_bars():
    five = feature_fixture()
    five.loc[2, ['reference_eligible', 'high', 'atr_before']] = [True, 990., 30.]
    set_red(five, 3, close=995.)
    signals, _ = bt.find_signals(five, bt.Settings())
    assert len(signals) == 1
    assert signals.iloc[0].reference_at == five.iloc[2].timestamp
    prefix, _ = bt.find_signals(five.iloc[:4], bt.Settings())
    pd.testing.assert_frame_equal(prefix, signals)


@pytest.mark.parametrize('damage', ['incomplete', 'missing', 'session'])
def test_patterns_do_not_cross_gaps_or_sessions(damage):
    five = feature_fixture()
    set_red(five, 3)
    if damage == 'incomplete':
        five.loc[1, 'complete'] = False
    elif damage == 'missing':
        five = five.drop(index=1)
    else:
        five.loc[1:, 'session_id'] = 'new_session'
    signals, _ = bt.find_signals(five, bt.Settings())
    assert signals.empty


def minute_rows(start, end, code='TMFK6', price=1000.):
    return pd.DataFrame(dict(code=code, minute_start=pd.date_range(start, end, freq='min', inclusive='left'),
                             open=price, high=price, low=price, close=price, volume=1., source='broker'))


def execution_fixture():
    start, end = pd.Timestamp('2026-11-02 08:45'), pd.Timestamp('2026-11-02 10:00')
    frame = minute_rows(start, end)
    signals = pd.DataFrame([dict(reference_at=pd.Timestamp('2026-11-02 08:50'),
                                 signal_at=pd.Timestamp('2026-11-02 08:55'),
                                 entry_at=pd.Timestamp('2026-11-02 09:00'), session_id=str(start),
                                 reference_atr=20., level=1000., age=1, signal_close=1010.)])
    window = dict(id=str(start), start=start, end=end, flat_at=end-5*bt.MINUTE,
                  opening_date='2026-11-02', kind='day')
    return frame, signals, [window], dict(unscorable_execution_sessions=[], _empty={})


def simulate(parts, s=None):
    return bt.simulate(*parts, s or bt.Settings())


def test_actual_month_fills_costs_and_session_flatten_reconcile():
    trades, equity, decisions = simulate(execution_fixture())
    t = trades.iloc[0]
    assert t.contract == 'TMFK6'
    assert t.entry_price == 1002 and t.stop == 999 and t.target == 1008
    # A flat 1000 price does not hit stop 999; close at 09:55.
    assert t.exit_reason == 'session_end' and t.exit_price == 998
    assert t.net_ntd == -82 and t.raw_gross_points == 0
    assert t.slippage_ntd == 40  # already in fill prices, never deducted twice
    assert equity.iloc[-1].equity_ntd == t.net_ntd
    assert decisions.iloc[0].status == 'entered'


@pytest.mark.parametrize('opening,high,low,reason,price', [
    (1000., 1020., 980., 'stop', 997.),
    (990., 995., 985., 'stop_gap', 988.),
    (1020., 1030., 1010., 'target_gap', 1006.),
])
def test_stop_first_and_opening_gap_execution(opening, high, low, reason, price):
    parts = execution_fixture()
    stamp = pd.Timestamp('2026-11-02 09:01')
    parts[0].loc[parts[0].minute_start.eq(stamp), ['open', 'high', 'low', 'close']] = [opening, high, low, opening]
    trades, _, _ = simulate(parts)
    assert trades.iloc[0].exit_reason == reason
    assert trades.iloc[0].exit_price == price


def test_time_limit_at_open_precedes_later_intraminute_stop():
    parts = execution_fixture()
    stamp = pd.Timestamp('2026-11-02 09:10')
    parts[0].loc[parts[0].minute_start.eq(stamp), 'low'] = 900.
    trades, _, _ = simulate(parts, replace(bt.Settings(), max_hold_minutes=10))
    assert trades.iloc[0].exit_reason == 'time_limit'
    assert trades.iloc[0].exit_at == stamp


def test_unknown_execution_session_is_excluded_without_inventing_fills():
    parts = execution_fixture()
    parts[3]['unscorable_execution_sessions'] = [parts[2][0]['id']]
    trades, _, decisions = simulate(parts)
    assert trades.empty
    assert decisions.iloc[0].status == 'unscorable_execution_session'


def test_known_no_trade_minute_is_not_fabricated_and_time_exit_defers():
    parts = execution_fixture()
    stamp = pd.Timestamp('2026-11-02 09:10')
    parts = (parts[0][parts[0].minute_start.ne(stamp)], *parts[1:])
    parts[3]['_empty'] = {'TMFK6': {stamp}}
    trades, equity, _ = simulate(parts, replace(bt.Settings(), max_hold_minutes=10))
    assert trades.iloc[0].exit_at == stamp+bt.MINUTE
    assert not equity.loc[equity.minute_start.eq(stamp), 'observed_price'].iloc[0]


def test_wilder_seed_excludes_reference_bar_and_resets_after_unknown_gap():
    start, end = pd.Timestamp('2026-10-28 08:45'), pd.Timestamp('2026-10-28 11:15')
    frame = minute_rows(start, end, 'TMFR1')
    frame['high'], frame['low'] = 1005., 995.
    frame.loc[frame.minute_start.between(start+20*bt.FIVE, start+21*bt.FIVE-bt.MINUTE), 'high'] = 1105.
    five = bt.make_five(frame, [(start, end)], {'confirmed_empty_minutes': []}, bt.Settings())
    assert five.iloc[19].atr20 == 10 and np.isnan(five.iloc[19].atr_before)
    assert five.iloc[20].atr_before == 10 and five.iloc[20].atr20 == 15
    missing = start+22*bt.FIVE
    broken = bt.make_five(frame[frame.minute_start.ne(missing)], [(start, end)],
                          {'confirmed_empty_minutes': []}, bt.Settings())
    assert not broken.iloc[22].complete and np.isnan(broken.iloc[-1].atr20)
    calendar = dict(confirmed_empty_minutes=[dict(code='TMFR1', minute_start=str(missing), evidence='verified')])
    confirmed = bt.make_five(frame[frame.minute_start.ne(missing)], [(start, end)], calendar, bt.Settings())
    assert confirmed.iloc[22].minutes == 4 and confirmed.iloc[22].coverage_minutes == 5
    assert confirmed.iloc[22].complete and np.isfinite(confirmed.iloc[-1].atr20)


def test_future_changes_do_not_change_existing_features_or_signals():
    start, end = pd.Timestamp('2026-10-28 08:45'), pd.Timestamp('2026-10-28 12:00')
    frame = minute_rows(start, end, 'TMFR1')
    original = bt.make_five(frame, [(start, end)], {}, bt.Settings())
    cutoff = pd.Timestamp('2026-10-28 11:00')
    frame.loc[frame.minute_start.ge(cutoff), ['open', 'high', 'low', 'close']] = 2000.
    changed = bt.make_five(frame, [(start, end)], {}, bt.Settings())
    pd.testing.assert_frame_equal(original[original.timestamp.lt(cutoff)], changed[changed.timestamp.lt(cutoff)])


def test_green_requires_large_body_new_twelve_bar_low_and_four_atr_decline():
    start, end = pd.Timestamp('2026-10-28 08:45'), pd.Timestamp('2026-10-28 11:15')
    frame = minute_rows(start, end, 'TMFR1')
    frame['high'], frame['low'] = 1005., 995.
    at = start+20*bt.FIVE
    mask = frame.minute_start.between(at, at+bt.FIVE-bt.MINUTE)
    frame.loc[mask, ['open', 'high', 'low', 'close']] = [1000., 1001., 950., 955.]
    five = bt.make_five(frame, [(start, end)], {}, bt.Settings())
    assert five.iloc[20].reference_eligible and five.iloc[20].atr_before == 10
    # A 35-point drop is large enough for a 1 ATR body but fails the 4 ATR context decline.
    shallow = frame.copy()
    shallow.loc[mask, ['open', 'high', 'low', 'close']] = [1000., 1001., 970., 975.]
    assert not bt.make_five(shallow, [(start, end)], {}, bt.Settings()).iloc[20].reference_eligible
    # A long lower wick without a large real body cannot become a reference.
    wick = frame.copy()
    wick.loc[mask, 'close'] = 995.
    assert not bt.make_five(wick, [(start, end)], {}, bt.Settings()).iloc[20].reference_eligible


def test_rollover_uses_actual_new_month_not_signal_prices():
    parts = execution_fixture()
    delta = pd.Timedelta(days=16)
    frame, signals, windows, audit = parts
    frame.minute_start += delta
    frame['code'] = 'TMFL6'
    for key in ['reference_at', 'signal_at', 'entry_at']:
        signals[key] += delta
    window = windows[0]
    for key in ['start', 'end', 'flat_at']:
        window[key] += delta
    window['id'] = signals.loc[0, 'session_id'] = str(window['start'])
    window['opening_date'] = '2026-11-18'
    continuous = frame.copy()
    continuous['code'] = 'TMFR1'
    continuous[['open', 'high', 'low', 'close']] = 2000.
    trades, _, _ = simulate((pd.concat([frame, continuous]), signals, windows, audit))
    assert trades.iloc[0].contract == 'TMFL6' and trades.iloc[0].entry_price == 1002


def test_import_does_not_load_broker_module(monkeypatch):
    import builtins
    original = builtins.__import__
    def guarded(name, *args, **kwargs):
        assert name.split('.')[0] not in {'shioaji', 'shioaji_client', 'trading', 'trade_service'}
        return original(name, *args, **kwargs)
    monkeypatch.setattr(builtins, '__import__', guarded)
    importlib.reload(bt)
