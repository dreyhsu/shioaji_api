"""Independent CSV-only oracle for the fixed selloff-reclaim v1 report.

No imports from the strategy implementation. Verifies signal causality and every
fill/cost directly against exported raw minute candles, then checks replay hashes.
"""
import argparse
import hashlib
import json
import math
from pathlib import Path

import pandas as pd


def verify(output, replay=None):
    output = Path(output)
    raw = pd.read_csv(output/'input_bars.csv', parse_dates=['minute_start'])
    bars = pd.read_csv(output/'five_minute_features.csv', parse_dates=['timestamp'])
    signals = pd.read_csv(output/'signals.csv', parse_dates=['reference_at', 'signal_at', 'entry_at'])
    trades = pd.read_csv(output/'trades_all_runs.csv', parse_dates=['reference_at', 'signal_at', 'entry_at', 'exit_at'])
    audit = json.loads((output/'audit.json').read_text(encoding='utf-8'))
    assert not audit['unknown_minutes'], 'This oracle expects the audited fully covered snapshot'
    # Independent nearest-reference / first-cross selection (no state machine import).
    oracle = []
    for _, group in bars.groupby('session_id', sort=False):
        group = group.reset_index(drop=True)
        for i in range(len(group)):
            row = group.iloc[i]
            earlier = group.iloc[max(0, i-6):i]
            candidates = earlier[earlier.reference_eligible]
            if candidates.empty:
                continue
            j = candidates.index[-1]
            reference = group.iloc[j]
            path = group.iloc[j:i+1]
            if not path.complete.all() or (path.timestamp.diff().dropna() != pd.Timedelta(minutes=5)).any():
                continue
            if (group.iloc[j+1:i].close > reference.high).any():
                continue
            body = row.close-row.open
            if (row.close > reference.high and body >= .5*reference.atr_before
                    and body > 0 and body/(row.high-row.low) >= .6):
                if audit['first_session'] <= str(row.timestamp) < audit['last_session_end']:
                    oracle.append((str(reference.timestamp), str(row.timestamp)))
    actual = [(str(r.reference_at), str(r.signal_at)) for r in signals.itertuples()]
    assert oracle == actual, (oracle, actual)
    # Verify qualifying reference conditions independently against raw OHLC aggregates.
    signal_raw = raw[raw.code.eq('TMFR1')].set_index('minute_start')
    aggregate = signal_raw.resample('5min').agg(dict(open='first', high='max', low='min', close='last'))
    for sig in signals.itertuples():
        ref = aggregate.loc[sig.reference_at]
        context = aggregate.loc[sig.reference_at-pd.Timedelta(minutes=60):sig.reference_at-pd.Timedelta(minutes=5)]
        assert len(context) == 12 and context.notna().all().all()
        assert ref.close < ref.open and ref.open-ref.close >= sig.reference_atr
        assert (ref.open-ref.close)/(ref.high-ref.low) >= .6
        assert ref.low < context.low.min()
        assert context.high.max()-ref.low >= 4*sig.reference_atr
        assert sig.entry_at == sig.signal_at+pd.Timedelta(minutes=5)
    verified = 0
    for t in trades.itertuples():
        slippage = 2 if t.run == 'baseline' else 5
        active = 'TMFK6' if t.entry_at < pd.Timestamp('2026-11-18 08:45') else 'TMFL6'
        assert t.contract == active
        contract = raw[raw.code.eq(active)].set_index('minute_start')
        entry = float(contract.loc[t.entry_at, 'open'])+slippage
        stop = contract.loc[(contract.index >= t.reference_at) & (contract.index < t.entry_at), 'low'].min()-1
        target = entry+2*(entry-stop)
        assert (entry, stop, target) == (t.entry_price, t.stop, t.target)
        session = next(row for row in audit['coverage'] if row['role'] == 'execution'
                       and row['session'] <= str(t.entry_at)
                       and pd.Timestamp(row['session']) <= t.entry_at < pd.Timestamp(row['session'])+pd.Timedelta(hours=14)
                       and (pd.Timestamp(row['session']).hour == 15 or t.entry_at.hour < 14))
        start = pd.Timestamp(session['session'])
        flat = (start.normalize()+pd.Timedelta(hours=13, minutes=40) if start.hour == 8
                else start.normalize()+pd.Timedelta(days=1, hours=4, minutes=55))
        deadline = min(t.entry_at+pd.Timedelta(minutes=60), flat)
        result = None
        for b in contract.loc[(contract.index >= t.entry_at) & (contract.index <= flat)].itertuples():
            if b.open <= stop:
                result = (b.Index, b.open, 'stop_gap')
            elif b.open >= target:
                result = (b.Index, target, 'target_gap')
            elif b.Index >= deadline:
                result = (b.Index, b.open, 'session_end' if deadline == flat else 'time_limit')
            elif b.low <= stop:
                result = (b.Index, stop, 'stop')
            elif b.high >= target:
                result = (b.Index, target, 'target')
            if result:
                break
        assert result == (t.exit_at, t.raw_exit, t.exit_reason), (t, result)
        exit_price = result[1]-slippage
        taxes = math.ceil(entry*10*.00002-1e-10)+math.ceil(exit_price*10*.00002-1e-10)
        net = (exit_price-entry)*10-40-taxes
        assert exit_price == t.exit_price and taxes == t.tax_ntd and net == t.net_ntd
        verified += 1
    checked = []
    if replay is not None:
        for name in ['input_bars.csv', 'settings_snapshot.ini', 'calendar_snapshot.ini', 'protocol_snapshot.md',
                     'metrics.json', 'trades.csv', 'trades_all_runs.csv', 'equity.csv', 'signals.csv',
                     'signal_decisions.csv', 'five_minute_features.csv', 'reference_events.csv', 'audit.json', 'report.html']:
            digest = lambda p: hashlib.sha256(p.read_bytes()).hexdigest()
            assert digest(output/name) == digest(Path(replay)/name), name
            checked.append(name)
    result = dict(independent_signals_verified=len(actual), independent_trade_fills_and_costs_verified=verified,
                  identical_replay_files=checked)
    (output/'verification.json').write_text(json.dumps(result, indent=2)+'\n', encoding='utf-8')
    print(json.dumps(result))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    parser.add_argument('--replay', type=Path)
    args = parser.parse_args()
    verify(args.output, args.replay)
