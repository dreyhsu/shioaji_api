"""Closed-bar lower-high/all-green and real-body bonus/strict semantics."""
from dataclasses import replace

import numpy as np
import pandas as pd
import pytest

import evaluate_selloff_reclaim_green15 as g


def fixture():
    times=pd.date_range('2026-11-02 16:15',periods=4,freq='15min')
    sid='2026-11-02 15:00:00'
    part=pd.DataFrame(dict(timestamp=times,available_at=times+pd.Timedelta(minutes=15),session_id=sid,
        complete=True,open=[100.,97.,91.,80.],high=[102.,99.,94.,85.],low=[97.,91.,81.,70.],
        close=[98.,92.,82.,72.],atr_before=5.))
    signal=dict(reference_at=pd.Timestamp('2026-11-02 17:00'),signal_at=pd.Timestamp('2026-11-02 17:10'),
                entry_at=pd.Timestamp('2026-11-02 17:15'),session_id=sid)
    return signal,part


def observe(parts=None):
    return g.observe(*(parts or fixture()),g.Definition())


def test_three_green_lower_highs_and_growing_real_bodies_pass():
    r=observe()
    assert r['old_close_pass'] and r['green_high_pass'] and r['green_high_growing_pass']
    assert [r[f'b{i}_body'] for i in [1,2,3]]==[2.,5.,9.]
    assert r['body_growth_steps']==2 and r['body_last_first_ratio']==4.5
    assert r['trend_available_at']==pd.Timestamp('2026-11-02 17:00')


def test_equal_real_body_is_not_growth_but_is_not_a_main_variant_rejection():
    parts=fixture()
    parts[1].loc[1,'close']=95.  # bodies 2,2,9
    r=observe(parts)
    assert r['green_high_pass'] and not r['green_high_growing_pass']
    assert r['body_growth_steps']==1


def test_lower_highs_are_required_independently_of_lower_closes():
    parts=fixture()
    parts[1].loc[2,'high']=105.
    r=observe(parts)
    assert r['old_close_pass'] and not r['green_high_pass']


@pytest.mark.parametrize('close',[91.,92.])
def test_doji_or_red_in_three_candles_fails_all_green_and_has_no_body_score(close):
    parts=fixture()
    parts[1].loc[2,'close']=close
    r=observe(parts)
    assert not r['all_green'] and not r['green_high_pass']
    assert r['body_growth_steps'] is None


def test_range_growth_from_shadows_is_not_real_body_growth():
    parts=fixture()
    parts[1].loc[:2,'open']=[100.,96.,86.]
    parts[1].loc[:2,'close']=[98.,94.,84.]
    parts[1].loc[:2,'low']=[97.,90.,70.]  # ranges expand; bodies remain 2,2,2
    r=observe(parts)
    assert r['green_high_pass'] and r['body_growth_steps']==0
    assert not r['green_high_growing_pass']


def test_equal_high_does_not_count_as_continuously_lower_highs():
    parts=fixture()
    parts[1].loc[2,'high']=99.
    assert not observe(parts)['green_high_pass']


def test_forming_and_future_fifteen_candles_cannot_change_past_structure():
    parts=fixture()
    old=observe(parts)
    parts[1].loc[3,['open','close','high','low','atr_before']]=[1000.,1.,1000.,1.,1000.]
    new=observe(parts)
    for key in ['green_high_pass','green_high_growing_pass','body_growth_steps','b3_body','atr_before_window']:
        assert old[key]==new[key]


@pytest.mark.parametrize('damage',['incomplete','session','atr'])
def test_unknown_or_cross_session_context_cannot_receive_a_growth_pass(damage):
    parts=fixture()
    if damage=='incomplete':
        parts[1].loc[1,'complete']=False
    elif damage=='session':
        parts[1].loc[0,'session_id']='previous_session'
    else:
        parts[1].loc[0,'atr_before']=np.nan
    r=observe(parts)
    assert not r['trend_known'] and not r['green_high_pass']
    assert r['body_growth_steps'] is None


def test_large_enough_drop_still_required_even_with_clean_structure():
    parts=fixture()
    parts[1].loc[0,'atr_before']=20.
    r=observe(parts)
    assert r['all_green'] and r['lower_highs'] and r['body_growth_steps']==2
    assert not r['green_high_pass'] and not r['green_high_growing_pass']


def test_no_unrequested_change_in_background_semantics():
    with pytest.raises(ValueError):
        replace(g.Definition(),trend_bars=2).validate()
    with pytest.raises(ValueError):
        replace(g.Definition(),decline_atr=float('nan')).validate()
