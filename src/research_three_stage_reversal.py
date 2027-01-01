"""Replay three-stage TMF reversal signals against a read-only price snapshot."""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing
from datetime import datetime
import hashlib
import math
from pathlib import Path
import sqlite3
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from backtest_selloff_reclaim import FIVE, MINUTE, evidence_sets, normalize, protective_fill, write_json
from config_io import read_config
from session_bars import add_sessions, session_anchor


ROOT = Path(__file__).resolve().parents[1]
CONTINUOUS = 'TMFR1'
CONTRACTS = ('TMFK6', 'TMFL6', 'TMFA7')
AGG = dict(open='first', high='max', low='min', close='last', volume='sum')
RISK_WEIGHTS = {'A': .2, 'B': .3, 'C': .5}
CASE_SESSIONS = tuple(pd.Timestamp(f'2026-12-{day} 08:45') for day in (15, 16))


def read_minutes(database):
    with closing(sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True)) as conn:
        conn.execute('PRAGMA query_only=ON')
        frame = pd.read_sql_query(
            'SELECT code, minute_start, open, high, low, close, volume '
            'FROM minute_bars ORDER BY code, minute_start', conn)
    return normalize(frame)


def month_at(start):
    if start < pd.Timestamp('2026-11-18 08:45'):
        return CONTRACTS[0]
    if start < pd.Timestamp('2026-12-16 08:45'):
        return CONTRACTS[1]
    return CONTRACTS[2]


def prepare_sessions(frame, calendar):
    covered_from = pd.Timestamp(calendar['coverage_start'])
    covered_until = pd.Timestamp(calendar['coverage_end'])
    continuous = frame[frame.code.eq(CONTINUOUS)]
    left = continuous.minute_start.min()
    cutoff = continuous.minute_start.max() + MINUTE
    grouped = add_sessions(frame)
    groups = {(code, session_anchor(key)): group.set_index('minute_start')
              for (code, key), group in grouped.groupby(['code', 'session_id'])}
    planned = {start: start + pd.Timedelta(minutes=300 if start.hour == 8 else 840)
               for code, start in groups if code == CONTINUOUS and start < covered_from}
    planned.update({pd.Timestamp(row['start']): pd.Timestamp(row['end'])
                    for row in calendar['sessions'] if pd.Timestamp(row['end']) > left
                    and pd.Timestamp(row['start']) < cutoff})
    empty = evidence_sets(calendar)
    for start, end in sorted(planned.items()):
        expected = pd.date_range(start, end, freq='min', inclusive='left')
        code = month_at(start)
        prices = {}
        row = dict(session=start, end=end, kind='day' if start.hour == 8 else 'night',
                   calendar='verified' if covered_from <= start < covered_until else 'observed',
                   month=code, expected=len(expected))
        for label, product in [('signal', CONTINUOUS), ('month', code)]:
            observed = groups.get((product, start), frame.iloc[:0].set_index('minute_start'))
            observed = observed.reindex(expected)
            confirmed = expected.isin(empty.get(product, set())) & observed.open.isna()
            row[f'{label}_actual'] = int(observed.open.notna().sum())
            row[f'{label}_empty'] = int(confirmed.sum())
            row[f'{label}_missing'] = int(observed.open.isna().sum() - confirmed.sum())
            prices[label] = observed
        row['usable'] = end <= cutoff and start.hour in (8, 15) and row['signal_missing'] == 0
        row['month_usable'] = row['usable'] and row['month_missing'] == 0
        yield row, prices


def five_minute(prices, previous):
    # Minute typical-price VWAP with session resets. Missing known-empty minutes add no trades.
    turnover = prices[['high', 'low', 'close']].mean(axis=1) * prices.volume
    vwap = turnover.fillna(0).cumsum() / prices.volume.fillna(0).cumsum().replace(0, np.nan)
    bars = prices.resample('5min').agg(AGG)
    bars['vwap'] = vwap.resample('5min').last()
    bars['atr_prior'] = np.nan
    closes = bars.close.to_numpy()
    highs = bars.high.to_numpy()
    lows = bars.low.to_numpy()
    previous_close, atr, warmup = previous
    for i, close in enumerate(closes):
        if np.isnan(close):
            continue
        bars.iat[i, bars.columns.get_loc('atr_prior')] = atr
        tr = highs[i] - lows[i]
        if np.isfinite(previous_close):
            tr = max(tr, abs(highs[i] - previous_close), abs(lows[i] - previous_close))
        if not np.isfinite(atr):
            warmup.append(tr)
            if len(warmup) == 20:
                atr = float(np.mean(warmup))
        else:
            atr = (19 * atr + tr) / 20
        previous_close = close
    return bars, (previous_close, atr, warmup)


def exhaustion(history, bar):
    if len(history) < 12 or history.close.isna().any() or not np.isfinite(bar.atr_prior):
        return False
    lookback = list(history.itertuples())
    preceding = lookback[:6]
    record = min(b.low for b in preceding)
    lower_lows = []
    recoveries = 0
    for b in [*lookback[6:], bar]:
        if b.low < record:
            lower_lows.append(record - b.low)
            recoveries += int(b.close > record)
            record = b.low
    return (bar.low == record and bar.low < history.low.min()
            and history.high.max() - bar.low >= 4 * bar.atr_prior
            and len(lower_lows) >= 3 and recoveries >= 2
            and lower_lows[-3] > lower_lows[-2] > lower_lows[-1])


def scan(bars, session):
    episode = None
    benchmark_done = False
    rows = []
    for i, bar in enumerate(bars.itertuples()):
        if np.isnan(bar.close):
            episode = None
            continue
        recent = bars.iloc[max(0, i - 6):i]
        history = bars.iloc[max(0, i - 12):i]
        if recent.close.isna().any():
            continue
        benchmark_high = recent.high.max()
        signal_at = bar.Index + FIVE
        fresh = exhaustion(history, bar)
        if episode and (i > episode['created'] + 24 or bar.low < episode['floor']):
            episode = None
        if fresh and episode is None:
            episode = dict(created=i, floor=bar.low, floor_at=bar.Index, level=benchmark_high,
                           confirmed=None, entered=None, peak=bar.high, trough=None, trough_at=None,
                           armed=False)
            rows.append(dict(stage='W', at=signal_at, episode_at=signal_at, level=benchmark_high,
                             anchor_at=bar.Index, signal_close=bar.close, anchor_low=bar.low))
        near_high = bar.high > bar.low and (bar.close - bar.low) >= .8 * (bar.high - bar.low)
        above_vwap = bar.close > bar.vwap
        volume_median = recent.volume.median()
        volume_ok = len(recent) == 6 and bar.volume > volume_median
        if episode:
            base_at = bars.index[episode['created']] + FIVE
            stage = None
            if episode['entered'] is None and i <= episode['created'] + 2:
                red = recent.loc[recent.close < recent.open]
                if not red.empty and bar.close > bar.open and near_high and bar.close > red.high.iloc[-1]:
                    episode['entered'] = i
                    stage, anchor, level = 'A', episode['floor_at'], red.high.iloc[-1]
            if stage is None and episode['entered'] is not None and episode['confirmed'] is None:
                if (episode['entered'] < i <= episode['created'] + 6
                        and bar.close > episode['level'] and above_vwap and volume_ok and near_high):
                    episode['confirmed'] = i
                    episode['peak'] = bar.high
                    stage, anchor, level = 'B', bar.Index, episode['level']
            if episode['confirmed'] is not None and i > episode['confirmed']:
                if not episode['armed'] and bar.high >= episode['peak']:
                    # The high and low of a single 5-minute bar have unknown ordering.
                    episode['peak'] = bar.high
                    episode['trough'] = episode['trough_at'] = None
                else:
                    if episode['trough'] is None or bar.low < episode['trough']:
                        episode['trough'], episode['trough_at'] = bar.low, bar.Index
                    depth = (episode['peak'] - episode['trough']) / (episode['peak'] - episode['floor'])
                    resume = bars.high.iloc[i-2:i].max()
                    if depth > .382:
                        episode = None
                    elif depth >= .236:
                        episode['armed'] = True
                        if bar.Index > episode['trough_at'] and bar.close > resume:
                            stage, anchor, level = 'C', episode['trough_at'], resume
            if stage:
                rows.append(dict(stage=stage, at=signal_at, episode_at=base_at, level=level,
                                 anchor_at=anchor, signal_close=bar.close,
                                 anchor_low=bars.at[anchor, 'low']))
                if stage == 'C':
                    rows[-1].update(pullback_fraction=depth, rebound_peak=episode['peak'])
                    episode = None
        # Control sampled once per session, with the same 60-minute trade exit policy.
        if (not benchmark_done and len(recent) == 6 and history.close.notna().all()
                and bar.close > benchmark_high):
            preceding_high = history.high.cummax().shift(1)
            prior_decline = (1 - history.low / preceding_high).max()
            if prior_decline >= .01:
                benchmark_done = True
                rows.append(dict(stage='base', at=signal_at, episode_at=signal_at, level=benchmark_high,
                                 anchor_at=bar.Index, signal_close=bar.close, anchor_low=bar.low))
        for row in reversed(rows):
            if row['at'] != signal_at:
                break
            row.update(vwap=bar.vwap, volume=bar.volume, prior_volume_median=volume_median,
                       vwap_ok=above_vwap, volume_ok=volume_ok, close_near_high=near_high)
    for row in rows:
        row.update(session=session, lag_minutes=int((row['at']-row['episode_at'])/MINUTE))
    return rows


def trade(event, prices, end, slippage):
    at = event['at']
    deadline = min(at + 60 * MINUTE, end - 5 * MINUTE)
    if at >= deadline:
        return dict(status='too_late')
    price = prices.at[at, 'open']
    stop = prices.loc[event['anchor_at']:event['anchor_at'] + 4 * MINUTE, 'low'].min() - 1
    if not np.isfinite(price) or not np.isfinite(stop):
        return dict(status='no_price')
    if price <= stop:
        return dict(status='already_below_stop')
    path = prices.loc[at:].dropna(subset=['open'])
    if path.empty or path.index[-1] < deadline:
        return dict(status='no_time_exit')
    entry = price + slippage
    risk = entry - stop
    target = entry + 2 * risk
    position = dict(stop=stop, target=target)
    for bar in path.itertuples():
        result = protective_fill(position, bar, at_open=True)
        if result is None and bar.Index >= deadline:
            result = bar.open, 'time'
        if result is None:
            result = protective_fill(position, bar)
        if result is not None:
            exit_price, reason = result
            break
    exit_price -= slippage
    tax = sum(math.ceil(p * 10 * .00002 - 1e-10) for p in (entry, exit_price))
    net = (exit_price - entry) * 10 - 40 - tax
    horizon = path[path.index < at + 60 * MINUTE]
    return dict(status='closed', entry=entry, stop=stop, target=target, exit_at=bar.Index,
                exit=exit_price, reason=reason, risk_points=risk, net_ntd=net, net_r=net/(10*risk),
                next_60_close_delta=horizon.close.iloc[-1]-price if deadline == at + 60*MINUTE else np.nan,
                next_60_low=horizon.low.min() if deadline == at + 60*MINUTE else np.nan)


def stats(rows):
    if rows.empty:
        return dict(n=0)
    r = rows.net_r
    n = len(r)
    wins = int((r > 0).sum())
    p = wins / n
    z = 1.96
    margin = z * math.sqrt((p * (1 - p) + z*z/(4*n)) / n)
    ci = [(p + z*z/(2*n) + sign*margin) / (1 + z*z/n) for sign in (-1, 1)]
    return dict(n=n, wins=wins, win_ci=ci, average_r=r.mean(), median_r=r.median(),
                total_net_ntd=rows.net_ntd.sum(), average_ntd=rows.net_ntd.mean(),
                profit_factor=r[r > 0].sum() / -r[r < 0].sum() if (r < 0).any() else None,
                reasons=dict(Counter(rows.reason)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--database', type=Path, default=ROOT/'data/tmf.db')
    parser.add_argument('--input-bars', type=Path, help='Replay a previously saved minute snapshot')
    parser.add_argument('--calendar', type=Path, default=ROOT/'config/market_calendar.ini')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    snapshot_started = datetime.now(ZoneInfo('Asia/Taipei')).isoformat()
    frame = normalize(pd.read_csv(args.input_bars)) if args.input_bars else read_minutes(args.database)
    calendar = read_config(args.calendar)
    args.output.mkdir(parents=True, exist_ok=True)
    input_path = args.output/'input_bars.csv.gz'
    studied = frame[frame.code.isin((CONTINUOUS, *CONTRACTS))]
    studied.to_csv(input_path, index=False, compression={'method':'gzip', 'mtime':0})
    (args.output/'calendar_snapshot.ini').write_bytes(args.calendar.read_bytes())
    audit, events, results = [], [], []
    previous = (np.nan, np.nan, [])
    for session, prices in prepare_sessions(studied, calendar):
        audit.append(session)
        if not session['usable']:
            previous = (np.nan, np.nan, [])
            continue
        bars, previous = five_minute(prices['signal'], previous)
        for event in scan(bars, session['session']):
            events.append(event)
            if event['stage'] == 'W':
                continue
            for basis in ('signal', 'month'):
                product = CONTINUOUS if basis == 'signal' else session['month']
                for slippage in (2, 5):
                    result = (dict(status='month_incomplete') if basis == 'month' and not session['month_usable']
                              else trade(event, prices[basis], session['end'], slippage))
                    results.append({**event, **result, 'basis':basis, 'product':product,
                                    'slippage':slippage, 'kind':session['kind'],
                                    'calendar':session['calendar']})
    audit_df, events_df, fills = map(pd.DataFrame, (audit, events, results))
    audit_df.to_csv(args.output/'sessions.csv', index=False)
    events_df.to_csv(args.output/'events.csv', index=False)
    fills.to_csv(args.output/'trades.csv', index=False)
    history = fills.loc[fills.status.eq('closed')
                        & fills.session.lt(CASE_SESSIONS[0].normalize())].copy()
    month_sessions = set(audit_df.loc[audit_df.month_usable, 'session'])
    history['matched'] = history.session.isin(month_sessions)
    splits = {}
    for name, dataset in [('all', history), ('matched', history[history.matched]),
                          ('verified', history[history.calendar.eq('verified')]),
                          ('day', history[history.kind.eq('day')]),
                          ('night', history[history.kind.eq('night')])]:
        splits[name] = {'/'.join(map(str,key)):stats(g) for key,g in
                        dataset.groupby(['basis','slippage','stage'])}
    weighted = history[(history.basis == 'month') & history.stage.isin(RISK_WEIGHTS)].copy()
    weighted['weighted_r'] = weighted.stage.map(RISK_WEIGHTS) * weighted.net_r
    combined = weighted.groupby(['slippage','session','episode_at']).weighted_r.sum().reset_index()
    combined.to_csv(args.output/'weighted_episodes.csv', index=False)
    diagnostics = []
    for basis in ('signal', 'month'):
        control = history[history.stage.eq('base') & history.slippage.eq(2) & history.basis.eq(basis)]
        for name, requirements in (
            ('base', []), ('vwap', ['vwap_ok']), ('volume', ['volume_ok']),
            ('vwap_volume', ['vwap_ok', 'volume_ok']),
            ('vwap_volume_close', ['vwap_ok', 'volume_ok', 'close_near_high']),
        ):
            selected = control[control[requirements].eq(True).all(axis=1)]
            diagnostics.append(dict(basis=basis, filter=name, **stats(selected)))
    write_json(args.output/'breakout_filters.json', diagnostics)
    database_inventory = {key:dict(n=len(g), first=str(g.minute_start.min()), last=str(g.minute_start.max()))
                          for key,g in frame.groupby('code')}
    write_json(args.output/'summary.json', dict(snapshot_started=snapshot_started, inventory=database_inventory,
               input_sha256=hashlib.sha256(input_path.read_bytes()).hexdigest(), splits=splits))


if __name__ == '__main__':
    main()
