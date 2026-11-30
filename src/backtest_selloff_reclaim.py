"""Offline five-minute selloff reclaim research. Never imports a broker client."""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing
from dataclasses import dataclass, fields, replace
import hashlib
import html
import json
import math
from pathlib import Path
import platform
import sqlite3

import numpy as np
import pandas as pd

from config_io import read_config
from session_bars import minute_bars_to_interval

ROOT = Path(__file__).resolve().parent.parent
MINUTE = pd.Timedelta(minutes=1)
FIVE = pd.Timedelta(minutes=5)


@dataclass(frozen=True)
class Settings:
    strategy_version: str = 'selloff_reclaim_v1'
    start: str = '2026-11-01'
    end: str = '2026-11-30'
    warmup_start: str = '2026-10-28'
    db: str = '../data/tmf.db'
    calendar: str = 'market_calendar.ini'
    signal_code: str = 'TMFR1'
    old_contract: str = 'TMFK6'
    new_contract: str = 'TMFL6'
    rollover: str = '2026-11-18 08:45:00'
    atr_length: int = 20
    context_bars: int = 12
    reference_wait_bars: int = 6
    decline_atr: float = 4.0
    green_body_atr: float = 1.0
    green_body_ratio: float = 0.60
    red_confirmation_bars: int = 1
    red_body_atr: float = 0.5
    red_body_ratio: float = 0.60
    breakout_level: str = 'high'
    breakout_price: str = 'close'
    stop_buffer_points: float = 1.0
    target_r: float = 2.0
    max_hold_minutes: int = 60
    flatten_before_close_minutes: int = 5
    commission_per_side_ntd: float = 20.0
    slippage_per_side_points: float = 2.0
    stress_slippage_per_side_points: float = 5.0
    point_value_ntd: float = 10.0
    tick_size: float = 1.0
    tax_rate: float = 0.00002

    def validate(self):
        if not pd.Timestamp(self.warmup_start) < pd.Timestamp(self.start) <= pd.Timestamp(self.end):
            raise ValueError('Require warmup < start <= end')
        for key in ('atr_length', 'context_bars', 'reference_wait_bars', 'max_hold_minutes',
                    'flatten_before_close_minutes'):
            value = getattr(self, key)
            if type(value) is not int or value <= 0:
                raise ValueError(f'{key} must be a positive integer')
        for field in fields(self):
            value = getattr(self, field.name)
            if isinstance(value, (int, float)) and (not math.isfinite(value) or value < 0):
                raise ValueError(f'Invalid numeric setting: {field.name}')
        if not (self.tick_size > 0 and self.point_value_ntd > 0 and self.target_r > 0):
            raise ValueError('Tick, point value and target R must be positive')
        if not (0 < self.green_body_ratio <= 1 and 0 < self.red_body_ratio <= 1):
            raise ValueError('Body ratios must be in (0,1]')
        if (self.red_confirmation_bars, self.breakout_level, self.breakout_price) != (1, 'high', 'close'):
            raise ValueError('v1 supports one red close above the reference high only')


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False,
                               default=str) + '\n', encoding='utf-8')


def normalize(frame):
    frame = frame.copy()
    required = ['code', 'minute_start', 'open', 'high', 'low', 'close', 'volume']
    if not set(required).issubset(frame.columns):
        raise ValueError('Missing OHLCV columns')
    frame['minute_start'] = pd.to_datetime(frame.minute_start)
    if frame.minute_start.dt.tz is not None:
        raise ValueError('Expected naive Asia/Taipei minute-open timestamps')
    if frame.duplicated(['code', 'minute_start']).any():
        raise ValueError('Duplicate minute bars')
    prices = frame[['open', 'high', 'low', 'close', 'volume']].astype(float)
    bad = (~np.isfinite(prices).all(axis=1) | prices.volume.lt(0)
           | prices[['open', 'high', 'low', 'close']].le(0).any(axis=1)
           | prices.high.lt(prices[['open', 'low', 'close']].max(axis=1))
           | prices.low.gt(prices[['open', 'high', 'close']].min(axis=1))
           | frame.minute_start.ne(frame.minute_start.dt.floor('min')))
    if bad.any():
        raise ValueError('Invalid minute OHLCV')
    frame[prices.columns] = prices
    if 'source' not in frame:
        frame['source'] = 'unknown'
    return frame.sort_values(['code', 'minute_start']).reset_index(drop=True)


def read_snapshot(db, s):
    path = Path(db).resolve()
    if not path.is_file():
        raise FileNotFoundError(path)
    until = pd.Timestamp(s.end) + pd.Timedelta(days=1, hours=5)
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as conn:
        conn.execute('PRAGMA query_only=ON')
        conn.execute('BEGIN')
        has_sources = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                                   "AND name='monitor_bar_sources'").fetchone()
        source = 's.source' if has_sources else "'unknown'"
        join = ('LEFT JOIN monitor_bar_sources s ON b.code=s.code '
                'AND b.minute_start=s.minute_start') if has_sources else ''
        frame = pd.read_sql_query(
            f'SELECT b.code,b.minute_start,b.open,b.high,b.low,b.close,b.volume,{source} AS source '
            f'FROM minute_bars b {join} WHERE b.code IN (?,?,?) '
            'AND b.minute_start>=? AND b.minute_start<? ORDER BY b.code,b.minute_start', conn,
            params=(s.signal_code, s.old_contract, s.new_contract, s.warmup_start, str(until)))
        conn.rollback()
    return normalize(frame)


def contract_at(stamp, s):
    return s.old_contract if stamp < pd.Timestamp(s.rollover) else s.new_contract


def evidence_sets(calendar):
    result = {}
    for row in calendar.get('confirmed_empty_minutes', []):
        if not row.get('evidence'):
            raise ValueError('Empty-minute attestation must retain evidence')
        result.setdefault(row['code'], set()).add(pd.Timestamp(row['minute_start']))
    return result


def session_plan(calendar, frame, s):
    signal = frame[frame.code.eq(s.signal_code)]
    if signal.empty:
        raise ValueError('No signal history')
    cutoff = min(signal.minute_start.max() + MINUTE,
                 pd.Timestamp(s.end) + pd.Timedelta(days=1, hours=5))
    warmup = pd.Timestamp(s.warmup_start)
    if pd.Timestamp(calendar['coverage_start']) > warmup:
        raise ValueError('Warmup starts before verified calendar coverage')
    selected, pending, history = [], [], []
    for item in calendar['sessions']:
        start, end = pd.Timestamp(item['start']), pd.Timestamp(item['end'])
        if start >= warmup and end <= cutoff:
            history.append((start, end))
        if not s.start <= start.strftime('%Y-%m-%d') <= s.end:
            continue
        if start.strftime('%H:%M') not in ('08:45', '15:00'):
            continue
        row = dict(id=str(start), start=start, end=end,
                   flat_at=end - pd.Timedelta(minutes=s.flatten_before_close_minutes),
                   opening_date=start.strftime('%Y-%m-%d'),
                   kind='day' if start.hour == 8 else 'night')
        (selected if end <= cutoff else pending).append(row)
    if not selected or not history:
        raise ValueError('No completed research sessions')
    if pd.Timestamp(calendar['coverage_end']) < max(x['end'] for x in selected):
        raise ValueError('Verified calendar does not cover scored sessions')
    return sorted(selected, key=lambda x: x['start']), pending, history, cutoff


def make_five(frame, history, calendar, s):
    signal = frame[frame.code.eq(s.signal_code)]
    five = minute_bars_to_interval(signal, 5).set_index('timestamp')
    expected = pd.DatetimeIndex([t for start, end in history
                                 for t in pd.date_range(start, end, freq='5min', inclusive='left')])
    five = five.reindex(expected).rename_axis('timestamp').reset_index()
    ids = {t: str(start) for start, end in history
           for t in pd.date_range(start, end, freq='5min', inclusive='left')}
    five['session_id'] = five.timestamp.map(ids)
    five['minutes'] = five.minutes.fillna(0).astype(int)
    observed = set(signal.minute_start)
    empty = evidence_sets(calendar).get(s.signal_code, set()) - observed
    five['confirmed_empty_minutes'] = [sum(t + n * MINUTE in empty for n in range(5))
                                       for t in five.timestamp]
    five['coverage_minutes'] = five.minutes + five.confirmed_empty_minutes
    five['complete'] = five.coverage_minutes.eq(5) & five.minutes.gt(0)
    # Unknown gaps reset Wilder state; confirmed wholly empty buckets retain it,
    # but carry no price/ATR row and cannot be used to join pattern geometry.
    seed, atr, previous_close = [], None, None
    atr_values, before_values, tr_values = [], [], []
    for b in five.itertuples():
        if b.coverage_minutes != 5:
            seed, atr, previous_close = [], None, None
        if not b.complete:
            atr_values.append(np.nan)
            before_values.append(np.nan)
            tr_values.append(np.nan)
            continue
        tr = b.high - b.low if previous_close is None else max(
            b.high - b.low, abs(b.high - previous_close), abs(b.low - previous_close))
        before_values.append(atr if atr is not None else np.nan)
        if atr is None:
            seed.append(tr)
            if len(seed) == s.atr_length:
                atr = sum(seed) / s.atr_length
        else:
            atr = ((s.atr_length - 1) * atr + tr) / s.atr_length
        atr_values.append(atr if atr is not None else np.nan)
        tr_values.append(tr)
        previous_close = b.close
    five['true_range'], five['atr20'], five['atr_before'] = tr_values, atr_values, before_values
    five['body'] = five.close - five.open
    five['body_ratio'] = five.body.abs() / (five.high - five.low).replace(0, np.nan)
    five['context_low'], five['context_high'] = np.nan, np.nan
    for _, indexes in five.groupby('session_id', sort=False).groups.items():
        part = five.loc[indexes]
        context_ok = part.complete.shift(1, fill_value=False).rolling(s.context_bars).sum().eq(s.context_bars)
        five.loc[indexes, 'context_low'] = part.low.shift().rolling(s.context_bars).min().where(context_ok)
        five.loc[indexes, 'context_high'] = part.high.shift().rolling(s.context_bars).max().where(context_ok)
    five['decline_points'] = five.context_high - five.low
    five['reference_eligible'] = (
        five.complete & five.atr_before.gt(0) & five.body.lt(0)
        & (-five.body).ge(s.green_body_atr * five.atr_before)
        & five.body_ratio.ge(s.green_body_ratio) & five.low.lt(five.context_low)
        & five.decline_points.ge(s.decline_atr * five.atr_before))
    return five


def find_signals(five, s):
    reference, session, previous_time, signals, events = None, None, None, [], []
    for i, row in enumerate(five.itertuples(index=False)):
        if (session != row.session_id or not row.complete
                or (previous_time is not None and row.timestamp - previous_time != FIVE)):
            if reference is not None:
                events.append(dict(event='invalidated_by_session_or_gap', at=row.timestamp,
                                   reference_at=reference.timestamp))
            reference = None
        session = row.session_id
        previous_time = row.timestamp
        if not row.complete:
            continue
        if row.reference_eligible:
            if reference is not None:
                events.append(dict(event='replaced', at=row.timestamp, reference_at=reference.timestamp))
            reference, reference_index = row, i
            events.append(dict(event='reference_created', at=row.timestamp,
                               reference_at=row.timestamp, level=row.high, atr=row.atr_before))
            continue
        if reference is None:
            continue
        age = i - reference_index
        if age > s.reference_wait_bars:
            events.append(dict(event='expired', at=row.timestamp, reference_at=reference.timestamp))
            reference = None
            continue
        if row.close > reference.high:
            valid = (row.body > 0 and row.body >= s.red_body_atr * reference.atr_before
                     and row.body_ratio >= s.red_body_ratio)
            events.append(dict(event='confirmed' if valid else 'first_breakout_red_rejected',
                               at=row.timestamp, reference_at=reference.timestamp,
                               level=reference.high, age=age))
            if valid:
                signals.append(dict(reference_at=reference.timestamp, signal_at=row.timestamp,
                                    entry_at=row.timestamp + FIVE, session_id=row.session_id,
                                    reference_atr=reference.atr_before, reference_open=reference.open,
                                    level=reference.high, reference_low=reference.low,
                                    reference_body=-reference.body, age=age,
                                    signal_close=row.close, red_body=row.body,
                                    red_body_ratio=row.body_ratio))
            reference = None  # first close through the level consumes it, even if rejected
        elif age == s.reference_wait_bars:
            events.append(dict(event='expired', at=row.timestamp, reference_at=reference.timestamp))
            reference = None
    return pd.DataFrame(signals, columns=[
        'reference_at', 'signal_at', 'entry_at', 'session_id', 'reference_atr', 'reference_open',
        'level', 'reference_low', 'reference_body', 'age', 'signal_close', 'red_body', 'red_body_ratio']), events


def audit_input(frame, calendar, sessions, pending, cutoff, s):
    observed = {code: set(part.minute_start) for code, part in frame.groupby('code')}
    empty = evidence_sets(calendar)
    rows, unknown = [], []
    unscorable_sessions = set()
    for window in sessions:
        expected = set(pd.date_range(window['start'], window['end'], freq='min', inclusive='left'))
        for role, code in [('signal', s.signal_code), ('execution', contract_at(window['start'], s))]:
            missing = expected - observed.get(code, set())
            confirmed, unexplained = missing & empty.get(code, set()), missing - empty.get(code, set())
            rows.append(dict(session=window['id'], role=role, code=code, expected=len(expected),
                             observed=len(expected) - len(missing), confirmed_empty=len(confirmed),
                             unknown=len(unexplained)))
            unknown.extend(dict(session=window['id'], role=role, code=code, minute=str(t))
                           for t in sorted(unexplained))
            if role == 'execution' and unexplained:
                unscorable_sessions.add(window['id'])
            if role == 'execution' and not any(t in observed.get(code, set()) for t in
                    pd.date_range(window['flat_at'], window['end'], freq='min', inclusive='left')):
                unscorable_sessions.add(window['id'])
    return dict(timezone='Asia/Taipei', available_until_exclusive=str(cutoff),
                first_session=str(sessions[0]['start']), last_session_end=str(sessions[-1]['end']),
                completed_sessions=len(sessions), pending_sessions=[str(w['start']) for w in pending],
                coverage=rows, unknown_minutes=unknown,
                unscorable_execution_sessions=sorted(unscorable_sessions),
                source_counts=frame.groupby(['code', 'source']).size().rename('rows').reset_index().to_dict('records'),
                input_coverage=[dict(code=code, rows=len(g), first=str(g.minute_start.min()),
                                     last=str(g.minute_start.max())) for code, g in frame.groupby('code')])


def tax(price, s):
    return math.ceil(price * s.point_value_ntd * s.tax_rate - 1e-10)


def protective_fill(p, b, at_open=False):
    if b.open <= p['stop']:
        return b.open, 'stop_gap'
    if b.open >= p['target']:
        return p['target'], 'target_gap'
    if at_open:
        return None
    if b.low <= p['stop']:
        return p['stop'], 'stop'
    if b.high >= p['target']:
        return p['target'], 'target'
    return None


TRADE_COLUMNS = [
    'trade_id', 'run', 'opening_date', 'session_kind', 'contract', 'reference_at', 'signal_at',
    'entry_at', 'exit_at', 'exit_precision', 'exit_reason', 'reference_atr', 'level', 'age',
    'signal_close', 'raw_entry', 'entry_price', 'raw_exit', 'exit_price', 'stop', 'target',
    'risk_points', 'raw_gross_points', 'gross_points_after_slippage', 'slippage_ntd',
    'commission_ntd', 'tax_ntd', 'net_ntd', 'net_points', 'net_r', 'held_minutes']


def simulate(frame, signals, sessions, audit, s, label='baseline'):
    lookup = {(r.code, r.minute_start): r for r in frame.itertuples(index=False)}
    signal_map = {r.entry_at: r._asdict() for r in signals.itertuples(index=False)}
    unscorable = set(audit['unscorable_execution_sessions'])
    empty = audit.get('_empty', {})
    trades, equity, decisions = [], [], []
    cash, position, last_exit = 0.0, None, None

    def close(stamp, raw, reason, precision):
        nonlocal cash, position, last_exit
        p = position
        price = raw - s.slippage_per_side_points
        taxes = p['entry_tax'] + tax(price, s)
        gross_points = price - p['entry_price']
        net = gross_points * s.point_value_ntd - 2 * s.commission_per_side_ntd - taxes
        cash += gross_points * s.point_value_ntd - s.commission_per_side_ntd - tax(price, s)
        trades.append(dict(trade_id=len(trades) + 1, run=label, opening_date=p['window']['opening_date'],
                           session_kind=p['window']['kind'], contract=p['contract'],
                           **{k: p['signal'][k] for k in ['reference_at', 'signal_at', 'entry_at',
                               'reference_atr', 'level', 'age', 'signal_close']},
                           exit_at=stamp, exit_precision=precision, exit_reason=reason,
                           raw_entry=p['raw_entry'], entry_price=p['entry_price'], raw_exit=float(raw),
                           exit_price=float(price), stop=p['stop'], target=p['target'], risk_points=p['risk'],
                           raw_gross_points=float(raw - p['raw_entry']),
                           gross_points_after_slippage=float(gross_points),
                           slippage_ntd=2 * s.slippage_per_side_points * s.point_value_ntd,
                           commission_ntd=2 * s.commission_per_side_ntd, tax_ntd=taxes,
                           net_ntd=float(net), net_points=float(net / s.point_value_ntd),
                           net_r=float(net / (p['risk'] * s.point_value_ntd)),
                           held_minutes=float((stamp - p['signal']['entry_at']) / MINUTE)))
        position, last_exit = None, stamp

    for window in sessions:
        code = contract_at(window['start'], s)
        if window['id'] in unscorable:
            for stamp, signal in signal_map.items():
                if signal['session_id'] == window['id']:
                    decisions.append(dict(**signal, run=label, status='unscorable_execution_session'))
            continue
        previous_mark = cash
        for stamp in pd.date_range(window['start'], window['end'], freq='min', inclusive='left'):
            b = lookup.get((code, stamp))
            signal = signal_map.get(stamp)
            if position is not None and b is not None:
                hit = protective_fill(position, b, at_open=True)
                if hit:
                    close(stamp, *hit, 'minute_open')
                elif stamp >= position['deadline']:
                    reason = 'session_end' if position['deadline'] == window['flat_at'] else 'time_limit'
                    close(stamp, b.open, reason, 'minute_open')
            if signal is not None:
                status = None
                if stamp >= window['flat_at']:
                    status = 'after_entry_cutoff'
                elif position is not None:
                    status = 'already_holding'
                elif last_exit == stamp:
                    status = 'same_minute_as_exit'
                elif b is None:
                    status = 'no_actual_entry_price'
                else:
                    path = pd.date_range(signal['reference_at'], stamp, freq='min', inclusive='left')
                    missing = [t for t in path if (code, t) not in lookup and t not in empty.get(code, set())]
                    price_rows = [lookup[(code, t)] for t in path if (code, t) in lookup]
                    if missing or not price_rows:
                        status = 'unscorable_stop_history'
                    else:
                        low = min(x.low for x in price_rows)
                        stop = math.floor((low - s.stop_buffer_points) / s.tick_size + 1e-10) * s.tick_size
                        entry = b.open + s.slippage_per_side_points
                        risk = entry - stop
                        if b.open <= stop or risk <= 0:
                            status = 'entry_gap_below_stop'
                        else:
                            target = math.ceil((entry + s.target_r * risk) / s.tick_size - 1e-10) * s.tick_size
                            entry_tax = tax(entry, s)
                            cash -= s.commission_per_side_ntd + entry_tax
                            position = dict(signal=signal, window=window, contract=code, stop=stop,
                                            target=target, entry_price=entry, raw_entry=b.open,
                                            entry_tax=entry_tax, risk=risk,
                                            deadline=min(stamp + pd.Timedelta(minutes=s.max_hold_minutes),
                                                         window['flat_at']))
                            status = 'entered'
                decisions.append(dict(**signal, run=label, status=status))
            if position is not None and b is not None:
                hit = protective_fill(position, b)
                if hit:
                    close(stamp, *hit, 'minute_open' if hit[1].endswith('_gap') else 'within_minute')
            if position is None:
                marked = cash
            elif b is not None:
                liquidation = b.close - s.slippage_per_side_points
                marked = cash + ((liquidation - position['entry_price']) * s.point_value_ntd
                                 - s.commission_per_side_ntd - tax(liquidation, s))
            else:
                marked = previous_mark  # explicit no-trade minute; no fabricated OHLC
            equity.append(dict(run=label, minute_start=stamp, opening_date=window['opening_date'],
                               session_kind=window['kind'], equity_ntd=float(marked),
                               realized_cash_ntd=float(cash), observed_price=b is not None))
            previous_mark = marked
        if position is not None:
            raise ValueError(f'No executable flat price before session end: {window["id"]}')
    trades = pd.DataFrame(trades, columns=TRADE_COLUMNS)
    if not math.isclose(cash, float(trades.net_ntd.sum()), abs_tol=1e-7):
        raise AssertionError('Cash does not reconcile to ledger')
    return trades, pd.DataFrame(equity), pd.DataFrame(decisions)


def summarize(trades, equity=None):
    values = trades.net_ntd.to_numpy(dtype=float)
    count, wins = len(values), int((values > 0).sum())
    if count:
        z = 1.959963984540054
        proportion, denominator = wins / count, 1 + z*z/count
        center = (proportion + z*z/(2*count)) / denominator
        radius = z * math.sqrt(proportion*(1-proportion)/count + z*z/(4*count*count)) / denominator
        interval = [max(0., center-radius), min(1., center+radius)]
    else:
        interval = None
    losses_total, wins_total = -values[values < 0].sum(), values[values > 0].sum()
    streak = longest = 0
    for value in values:
        streak = streak + 1 if value < 0 else 0
        longest = max(longest, streak)
    drawdown = None
    if equity is not None and len(equity):
        curve = np.r_[0., equity.equity_ntd.to_numpy(dtype=float)]
        drawdown = float((np.maximum.accumulate(curve) - curve).max())
    return dict(trades=count, wins=wins, losses=int((values < 0).sum()), breakeven=int((values == 0).sum()),
                win_rate=wins/count if count else None, win_rate_wilson_95=interval,
                net_ntd=float(values.sum()), net_points=float(trades.net_points.sum()),
                average_net_ntd=float(values.mean()) if count else None,
                profit_factor=float(wins_total/losses_total) if losses_total else None,
                no_losing_trades=bool(count and not losses_total),
                expectancy_r=float(trades.net_r.mean()) if count else None,
                maximum_drawdown_ntd=drawdown, longest_losing_streak=longest,
                slippage_ntd=float(trades.slippage_ntd.sum()),
                commission_ntd=float(trades.commission_ntd.sum()), tax_ntd=float(trades.tax_ntd.sum()),
                exit_reasons=dict(Counter(trades.exit_reason)))


def breakdowns(trades):
    result = {}
    for key in ['session_kind', 'opening_date']:
        result[key] = {str(name): summarize(g) for name, g in trades.groupby(key, sort=True)}
    weeks = pd.to_datetime(trades.opening_date).dt.to_period('W-SUN').astype(str)
    result['week'] = {str(name): summarize(g) for name, g in trades.groupby(weeks, sort=True)}
    result['before_2026_11_27'] = summarize(trades[trades.opening_date.lt('2026-11-27')])
    result['opening_date_2026_11_27'] = summarize(trades[trades.opening_date.eq('2026-11-27')])
    return result


def candle_svg(bars, lines=(), marks=(), width=1000, height=300):
    if bars.empty:
        return '<p>無可用 K 棒。</p>'
    bars = bars.reset_index(drop=True)
    all_values = list(bars.low) + list(bars.high) + [v for _, v in lines]
    low, high = min(all_values), max(all_values)
    pad = max((high-low)*.08, 1.)
    low, high = low-pad, high+pad
    left, right, top, bottom = 70, width-20, 18, height-40
    y = lambda v: bottom - (v-low)/(high-low)*(bottom-top)
    step = (right-left)/len(bars)
    x = lambda i: left + (i+.5)*step
    out = [f'<svg viewBox="0 0 {width} {height}" role="img" aria-label="五分 K 走勢" '
           'xmlns="http://www.w3.org/2000/svg">', '<rect width="100%" height="100%" fill="#fff"/>']
    for v in np.linspace(low, high, 5):
        out.append(f'<path d="M{left},{y(v):.1f}H{right}" stroke="#e5e7eb"/>'
                   f'<text x="{left-8}" y="{y(v)+4:.1f}" text-anchor="end" font-size="12">{v:.0f}</text>')
    for i, b in enumerate(bars.itertuples()):
        color = '#d52a3b' if b.close >= b.open else '#16834a'
        out.append(f'<g><title>{b.timestamp}: O {b.open:g}, H {b.high:g}, L {b.low:g}, C {b.close:g}</title>'
                   f'<path d="M{x(i):.1f},{y(b.high):.1f}V{y(b.low):.1f}" stroke="{color}"/>'
                   f'<rect x="{x(i)-step*.31:.1f}" y="{min(y(b.open),y(b.close)):.1f}" '
                   f'width="{step*.62:.1f}" height="{max(abs(y(b.open)-y(b.close)),1):.1f}" fill="{color}"/></g>')
        if i % max(1, len(bars)//9) == 0:
            out.append(f'<text x="{x(i):.1f}" y="{height-15}" text-anchor="middle" font-size="12">'
                       f'{b.timestamp:%H:%M}</text>')
    for label, value in lines:
        out.append(f'<path d="M{left},{y(value):.1f}H{right}" stroke="#526a9c" stroke-dasharray="5 4"/>'
                   f'<text x="{left+4}" y="{y(value)-5:.1f}" font-size="12">{html.escape(label)} {value:g}</text>')
    for label, stamp in marks:
        indexes = bars.index[bars.timestamp.eq(pd.Timestamp(stamp))]
        if len(indexes):
            xx = x(indexes[0])
            out.append(f'<path d="M{xx:.1f},{top}V{bottom}" stroke="#8252aa" stroke-dasharray="3 3"/>'
                       f'<text x="{xx+3:.1f}" y="{top+12}" font-size="12">{html.escape(label)}</text>')
    return ''.join(out) + '</svg>'


def table(frame):
    return frame.to_html(index=False, border=0, escape=True, float_format=lambda v: f'{v:,.2f}') if len(frame) else '<p>無資料。</p>'


STYLE = '''body{font:16px/1.65 system-ui,"Microsoft JhengHei",sans-serif;color:#263344;background:#f4f6f8;margin:0}
main{max-width:1200px;margin:auto;padding:28px}section{background:#fff;padding:22px;margin:20px 0;overflow:auto}
h1,h2,h3{line-height:1.35}table{border-collapse:collapse;font-size:13px;white-space:nowrap;width:100%}
th,td{padding:7px 10px;border-bottom:1px solid #dce0e5;text-align:right}th{background:#eef1f5}
svg{width:100%;height:auto}a{color:#245f9d}.lead{font-size:20px}code{background:#eee;padding:2px 5px}'''


def write_report(output, result, frame, five, trades, equity, signals):
    summary = pd.DataFrame([dict(run=name, **r['all']) for name, r in result['runs'].items()])
    keys = ['run', 'trades', 'wins', 'losses', 'win_rate', 'net_ntd', 'average_net_ntd',
            'profit_factor', 'maximum_drawdown_ntd', 'longest_losing_streak']
    summary['win_rate'] = summary.win_rate * 100
    detail = []
    for t in trades.itertuples(index=False):
        begin, until = t.reference_at - 12*FIVE, t.exit_at + 3*FIVE
        sb = five[five.timestamp.between(begin, until) & five.complete]
        actual = frame[frame.code.eq(t.contract) & frame.minute_start.ge(begin)
                       & frame.minute_start.lt(until + FIVE)]
        ab = minute_bars_to_interval(actual, 5)
        signal_chart = candle_svg(sb, [('參考綠 K 最高價', t.level)],
                                  [('綠 K', t.reference_at), ('訊號紅 K', t.signal_at)])
        fill_chart = candle_svg(ab, [('進場', t.entry_price), ('停損', t.stop), ('停利', t.target)],
                                [('進場', t.entry_at), ('出場分鐘', t.exit_at.floor('5min'))])
        filename = f'trade_{t.trade_id:03d}.html'
        page = f'''<!doctype html><html lang="zh-Hant"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>交易 {t.trade_id}</title><style>{STYLE}</style><main><a href="report.html">回報告</a>
<h1>交易 {t.trade_id} · {t.entry_at} · 淨損益 NT${t.net_ntd:,.0f}</h1>
<section><h2>TMFR1 訊號</h2><p>五分 K 開始時間；訊號收定後下一根進場。紅漲綠跌。</p>{signal_chart}</section>
<section><h2>{html.escape(t.contract)} 成交與風控</h2><p>出場 {t.exit_at}（{t.exit_precision}），{t.exit_reason}。
碰價只能定位到一分鐘區間，不是精確 tick 成交時間。</p>{fill_chart}</section>
<section>{table(pd.DataFrame([t._asdict()]))}</section></main></html>'''
        (output / filename).write_text(page, encoding='utf-8')
        detail.append(f'<li><a href="{filename}">#{t.trade_id} {t.entry_at}：NT${t.net_ntd:,.0f} · {t.exit_reason}</a></li>')
    example = five[five.timestamp.between('2026-11-27 21:45', '2026-11-27 23:45') & five.complete]
    example_chart = candle_svg(example, [('22:45 綠 K 最高價', 38847)],
                               [('22:45', pd.Timestamp('2026-11-27 22:45')),
                                ('23:10', pd.Timestamp('2026-11-27 23:10'))])
    group_tables = []
    for key, title in [('session_kind', '日／夜盤'), ('week', '每週')]:
        rows = [dict(group=name, **value) for name, value in result['runs']['baseline']['breakdowns'][key].items()]
        group_tables.append(f'<h3>{title}</h3>' + table(pd.DataFrame(rows).reindex(
            columns=['group', 'trades', 'wins', 'losses', 'win_rate', 'net_ntd', 'profit_factor'])))
    # Real minute-close liquidation curve, no interpolated intraminute path.
    curve = ''
    if len(equity):
        # Retain each bucket's extrema, not just every Nth minute, so brief
        # drawdown peaks and troughs remain visible in the exported curve.
        bucket_size = max(1, math.ceil(len(equity)/700))
        selected = {0, len(equity)-1}
        for offset in range(0, len(equity), bucket_size):
            part = equity.iloc[offset:offset+bucket_size].equity_ntd
            selected.update([int(part.idxmin()), int(part.idxmax())])
        sample = equity.loc[sorted(selected)]
        vals = np.r_[0., sample.equity_ntd.to_numpy()]
        lo, hi = min(vals), max(vals)
        scale = max(hi-lo, 1.)
        points = ' '.join(f'{60+i/max(len(vals)-1,1)*920:.1f},{245-(v-lo)/scale*220:.1f}' for i, v in enumerate(vals))
        curve = (f'<svg viewBox="0 0 1000 280" role="img" aria-label="分鐘收盤清算權益">'
                 f'<rect width="100%" height="100%" fill="white"/><polyline points="{points}" '
                 'fill="none" stroke="#2464a0" stroke-width="2"/>'
                 f'<text x="5" y="25">{hi:,.0f}</text><text x="5" y="245">{lo:,.0f}</text>'
                 '<text x="60" y="275">研究起點</text><text x="870" y="275">資料截止</text></svg>')
    m = result['runs']['baseline']['all']
    rate = f'{m["win_rate"]*100:.1f}%' if m['win_rate'] is not None else '無交易'
    interval = m['win_rate_wilson_95']
    ci = f'{interval[0]*100:.1f}%–{interval[1]*100:.1f}%' if interval else '無法估計'
    audit = result['audit']
    doclink = '../../doc/2026-11_five_minute_selloff_reclaim_backtest.md'
    page = f'''<!doctype html><html lang="zh-Hant"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>十一月五分 K 急跌收復回測</title><style>{STYLE}</style><main>
<h1>十一月五分 K：急跌綠 K 高點收復</h1>
<p>Asia/Taipei · {audit['first_session']} 至 {audit['last_session_end']}（終點不含） · 每次 1 口微台</p>
<section><p class="lead">{m['trades']} 筆，{m['wins']} 勝 {m['losses']} 負，扣成本勝率 {rate}；淨損益 NT${m['net_ntd']:,.0f}。</p>
<p>95% Wilson 區間 {ci}；交易並非必然獨立，這個區間不能代表未來保證。十一月尚未結束，未納入尚未發生的時段。</p>
<p>11/27 已被用來討論規則，屬已看過的樣本；這份單月描述性回測不宣稱樣本外驗證。</p></section>
<section><h2>事先固定規則</h2><p>五分 Wilder ATR(20)；綠 K 前 12 根背景跌幅至少 4 ATR；
1 根創低綠 K，實體至少 1 ATR、占振幅 60%；後 6 根內首次收盤突破綠 K 最高價，
須為 1 根紅 K、實體至少 0.5 ATR 且占 60%。下一根開盤做多。ATR 使用參考綠 K 之前的值。</p>
<p>實際月份合約參考到訊號最低點減 1 點停損；停利 2R；最多 60 分鐘，時段結束前 5 分鐘平倉。
沒有移動停損或保本。<a href="{doclink}">完整規則</a> · <a href="settings_snapshot.ini">INI 設定快照</a>。</p>
<p>每邊手續費 NT$20、主測滑價 2 點、壓力滑價 5 點；另估每邊交易稅。
每點 NT$10 與最小跳動 1 點依<a href="https://www.taifex.com.tw/cht/2/tMF?menuid1=12">期交所 TMF 規格</a>；
稅率參考<a href="https://www.taifex.com.tw/cht/4/feeSchedules">期交所費率表</a>。
手續費與滑價是研究假設，未查核個人費率。</p></section>
<section><h2>績效與成本壓力</h2>{table(summary[keys])}<p>win_rate 欄為百分比；最大回撤以每分鐘收盤清算價計，含估計平倉成本。
滑價已反映在成交價，不重複扣款；2R 是價格目標，扣成本後不等於淨賺 2R。</p>{curve}</section>
<section><h2>分組結果</h2>{''.join(group_tables)}<h3>11/27 之前與當日</h3>
{table(pd.DataFrame([dict(group=k, **result['runs']['baseline']['breakdowns'][k]) for k in ['before_2026_11_27','opening_date_2026_11_27']]).reindex(columns=['group','trades','wins','losses','win_rate','net_ntd']))}
<p>分組表 win_rate 為 0–1 比例；不是獨立驗證。</p></section>
<section><h2>所有交易</h2>{table(trades[['trade_id','contract','reference_at','entry_at','entry_price','stop','target','exit_at','exit_reason','net_ntd']])}
<h3>逐筆五分 K 圖</h3><ol>{''.join(detail)}</ol></section>
<section><h2>11/27 討論案例</h2>{example_chart}
{table(signals[signals.signal_at.between('2026-11-27 22:20','2026-11-27 23:20')])}
<p>這個例子是規則設計的已知案例，不作獨立證據。</p></section>
<section><h2>資料稽核</h2><p>已結束時段 {audit['completed_sessions']} 個；未知缺分鐘 {len(audit['unknown_minutes'])}；
不可評分的實際合約時段 {len(audit['unscorable_execution_sessions'])} 個。已確認無成交不補造 OHLC。</p>
{table(pd.DataFrame(audit['input_coverage']))}<p>缺價與非進場原因見 <a href="signal_decisions.csv">訊號決策</a>。
所有來源、分商品覆蓋、已確認無成交及未知缺口見 <a href="audit.json">稽核</a>。</p>
<p>一分 K 同分鐘同碰停損與停利時先算停損，跳空另處理；無法還原 tick 順序、價差、拒單或真實成交。
歷史修正價不等於當時實盤可得資料；未執行正式部署或實際下單。</p></section>
<section><h2>重播資料</h2><a href="trades.csv">交易明細</a> · <a href="metrics.json">完整統計</a> ·
<a href="five_minute_features.csv">五分特徵</a> · <a href="reference_events.csv">參考綠 K 事件</a> ·
<a href="input_bars.csv">分鐘快照</a> · <a href="calendar_snapshot.ini">日曆快照</a> ·
<a href="manifest.json">來源雜湊</a></section></main></html>'''
    (output / 'report.html').write_text(page, encoding='utf-8')


def analyze(frame, calendar, s, output):
    s.validate()
    frame = normalize(frame)
    sessions, pending, history, cutoff = session_plan(calendar, frame, s)
    # Keep only complete calendar sessions for indicators; future source rows cannot enter features.
    five = make_five(frame, history, calendar, s)
    all_signals, events = find_signals(five, s)
    session_ids = {w['id'] for w in sessions}
    signals = all_signals[all_signals.session_id.isin(session_ids)].copy()
    audit = audit_input(frame, calendar, sessions, pending, cutoff, s)
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    write_json(output / 'audit.json', audit)
    execution_audit = {**audit, '_empty': evidence_sets(calendar)}
    runs, ledgers, curves, decisions = {}, {}, {}, []
    for label, settings in [('baseline', s), ('stress', replace(s, slippage_per_side_points=s.stress_slippage_per_side_points))]:
        trades, equity, decision = simulate(frame, signals, sessions, execution_audit, settings, label)
        ledgers[label], curves[label] = trades, equity
        runs[label] = dict(all=summarize(trades, equity), breakdowns=breakdowns(trades))
        decisions.append(decision)
    result = dict(strategy_version=s.strategy_version, audit=audit, signal_count=len(signals), runs=runs,
                  decision_counts={str(k): int(v) for k, v in decisions[0].status.value_counts().items()}
                  if len(decisions[0]) else {},
                  limitations=['Only available completed November sessions; not the full calendar month.',
                               'November 27 was used to formulate these rules; no independent holdout claim.',
                               'Minute OHLC cannot reconstruct actual live execution or tick ordering.'])
    write_json(output / 'metrics.json', result)
    pd.concat(ledgers.values(), ignore_index=True).to_csv(output / 'trades_all_runs.csv', index=False)
    ledgers['baseline'].to_csv(output / 'trades.csv', index=False)
    curves['baseline'].to_csv(output / 'equity.csv', index=False)
    pd.concat(decisions, ignore_index=True).to_csv(output / 'signal_decisions.csv', index=False)
    five.to_csv(output / 'five_minute_features.csv', index=False, float_format='%.17g')
    signals.to_csv(output / 'signals.csv', index=False, float_format='%.17g')
    pd.DataFrame(events).to_csv(output / 'reference_events.csv', index=False)
    write_report(output, result, frame, five, ledgers['baseline'], curves['baseline'], signals)
    return result


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, default=ROOT/'config/backtest_selloff_reclaim.ini')
    parser.add_argument('--bars-csv', type=Path)
    parser.add_argument('--calendar', type=Path)
    parser.add_argument('--protocol', type=Path)
    parser.add_argument('--output', type=Path, default=ROOT/'reports/selloff_reclaim_202611')
    args = parser.parse_args(argv)
    config = args.config.resolve()
    s = Settings(**read_config(config))
    s.validate()
    calendar_path = (args.calendar or config.parent / s.calendar).resolve()
    calendar = read_config(calendar_path)
    frame = normalize(pd.read_csv(args.bars_csv, float_precision='round_trip')) if args.bars_csv else read_snapshot(config.parent/s.db, s)
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    # Persist the protocol, settings, evidence and input BEFORE scoring anything.
    (output/'settings_snapshot.ini').write_bytes(config.read_bytes())
    (output/'calendar_snapshot.ini').write_bytes(calendar_path.read_bytes())
    replay_protocol = config.parent/'protocol_snapshot.md'
    protocol = args.protocol or (replay_protocol if args.bars_csv and replay_protocol.is_file()
                                 else ROOT/'doc/2026-11_five_minute_selloff_reclaim_backtest.md')
    (output/'protocol_snapshot.md').write_bytes(protocol.read_bytes())
    frame.to_csv(output/'input_bars.csv', index=False, float_format='%.17g', lineterminator='\n')
    write_json(output/'manifest.json', dict(
        implementation_sha256=sha(__file__), input_sha256=sha(output/'input_bars.csv'),
        dependency_sha256={name: sha(ROOT/'src'/name) for name in ['session_bars.py', 'config_io.py']},
        settings_sha256=sha(config), calendar_sha256=sha(calendar_path), protocol_sha256=sha(protocol),
        input_source=str(args.bars_csv or (config.parent/s.db).resolve()),
        python=platform.python_version(), pandas=pd.__version__, numpy=np.__version__,
        replay='conda run -n tss python src/backtest_selloff_reclaim.py --config INPUT/settings_snapshot.ini '
               '--bars-csv INPUT/input_bars.csv --calendar INPUT/calendar_snapshot.ini --output NEW_OUTPUT'))
    result = analyze(frame, calendar, s, output)
    print(json.dumps(dict(baseline=result['runs']['baseline']['all'], stress=result['runs']['stress']['all'],
                          signal_count=result['signal_count'], decision_counts=result['decision_counts']),
                     ensure_ascii=False, allow_nan=False))
    print(f'Report: {output / "report.html"}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
