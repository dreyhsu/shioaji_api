"""Long-wick causality and predeclared frequency selection safeguards."""
from dataclasses import replace

import pandas as pd
import pytest

import backtest_selloff_reclaim as bt
import research_selloff_reclaim_frequency as rf


def wick_frame(color='red'):
    opening,close = (1000.,1010.) if color == 'red' else (1010.,1000.)
    return pd.DataFrame([dict(timestamp=pd.Timestamp('2026-11-02 10:00'),
        session_id='2026-11-02 08:45:00',complete=True,atr_before=100.,open=opening,
        close=close,high=1070.,low=900.,body=close-opening,body_ratio=10/170,
        context_low=950.,context_high=1300.,decline_points=400.,reference_eligible=False)])


@pytest.mark.parametrize('color,kind',[('green','wick_green'),('red','wick_red')])
def test_red_and_green_small_body_lower_wicks_both_qualify(color,kind):
    c = rf.Candidate(id='test',label='test',setup_mode='wick',decline_atr=3.)
    five = rf.reference_features(wick_frame(color),c,rf.Research())
    assert five.iloc[0].reference_eligible
    assert five.iloc[0].reference_kind == kind
    assert five.iloc[0].lower_wick == 100


@pytest.mark.parametrize('damage',['short_wick','too_much_body','weak_close','not_new_low','incomplete','doji'])
def test_wick_filters_reject_noise_and_missing_or_weak_rejection(damage):
    five = wick_frame()
    if damage == 'short_wick':
        five.loc[0,'atr_before'] = 200.
    elif damage == 'too_much_body':
        five.loc[0,'body_ratio'] = .5
    elif damage == 'weak_close':
        # A broad upper wick leaves the close below the 55% recovery threshold.
        five.loc[0,'high'] = 1120.
        five.loc[0,'body_ratio'] = 10/220
    elif damage == 'not_new_low':
        five.loc[0,'context_low'] = 900.
    elif damage == 'incomplete':
        five.loc[0,'complete'] = False
    else:
        five.loc[0,['open','close','body','body_ratio']] = [1000.,1000.,0.,0.]
    c = rf.Candidate(id='test',label='test',setup_mode='wick',decline_atr=3.)
    assert not rf.reference_features(five,c,rf.Research()).iloc[0].reference_eligible


def append_confirmation(five):
    second = five.iloc[0].copy()
    second['timestamp'] += bt.FIVE
    second[['open','close','high','low','body','body_ratio']] = [1000.,1090.,1100.,990.,90.,90/110]
    second['reference_eligible'] = False
    return pd.concat([five,pd.DataFrame([second])],ignore_index=True)


def test_red_wick_is_reference_not_same_candle_entry_and_body_magnitude_is_positive():
    c = rf.Candidate(id='test',label='test',setup_mode='wick',decline_atr=3.,red_body_atr=.3,red_body_ratio=.5)
    s = rf.strategy_settings(bt.Settings(),c)
    one = rf.reference_features(wick_frame(),c,rf.Research())
    signals,_ = rf.signals_with_kinds(one,s)
    assert signals.empty
    full = rf.reference_features(append_confirmation(wick_frame()),c,rf.Research())
    signals,_ = rf.signals_with_kinds(full,s)
    assert len(signals) == 1
    assert signals.iloc[0].reference_kind == 'wick_red'
    assert signals.iloc[0].reference_body == 10
    assert signals.iloc[0].entry_at == pd.Timestamp('2026-11-02 10:10')


def test_body_only_does_not_silently_enable_wick_and_combined_does_not_duplicate():
    base = wick_frame()
    c = rf.Candidate(id='test',label='test',setup_mode='body',decline_atr=3.)
    assert not rf.reference_features(base,c,rf.Research()).iloc[0].reference_eligible
    c = replace(c,setup_mode='either',red_body_atr=.3,red_body_ratio=.5)
    five = rf.reference_features(append_confirmation(base),c,rf.Research())
    signals,_ = rf.signals_with_kinds(five,rf.strategy_settings(bt.Settings(),c))
    assert len(signals) == 1


def test_new_wick_replaces_old_reference_instead_of_confirming_and_entering_same_bar():
    old = wick_frame('green')
    old.loc[0,['open','close','high','low','body','body_ratio','reference_eligible']] = [
        1000.,910.,1000.,900.,-90.,.9,True]
    wick = old.iloc[0].copy()
    wick['timestamp'] += bt.FIVE
    wick[['open','close','high','low','body','body_ratio']] = [1000.,1010.,1100.,800.,10.,10/300]
    wick['decline_points'],wick['reference_eligible'] = 500.,False
    confirm = wick.copy()
    confirm['timestamp'] += bt.FIVE
    confirm[['open','close','high','low','body','body_ratio']] = [1010.,1110.,1120.,1000.,100.,100/120]
    five = pd.concat([old,pd.DataFrame([wick,confirm])],ignore_index=True)
    c = rf.Candidate(id='test',label='test',setup_mode='either',decline_atr=3.,red_body_atr=.3,red_body_ratio=.5)
    five = rf.reference_features(five,c,rf.Research())
    signals,_ = rf.signals_with_kinds(five,rf.strategy_settings(bt.Settings(),c))
    assert len(signals) == 1
    assert signals.iloc[0].reference_at == pd.Timestamp('2026-11-02 10:05')
    assert signals.iloc[0].entry_at == pd.Timestamp('2026-11-02 10:15')


def run_stub(trades=20,net=100.,stress=50.,before=50.,changes=1,require_trend=True):
    return dict(candidate=dict(require_trend=require_trend),changed_fields=['x']*changes,
                baseline=dict(trades=trades,net_ntd=net),stress=dict(net_ntd=stress),
                groups=dict(before_2026_11_27=dict(net_ntd=before)))


def test_selection_prefers_fewer_rule_changes_not_the_highest_profit():
    runs = dict(simple=run_stub(trades=18,changes=1),profit_leader=run_stub(trades=20,net=99999.,changes=2))
    selected,_ = rf.select_candidate(runs,rf.Research())
    assert selected == 'simple'


@pytest.mark.parametrize('bad',[
    dict(stress=-1.),dict(before=-1.),dict(net=-1.),dict(trades=25),dict(require_trend=False)])
def test_twenty_trades_alone_cannot_make_a_failed_candidate_qualify(bad):
    runs = dict(bad=run_stub(**bad),diagnostic=run_stub(trades=15,net=-10.))
    selected,_ = rf.select_candidate(runs,rf.Research())
    assert selected is None


def test_future_wicks_cannot_change_an_already_confirmed_signal():
    c = rf.Candidate(id='test',label='test',setup_mode='either',decline_atr=3.,red_body_atr=.3,red_body_ratio=.5)
    prefix = append_confirmation(wick_frame())
    full = pd.concat([prefix,wick_frame()],ignore_index=True)
    full.loc[2,'timestamp'] = pd.Timestamp('2026-11-02 10:20')
    s = rf.strategy_settings(bt.Settings(),c)
    a,_ = rf.signals_with_kinds(rf.reference_features(prefix,c,rf.Research()),s)
    b,_ = rf.signals_with_kinds(rf.reference_features(full,c,rf.Research()),s)
    pd.testing.assert_frame_equal(a,b)
