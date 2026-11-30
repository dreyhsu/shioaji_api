"""Independent raw-minute fills and exact reference-low verification (no strategy imports)."""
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
    output=Path(output)
    manifest=json.loads((output/'manifest.json').read_text(encoding='utf-8'))
    source=Path(manifest['baseline_report'])
    filter_source=Path(manifest['filter_report'])
    s=read_config(source/'settings_snapshot.ini')
    rule=read_config(output/'settings_snapshot.ini')
    raw=pd.read_csv(source/'input_bars.csv',parse_dates=['minute_start'])
    signals=pd.read_csv(output/'signals.csv',parse_dates=['reference_at','entry_at'])
    prior=pd.read_csv(filter_source/'signal_observations.csv',parse_dates=['reference_at','entry_at'])
    prior=prior[prior.trend_pass]
    assert list(zip(signals.reference_at,signals.entry_at))==list(zip(prior.reference_at,prior.entry_at))
    all_trades=pd.read_csv(output/'trades_all_runs.csv',parse_dates=['reference_at','signal_at','entry_at','exit_at'])
    metrics=json.loads((output/'metrics.json').read_text(encoding='utf-8'))
    equity=pd.read_csv(output/'equity_all_runs.csv')
    verified,ambiguous=0,0
    for run,trades in all_trades.groupby('run',sort=False):
        variant,cost=run.rsplit('_',1)
        slip=s['slippage_per_side_points'] if cost=='baseline' else s['stress_slippage_per_side_points']
        m=metrics['runs'][variant][cost]
        assert len(trades)==m['trades'] and int(trades.net_ntd.gt(0).sum())==m['wins']
        assert float(trades.net_ntd.sum())==m['net_ntd']
        curve=np.r_[0.,equity.loc[equity.run.eq(run),'equity_ntd'].to_numpy()]
        assert float((np.maximum.accumulate(curve)-curve).max())==m['maximum_drawdown_ntd']
        for t in trades.itertuples():
            code=s['old_contract'] if t.entry_at<pd.Timestamp(s['rollover']) else s['new_contract']
            assert code==t.contract
            bars=raw[raw.code.eq(code)].set_index('minute_start')
            entry=float(bars.loc[t.entry_at,'open'])+slip
            end=t.reference_at+pd.Timedelta(minutes=5) if variant=='fixed' else t.entry_at
            low=bars.loc[(bars.index>=t.reference_at)&(bars.index<end),'low'].min()
            stop=low if variant=='fixed' else math.floor((low-s['stop_buffer_points'])/s['tick_size']+1e-10)*s['tick_size']
            target=entry+rule['target_points'] if variant=='fixed' else entry+s['target_r']*(entry-stop)
            target=math.ceil(target/s['tick_size']-1e-10)*s['tick_size']
            assert (entry,stop,target)==(t.entry_price,t.stop,t.target)
            assert (t.reference_at,t.entry_at) in set(zip(signals.reference_at,signals.entry_at))
            opening=pd.Timestamp(t.opening_date)
            flat=(opening+pd.Timedelta(hours=13,minutes=40) if t.session_kind=='day'
                  else opening+pd.Timedelta(days=1,hours=4,minutes=55))
            deadline=min(t.entry_at+pd.Timedelta(minutes=s['max_hold_minutes']),flat)
            result=None
            for b in bars.loc[(bars.index>=t.entry_at)&(bars.index<flat+pd.Timedelta(minutes=5))].itertuples():
                if b.open<=stop:
                    result=(b.Index,b.open,'stop_gap')
                elif b.open>=target:
                    result=(b.Index,target,'target_gap')
                elif b.Index>=deadline:
                    result=(b.Index,b.open,'session_end' if deadline==flat else 'time_limit')
                elif b.low<=stop:
                    result=(b.Index,stop,'stop')
                    if b.high>=target:
                        ambiguous+=1
                elif b.high>=target:
                    result=(b.Index,target,'target')
                if result:
                    break
            assert result==(t.exit_at,t.raw_exit,t.exit_reason)
            price=result[1]-slip
            tax=math.ceil(entry*s['point_value_ntd']*s['tax_rate']-1e-10)+math.ceil(price*s['point_value_ntd']*s['tax_rate']-1e-10)
            net=(price-entry)*s['point_value_ntd']-2*s['commission_per_side_ntd']-tax
            assert price==t.exit_price and tax==t.tax_ntd and net==t.net_ntd
            verified+=1
    identical=[]
    if replay is not None:
        for name in ['settings_snapshot.ini','protocol_snapshot.md','manifest.json','metrics.json','comparison.csv',
                     'signals.csv','signal_observations.csv','trades.csv','trades_all_runs.csv','equity_all_runs.csv',
                     'signal_decisions.csv','report.html']:
            digest=lambda p:hashlib.sha256(p.read_bytes()).hexdigest()
            assert digest(output/name)==digest(Path(replay)/name),name
            identical.append(name)
    result=dict(original_trend_signals_verified=len(signals),raw_minute_fills_and_costs_verified=verified,
                same_minute_both_touches=ambiguous,minute_equity_drawdowns_verified=4,identical_replay_files=identical)
    (output/'verification.json').write_text(json.dumps(result,indent=2)+'\n',encoding='utf-8')
    print(json.dumps(result))


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output',type=Path)
    parser.add_argument('--replay',type=Path)
    args=parser.parse_args()
    verify(args.output,args.replay)
