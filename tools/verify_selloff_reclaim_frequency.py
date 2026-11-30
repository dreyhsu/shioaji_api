"""Raw-price verification of frequency-study references, confirmation and fills.

Uses only config parsing, exported original ATR features and raw minute prices;
does not import the strategy or simulator implementation.
"""
import argparse
import hashlib
import json
import math
from pathlib import Path
import sys

import numpy as np
import pandas as pd

sys.path.insert(0,str(Path(__file__).resolve().parent.parent/'src'))
from config_io import read_config


def verify(output,replay=None):
    output = Path(output)
    manifest = json.loads((output/'manifest.json').read_text(encoding='utf-8'))
    source = Path(manifest['baseline_report'])
    raw = pd.read_csv(source/'input_bars.csv',parse_dates=['minute_start'])
    old_five = pd.read_csv(source/'five_minute_features.csv',parse_dates=['timestamp']).set_index('timestamp')
    observations = pd.read_csv(output/'signal_observations.csv',parse_dates=['reference_at','signal_at','entry_at'])
    trades = pd.read_csv(output/'trades_all_runs.csv',parse_dates=['reference_at','signal_at','entry_at','exit_at'])
    configs = {path.stem:read_config(path) for path in (output/'candidate_settings').glob('*.ini')}
    summary = json.loads((output/'metrics.json').read_text(encoding='utf-8'))
    fifteen = pd.read_csv(output/'fifteen_minute_features.csv',parse_dates=['timestamp','available_at'])
    scored_ids = {r['session'] for r in summary['audit']['coverage']}
    def flags(part,c,r):
        body = part.close-part.open
        span = part.high-part.low
        ratio = body.abs()/span.replace(0,np.nan)
        context = (part.complete & part.atr_before.gt(0) & part.low.lt(part.context_low)
                   & (part.context_high-part.low).ge(c['decline_atr']*part.atr_before))
        big = context & body.lt(0) & (-body).ge(c['green_body_atr']*part.atr_before) & ratio.ge(c['green_body_ratio'])
        wick = part[['open','close']].min(axis=1)-part.low
        lower = (context & body.ne(0) & wick.ge(r['wick_atr']*part.atr_before)
                 & (wick/span).ge(r['wick_range_ratio']) & ratio.le(r['wick_max_body_ratio'])
                 & ((part.close-part.low)/span).ge(r['wick_close_location']))
        return (big if c['setup_mode']=='body' else lower if c['setup_mode']=='wick' else big|lower)
    checked_refs = 0
    for key,group in observations.groupby('candidate',sort=False):
        cfg = configs[key]
        c,r = cfg['candidate'],cfg['research']
        eligible = flags(old_five,c,r)
        assert int((eligible & old_five.session_id.isin(scored_ids)).sum())==summary['runs'][key]['references']
        assert len(group)==summary['runs'][key]['raw_signals']
        for sig in group.itertuples():
            ref = old_five.loc[sig.reference_at]
            assert eligible.loc[sig.reference_at]
            expected_kind = ('wick_red' if ref.close>ref.open else 'wick_green')
            body = ref.close-ref.open
            big = (body<0 and -body>=c['green_body_atr']*ref.atr_before
                   and abs(body)/(ref.high-ref.low)>=c['green_body_ratio'])
            if c['setup_mode'] in ['body','either'] and big:
                expected_kind = 'body_green'
            assert sig.reference_kind == expected_kind
            path = old_five.loc[(old_five.index>sig.reference_at)&(old_five.index<=sig.signal_at)]
            assert 1<=len(path)<=c['reference_wait_bars'] and path.complete.all()
            assert (path.index.to_series().diff().dropna()==pd.Timedelta(minutes=5)).all()
            assert not eligible.loc[path.index].any(), 'A newer reference should have replaced this one'
            assert not (path.iloc[:-1].close>ref.high).any(), 'Reference already consumed by an earlier close'
            signal = path.iloc[-1]
            assert signal.close>ref.high and signal.close>signal.open
            assert signal.close-signal.open>=c['red_body_atr']*ref.atr_before
            assert (signal.close-signal.open)/(signal.high-signal.low)>=c['red_body_ratio']
            assert sig.entry_at==sig.signal_at+pd.Timedelta(minutes=5)
            trend=fifteen[(fifteen.available_at<=sig.reference_at)&fifteen.session_id.eq(sig.session_id)].tail(3)
            known=(len(trend)==3 and trend.complete.all()
                   and trend.timestamp.diff().dropna().eq(pd.Timedelta(minutes=15)).all()
                   and np.isfinite(trend.iloc[0].atr_before) and trend.iloc[0].atr_before>0)
            down=bool(known and (trend.close.diff().dropna()<0).all()
                      and trend.iloc[0].open-trend.iloc[-1].close>=c['trend_decline_atr']*trend.iloc[0].atr_before)
            assert bool(sig.trend_pass)==down
            assert bool(sig.accepted_by_trend)==(down or not c['require_trend'])
            checked_refs += 1
        assert int(group.accepted_by_trend.sum())==summary['runs'][key]['accepted_signals']
    allowed={(r.candidate,r.reference_at,r.entry_at) for r in observations.itertuples() if r.accepted_by_trend}
    checked_fills = 0
    for run,group in trades.groupby('run',sort=False):
        key,cost = run.rsplit('_',1)
        cfg = configs[key]
        s = cfg['strategy']
        slip = s['slippage_per_side_points'] if cost=='baseline' else s['stress_slippage_per_side_points']
        group = group.sort_values('entry_at')
        assert not group.entry_at.duplicated().any()
        assert (group.entry_at.reset_index(drop=True).iloc[1:].to_numpy()
                >group.exit_at.reset_index(drop=True).iloc[:-1].to_numpy()).all()
        metric=summary['runs'][key][cost]
        assert len(group)==metric['trades']
        assert int(group.net_ntd.gt(0).sum())==metric['wins']
        assert float(group.net_ntd.sum())==metric['net_ntd']
        for t in group.itertuples():
            assert (key,t.reference_at,t.entry_at) in allowed
            active = s['old_contract'] if t.entry_at<pd.Timestamp(s['rollover']) else s['new_contract']
            assert t.contract==active
            contract = raw[raw.code.eq(active)].set_index('minute_start')
            entry = contract.loc[t.entry_at,'open']+slip
            low = contract.loc[(contract.index>=t.reference_at)&(contract.index<t.entry_at),'low'].min()
            stop = math.floor((low-s['stop_buffer_points'])/s['tick_size']+1e-10)*s['tick_size']
            target = math.ceil((entry+s['target_r']*(entry-stop))/s['tick_size']-1e-10)*s['tick_size']
            assert (entry,stop,target)==(t.entry_price,t.stop,t.target)
            opening = pd.Timestamp(t.opening_date)
            flat = opening+pd.Timedelta(hours=13,minutes=40) if t.session_kind=='day' else opening+pd.Timedelta(days=1,hours=4,minutes=55)
            end = flat+pd.Timedelta(minutes=5)
            deadline = min(t.entry_at+pd.Timedelta(minutes=s['max_hold_minutes']),flat)
            result = None
            for b in contract.loc[(contract.index>=t.entry_at)&(contract.index<end)].itertuples():
                if b.open<=stop:
                    result=(b.Index,b.open,'stop_gap')
                elif b.open>=target:
                    result=(b.Index,target,'target_gap')
                elif b.Index>=deadline:
                    result=(b.Index,b.open,'session_end' if deadline==flat else 'time_limit')
                elif b.low<=stop:
                    result=(b.Index,stop,'stop')
                elif b.high>=target:
                    result=(b.Index,target,'target')
                if result:
                    break
            assert result==(t.exit_at,t.raw_exit,t.exit_reason)
            exit_price=result[1]-slip
            tax=math.ceil(entry*s['point_value_ntd']*s['tax_rate']-1e-10)+math.ceil(exit_price*s['point_value_ntd']*s['tax_rate']-1e-10)
            net=(exit_price-entry)*s['point_value_ntd']-2*s['commission_per_side_ntd']-tax
            assert exit_price==t.exit_price and tax==t.tax_ntd and net==t.net_ntd
            checked_fills+=1
    # Independently check target-band eligibility and deterministic selection order.
    eligible=[]
    for order,(key,run) in enumerate(summary['runs'].items()):
        c,r=configs[key]['candidate'],configs[key]['research']
        m=run['baseline']
        good=(c['require_trend'] and r['target_min']<=m['trades']<=r['target_max']
              and m['net_ntd']>0 and run['stress']['net_ntd']>0
              and run['groups']['before_2026_11_27']['net_ntd']>0)
        assert good==run['eligible_for_further_validation']
        if good:
            eligible.append((len(run['changed_fields']),abs(m['trades']-r['target_trades']),order,key))
    assert summary['selected_candidate']==(min(eligible)[-1] if eligible else None)
    replay_files=[]
    if replay is not None:
        for name in ['settings_snapshot.ini','protocol_snapshot.md','manifest.json','metrics.json','comparison.csv',
                     'signal_observations.csv','trades_all_runs.csv','signal_decisions.csv','equity_all_runs.csv',
                     'fifteen_minute_features.csv','report.html']:
            digest=lambda p:hashlib.sha256(p.read_bytes()).hexdigest()
            assert digest(output/name)==digest(Path(replay)/name),name
            replay_files.append(name)
    result=dict(candidate_count=len(configs),references_and_confirmations_verified=checked_refs,
                trade_fills_costs_and_nonoverlap_verified=checked_fills,
                selection_verified=True,identical_replay_files=replay_files)
    (output/'verification.json').write_text(json.dumps(result,indent=2)+'\n',encoding='utf-8')
    print(json.dumps(result))


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output',type=Path)
    parser.add_argument('--replay',type=Path)
    args=parser.parse_args()
    verify(args.output,args.replay)
