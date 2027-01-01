"""Replay volume reversals gated by a closed 15-minute SMA20 cross."""

from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass
import math
from pathlib import Path
from time import perf_counter

import numpy as np
import pandas as pd

from backtest_volume_reversal import (
    CONTINUOUS, FEE, FLAT_BEFORE_CLOSE, HOLD_LIMIT, LEVEL_MINUTES, MATCHED, MINUTE,
    MULTIPLIERS, ROOT, SLIPPAGE, STOP_BUFFER, TARGET_R, TAX_RATE, case_day, entry_time, find_signals,
    month_for_session, normalize, opening, prepare_sessions, price_exit, summarize, write_json,
)
from config_io import read_config


BACKTEST = ROOT / 'reports/volume_reversal_20261219'
FIFTEEN = 15 * MINUTE
MA_LENGTH = 20
HORIZONS = ('45m', '1', '2', '3')
POLICIES = {'2R': TARGET_R, 'stop_only': None}


@dataclass
class MarketPath:
    bars: pd.DataFrame
    empty_minutes: set
    deadlines: dict


def session_plan(sessions, calendar, last_minute):
    cutoff = last_minute + MINUTE
    plan = {stamp: session.end for (code, stamp), session in sessions.items()
            if code == CONTINUOUS and session.end <= cutoff}
    first = min(plan)
    for row in calendar['sessions']:
        start, end = pd.Timestamp(row['start']), pd.Timestamp(row['end'])
        if first <= opening(start) and end <= cutoff:
            plan[opening(start)] = end
    return dict(sorted(plan.items()))


def closed_ma20(sessions, plan, *, include_flip=False):
    chunks = []
    for anchor, end in plan.items():
        source = sessions.get((CONTINUOUS, anchor))
        if source is None:
            index = pd.date_range(anchor + FIFTEEN, end, freq=FIFTEEN)
            chunks.append(pd.DataFrame({'session': anchor, 'close': np.nan, 'unknown': True},
                                       index=index))
            continue
        close = source.bars.close
        covered = close.notna() | close.index.isin(source.empty_minutes)
        options = dict(rule=FIFTEEN, origin=anchor, label='right', closed='left')
        candles = close.resample(**options).last().rename('close').to_frame()
        if include_flip:
            candles['open'] = source.bars.open.resample(**options).first()
        candles['unknown'] = covered.resample(**options).sum().ne(15)
        candles['session'] = anchor
        chunks.append(candles.loc[candles['unknown'] | candles.close.notna()])
    result = pd.concat(chunks)
    close = result.close.where(~result.unknown)
    result['ma20'] = close.rolling(MA_LENGTH).mean()
    diff = close - result.ma20
    before = diff.shift()
    result['cross'] = np.select([diff.gt(0) & before.le(0), diff.lt(0) & before.ge(0)],
                                [1, -1], default=0)
    if include_flip:
        body = close - result.open
        previous = body.shift().rolling(3)
        spans = result.index.to_series().diff(3).eq(3 * FIFTEEN)
        consecutive = spans & result.session.eq(result.session.shift(3))
        bullish = consecutive & body.gt(0) & previous.max().lt(0)
        bearish = consecutive & body.lt(0) & previous.min().gt(0)
        result['three_bar_flip'] = np.select([bullish, bearish], [1, -1], default=0)
    return result


def confirmation_window(signal, source, candles, forward_window=None):
    now = signal['signal_at']
    if forward_window is None:
        i = candles.index.searchsorted(now, side='right')
        # A cross on the latest already closed candle remains usable until the next close.
        nearby = candles.iloc[max(0, i - 1):i + 1]
        offset = nearby.index - now
        nearby = nearby.loc[(offset > -FIFTEEN) & (offset <= FIFTEEN)]
    else:
        expires = min(now + forward_window, source.end - MINUTE)
        nearby = candles.loc[now:expires]
    return nearby.loc[nearby.session.eq(source.start)]


def wait_for_confirmation(signal, source, candles, forward_window=None, *,
                          require_ma20=True, require_flip=False):
    side = signal['side']
    entry = signal['signal_at']
    details = {}
    levels = [signal['level']]
    if require_flip:
        nearby = confirmation_window(signal, source, candles)
        same_side = nearby.loc[nearby.three_bar_flip.eq(side)]
        if same_side.empty:
            return None, 'no_three_bar_flip'
        details['flip_at'] = same_side.index[0]
        entry = max(entry, details['flip_at'])
    if require_ma20:
        nearby = confirmation_window(signal, source, candles, forward_window)
        same_side = nearby.loc[nearby.cross.eq(side)]
        if same_side.empty:
            return None, 'no_ma_cross'
        details['cross_at'] = same_side.index[0]
        details['ma20'] = float(same_side.ma20.iat[0])
        levels.append(details['ma20'])
        entry = max(entry, details['cross_at'])
    entry_open = source.bars.open.get(entry, np.nan)
    if not np.isfinite(entry_open):
        return None, 'missing_entry'
    if any((entry_open - level) * side <= 0 for level in levels):
        return None, 'open_inside'
    return dict(**signal, **details, entry_at=entry), 'accepted'


def market_path(sessions, plan, anchors, run):
    first = anchors[0]
    active_month = month_for_session(first)
    contract = active_month if run == MATCHED else CONTINUOUS
    bars, empty = [], set()
    deadlines = {}
    for i, anchor in enumerate(anchors, start=1):
        # Stop before the switch so a continuous price jump cannot become a fill.
        if month_for_session(anchor) != active_month:
            deadlines[str(i)] = deadlines[str(i - 1)]
            continue
        session = sessions.get((contract, anchor))
        end = min(session.end, plan[anchor]) if session else plan[anchor]
        deadlines[str(i)] = end - FLAT_BEFORE_CLOSE * MINUTE
        if len(bars) == i - 1 and session:
            bars.append(session.bars)
            empty.update(session.empty_minutes)
    if not bars:
        return contract, None
    return contract, MarketPath(pd.concat(bars), empty, deadlines)


def initialize_entry(signal, market):
    entry, side = signal['entry_at'], signal['side']
    if entry >= market.deadlines['1']:
        return None, 'too_late'
    candles = market.bars
    structure = candles.loc[signal['bar_at'] - LEVEL_MINUTES * MINUTE:signal['bar_at']]
    raw = candles.open.get(entry, np.nan)
    if len(structure) != LEVEL_MINUTES + 1 or structure.close.isna().any() or not np.isfinite(raw):
        return None, 'missing_contract_prices'
    stop = structure.low.min() - STOP_BUFFER if side == 1 else structure.high.max() + STOP_BUFFER
    if (raw - stop) * side <= 0:
        return None, 'opened_through_stop'
    fill = raw + SLIPPAGE * side
    return dict(entry_price=fill, stop=stop, risk_points=(fill - stop) * side), 'ready'


def simulate_exit(signal, market, position, contract, horizon, policy):
    entry, side = signal['entry_at'], signal['side']
    fill, stop, risk = (position[key] for key in ('entry_price', 'stop', 'risk_points'))
    multiple = POLICIES[policy]
    target = fill + side * multiple * risk if multiple else side * math.inf
    deadline = (min(entry + HOLD_LIMIT * MINUTE, market.deadlines['1']) if horizon == '45m'
                else market.deadlines[horizon])
    raw_exit, at, reason = price_exit(market.bars, entry, deadline, side, stop, target,
                                     market.empty_minutes)
    row = dict(**signal, **position, contract=contract, horizon=horizon, policy=policy,
               deadline=deadline, exit_at=at, exit_reason=reason, target=target if multiple else None)
    if raw_exit is None:
        return row
    price = raw_exit - SLIPPAGE * side
    multiplier, fee = MULTIPLIERS[contract[:3]], FEE[contract[:3]]
    tax = sum(math.floor(px * multiplier * TAX_RATE + .5) for px in (fill, price))
    net = (price - fill) * side * multiplier - 2 * fee - tax
    return dict(**row, exit_price=price, net_ntd=net, net_points=net / multiplier,
                net_r=net / (risk * multiplier))


def one_position(rows):
    trades, skipped = [], Counter()
    busy_until = None
    for row in rows:
        if busy_until is not None and row['entry_at'] <= busy_until:
            skipped['position_open'] += 1
        elif 'net_ntd' in row:
            trades.append(row)
            busy_until = row['exit_at']
        else:
            skipped[row['exit_reason']] += 1
            busy_until = row['deadline']
    return trades, dict(skipped)


def compare_run(setups, sessions, plan, run):
    paths, ready, stats = {}, [], Counter()
    anchors = list(plan)
    index = {at: i for i, at in enumerate(anchors)}
    entry_times = set()
    for signal in setups:
        anchor, at = signal['session'], signal['entry_at']
        if at in entry_times:
            stats['same_entry_minute'] += 1
            continue
        if anchor not in paths:
            start = index[anchor]
            paths[anchor] = market_path(sessions, plan, anchors[start:start + 3], run)
        contract, path = paths[anchor]
        if not path:
            stats['missing_contract'] += 1
            continue
        position, reason = initialize_entry(signal, path)
        stats[reason] += 1
        if position:
            ready.append((signal, path, position, contract))
            entry_times.add(at)
    results, independent, portfolio = {}, [], []
    for policy in POLICIES:
        rows = {h: [dict(run=run, **simulate_exit(s, path, p, c, h, policy))
                    for s, path, p, c in ready] for h in HORIZONS}
        outcomes = {h: {r['entry_at']: r for r in group if 'net_ntd' in r}
                    for h, group in rows.items()}
        shared = sorted(set.intersection(*(set(group) for group in outcomes.values())))
        runs = {}
        for h, group in rows.items():
            fills, skipped = one_position(group)
            eligible = [outcomes[h][at] for at in shared]
            independent.extend(group)
            portfolio.extend(fills)
            runs[h] = dict(portfolio=summarize(fills), paired=summarize(eligible),
                           excluding_example_sessions=summarize([r for r in fills if not case_day(r)]),
                           portfolio_skipped=skipped,
                           paired_delta_vs_1=sum(r['net_ntd'] - outcomes['1'][at]['net_ntd']
                                                 for at, r in zip(shared, eligible)),
                           paired_changed_vs_1=sum(r['net_ntd'] != outcomes['1'][at]['net_ntd']
                                                   for at, r in zip(shared, eligible)))
        results[policy] = runs
    return dict(entry_counts=dict(stats), results=results), independent, portfolio


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input-bars', type=Path, default=BACKTEST / 'input_bars.csv.gz')
    parser.add_argument('--calendar', type=Path, default=BACKTEST / 'calendar_snapshot.ini')
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--compare-no-ma20', action='store_true',
                        help='Also replay without MA20 on the same sessions and exits')
    parser.add_argument('--ma20-cross-window-minutes', type=int,
                        help='Require a fresh cross within this many minutes of the reversal')
    parser.add_argument('--three-bar-flip', nargs='?', const='15m', choices=('15m', '1m'),
                        help='Require three opposite candle bodies before a flip (15m by default)')
    args = parser.parse_args()
    window_minutes = args.ma20_cross_window_minutes
    if window_minutes is not None and window_minutes < 1:
        parser.error('--ma20-cross-window-minutes must be positive')
    forward_window = window_minutes * MINUTE if window_minutes is not None else None
    start = perf_counter()
    frame = normalize(pd.read_csv(args.input_bars))
    calendar = read_config(args.calendar)
    sessions, _ = prepare_sessions(frame, calendar)
    signal_bars = frame.loc[frame.code.eq(CONTINUOUS), 'minute_start']
    plan = session_plan(sessions, calendar, signal_bars.max())
    flip_fifteen = args.three_bar_flip == '15m'
    candles = closed_ma20(sessions, plan, include_flip=flip_fifteen)
    counts, attempts, setups = Counter(), [], []
    control_counts, control_setups = Counter(), []
    control_attempts = []
    for anchor in list(plan)[:-2]:
        source = sessions.get((CONTINUOUS, anchor))
        if not source:
            continue
        for signal in find_signals(CONTINUOUS, source,
                                   require_three_bar_flip=args.three_bar_flip == '1m'):
            ready, status = wait_for_confirmation(signal, source, candles, forward_window,
                                                  require_flip=flip_fifteen)
            counts[status] += 1
            attempts.append(dict(**(ready or signal), status=status))
            if ready:
                setups.append(ready)
            if args.compare_no_ma20:
                if flip_fifteen:
                    control_ready, reason = wait_for_confirmation(
                        signal, source, candles, require_ma20=False, require_flip=True)
                    control_attempts.append(dict(**(control_ready or signal), status=reason))
                else:
                    at, reason = entry_time(signal, source, 0)
                    control_ready = dict(**signal, entry_at=at) if at is not None else None
                control_counts[reason or 'accepted'] += 1
                if control_ready:
                    control_setups.append(control_ready)
    setups.sort(key=lambda row: (row['entry_at'], row['signal_at']))
    results, independent, portfolio = {}, [], []
    for run in (CONTINUOUS, MATCHED):
        summary, comparisons, fills = compare_run(setups, sessions, plan, run)
        results[run] = summary
        independent.extend(comparisons)
        portfolio.extend(fills)
    args.output.mkdir(parents=True, exist_ok=True)
    for name, rows in [('entries', attempts), ('matched_outcomes', independent), ('trades', portfolio)]:
        pd.DataFrame(rows).to_csv(args.output / f'{name}.csv', index=False, lineterminator='\n')
    candles.to_csv(args.output / 'ma20_candles.csv', index_label='closed_at', lineterminator='\n')
    control = {}
    if args.compare_no_ma20:
        if flip_fifteen:
            pd.DataFrame(control_attempts).to_csv(args.output / 'entries_no_ma20.csv',
                                                 index=False, lineterminator='\n')
            control_setups.sort(key=lambda row: (row['entry_at'], row['signal_at']))
        control_trades = []
        for run in (CONTINUOUS, MATCHED):
            control[run], _, fills = compare_run(control_setups, sessions, plan, run)
            control_trades.extend(fills)
        pd.DataFrame(control_trades).to_csv(args.output / 'trades_no_ma20.csv', index=False,
                                            lineterminator='\n')
    elapsed = perf_counter() - start
    summary = dict(input_rows=len(frame), tmfr1_rows=len(signal_bars),
                   from_minute=signal_bars.min(), through_minute=signal_bars.max(),
                   planned_sessions=len(plan), first_entry_session=min(plan),
                   last_entry_session=list(plan)[-3], entry_filter=dict(counts),
                   ma20_cross_window_minutes=window_minutes, results=results,
                   elapsed_seconds=elapsed)
    if args.compare_no_ma20:
        summary['no_ma20'] = dict(entry_filter=dict(control_counts), results=control)
    if args.three_bar_flip:
        summary['three_bar_flip'] = True
    if flip_fifteen:
        summary['three_bar_flip_minutes'] = 15
    write_json(args.output / 'summary.json', summary)
    print(f'{len(signal_bars):,} TMFR1 bars, {len(setups):,} MA-confirmed signals, '
          f'{len(portfolio):,} trades across portfolios, {elapsed:.2f} s')


if __name__ == '__main__':
    main()
