"""Replay a two-sided volume reversal on all stored one-minute price series."""

from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing
from dataclasses import dataclass
import math
from pathlib import Path
import sqlite3
from time import perf_counter

import numpy as np
import pandas as pd

from backtest_selloff_reclaim import MINUTE, evidence_sets, normalize, write_json
from config_io import read_config
from session_bars import add_sessions, session_anchor, session_fields


ROOT = Path(__file__).resolve().parents[1]
CONTINUOUS = 'TMFR1'
MATCHED = 'TMFR1_MONTH'
CASE_DATES = {'2026-11-06', '2026-12-04', '2026-12-16'}
MULTIPLIERS = {'TMF': 10, 'MXF': 50}
EXPIRY = {
    'TMFK6': pd.Timestamp('2026-11-18 08:45'),
    'TMFL6': pd.Timestamp('2026-12-16 08:45'),
    'MXFL6': pd.Timestamp('2026-12-16 08:45'),
}
PRICE_COLUMNS = ['open', 'high', 'low', 'close', 'volume']
VARIANTS = {'breakout': 0, 'hold_3': 3}
LEG_MINUTES = 20
LEVEL_MINUTES = 5
VOLUME_MINUTES = 15
MIN_REVERSAL_MOVE = 0.0025
MIN_BREAKOUT_SPEED = 0.00075
MIN_VOLUME_RATIO = 1.5
STOP_BUFFER = 1
TARGET_R = 2
HOLD_LIMIT = 45
FLAT_BEFORE_CLOSE = 5
SLIPPAGE = 2
FEE = {'TMF': 20, 'MXF': 30}
TAX_RATE = 0.00002


@dataclass
class Session:
    start: pd.Timestamp
    end: pd.Timestamp
    kind: str
    bars: pd.DataFrame
    empty_minutes: set


def read_minutes(database):
    with closing(sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True)) as conn:
        conn.execute('PRAGMA query_only=ON')
        return pd.read_sql_query(
            'SELECT code, minute_start, open, high, low, close, volume '
            'FROM minute_bars ORDER BY code, minute_start', conn)


def opening(stamp):
    kind, day = session_fields(stamp)
    return session_anchor(f'{day:%Y-%m-%d} {kind}')


def month_for_session(start):
    if start < EXPIRY['TMFK6']:
        return 'TMFK6'
    if start < EXPIRY['TMFL6']:
        return 'TMFL6'
    return 'TMFA7'


def prepare_sessions(frame, calendar):
    verified_from = pd.Timestamp(calendar['coverage_start'])
    verified_to = pd.Timestamp(calendar['coverage_end'])
    verified = {}
    for item in calendar['sessions']:
        start, end = pd.Timestamp(item['start']), pd.Timestamp(item['end'])
        verified[opening(start)] = start, end
    evidence = evidence_sets(calendar)
    grouped = add_sessions(frame)
    sessions, audit = {}, []
    for (code, session_id), rows in grouped.groupby(['code', 'session_id'], sort=True):
        anchor = session_anchor(session_id)
        kind = 'day' if anchor.hour == 8 else 'night'
        scheduled_end = anchor + (300 if kind == 'day' else 840) * MINUTE
        verified_range = verified.get(anchor)
        in_calendar = anchor < verified_to and scheduled_end > verified_from
        if in_calendar and verified_range is None:
            audit.append(dict(code=code, session=anchor, kind=kind, calendar='closed',
                              stored=len(rows), used=0, outside=len(rows), missing=0,
                              confirmed_empty=0))
            continue
        start, end = verified_range or (anchor, scheduled_end)
        calendar_basis = 'verified' if verified_range else 'observed'
        if verified_range and anchor < verified_from == start:
            # The calendar starts at midnight during an already observed night session.
            start, calendar_basis = anchor, 'mixed'
        if anchor == EXPIRY.get(code):
            end = min(end, anchor + 285 * MINUTE)
        expected = pd.date_range(start, end, freq='min', inclusive='left')
        bars = rows.set_index('minute_start')[PRICE_COLUMNS].reindex(expected)
        used = int(bars.close.notna().sum())
        known_empty = set(bars.index[bars.close.isna()]).intersection(evidence.get(code, set()))
        audit.append(dict(code=code, session=anchor, kind=kind, calendar=calendar_basis,
                          stored=len(rows), used=used, outside=len(rows) - used,
                          missing=len(expected) - used - len(known_empty),
                          confirmed_empty=len(known_empty)))
        if used:
            sessions[code, anchor] = Session(anchor, end, kind, bars, known_empty)
    return sessions, pd.DataFrame(audit)


def find_signals(code, session, *, require_three_bar_flip=False):
    bars = session.bars
    previous = bars.close.shift()
    move = (bars.close - previous) / previous
    prior_volume = bars.volume.shift().rolling(VOLUME_MINUTES).median()
    volume_ratio = bars.volume / prior_volume.where(prior_volume.gt(0))
    warmed = bars.close.shift().rolling(LEG_MINUTES).count().eq(LEG_MINUTES)
    eligible = warmed & volume_ratio.ge(MIN_VOLUME_RATIO)
    prior_high = bars.high.shift().rolling(LEVEL_MINUTES).max()
    prior_low = bars.low.shift().rolling(LEVEL_MINUTES).min()
    buy = eligible & bars.close.gt(prior_high) & move.ge(MIN_BREAKOUT_SPEED)
    sell = eligible & bars.close.lt(prior_low) & move.le(-MIN_BREAKOUT_SPEED)
    if require_three_bar_flip:
        body = bars.close - bars.open
        previous_bodies = body.shift().rolling(3)
        buy &= body.gt(0) & previous_bodies.max().lt(0)
        sell &= body.lt(0) & previous_bodies.min().gt(0)
    for i in np.flatnonzero((buy | sell).to_numpy()):
        side = 1 if buy.iat[i] else -1
        lead = bars.iloc[i - LEG_MINUTES:i]
        highs, lows = lead.high.to_numpy(), lead.low.to_numpy()
        # Compare distinct minutes so intrabar high/low order is immaterial.
        if side == 1:
            leg = (np.maximum.accumulate(highs[:-1]) - lows[1:]).max()
            level = prior_high.iat[i]
        else:
            leg = (highs[1:] - np.minimum.accumulate(lows[:-1])).max()
            level = prior_low.iat[i]
        if leg / previous.iat[i] < MIN_REVERSAL_MOVE:
            continue
        at = bars.index[i]
        yield dict(code=code, session=session.start, kind=session.kind, bar_at=at,
                   signal_at=at + MINUTE, side=side, level=level, close=bars.close.iat[i],
                   move_points=bars.close.iat[i] - previous.iat[i], opposite_leg=leg,
                   volume=bars.volume.iat[i], volume_median=prior_volume.iat[i],
                   volume_ratio=volume_ratio.iat[i])


def entry_time(signal, source, wait):
    start = signal['signal_at']
    entry = start + wait * MINUTE
    side = signal['side']
    closes = source.bars.loc[start:entry - MINUTE, 'close']
    if wait and (len(closes) != wait or not ((closes - signal['level']) * side > 0).all()):
        return None, 'failed_hold'
    entry_open = source.bars.open.get(entry, np.nan)
    if not np.isfinite(entry_open):
        return None, 'missing_entry'
    if (entry_open - signal['level']) * side <= 0:
        return None, 'opened_back_inside'
    return entry, None


def price_exit(bars, entry, deadline, side, stop, target, empty_minutes):
    last_time = deadline
    while last_time in empty_minutes:
        last_time += MINUTE
    for at, open_price, high, low, _, _ in bars.loc[entry:last_time].itertuples(name=None):
        if at in empty_minutes:
            continue
        if pd.isna(open_price):
            return None, at, 'missing_exit'
        if (open_price - stop) * side <= 0:
            return open_price, at, 'stop_gap'
        if (open_price - target) * side >= 0:
            return target, at, 'target_gap'
        if at >= deadline:
            return open_price, at, 'time'
        adverse, favorable = (low, high) if side == 1 else (high, low)
        if (adverse - stop) * side <= 0:
            return stop, at, 'stop'
        if (favorable - target) * side >= 0:
            return target, at, 'target'
    return None, last_time, 'missing_exit'


def run_variant(signals, sessions, run, name, wait):
    attempts, trades = [], []
    busy_until = None
    for signal in signals:
        anchor, code, side = signal['session'], signal['code'], signal['side']
        source = sessions[code, anchor]
        fill_code = month_for_session(anchor) if run == MATCHED else code
        market = sessions.get((fill_code, anchor))
        entry, reason = entry_time(signal, source, wait)
        row = dict(**signal, run=run, variant=name, contract=fill_code,
                   entry_at=entry, status=reason)
        attempts.append(row)
        if reason:
            continue
        if market is None:
            row['status'] = 'missing_contract'
            continue
        if busy_until is not None and entry <= busy_until:
            row['status'] = 'position_open'
            continue
        flat_at = min(market.end, source.end) - FLAT_BEFORE_CLOSE * MINUTE
        if entry >= flat_at:
            row['status'] = 'too_late'
            continue
        bars = market.bars
        structure = bars.loc[signal['bar_at'] - LEVEL_MINUTES * MINUTE:signal['bar_at']]
        raw_entry = bars.open.get(entry, np.nan)
        if (len(structure) != LEVEL_MINUTES + 1 or structure.close.isna().any()
                or not np.isfinite(raw_entry)):
            row['status'] = 'missing_contract_prices'
            continue
        stop = structure.low.min() - STOP_BUFFER if side == 1 else structure.high.max() + STOP_BUFFER
        if (raw_entry - stop) * side <= 0:
            row['status'] = 'opened_through_stop'
            continue
        fill = raw_entry + SLIPPAGE * side
        risk = (fill - stop) * side
        target = fill + TARGET_R * risk * side
        deadline = min(entry + HOLD_LIMIT * MINUTE, flat_at)
        raw_exit, exit_at, status = price_exit(
            bars, entry, deadline, side, stop, target, market.empty_minutes)
        row['status'] = status if raw_exit is None else 'closed'
        busy_until = deadline if raw_exit is None else exit_at
        if raw_exit is None:
            continue
        exit_price = raw_exit - SLIPPAGE * side
        point_value, fee = MULTIPLIERS[fill_code[:3]], FEE[fill_code[:3]]
        tax = sum(math.floor(price * point_value * TAX_RATE + 0.5)
                  for price in (fill, exit_price))
        net = (exit_price - fill) * side * point_value - 2 * fee - tax
        trades.append(dict(**row, exit_at=exit_at, exit_reason=status, entry_price=fill,
                           exit_price=exit_price, raw_entry=raw_entry, raw_exit=raw_exit,
                           stop=stop, target=target, risk_points=risk, net_ntd=net,
                           net_points=net / point_value, net_r=net / (risk * point_value),
                           fees=2 * fee, tax=tax, slippage=2 * SLIPPAGE * point_value))
    return attempts, trades


def summarize(trades):
    pnl = np.array([r['net_ntd'] for r in trades], dtype=float)
    equity = np.r_[0., pnl.cumsum()]
    wins, losses = pnl[pnl > 0], pnl[pnl < 0]
    return dict(trades=len(pnl), win_rate=len(wins) / len(pnl) if len(pnl) else None,
                net_ntd=float(pnl.sum()), net_points=sum(r['net_points'] for r in trades),
                avg_net_r=float(np.mean([r['net_r'] for r in trades])) if len(pnl) else None,
                profit_factor=float(wins.sum() / -losses.sum()) if len(losses) else None,
                max_closed_drawdown_ntd=float((np.maximum.accumulate(equity) - equity).max()),
                exits=dict(Counter(r['exit_reason'] for r in trades)))


def case_day(row):
    return row['kind'] == 'day' and row['session'].strftime('%Y-%m-%d') in CASE_DATES


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--database', type=Path, default=ROOT / 'data/tmf.db')
    parser.add_argument('--input-bars', type=Path, help='Replay an exported OHLCV snapshot')
    parser.add_argument('--calendar', type=Path, default=ROOT / 'config/market_calendar.ini')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()

    start = perf_counter()
    frame = pd.read_csv(args.input_bars) if args.input_bars else read_minutes(args.database)
    calendar = read_config(args.calendar)
    after_read = perf_counter()
    frame = normalize(frame)
    inventory = frame.groupby('code').minute_start.agg(['count', 'min', 'max'])
    unknown = {code for code in inventory.index if code[:3] not in MULTIPLIERS}
    if unknown:
        raise ValueError(f'Missing cost assumptions for {sorted(unknown)}')
    sessions, audit = prepare_sessions(frame, calendar)
    after_prepare = perf_counter()
    signals = {code: [] for code in inventory.index}
    for (code, _), session in sorted(sessions.items()):
        signals[code].extend(find_signals(code, session))
    if CONTINUOUS in signals:
        signals[MATCHED] = signals[CONTINUOUS]
    after_scan = perf_counter()
    results, attempts, trades = {}, [], []
    for run, setup in signals.items():
        results[run] = {}
        for name, wait in VARIANTS.items():
            run_attempts, run_trades = run_variant(setup, sessions, run, name, wait)
            attempts.extend(run_attempts)
            trades.extend(run_trades)
            results[run][name] = dict(
                all=summarize(run_trades),
                excluding_example_sessions=summarize([r for r in run_trades if not case_day(r)]),
                by_side={label: summarize([r for r in run_trades if r['side'] == side])
                         for side, label in [(1, 'long'), (-1, 'short')]},
                by_session={kind: summarize([r for r in run_trades if r['kind'] == kind])
                            for kind in ('day', 'night')},
                dispositions=dict(Counter(r['status'] for r in run_attempts)))
    after_simulate = perf_counter()
    args.output.mkdir(parents=True, exist_ok=True)
    audit.to_csv(args.output / 'sessions.csv', index=False, lineterminator='\n')
    pd.DataFrame(attempts).to_csv(args.output / 'signals.csv', index=False, lineterminator='\n')
    pd.DataFrame(trades).to_csv(args.output / 'trades.csv', index=False, lineterminator='\n')
    if not args.input_bars:
        frame[['code', 'minute_start', *PRICE_COLUMNS]].to_csv(
            args.output / 'input_bars.csv.gz', index=False, lineterminator='\n')
    (args.output / 'calendar_snapshot.ini').write_bytes(args.calendar.read_bytes())
    done = perf_counter()
    payload = dict(
        inventory=inventory.to_dict('index'), sessions_rows_used=int(audit.used.sum()),
        assumptions=dict(lookback_minutes=LEG_MINUTES, level_minutes=LEVEL_MINUTES,
                         volume_baseline_minutes=VOLUME_MINUTES,
                         min_opposite_move=MIN_REVERSAL_MOVE, min_breakout_speed=MIN_BREAKOUT_SPEED,
                         min_volume_ratio=MIN_VOLUME_RATIO, confirmation_minutes=VARIANTS,
                         stop_buffer_points=STOP_BUFFER, target_r=TARGET_R,
                         max_hold_minutes=HOLD_LIMIT, flatten_before_close_minutes=FLAT_BEFORE_CLOSE,
                         slippage_per_side_points=SLIPPAGE, fee_per_side_ntd=FEE,
                         multiplier_ntd=MULTIPLIERS, tax_rate=TAX_RATE),
        results=results, timing_seconds=dict(
            read=after_read - start, prepare=after_prepare - after_read, scan=after_scan - after_prepare,
            simulate=after_simulate - after_scan, export=done - after_simulate, total=done - start))
    write_json(args.output / 'summary.json', payload)
    print(f'{len(frame):,} bars, {len(trades):,} simulated trades across all variants, '
          f'{done - start:.2f} s')


if __name__ == '__main__':
    main()
