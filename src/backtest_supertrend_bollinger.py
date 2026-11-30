"""Offline, causal TMF research; no broker imports and no database writes.

Example (activate conda tss first)::
    python src/backtest_supertrend_bollinger.py --db data/tmf.db \
        --start 2026-11-01 --end 2026-11-20 --output reports/supertrend_bollinger

Dates identify window opening dates, including the final date's night window.
An exported snapshot can be replayed with --bars-csv OUTPUT/input_bars.csv.
"""
from __future__ import annotations

import argparse
from contextlib import closing
from dataclasses import asdict, dataclass, replace
from datetime import time
import hashlib
import html
import json
import math
from pathlib import Path
import platform
import sqlite3
import sys

import numpy as np
import pandas as pd

from session_bars import minute_bars_to_interval, session_fields
from supertrend import calculate_supertrend, wilder_rma

ROOT = Path(__file__).resolve().parent.parent
MINUTE = pd.Timedelta(minutes=1)
TRADE_COLUMNS = [
    'run', 'candidate', 'window_id', 'opening_date', 'window_type', 'block',
    'contract', 'side', 'signal_at', 'entry_at', 'exit_minute', 'exit_precision',
    'exit_reason', 'signal_price', 'hour_available_at', 'atr20', 'raw_entry',
    'entry_price', 'raw_exit', 'exit_price', 'stop', 'target', 'risk_points',
    'gross_points', 'gross_ntd', 'commission_ntd', 'tax_ntd', 'slippage_ntd',
    'net_ntd', 'net_points', 'net_r',
]


@dataclass(frozen=True)
class Settings:
    start: str = '2026-11-01'
    end: str = '2026-11-20'
    warmup_start: str = '2026-10-01'
    development_end: str = '2026-11-06'
    validation_end: str = '2026-11-13'
    rollover: str = '2026-11-18 08:45:00'
    signal_code: str = 'TMFR1'
    old_contract: str = 'TMFK6'
    new_contract: str = 'TMFL6'
    st_length: int = 10
    st_multiplier: float = 3.0
    bb_length: int = 20
    bb_deviations: float = 2.0
    risk_atr_length: int = 20
    stop_atr: float = 0.5
    target_r: float = 2.0
    commission: float = 20.0
    slippage: float = 2.0
    point_value: float = 10.0
    tax_rate: float = 0.00002

    @property
    def until(self):
        return pd.Timestamp(self.end) + pd.Timedelta(days=1, hours=5)

    def validate(self):
        if not (pd.Timestamp(self.warmup_start) < pd.Timestamp(self.start)
                <= pd.Timestamp(self.development_end)
                < pd.Timestamp(self.validation_end) < pd.Timestamp(self.end)):
            raise ValueError('Require warmup < start <= development-end < validation-end < end')


@dataclass(frozen=True)
class Window:
    id: str
    opening_date: str
    kind: str
    start: pd.Timestamp
    flat_at: pd.Timestamp


class DataIntegrityError(ValueError):
    """Scoring is prohibited when the required price path is unknown."""


def windows_for(calendar, settings):
    windows = []
    for session in calendar['sessions']:
        start, end = pd.Timestamp(session['start']), pd.Timestamp(session['end'])
        date = start.strftime('%Y-%m-%d')
        if not settings.start <= date <= settings.end:
            continue
        if start.time() == time(8, 45):
            kind, begin, flat = 'day', start, start.normalize() + pd.Timedelta(hours=13, minutes=40)
        elif start.time() == time(15):
            kind = 'night'
            begin = start.normalize() + pd.Timedelta(hours=21)
            flat = start.normalize() + pd.Timedelta(days=1, hours=4, minutes=55)
        else:
            continue
        if flat >= end:
            raise DataIntegrityError(f'Calendar session too short for window {date} {kind}')
        windows.append(Window(f'{date} {kind}', date, kind, begin, flat))
    return sorted(windows, key=lambda w: w.start)


def read_snapshot(db_path, settings):
    """Use SQLite's read transaction, including committed WAL data (not immutable=1)."""
    path = Path(db_path).resolve()
    if not path.is_file():
        raise FileNotFoundError(path)
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as conn:
        conn.execute('PRAGMA query_only=ON')
        conn.execute('BEGIN')
        has_sources = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='monitor_bar_sources'"
        ).fetchone()
        source = 's.source' if has_sources else "'unknown'"
        join = ('LEFT JOIN monitor_bar_sources s ON b.code=s.code '
                'AND b.minute_start=s.minute_start') if has_sources else ''
        frame = pd.read_sql_query(
            f'SELECT b.code,b.minute_start,b.open,b.high,b.low,b.close,b.volume,{source} AS source '
            f'FROM minute_bars b {join} WHERE b.code IN (?,?,?) '
            'AND b.minute_start>=? AND b.minute_start<? ORDER BY b.code,b.minute_start',
            conn, params=(settings.signal_code, settings.old_contract, settings.new_contract,
                          settings.warmup_start, str(settings.until)),
        )
        conn.rollback()
    return normalize_bars(frame)


def normalize_bars(frame):
    frame = frame.copy()
    required = {'code', 'minute_start', 'open', 'high', 'low', 'close', 'volume'}
    if not required.issubset(frame.columns):
        raise DataIntegrityError(f'Missing input columns: {sorted(required-set(frame.columns))}')
    frame['minute_start'] = pd.to_datetime(frame.minute_start)
    if frame.minute_start.dt.tz is not None:
        raise DataIntegrityError('Input timestamps must be naive Asia/Taipei minute-open labels')
    if frame.duplicated(['code', 'minute_start']).any():
        raise DataIntegrityError('Duplicate code/minute prices are not permitted')
    prices = frame[['open', 'high', 'low', 'close', 'volume']].astype(float)
    bad = (~np.isfinite(prices).all(axis=1) | prices[['open', 'high', 'low', 'close']].le(0).any(axis=1)
           | prices.volume.lt(0) | prices.high.lt(prices[['open', 'low', 'close']].max(axis=1))
           | prices.low.gt(prices[['open', 'high', 'close']].min(axis=1))
           | frame.minute_start.ne(frame.minute_start.dt.floor('min')))
    if bad.any():
        rows = frame.loc[bad, ['code', 'minute_start']].head(10).astype(str).values.tolist()
        raise DataIntegrityError(f'Invalid OHLCV/minute labels: {rows}')
    frame[prices.columns] = prices
    if 'source' not in frame:
        frame['source'] = 'unknown'
    frame['source'] = frame.source.fillna('unknown')
    return frame.sort_values(['code', 'minute_start']).reset_index(drop=True)


def contract_at(stamp, settings):
    return settings.old_contract if stamp < pd.Timestamp(settings.rollover) else settings.new_contract


def block_for(date, settings):
    if date <= settings.development_end:
        return 'development'
    return 'validation' if date <= settings.validation_end else 'test'


def expected_minutes(calendar, start, until):
    result = pd.DatetimeIndex([])
    for session in calendar['sessions']:
        a, b = max(pd.Timestamp(session['start']), start), min(pd.Timestamp(session['end']), until)
        if a < b:
            result = result.union(pd.date_range(a, b, freq='min', inclusive='left'))
    return result


def audit_data(frame, calendar, windows, settings):
    start, until = pd.Timestamp(settings.start), settings.until
    if (pd.Timestamp(calendar['coverage_start']) > start
            or pd.Timestamp(calendar['coverage_end']) < until):
        raise DataIntegrityError('Calendar does not cover the entire requested analysis interval')
    target = frame[frame.minute_start.ge(start) & frame.minute_start.lt(until)]
    signal = pd.DatetimeIndex(target.loc[target.code.eq(settings.signal_code), 'minute_start'])
    expected = expected_minutes(calendar, start, until)
    missing_signal, extra_signal = expected.difference(signal), signal.difference(expected)
    keys = set(zip(frame.code, frame.minute_start))
    missing_execution, execution_counts = [], {}
    for window in windows:
        for stamp in pd.date_range(window.start, window.flat_at, freq='min'):
            code = contract_at(stamp, settings)
            execution_counts[code] = execution_counts.get(code, 0) + 1
            if (code, stamp) not in keys:
                missing_execution.append({'code': code, 'minute': str(stamp), 'window': window.id})
    coverage = []
    for code, rows in frame.groupby('code', sort=True):
        coverage.append(dict(code=code, rows=len(rows), first=str(rows.minute_start.min()),
                             last=str(rows.minute_start.max())))
    return dict(
        valid=bool(windows) and not len(missing_signal) and not len(extra_signal) and not missing_execution,
        timezone='Asia/Taipei', expected_signal_minutes=len(expected), observed_signal_minutes=len(signal),
        missing_signal_minutes=[str(x) for x in missing_signal],
        unexpected_signal_minutes=[str(x) for x in extra_signal],
        required_execution_minutes=execution_counts, missing_execution_minutes=missing_execution,
        coverage=coverage, window_count=len(windows),
        provenance=target.groupby(['code', 'source']).size().rename('rows').reset_index().to_dict('records'),
        notes=[
            'Warm-up before the local calendar coverage uses observed session bars; it is not calendar-certified.',
            'Final broker history is a reconstructed price path, not evidence of live feed availability or fills.',
            'Missing data in an unused contract does not invalidate another contract used for execution.',
            'No price interpolation, continuous-contract fills, broker login, or database mutations.',
        ],
    )


def intervals_with_gaps(minutes, interval, calendar, cutoff):
    """Insert empty calendar buckets so neither ATR nor bands can bridge unknown bars."""
    bars = minute_bars_to_interval(minutes, interval).set_index('timestamp')
    expected = {}
    lower = minutes.minute_start.min()
    for session in calendar['sessions']:
        a, b = pd.Timestamp(session['start']), min(pd.Timestamp(session['end']), cutoff)
        for stamp in pd.date_range(a, b, freq=f'{interval}min', inclusive='left') if a < b else []:
            if stamp < lower or stamp + pd.Timedelta(minutes=interval) > cutoff:
                continue
            kind, date = session_fields(stamp)
            expected[stamp] = f'{date:%Y-%m-%d} {kind}'
    bars = bars.reindex(bars.index.union(pd.DatetimeIndex(expected))).sort_index()
    bars['minutes'] = bars.minutes.fillna(0).astype(int)
    bars['session_id'] = bars.session_id.fillna(pd.Series(expected, dtype=object))
    bars['timestamp'] = bars.index
    bars = bars.reset_index(drop=True)
    return bars[bars.timestamp + pd.Timedelta(minutes=interval) <= cutoff].copy()


def complete_groups(bars, interval):
    complete = bars.minutes.eq(interval)
    gap = (bars.session_id.eq(bars.session_id.shift())
           & bars.timestamp.diff().ne(pd.Timedelta(minutes=interval)))
    return complete, ((~complete) | gap).cumsum()


def build_features(frame, calendar, settings):
    signal = frame[frame.code.eq(settings.signal_code)].copy()
    if signal.empty:
        raise DataIntegrityError('Signal-code history is empty')
    cutoff = min(settings.until, signal.minute_start.max() + MINUTE)
    hourly = intervals_with_gaps(signal, 60, calendar, cutoff)
    hourly['available_at'] = hourly.timestamp + pd.Timedelta(hours=1)
    for col in ['direction', 'supertrend', 'atr20']:
        hourly[col] = np.nan
    complete, groups = complete_groups(hourly, 60)
    for _, part in hourly.loc[complete].groupby(groups[complete], sort=False):
        calculated = calculate_supertrend(part, settings.st_length, settings.st_multiplier)
        hourly.loc[part.index, 'direction'] = calculated.supertrend_direction.to_numpy(dtype=float)
        hourly.loc[part.index, 'supertrend'] = calculated.supertrend.to_numpy()
        hourly.loc[part.index, 'atr20'] = wilder_rma(calculated.true_range, settings.risk_atr_length).to_numpy()

    five = intervals_with_gaps(signal, 5, calendar, cutoff)
    five['available_at'] = five.timestamp + pd.Timedelta(minutes=5)
    five['middle'], five['std'] = np.nan, np.nan
    complete, groups = complete_groups(five, 5)
    for _, part in five.loc[complete].groupby(groups[complete], sort=False):
        rolling = part.close.rolling(settings.bb_length, min_periods=settings.bb_length)
        five.loc[part.index, 'middle'] = rolling.mean().to_numpy()
        five.loc[part.index, 'std'] = rolling.std(ddof=0).to_numpy()
    five['upper'] = five.middle + settings.bb_deviations * five['std']
    five['lower'] = five.middle - settings.bb_deviations * five['std']
    five = pd.merge_asof(five, hourly[['available_at', 'direction', 'supertrend', 'atr20']]
                         .rename(columns={'available_at': 'hour_available_at'}),
                         left_on='available_at', right_on='hour_available_at', direction='backward')
    return five, hourly


def entry_signals(five, windows, candidate):
    five = five.copy()
    five['window_id'] = None
    for window in windows:
        eligible = five.timestamp.ge(window.start) & five.available_at.lt(window.flat_at)
        five.loc[eligible, 'window_id'] = window.id
    previous = five.shift(1)
    adjacent = (five.timestamp.sub(previous.timestamp).eq(pd.Timedelta(minutes=5))
                & five.window_id.notna() & five.window_id.eq(previous.window_id)
                & five.minutes.eq(5) & previous.minutes.eq(5)
                & five.atr20.gt(0) & five['std'].gt(0))
    if candidate == 'breakout':
        long = previous.close.le(previous.upper) & five.close.gt(five.upper)
        short = previous.close.ge(previous.lower) & five.close.lt(five.lower)
    elif candidate == 'pullback':
        long = previous.close.le(previous.lower) & five.close.gt(five.lower)
        short = previous.close.ge(previous.upper) & five.close.lt(five.upper)
    else:
        raise ValueError(f'Unknown candidate: {candidate}')
    five['side'] = np.where(long & five.direction.eq(1), 1,
                            np.where(short & five.direction.eq(-1), -1, 0))
    selected = five.loc[adjacent & five.side.ne(0)]
    return {row.available_at: row._asdict() for row in selected.itertuples(index=False)}


def tax_for(price, settings):
    # Decimal-style ceiling with a tiny float tolerance at exact integer boundaries.
    return math.ceil(price * settings.point_value * settings.tax_rate - 1e-10)


def initial_levels(entry, side, atr, settings):
    raw = entry - side * settings.stop_atr * atr
    stop = math.floor(raw) if side == 1 else math.ceil(raw)
    risk = abs(entry - stop)
    if risk <= 0:
        raise DataIntegrityError('Non-positive stop risk')
    raw_target = entry + side * settings.target_r * risk
    target = math.ceil(raw_target) if side == 1 else math.floor(raw_target)
    return stop, target, risk


def protective_fill(position, bar, *, at_open=False):
    """Return un-slipped reference fill. Favorable gaps receive no target bonus."""
    side, stop, target = position['side'], position['stop'], position['target']
    if (bar.open <= stop if side == 1 else bar.open >= stop):
        return bar.open, 'stop_gap'
    if (bar.open >= target if side == 1 else bar.open <= target):
        return target, 'target_gap'
    if at_open:
        return None
    if (bar.low <= stop if side == 1 else bar.high >= stop):
        return stop, 'stop'
    if (bar.high >= target if side == 1 else bar.low <= target):
        return target, 'target'
    return None


def run_backtest(frame, five, hourly, windows, settings, candidate, label):
    signals = entry_signals(five, windows, candidate)
    bars = {(row.code, row.minute_start): row for row in frame.itertuples(index=False)}
    times = pd.DatetimeIndex([stamp for w in windows for stamp in pd.date_range(w.start, w.flat_at, freq='min')])
    context = pd.merge_asof(pd.DataFrame({'at': times}), hourly[['available_at', 'direction']],
                             left_on='at', right_on='available_at', direction='backward').set_index('at')
    directions = context.direction.to_dict()
    cash, position, last_exit = 0.0, None, pd.Timestamp.min
    trades, equity = [], []

    def close_position(stamp, raw_exit, reason, precision):
        nonlocal cash, position, last_exit
        p = position
        exit_price = raw_exit - p['side'] * settings.slippage
        exit_tax = tax_for(exit_price, settings)
        gross_points = p['side'] * (exit_price - p['entry_price'])
        gross = gross_points * settings.point_value
        cash += gross - settings.commission - exit_tax
        net = gross - 2 * settings.commission - p['entry_tax'] - exit_tax
        trades.append(dict(
            run=label, candidate=candidate, window_id=p['window'].id,
            opening_date=p['window'].opening_date, window_type=p['window'].kind,
            block=block_for(p['window'].opening_date, settings), contract=p['contract'],
            side='long' if p['side'] == 1 else 'short', signal_at=str(p['signal']['available_at']),
            entry_at=str(p['entry_at']), exit_minute=str(stamp), exit_precision=precision,
            exit_reason=reason, signal_price=p['signal']['close'],
            hour_available_at=str(p['signal']['hour_available_at']), atr20=p['signal']['atr20'],
            raw_entry=p['raw_entry'], entry_price=p['entry_price'], raw_exit=float(raw_exit),
            exit_price=exit_price, stop=p['stop'], target=p['target'], risk_points=p['risk'],
            gross_points=gross_points, gross_ntd=gross, commission_ntd=2 * settings.commission,
            tax_ntd=p['entry_tax'] + exit_tax, slippage_ntd=2 * settings.slippage * settings.point_value,
            net_ntd=net, net_points=net / settings.point_value,
            net_r=net / (p['risk'] * settings.point_value),
        ))
        position, last_exit = None, stamp

    for window in windows:
        window_start_balance = cash
        for stamp in pd.date_range(window.start, window.flat_at, freq='min'):
            code = contract_at(stamp, settings)
            if (code, stamp) not in bars:
                raise DataIntegrityError(f'Missing execution minute: {code} {stamp}')
            bar = bars[code, stamp]
            direction = directions.get(stamp, np.nan)
            if position is not None:
                if position['contract'] != code:
                    raise DataIntegrityError('Open position crosses a contract rollover')
                hit = protective_fill(position, bar, at_open=True)
                if hit:
                    close_position(stamp, *hit, 'minute_open')
                elif stamp == window.flat_at:
                    close_position(stamp, bar.open, 'window_end', 'minute_open')
                elif pd.notna(direction) and direction != position['side']:
                    close_position(stamp, bar.open, 'supertrend_reversal', 'minute_open')
            signal = signals.get(stamp)
            if (position is None and signal is not None and stamp < window.flat_at
                    and stamp > last_exit and signal['window_id'] == window.id):
                side = int(signal['side'])
                entry = bar.open + side * settings.slippage
                stop, target, risk = initial_levels(entry, side, signal['atr20'], settings)
                entry_tax = tax_for(entry, settings)
                cash -= settings.commission + entry_tax
                position = dict(side=side, contract=code, entry_price=entry, raw_entry=bar.open,
                                stop=stop, target=target, risk=risk, entry_tax=entry_tax,
                                signal=signal, window=window, entry_at=stamp)
            if position is not None:
                hit = protective_fill(position, bar)
                if hit:
                    precision = 'minute_open' if hit[1].endswith('_gap') else 'within_minute'
                    close_position(stamp, *hit, precision)
            marked = cash
            if position is not None:
                liquidation = bar.close - position['side'] * settings.slippage
                marked += (position['side'] * (liquidation - position['entry_price']) * settings.point_value
                           - settings.commission - tax_for(liquidation, settings))
            equity.append(dict(run=label, minute_start=stamp, opening_date=window.opening_date,
                               window_type=window.kind, block=block_for(window.opening_date, settings),
                               equity_ntd=marked, realized_cash_ntd=cash,
                               window_start_balance=window_start_balance))
        if position is not None:
            raise DataIntegrityError(f'Unclosed position at {window.id}')
    trades = pd.DataFrame(trades, columns=TRADE_COLUMNS)
    equity = pd.DataFrame(equity)
    if not trades.empty and not math.isclose(cash, float(trades.net_ntd.sum()), abs_tol=1e-7):
        raise AssertionError('Trade ledger does not reconcile with cash')
    return trades, equity


def metrics(trades, equity=None):
    net = trades.net_ntd.astype(float)
    wins, losses = net[net.gt(0)].sum(), -net[net.lt(0)].sum()
    longest, streak = 0, 0
    for value in net:
        streak = streak + 1 if value < 0 else 0
        longest = max(longest, streak)
    drawdown = None
    if equity is not None and not equity.empty:
        values = np.r_[0.0, equity.equity_ntd.to_numpy() - equity.iloc[0].window_start_balance]
        drawdown = float((np.maximum.accumulate(values) - values).max())
    return dict(trades=len(trades), net_ntd=float(net.sum()), net_points=float(net.sum() / 10),
                gross_ntd=float(trades.gross_ntd.sum()), commission_ntd=float(trades.commission_ntd.sum()),
                tax_ntd=float(trades.tax_ntd.sum()), slippage_ntd=float(trades.slippage_ntd.sum()),
                profit_factor=float(wins / losses) if losses else None,
                no_losing_trades=bool(len(trades) and not losses),
                win_rate=float(net.gt(0).mean()) if len(net) else None,
                expectancy_r=float(trades.net_r.mean()) if len(trades) else None,
                maximum_drawdown_ntd=drawdown, longest_losing_streak=longest)


def summarize(trades, equity):
    result = {'all': metrics(trades, equity), 'blocks': {}, 'breakdowns': {}}
    for block in ['development', 'validation', 'test']:
        result['blocks'][block] = metrics(trades[trades.block.eq(block)], equity[equity.block.eq(block)])
    for column in ['opening_date', 'window_type', 'side']:
        result['breakdowns'][column] = {str(key): metrics(part) for key, part in trades.groupby(column, sort=True)}
    if len(trades):
        best_trade = trades.net_ntd.idxmax()
        best_day = trades.groupby('opening_date').net_ntd.sum().idxmax()
        result['concentration'] = dict(
            best_trade_net_ntd=float(trades.loc[best_trade, 'net_ntd']),
            best_day=best_day, best_day_net_ntd=float(trades[trades.opening_date.eq(best_day)].net_ntd.sum()),
            net_without_best_trade_ntd=float(trades.drop(index=best_trade).net_ntd.sum()),
            net_without_best_day_ntd=float(trades[trades.opening_date.ne(best_day)].net_ntd.sum()))
    return result


def select_candidate(summaries):
    eligible = []
    for candidate in ['breakout', 'pullback']:
        m = summaries[candidate]['blocks']['development']
        if m['trades'] >= 10 and m['net_ntd'] > 0:
            score = m['net_ntd'] / max(m['maximum_drawdown_ntd'], 1e-12)
            eligible.append((score, -m['trades'], candidate == 'breakout', candidate))
    return max(eligible)[-1] if eligible else None


def verdict(selected, summaries):
    if selected is None:
        return 'No qualifying candidate: neither met the predeclared development selection requirements.'
    baseline = summaries[selected]['blocks']
    count = baseline['validation']['trades'] + baseline['test']['trades']
    if count < 10:
        return f'Insufficient evidence: {selected} has only {count} later-block trades.'
    stress = summaries[f'{selected}_stress']['blocks']
    if (baseline['validation']['net_ntd'] > 0 and baseline['test']['net_ntd'] > 0
            and stress['validation']['net_ntd'] + stress['test']['net_ntd'] > 0):
        return f'Provisionally promising: {selected} passed the predeclared chronological validation checks.'
    return f'Not validated: {selected} failed the predeclared later-block profitability checks.'


def sensitivity_settings(settings):
    for name, changes in [
        ('bb_length_16', {'bb_length': 16}), ('bb_length_24', {'bb_length': 24}),
        ('bb_deviations_1.8', {'bb_deviations': 1.8}), ('bb_deviations_2.2', {'bb_deviations': 2.2}),
        ('st_multiplier_2.5', {'st_multiplier': 2.5}), ('st_multiplier_3.5', {'st_multiplier': 3.5}),
    ]:
        yield name, replace(settings, **changes)


def table(rows, columns=None):
    frame = pd.DataFrame(rows)
    if frame.empty:
        return '<p>No completed trades.</p>'
    if columns:
        frame = frame.reindex(columns=columns)
    return frame.to_html(index=False, border=0, escape=True, float_format=lambda x: f'{x:,.2f}', na_rep='—')


def write_report(output, result, all_trades, all_equity, features, frame, windows):
    import plotly.graph_objects as go
    from plotly.subplots import make_subplots

    selected = result['selected_candidate']
    comparison = []
    for name in ['breakout', 'pullback', 'breakout_stress', 'pullback_stress']:
        for block in ['development', 'validation', 'test', 'all']:
            m = result['runs'][name]['all'] if block == 'all' else result['runs'][name]['blocks'][block]
            comparison.append(dict(run=name, block=block, **m))
    fig = make_subplots(rows=2, cols=1, shared_xaxes=True, subplot_titles=(
        'Liquidation equity after estimated costs (NT$)', 'Minute-marked drawdown (NT$)'))
    colors = {'breakout': '#2878b5', 'pullback': '#da7845'}
    for name in ['breakout', 'pullback']:
        eq = all_equity[name]
        values = eq.equity_ntd.to_numpy()
        peaks = np.maximum.accumulate(np.r_[0, values])[1:]
        fig.add_trace(go.Scatter(x=eq.minute_start, y=values, name=name,
                                line=dict(color=colors[name])), row=1, col=1)
        fig.add_trace(go.Scatter(x=eq.minute_start, y=values-peaks, name=name,
                                showlegend=False, line=dict(color=colors[name])), row=2, col=1)
    fig.update_layout(height=650, template='plotly_white', hovermode='x unified',
                      margin=dict(l=65, r=25, t=60, b=40))
    charts = fig.to_html(full_html=False, include_plotlyjs=True)

    representatives = []
    for name in ['breakout', 'pullback']:
        trades = all_trades[name]
        if trades.empty:
            continue
        for label, idx in [('first trade', trades.index[0]), ('largest net gain', trades.net_ntd.idxmax()),
                           ('largest net loss', trades.net_ntd.idxmin())]:
            row = trades.loc[idx].to_dict()
            representatives.append(dict(example=label, **row))
    example_charts = []
    # Explain one largest losing trade per candidate with separate signal and executable price axes.
    for name in ['breakout', 'pullback']:
        trades = all_trades[name]
        if trades.empty:
            continue
        trade = trades.loc[trades.net_ntd.idxmin()]
        a = pd.Timestamp(trade.entry_at) - pd.Timedelta(minutes=60)
        b = pd.Timestamp(trade.exit_minute) + pd.Timedelta(minutes=20)
        five, _ = features[name]
        signal = five[five.timestamp.between(a, b)]
        actual = frame[frame.code.eq(trade.contract) & frame.minute_start.between(a, b)]
        example = make_subplots(rows=2, cols=1, shared_xaxes=True, subplot_titles=(
            f'{name}: TMFR1 signals (five-minute close/availability labels)',
            f'{trade.contract}: actual contract prices; largest losing trade'))
        for col in ['close', 'middle', 'upper', 'lower', 'supertrend']:
            example.add_trace(go.Scatter(x=signal.available_at, y=signal[col], name=f'signal {col}',
                                         line_shape='hv' if col == 'supertrend' else 'linear',
                                         connectgaps=False), row=1, col=1)
        example.add_trace(go.Scatter(x=actual.minute_start + MINUTE, y=actual.close,
                                    name='actual contract close'), row=2, col=1)
        for level in ['entry_price', 'stop', 'target']:
            example.add_hline(y=float(trade[level]), annotation_text=level, row=2, col=1)
        for value in [trade.entry_at, trade.exit_minute]:
            example.add_vline(x=pd.Timestamp(value), line_dash='dot')
        example.update_layout(height=600, template='plotly_white', margin=dict(l=65, r=25, t=60, b=40))
        example_charts.append(example.to_html(full_html=False, include_plotlyjs=False))

    breakdowns, concentration = '', ''
    if selected:
        for field, entries in result['runs'][selected]['breakdowns'].items():
            breakdowns += f'<h3>{html.escape(field)}</h3>' + table([dict(group=k, **v) for k, v in entries.items()],
                ['group', 'trades', 'net_ntd', 'net_points', 'profit_factor', 'expectancy_r', 'longest_losing_streak'])
        concentration = table([result['runs'][selected].get('concentration', {})])
    sensitivity = [dict(run=name, net_ntd=value['all']['net_ntd'],
                        validation_net=value['blocks']['validation']['net_ntd'],
                        test_net=value['blocks']['test']['net_ntd'],
                        trades=value['all']['trades'])
                   for name, value in result['runs'].items() if name.startswith('sensitivity_')]
    settings = result['settings']
    columns = ['run', 'block', 'trades', 'net_ntd', 'net_points', 'profit_factor', 'expectancy_r',
               'maximum_drawdown_ntd', 'longest_losing_streak']
    document = f'''<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>TMF Supertrend / Bollinger research</title><style>
body{{font:16px/1.6 system-ui,sans-serif;color:#203044;background:#f7f9fc;margin:0}}
main{{max-width:1250px;margin:auto;padding:30px}}h1,h2,h3{{line-height:1.25}}
section{{background:white;padding:24px;margin:22px 0;border-radius:12px;overflow:auto}}
table{{border-collapse:collapse;font-size:13px;width:100%;white-space:nowrap}}
th,td{{padding:8px 10px;text-align:right;border-bottom:1px solid #dbe3ed}}
th{{background:#eef3fa}}.outcome{{font-size:21px;font-weight:650;color:#124c72}}
code{{background:#eef3fa;padding:2px 5px}}a{{color:#236bb1}}li{{margin:8px 0}}
</style><main><h1>1-hour Supertrend / 5-minute Bollinger Bands</h1>
<p>{html.escape(settings['start'])}–{html.escape(settings['end'])} window opening dates · Asia/Taipei · one TMF contract</p>
<section><p class="outcome">{html.escape(result['verdict'])}</p>
<p>Selected using development data only: <strong>{html.escape(selected or 'none')}</strong>.
Historical simulated profitability is not evidence of future profitability. Generalization remains unproven.
These are chronological validation blocks; the dates were already discussed and are not a pristine independent sample.</p></section>
<section><h2>Exact, simple rules</h2><ol>
<li>Use the last complete hourly Supertrend (Wilder ATR 10 × 3). Long only in +1; short only in −1.
Day hours begin 08:45; night hours begin 15:00. Never use a forming hour.</li>
<li>Five-minute bands: SMA(20) ± 2 population standard deviations, including 15:00–21:00 history.
Breakout: close crosses above upper band for longs, below lower for shorts.
Pullback: previous close at/below its lower band and current close above its lower band for longs;
mirror at the upper band for shorts. Crosses compare each close with its own contemporaneous band.</li>
<li>Entry windows: 08:45 ≤ fill time &lt; 13:40 and 21:00 ≤ fill time &lt; 04:55 next morning.
Both adjacent signal candles must begin inside the same window. Earliest fill: 08:55 or 21:10.
Fill at the next minute-open after the five-minute candle completes (08:50–08:54 becomes available 08:55).
One position, no pyramiding, fresh crosses only after exits; no same-minute re-entry.</li>
<li>Stop: 0.5 × confirmed hourly TMFR1 ATR(20), frozen at signal time, offset from actual entry fill
and rounded outward to one point. Target: 2 × this rounded risk. Exit on stop, target,
confirmed hourly Supertrend reversal, or mandatory 13:40 / 04:55 flattening.</li>
<li>All fills use TMFK6 before November 18 08:45 and TMFL6 thereafter. No continuous-price P&amp;L.
Stop/target touches use actual contract minute ranges. Existing opening stop/target gaps are handled first,
then scheduled/reversal exits at the open, then intraminute protections. Both levels within a minute: stop first.
Adverse stop gaps fill at open; favorable target gaps receive no price improvement. No breakeven/profit lock.</li>
<li>Commission NT$20/side; tax ceil(fill price × 10 × 0.00002) per side; adverse slippage 2 points/side.
Stress: 5 points/side. Gross P&amp;L already includes slippage; it is not deducted again.</li></ol>
<p>Sources: <a href="https://www.taifex.com.tw/cht/2/tMF?menuid1=12">TAIFEX TMF contract</a>,
<a href="https://www.taifex.com.tw/cht/4/feeSchedules">TAIFEX taxes</a>,
<a href="https://www.bollingerbands.com/bollinger-band-rules">John Bollinger’s rules</a>.</p></section>
<section><h2>Performance after estimated costs</h2>
<p>Development: Nov 2–6; validation: Nov 9–13; test: Nov 16–20, including each final night.
Selection requires ≥10 development trades and positive net; rank net / minute-marked drawdown,
then fewer trades, then breakout. Later results never change the selection.</p>
{table(comparison, columns)}
<p>Net points = net NT$ / 10. Profit factor uses net winning/losing trades. A blank profit factor means
no denominator (see JSON no_losing_trades). Drawdown uses each minute’s closing liquidation value,
including estimated exit costs; it is not a tick-level worst-case drawdown.</p>{charts}</section>
<section><h2>Selected candidate breakdowns</h2>{breakdowns or '<p>No candidate qualified; no later winner was substituted.</p>'}
<h3>Profit concentration</h3>{concentration or '<p>Not applicable without a selected candidate.</p>'}</section>
<section><h2>Predeclared sensitivity checks</h2>
<p>Change only one parameter at a time. These runs do not replace the selected settings.</p>
{table(sensitivity) if sensitivity else '<p>Skipped because neither baseline candidate qualified.</p>'}</section>
<section><h2>Representative trades</h2><p>First trade, largest gain and largest loss per candidate,
chosen by these fixed labels for explanation. Touch exits identify a minute interval, not an exact tick time.</p>
{table(representatives, ['example', 'candidate', 'contract', 'side', 'entry_at', 'entry_price', 'exit_minute',
                         'exit_precision', 'exit_price', 'exit_reason', 'net_ntd', 'net_r'])}
{''.join(example_charts)}</section>
<section><h2>Data audit and practical limits</h2>
{table(result['audit']['coverage'])}
<p>Expected / observed signal minutes: {result['audit']['expected_signal_minutes']} /
{result['audit']['observed_signal_minutes']}. Required execution minutes:
{html.escape(str(result['audit']['required_execution_minutes']))}. Missing required execution minutes:
{len(result['audit']['missing_execution_minutes'])}.</p><ul>
<li>Only complete closed candles contribute indicators. Unknown calendar buckets invalidate indicator history;
normal market closures preserve it. Missing required execution data prohibits scoring.</li>
<li>December’s unused November 17 03:24 gap and November’s incomplete expiry close do not create fills;
the fixed rollover uses available required prices. See audit.json for all input-contract gaps.</li>
<li>Final broker historical candles may include corrections unavailable live. Feed health, bid/ask spread,
queue position, order rejection and tick ordering are not reconstructed. Cost estimates cannot guarantee execution.</li>
<li>November is a short, already examined period. Additional independent data and paper trading are needed
before any claim of generalization. No annualized return or return-on-capital is invented.</li>
</ul><p>Artifacts: <a href="trades.csv">trade ledger</a> · <a href="equity.csv">baseline equity</a> ·
<a href="metrics.json">metrics</a> · <a href="settings.json">settings and hashes</a> ·
<a href="audit.json">audit</a> · <a href="input_bars.csv">replayable input snapshot</a> ·
<a href="calendar.json">calendar snapshot</a>.</p></section></main></html>'''
    (output / 'report.html').write_text(document, encoding='utf-8')


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + '\n', encoding='utf-8')


def analyze(frame, calendar, settings, output, input_description='in-memory'):
    settings.validate()
    frame = normalize_bars(frame)
    frame = frame[frame.minute_start.ge(pd.Timestamp(settings.warmup_start)) & frame.minute_start.lt(settings.until)]
    windows = windows_for(calendar, settings)
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    audit = audit_data(frame, calendar, windows, settings)
    # Audit unused contracts as well, without incorrectly rejecting the active contract's price path.
    active_expected = expected_minutes(calendar, pd.Timestamp(settings.start), settings.until)
    unused_gaps = {}
    for code, part in frame.groupby('code'):
        observed = pd.DatetimeIndex(part.minute_start)
        bounded = active_expected[(active_expected >= observed.min()) & (active_expected <= observed.max())]
        unused_gaps[code] = [str(t) for t in bounded.difference(observed)]
    audit['input_contract_interior_gaps'] = unused_gaps
    write_json(output / 'audit.json', audit)
    if not audit['valid']:
        raise DataIntegrityError(f'Input integrity failed; see {output / "audit.json"}. No performance was scored.')
    snapshot_text = frame.to_csv(index=False, float_format='%.17g', lineterminator='\n')
    (output / 'input_bars.csv').write_text(snapshot_text, encoding='utf-8', newline='')
    write_json(output / 'calendar.json', calendar)
    manifest = dict(settings=asdict(settings), input=input_description,
                    input_sha256=hashlib.sha256(snapshot_text.encode()).hexdigest(),
                    calendar_sha256=hashlib.sha256(json.dumps(calendar, sort_keys=True).encode()).hexdigest(),
                    implementation_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                    python=platform.python_version(), pandas=pd.__version__, numpy=np.__version__,
                    command_example='python src/backtest_supertrend_bollinger.py --bars-csv INPUT/input_bars.csv '
                    '--calendar INPUT/calendar.json --output NEW_OUTPUT (also retain settings.json date arguments)')
    write_json(output / 'settings.json', manifest)
    features, summaries, all_trades, all_equity = {}, {}, {}, {}
    five, hourly = build_features(frame, calendar, settings)
    for candidate in ['breakout', 'pullback']:
        for label, run_settings in [(candidate, settings), (f'{candidate}_stress', replace(settings, slippage=5.0))]:
            trades, equity = run_backtest(frame, five, hourly, windows, run_settings, candidate, label)
            all_trades[label], all_equity[label] = trades, equity
            summaries[label] = summarize(trades, equity)
        features[candidate] = (five, hourly)
    selected = select_candidate(summaries)
    if selected:
        for name, variant in sensitivity_settings(settings):
            label = f'sensitivity_{name}'
            variant_five, variant_hourly = build_features(frame, calendar, variant)
            trades, equity = run_backtest(frame, variant_five, variant_hourly, windows, variant, selected, label)
            all_trades[label] = trades
            summaries[label] = summarize(trades, equity)
    result = dict(settings=asdict(settings), selected_candidate=selected, verdict=verdict(selected, summaries),
                  audit=audit, runs=summaries,
                  limitations=['Historical simulation; future profitability and generalization are unproven.',
                               'The discussed period is not a pristine independent holdout.'])
    write_json(output / 'metrics.json', result)
    pd.concat(all_trades.values(), ignore_index=True).to_csv(output / 'trades.csv', index=False)
    pd.concat([all_equity[k] for k in ['breakout', 'pullback']], ignore_index=True).to_csv(output / 'equity.csv', index=False)
    write_report(output, result, all_trades, all_equity, features, frame, windows)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    source = parser.add_mutually_exclusive_group()
    source.add_argument('--db', type=Path, default=ROOT / 'data/tmf.db')
    source.add_argument('--bars-csv', type=Path, help='Replay an exported input_bars.csv without opening SQLite')
    parser.add_argument('--calendar', type=Path, default=ROOT / 'config/market_calendar.ini')
    parser.add_argument('--output', type=Path, default=ROOT / 'reports/supertrend_bollinger_20261101_20261120')
    for flag, default in [('start', '2026-11-01'), ('end', '2026-11-20'), ('warmup-start', '2026-10-01'),
                          ('development-end', '2026-11-06'), ('validation-end', '2026-11-13'),
                          ('rollover', '2026-11-18 08:45:00')]:
        parser.add_argument('--' + flag, default=default)
    args = parser.parse_args(argv)
    settings = Settings(**{name: getattr(args, name) for name in
                          ['start', 'end', 'warmup_start', 'development_end', 'validation_end', 'rollover']})
    try:
        settings.validate()
        frame = (normalize_bars(pd.read_csv(args.bars_csv, float_precision='round_trip'))
                 if args.bars_csv else read_snapshot(args.db, settings))
        from config_io import read_config
        calendar = read_config(args.calendar)
        result = analyze(frame, calendar, settings, args.output, str(args.bars_csv or args.db))
    except (DataIntegrityError, ValueError, FileNotFoundError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(result['verdict'])
    for name in ['breakout', 'pullback']:
        print(name, json.dumps(result['runs'][name]['blocks'], allow_nan=False))
    print(f'Report: {args.output.resolve() / "report.html"}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
