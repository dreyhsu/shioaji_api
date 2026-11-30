"""Timing, denominator and missing-data safeguards for the two extra filters."""
from dataclasses import replace

import numpy as np
import pandas as pd
import pytest

import backtest_selloff_reclaim as bt
import evaluate_selloff_reclaim_filters as ef


def fixture():
    start = pd.Timestamp('2026-11-02 15:00')
    sid = str(start)
    five_times = pd.date_range(start, periods=40, freq='5min')
    five = pd.DataFrame(dict(timestamp=five_times, session_id=sid, complete=True,
                             open=100., high=101., low=98., close=99., volume=100.))
    reference, red = pd.Timestamp('2026-11-02 17:00'), pd.Timestamp('2026-11-02 17:15')
    five.loc[five.timestamp.eq(reference), 'volume'] = 200.
    fifteen_times = pd.date_range(start, periods=14, freq='15min')
    fifteen = pd.DataFrame(dict(timestamp=fifteen_times,
                                available_at=fifteen_times+pd.Timedelta(minutes=15), session_id=sid,
                                complete=True, open=200., high=205., low=175., close=200., atr_before=10.))
    for time, opening, close in [('16:15',200.,195.), ('16:30',195.,190.), ('16:45',190.,180.)]:
        fifteen.loc[fifteen.timestamp.eq(pd.Timestamp('2026-11-02 '+time)), ['open','close']] = [opening,close]
    signal = dict(reference_at=reference, signal_at=red, entry_at=red+bt.FIVE, session_id=sid)
    return signal, five, fifteen


def observe(parts, f=None):
    return ef.observe_signal(*parts, f or ef.Filters())


def test_three_closed_fifteen_bars_and_exact_two_times_volume_pass():
    result = observe(fixture())
    assert result['trend_pass'] and result['volume_pass'] and result['both_pass']
    assert result['trend_decline_points'] == 20 and result['trend_decline_atr'] == 2
    assert result['trend_available_at'] == pd.Timestamp('2026-11-02 17:00')
    assert result['volume_baseline_mean'] == 100 and result['volume_multiple'] == 2


def test_formation_and_future_fifteen_bars_do_not_change_trend():
    parts = fixture()
    original = observe(parts)
    parts[2].loc[parts[2].timestamp.ge(pd.Timestamp('2026-11-02 17:00')),
                 ['open','close','atr_before']] = [1000.,10.,900.]
    changed = observe(parts)
    for key in ['trend_pass','trend_closes','trend_decline_points','trend_atr_before_window']:
        assert changed[key] == original[key]


def test_volume_baseline_excludes_reference_and_signal_volume():
    parts = fixture()
    parts[1].loc[parts[1].timestamp.eq(parts[0]['reference_at']), 'volume'] = 100000.
    result = observe(parts)
    assert result['volume_baseline_mean'] == 100
    assert result['volume_multiple'] == 1000
    # Red-candle and all future volume cannot rescue a non-explosive preceding selloff.
    parts = fixture()
    parts[1]['volume'] = 100.
    parts[1].loc[parts[1].timestamp.ge(parts[0]['signal_at']), 'volume'] = 100000.
    assert not observe(parts)['volume_pass']
    assert observe(parts)['volume_multiple'] == 1


def test_large_volume_on_rebound_red_is_excluded():
    parts = fixture()
    ref = parts[0]['reference_at']
    parts[1].loc[parts[1].timestamp.eq(ref), 'volume'] = 100.
    later = parts[1].timestamp.eq(ref+bt.FIVE)
    parts[1].loc[later, ['open','close','volume']] = [99.,100.,100000.]
    assert not observe(parts)['volume_pass']


@pytest.mark.parametrize('damage', ['short','gap','session','zero'])
def test_volume_insufficient_data_is_distinguished_from_failed_threshold(damage):
    signal, five, fifteen = fixture()
    if damage == 'short':
        five = five[five.timestamp.ge(pd.Timestamp('2026-11-02 16:00'))]
    elif damage == 'gap':
        five.loc[five.timestamp.eq(pd.Timestamp('2026-11-02 16:55')), 'complete'] = False
    elif damage == 'session':
        five.loc[five.timestamp.lt(pd.Timestamp('2026-11-02 16:00')), 'session_id'] = 'other'
    else:
        five.loc[five.timestamp.lt(signal['reference_at']), 'volume'] = 0.
    result = observe((signal,five,fifteen))
    assert result['volume_status'] == 'insufficient_data' and not result['volume_pass']


def test_trend_needs_monotonic_closes_and_at_least_one_and_half_atr_decline():
    parts = fixture()
    parts[2].loc[parts[2].timestamp.eq(pd.Timestamp('2026-11-02 16:45')), 'close'] = 191.
    assert observe(parts)['trend_status'] == 'fail'
    parts = fixture()
    parts[2].loc[parts[2].timestamp.eq(pd.Timestamp('2026-11-02 16:15')), 'atr_before'] = 14.
    assert observe(parts)['trend_status'] == 'fail'  # drop 20 < 21
    parts = fixture()
    parts[2].loc[parts[2].timestamp.eq(pd.Timestamp('2026-11-02 16:30')), 'complete'] = False
    assert observe(parts)['trend_status'] == 'insufficient_data'


def test_fifteen_wilder_seed_and_confirmed_empty_minutes_preserve_real_counts():
    start, end = pd.Timestamp('2026-10-28 15:00'), pd.Timestamp('2026-10-28 21:15')
    stamps = pd.date_range(start, end, freq='min', inclusive='left')
    frame = pd.DataFrame(dict(code='TMFR1', minute_start=stamps, open=1000., high=1005., low=995.,
                              close=1000., volume=1.))
    history = [(start,end)]
    # Twenty-five contiguous night-session buckets; no broker requests.
    five = ef.make_fifteen(frame, history, {}, bt.Settings(), ef.Filters())
    assert five.iloc[19].atr == 10 and np.isnan(five.iloc[19].atr_before)
    assert five.iloc[20].atr_before == 10
    missing = start+pd.Timedelta(minutes=20*15)
    reduced = frame[frame.minute_start.ne(missing)]
    broken = ef.make_fifteen(reduced, history, {}, bt.Settings(), ef.Filters())
    assert not broken.iloc[20].complete and np.isnan(broken.iloc[-1].atr)
    calendar = dict(confirmed_empty_minutes=[dict(code='TMFR1', minute_start=str(missing), evidence='verified')])
    confirmed = ef.make_fifteen(reduced, history, calendar, bt.Settings(), ef.Filters())
    assert confirmed.iloc[20].minutes == 14 and confirmed.iloc[20].coverage_minutes == 15
    assert confirmed.iloc[20].complete and confirmed.iloc[-1].atr == 10


def test_filter_impact_counts_removed_winners_and_losers():
    original = pd.DataFrame(dict(entry_at=[1,2,3], net_ntd=[100.,-50.,-20.]))
    kept = original.iloc[[0,2]]
    impact = ef.filter_impact(original,kept)
    assert impact['removed_wins'] == 0 and impact['removed_losses'] == 1
    assert impact['removed_net_ntd'] == -50
    assert impact['newly_executable_trades'] == 0


def test_invalid_or_unsupported_parameter_definitions_are_rejected():
    with pytest.raises(ValueError):
        replace(ef.Filters(), volume_spike_multiple=float('nan')).validate()
    with pytest.raises(ValueError):
        replace(ef.Filters(), exclude_signal_candle_volume=False).validate()
