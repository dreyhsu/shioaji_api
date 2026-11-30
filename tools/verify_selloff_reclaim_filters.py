"""CSV/raw-minute oracle for the filter experiment; no strategy imports."""
import argparse
import hashlib
import json
import math
from pathlib import Path
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent/'src'))
from config_io import read_config


def verify(output, replay=None):
    output = Path(output)
    manifest = json.loads((output/'manifest.json').read_text(encoding='utf-8'))
    source = Path(manifest['baseline_report'])
    cfg = read_config(source/'settings_snapshot.ini')
    cal = read_config(source/'calendar_snapshot.ini')
    raw = pd.read_csv(source/'input_bars.csv', parse_dates=['minute_start'])
    signal = raw[raw.code.eq(cfg['signal_code'])].set_index('minute_start')
    empty = {pd.Timestamp(r['minute_start']) for r in cal.get('confirmed_empty_minutes', [])
             if r['code'] == cfg['signal_code']}
    aggregates = {}
    observed = set(signal.index)
    for interval in [5,15]:
        aggregates[interval] = signal.resample(f'{interval}min').agg(
            dict(open='first',high='max',low='min',close='last',volume='sum'))
    def complete(stamp, interval):
        minutes = pd.date_range(stamp, periods=interval, freq='min')
        return (any(t in observed for t in minutes)
                and all(t in observed or t in empty for t in minutes))
    # Independently reconstruct fifteen-minute ATR from raw minutes, including warmup.
    cutoff = signal.index.max()+pd.Timedelta(minutes=1)
    atr_before, seed, atr, previous = {}, [], None, None
    for session in cal['sessions']:
        start,end = pd.Timestamp(session['start']),pd.Timestamp(session['end'])
        if start < pd.Timestamp(cfg['warmup_start']) or end > cutoff:
            continue
        for stamp in pd.date_range(start,end,freq='15min',inclusive='left'):
            minutes = pd.date_range(stamp,periods=15,freq='min')
            if not all(t in observed or t in empty for t in minutes):
                seed,atr,previous = [],None,None
            if not complete(stamp,15):
                atr_before[stamp] = np.nan
                continue
            row = aggregates[15].loc[stamp]
            atr_before[stamp] = atr if atr is not None else np.nan
            tr = row.high-row.low if previous is None else max(row.high-row.low,
                abs(row.high-previous),abs(row.low-previous))
            if atr is None:
                seed.append(tr)
                if len(seed) == 20:
                    atr = sum(seed)/20
            else:
                atr = (19*atr+tr)/20
            previous = row.close
    exported = pd.read_csv(output/'fifteen_minute_features.csv',parse_dates=['timestamp'])
    for row in exported.itertuples():
        expected = atr_before[row.timestamp]
        assert (np.isnan(expected) and np.isnan(row.atr_before)) or math.isclose(
            expected,row.atr_before,rel_tol=1e-12,abs_tol=1e-10)
    obs = pd.read_csv(output/'signal_observations.csv',parse_dates=['reference_at','signal_at','entry_at'])
    for r in obs.itertuples():
        start = pd.Timestamp(r.session_id)
        until = r.reference_at.floor('15min')
        times = pd.date_range(until-pd.Timedelta(minutes=45),periods=3,freq='15min')
        known = times[0] >= start and all(complete(t,15) for t in times)
        a = atr_before.get(times[0], np.nan)
        known = known and np.isfinite(a) and a > 0
        down = False
        if known:
            bars = aggregates[15].loc[times]
            down = bool((bars.close.diff().dropna() < 0).all()
                        and bars.iloc[0].open-bars.iloc[-1].close >= 1.5*a)
        assert r.trend_status == ('pass' if down else 'fail' if known else 'insufficient_data')
        prior = pd.date_range(r.reference_at-pd.Timedelta(minutes=100),periods=20,freq='5min')
        path = pd.date_range(r.reference_at,r.signal_at,freq='5min',inclusive='left')
        known = prior[0] >= start and all(complete(t,5) for t in list(prior)+list(path))
        mean = aggregates[5].loc[prior,'volume'].mean() if known else np.nan
        known = known and np.isfinite(mean) and mean > 0
        spike = False
        if known:
            bars = aggregates[5].loc[path]
            green = bars[bars.close < bars.open]
            ratio = green.volume.max()/mean if len(green) else np.nan
            spike = bool(np.isfinite(ratio) and ratio >= 2.)
            assert math.isclose(mean,r.volume_baseline_mean,rel_tol=1e-12)
            if np.isfinite(ratio):
                assert math.isclose(ratio,r.volume_multiple,rel_tol=1e-12)
        assert r.volume_status == ('pass' if spike else 'fail' if known else 'insufficient_data')
        assert bool(r.both_pass) == (down and spike)
    # All observed variants remain subsets of original fills in this snapshot;
    # verify prices, exit timing and costs rather than assuming subsetting is valid.
    originals = pd.read_csv(source/'trades_all_runs.csv')
    variants = pd.read_csv(output/'trades_all_runs.csv')
    checked = ['contract','reference_at','signal_at','entry_at','exit_at','exit_reason',
               'entry_price','exit_price','stop','target','net_ntd','commission_ntd','tax_ntd']
    for t in variants.itertuples():
        cost = t.run.rsplit('_',1)[1]
        match = originals[originals.run.eq(cost) & originals.entry_at.eq(t.entry_at)]
        assert len(match) == 1
        for key in checked:
            assert getattr(t,key) == match.iloc[0][key], (t.run,key)
    replay_files = []
    if replay is not None:
        for name in ['settings_snapshot.ini','protocol_snapshot.md','manifest.json','metrics.json',
                     'comparison.csv','comparison_common_eligible.csv','signal_observations.csv',
                     'fifteen_minute_features.csv','trades_all_runs.csv','equity_all_runs.csv',
                     'signal_decisions.csv','report.html']:
            digest = lambda p: hashlib.sha256(p.read_bytes()).hexdigest()
            assert digest(output/name) == digest(Path(replay)/name), name
            replay_files.append(name)
    result = dict(raw_minute_signal_observations_verified=len(obs),
                  fifteen_minute_atr_values_verified=len(exported),
                  simulated_fill_and_cost_rows_verified=len(variants), identical_replay_files=replay_files)
    (output/'verification.json').write_text(json.dumps(result,indent=2)+'\n',encoding='utf-8')
    print(json.dumps(result))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output',type=Path)
    parser.add_argument('--replay',type=Path)
    args = parser.parse_args()
    verify(args.output,args.replay)
