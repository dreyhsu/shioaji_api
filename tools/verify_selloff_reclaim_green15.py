"""Raw-minute verification of three-green/lower-high/body-growth observations."""
import argparse
import hashlib
import json
import math
from pathlib import Path

import numpy as np
import pandas as pd


def verify(output,replay=None):
    output=Path(output)
    manifest=json.loads((output/'manifest.json').read_text(encoding='utf-8'))
    source=Path(manifest['baseline_report'])
    previous=Path(manifest['fixed_exit_report'])
    old_manifest=json.loads((previous/'manifest.json').read_text(encoding='utf-8'))
    filter_source=Path(old_manifest['filter_report'])
    raw=pd.read_csv(source/'input_bars.csv',parse_dates=['minute_start'])
    raw=raw[raw.code.eq('TMFR1')].set_index('minute_start')
    aggregate=raw.resample('15min').agg(dict(open='first',high='max',low='min',close='last'))
    fifteen=pd.read_csv(output/'fifteen_minute_features.csv',parse_dates=['timestamp'])
    old_fifteen=pd.read_csv(filter_source/'fifteen_minute_features.csv',parse_dates=['timestamp'])
    pd.testing.assert_frame_equal(fifteen,old_fifteen)
    fifteen=fifteen.set_index('timestamp')
    observations=pd.read_csv(output/'signal_observations.csv',parse_dates=['reference_at','signal_at','entry_at'])
    for row in observations.itertuples():
        end=row.reference_at.floor('15min')
        times=pd.date_range(end-pd.Timedelta(minutes=45),periods=3,freq='15min')
        bars=aggregate.loc[times]
        available=fifteen.loc[times]
        assert (available.session_id==row.session_id).all()
        assert available.complete.all()
        for i,bar in enumerate(bars.itertuples(),1):
            for key in ['open','high','low','close']:
                assert getattr(row,f'b{i}_{key}')==getattr(bar,key)
            assert getattr(row,f'b{i}_body')==bar.open-bar.close
        atr=available.iloc[0].atr_before
        assert np.isfinite(atr) and atr>0
        assert math.isclose(row.atr_before_window,atr,rel_tol=1e-12)
        magnitude=bars.iloc[0].open-bars.iloc[-1].close>=1.5*atr
        green=bool((bars.close<bars.open).all())
        high=bool((bars.high.diff().dropna()<0).all())
        closes=bool((bars.close.diff().dropna()<0).all())
        body=bars.open-bars.close
        score=int((body.diff().dropna()>0).sum()) if green else None
        assert bool(row.old_close_pass)==(magnitude and closes)
        assert bool(row.green_high_pass)==(magnitude and green and high)
        assert bool(row.green_high_growing_pass)==(magnitude and green and high and score==2)
        if score is None:
            assert np.isnan(row.body_growth_steps)
        else:
            assert row.body_growth_steps==score
    trades=pd.read_csv(output/'trades_all_runs.csv')
    prior_trades=pd.read_csv(previous/'trades_all_runs.csv')
    decisions=pd.read_csv(output/'signal_decisions.csv')
    equity=pd.read_csv(output/'equity_all_runs.csv')
    metrics=json.loads((output/'metrics.json').read_text(encoding='utf-8'))
    verified=0
    keys=['contract','reference_at','signal_at','entry_at','entry_price','stop','target',
          'exit_at','exit_reason','exit_price','net_ntd','commission_ntd','tax_ntd']
    for run,group in trades.groupby('run',sort=False):
        variant,cost=run.rsplit('_',1)
        m=metrics['runs'][variant][cost]
        assert len(group)==m['trades'] and int(group.net_ntd.gt(0).sum())==m['wins']
        assert float(group.net_ntd.sum())==m['net_ntd']
        curve=np.r_[0.,equity.loc[equity.run.eq(run),'equity_ntd'].to_numpy()]
        assert float((np.maximum.accumulate(curve)-curve).max())==m['maximum_drawdown_ntd']
        expected=observations.loc[observations[f'{variant}_pass'],'entry_at'].astype(str).tolist()
        actual=decisions.loc[decisions.run.eq(run),'entry_at'].tolist()
        assert actual==expected
        for t in group.itertuples():
            match=prior_trades[prior_trades.run.eq(f'fixed_{cost}')&prior_trades.entry_at.eq(t.entry_at)]
            assert len(match)==1, 'This snapshot has a new fill requiring direct raw execution verification'
            for key in keys:
                assert getattr(t,key)==match.iloc[0][key],(run,key)
            verified+=1
    files=[]
    if replay is not None:
        for name in ['settings_snapshot.ini','protocol_snapshot.md','manifest.json','metrics.json','comparison.csv',
                     'signal_observations.csv','fifteen_minute_features.csv','trades_all_runs.csv',
                     'equity_all_runs.csv','signal_decisions.csv','report.html']:
            sha=lambda p:hashlib.sha256(p.read_bytes()).hexdigest()
            assert sha(output/name)==sha(Path(replay)/name),name
            files.append(name)
    result=dict(raw_minute_background_observations_verified=len(observations),
        unchanged_fifteen_minute_atr_features_verified=len(fifteen),
        fills_and_costs_matched_to_independently_verified_prior=verified,
        minute_equity_drawdowns_verified=len(metrics['runs'])*2,identical_replay_files=files)
    (output/'verification.json').write_text(json.dumps(result,indent=2)+'\n',encoding='utf-8')
    print(json.dumps(result))


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output',type=Path)
    parser.add_argument('--replay',type=Path)
    args=parser.parse_args()
    verify(args.output,args.replay)
