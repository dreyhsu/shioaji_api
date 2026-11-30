"""Exact reference-candle stop, fixed target, fill order and frozen control tests."""
from dataclasses import replace

import pandas as pd
import pytest

import backtest_selloff_reclaim as bt
import backtest_selloff_reclaim_fixed_exit as fx


def fixture():
    start,end=pd.Timestamp('2026-11-02 08:45'),pd.Timestamp('2026-11-02 10:10')
    stamps=pd.date_range(start,end,freq='min',inclusive='left')
    frame=pd.DataFrame(dict(code='TMFK6',minute_start=stamps,open=1000.,high=1000.,low=1000.,close=1000.,volume=1.))
    frame.loc[frame.minute_start.eq(pd.Timestamp('2026-11-02 08:52')),'low']=950.
    frame.loc[frame.minute_start.eq(pd.Timestamp('2026-11-02 08:54')),['low','close']]=990.
    frame.loc[frame.minute_start.eq(pd.Timestamp('2026-11-02 08:56')),'low']=900.
    signal=pd.DataFrame([dict(reference_at=pd.Timestamp('2026-11-02 08:50'),signal_at=pd.Timestamp('2026-11-02 08:55'),
        entry_at=pd.Timestamp('2026-11-02 09:00'),session_id=str(start),reference_atr=20.,level=1000.,age=1,signal_close=1010.)])
    window=dict(id=str(start),start=start,end=end,flat_at=end-5*bt.MINUTE,opening_date='2026-11-02',kind='day')
    return frame,signal,[window],dict(unscorable_execution_sessions=[],_empty={})


def run(parts=None,s=None,legacy=False):
    return fx.simulate(*(parts or fixture()),s or bt.Settings(),fx.ExitRule(),'test',legacy=legacy)


def test_stop_is_only_reference_green_candle_low_and_target_is_actual_entry_plus_200():
    trades,_,_=run()
    t=trades.iloc[0]
    assert t.entry_price==1002
    assert t.stop==950  # later low 900 is intentionally excluded; no 1-point buffer
    assert t.target==1202 and t.risk_points==52
    assert t.exit_reason=='time_limit' and t.exit_at==pd.Timestamp('2026-11-02 10:00')


def test_legacy_engine_reproduces_original_simulator_including_costs_and_equity():
    parts=fixture()
    expected=bt.simulate(*parts,bt.Settings(),'test')
    actual=run(parts,legacy=True)
    for a,b in zip(actual,expected):
        pd.testing.assert_frame_equal(a,b)
    assert actual[0].iloc[0].stop==899 and actual[0].iloc[0].target==1208


@pytest.mark.parametrize('opening,high,low,reason,price',[
    (1000.,1250.,1000.,'target',1200.),
    (1000.,1250.,940.,'stop',948.),
    (930.,935.,920.,'stop_gap',928.),
    (1250.,1250.,1250.,'target_gap',1200.)])
def test_fills_keep_stop_first_same_minute_and_conservative_gap_rules(opening,high,low,reason,price):
    parts=fixture()
    mask=parts[0].minute_start.eq(pd.Timestamp('2026-11-02 09:01'))
    parts[0].loc[mask,['open','high','low','close']]=[opening,high,low,opening]
    trades,equity,_=run(parts)
    assert trades.iloc[0].exit_reason==reason and trades.iloc[0].exit_price==price
    assert equity.iloc[-1].equity_ntd==trades.net_ntd.sum()


def test_nominal_200_point_target_is_not_net_200_points():
    parts=fixture()
    parts[0].loc[parts[0].minute_start.eq(pd.Timestamp('2026-11-02 09:01')),'high']=1250.
    trades,_,_=run(parts)
    t=trades.iloc[0]
    assert t.target-t.entry_price==200
    assert t.gross_points_after_slippage==198
    assert t.net_ntd==1938  # 1980 less commission 40 and two ceil-tax charges of 1


def test_signal_continuous_contract_low_is_never_used_as_monthly_stop():
    frame,signals,windows,audit=fixture()
    other=frame.copy()
    other['code']='TMFR1'
    other[['open','high','low','close']]=500.
    trades,_,_=run((pd.concat([frame,other]),signals,windows,audit))
    assert trades.iloc[0].contract=='TMFK6' and trades.iloc[0].stop==950


def test_unknown_reference_minute_prevents_inventing_stop_but_confirmed_empty_is_allowed():
    frame,signals,windows,audit=fixture()
    stamp=pd.Timestamp('2026-11-02 08:51')
    reduced=frame[frame.minute_start.ne(stamp)]
    trades,_,decisions=run((reduced,signals,windows,audit))
    assert trades.empty and decisions.iloc[0].status=='unscorable_stop_history'
    audit['_empty']={'TMFK6':{stamp}}
    trades,_,_=run((reduced,signals,windows,audit))
    assert len(trades)==1 and trades.iloc[0].stop==950


def test_open_below_green_stop_cancels_instead_of_loosening_stop():
    parts=fixture()
    parts[0].loc[parts[0].minute_start.eq(pd.Timestamp('2026-11-02 09:00')),
                 ['open','high','low','close']]=940.
    trades,_,decisions=run(parts)
    assert trades.empty and decisions.iloc[0].status=='entry_gap_below_stop'


def test_time_limit_is_preserved_and_precedes_later_range_touch():
    parts=fixture()
    parts[0].loc[parts[0].minute_start.eq(pd.Timestamp('2026-11-02 09:10')),'low']=900.
    trades,_,_=run(parts,replace(bt.Settings(),max_hold_minutes=10))
    assert trades.iloc[0].exit_reason=='time_limit'


def test_protection_also_runs_in_the_entry_minute():
    parts=fixture()
    parts[0].loc[parts[0].minute_start.eq(pd.Timestamp('2026-11-02 09:00')),'low']=940.
    trades,_,_=run(parts)
    assert trades.iloc[0].exit_reason=='stop' and trades.iloc[0].exit_at==pd.Timestamp('2026-11-02 09:00')


def test_reject_invalid_target_or_unrequested_exit_semantics():
    for rule in [replace(fx.ExitRule(),target_points=float('nan')),
                 replace(fx.ExitRule(),stop_buffer_points=1),replace(fx.ExitRule(),preserve_time_exits=False)]:
        with pytest.raises(ValueError):
            rule.validate()
