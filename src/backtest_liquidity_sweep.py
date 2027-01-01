"""Offline 60m support / 15m liquidity sweep / 5m first-retest study."""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing
from dataclasses import asdict, dataclass
import hashlib
import math
from pathlib import Path
import sqlite3

import numpy as np
import pandas as pd

from backtest_selloff_reclaim import FIVE, MINUTE, ROOT, evidence_sets, normalize, protective_fill, write_json
from config_io import loads_config
from session_bars import session_anchor, session_fields
from snr_core import pine_atr, pine_rma


CODE = 'TMFR1'
FIFTEEN = 15 * MINUTE
OHLCV = {'open': 'first', 'high': 'max', 'low': 'min', 'close': 'last', 'volume': 'sum'}
SCREEN_STAGES = ('warmup', 'decline', 'sweep', 'depth', 'volume', 'support', 'pivot')


@dataclass(frozen=True)
class Rules:
    atr_length: int = 14
    decline_bars: int = 20
    decline_atr: float = 3.0
    prior_low_bars: int = 40
    sweep_atr_min: float = 0.1
    sweep_atr_max: float = 0.8
    volume_bars: int = 20
    volume_multiple: float = 1.5
    support_bars: int = 40
    support_distance_atr: float = 0.5
    pivot_side_bars: int = 2
    reclaim_bars: int = 3
    breakout_minutes: int = 60
    retest_minutes: int = 30
    retest_distance_atr: float = 0.2
    retest_volume_ratio: float = 0.7
    entry_buffer: int = 1
    stop_buffer_atr: float = 0.2
    entry_minutes: int = 15
    max_hold_minutes: int = 120
    flat_minutes: int = 5
    targets_r: tuple[int, ...] = (2, 3)
    point_value: int = 10
    slippage: int = 2
    commission: int = 20
    tax_rate: float = 0.00002


def read_minutes(path):
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as conn:
        conn.execute('PRAGMA query_only=ON')
        return pd.read_sql_query(
            'SELECT code, minute_start, open, high, low, close, volume '
            'FROM minute_bars WHERE code=? ORDER BY minute_start', conn, params=(CODE,),
        )


def session_windows(index, calendar):
    lower = pd.Timestamp(calendar['coverage_start'])
    upper = pd.Timestamp(calendar['coverage_end'])
    cutoff = index[-1] + MINUTE
    if cutoff > upper:
        raise ValueError('Snapshot extends past the verified calendar')
    observed = set()
    for stamp in index:
        if stamp >= lower:
            break
        fields = session_fields(stamp)
        if fields:
            kind, day = fields
            observed.add(session_anchor(f'{day:%Y-%m-%d} {kind}'))
    planned = {start: (start + (300 if start.hour == 8 else 840) * MINUTE, 'observed')
               for start in observed}
    for row in calendar['sessions']:
        start, end = pd.Timestamp(row['start']), pd.Timestamp(row['end'])
        if end <= index[0] or start >= cutoff:
            continue
        if start == lower and start.hour == 0:
            # The verified 00:00–05:00 segment belongs to the prior night's grid.
            start = start.normalize() - 9 * 60 * MINUTE
            basis = 'mixed' if start in observed else 'verified_tail'
        else:
            basis = 'verified'
        planned[start] = end, basis
    return sorted((start, end, basis) for start, (end, basis) in planned.items())


def build_market(frame, calendar, rules):
    minutes = frame.set_index('minute_start')[list(OHLCV)]
    cutoff = minutes.index[-1] + MINUTE
    evidence = evidence_sets(calendar).get(CODE, set())
    audit, paths = [], {}
    candles = {5: [], 15: [], 60: []}
    for start, end, basis in session_windows(minutes.index, calendar):
        grid = pd.date_range(start, end, freq=MINUTE, inclusive='left')
        window = minutes.loc[start:end - MINUTE].reindex(grid)
        observed = window.open.notna()
        known_empty = ~observed & grid.isin(evidence)
        unknown = ~observed & ~known_empty
        kind = 'day' if start.hour == 8 else 'night'
        flat_at = end - rules.flat_minutes * MINUTE
        actual = window.loc[observed]
        if unknown.any():
            status = 'pending_session' if end > cutoff else 'unknown_minutes'
        elif actual.empty or actual.index[-1] < flat_at:
            status = 'no_flat_price'
        else:
            status = 'scorable'
            paths[start] = (actual, flat_at)
        audit.append(dict(session=start, end=end, kind=kind, calendar=basis, expected=len(grid),
                          observed=int(observed.sum()), confirmed_empty=int(known_empty.sum()),
                          unknown=int(unknown.sum()), status=status))

        for size, parts in candles.items():
            interval = size * MINUTE
            buckets = window.resample(interval, origin=start)
            bars = buckets.agg(OHLCV)
            bars['unknown'] = unknown.resample(interval, origin=start).max()
            bars['session'] = start
            bars['start'] = bars.index
            bars['close_at'] = bars.index + interval
            # Preserve gap rows for resetting history, and omit buckets still forming.
            bars = bars.loc[bars.close_at.le(min(end, cutoff))]
            columns = list(OHLCV)
            bars.loc[bars.unknown | bars.open.isna(), columns] = np.nan
            parts.append(bars)
    return (pd.DataFrame(audit), paths,
            {size: pd.concat(parts).reset_index(drop=True) for size, parts in candles.items()})


def valid_bars(bars):
    result = bars.assign(segment=bars.unknown.cumsum())
    return result.loc[result.open.notna()].reset_index(drop=True)


def features_15(bars, rules):
    bars = valid_bars(bars)
    for _, part in bars.groupby('segment', sort=False):
        idx = part.index
        bars.loc[idx, 'atr'] = pine_atr(part, rules.atr_length).shift()
        bars.loc[idx, 'prior_high'] = part.high.shift().rolling(rules.decline_bars).max()
        bars.loc[idx, 'prior_low'] = part.low.shift().rolling(rules.prior_low_bars).min()
        mean_volume = part.volume.shift().rolling(rules.volume_bars).mean().replace(0, np.nan)
        bars.loc[idx, 'relative_volume'] = part.volume / mean_volume
        change = part.close.diff()
        gains = pine_rma(change.clip(lower=0), rules.atr_length)
        losses = pine_rma(-change.clip(upper=0), rules.atr_length)
        bars.loc[idx, 'rsi14'] = 100 * gains / (gains + losses)
        high_volume_bear = ((part.open - part.close >= bars.loc[idx, 'atr'])
                            & (part.close - part.low <= 0.2 * (part.high - part.low))
                            & (bars.loc[idx, 'relative_volume'] >= rules.volume_multiple))
        bars.loc[idx, 'prior_two_heavy_bear'] = high_volume_bear.shift(1, fill_value=False) & (
            high_volume_bear.shift(2, fill_value=False))
    return bars


def pivots(bars, price, side_bars):
    """Record a center only when all its right-side bars have closed."""
    result = bars.copy()
    is_pivot = pd.Series(True, index=bars.index)
    compare = pd.Series.lt if price == 'low' else pd.Series.gt
    for offset in range(1, side_bars + 1):
        for shift in (-offset, offset):
            is_pivot &= compare(bars[price], bars[price].shift(shift))
            is_pivot &= bars.segment.eq(bars.segment.shift(shift))
    result['confirmed_at'] = bars.close_at.shift(-side_bars).where(is_pivot)
    return result


def screen_sweeps(fifteen, supports, swings, rules):
    """Create a funnel row for each complete 15m candle using only known references."""
    rows = []
    for bar in fifteen.itertuples():
        event = dict(session=bar.session, sweep_start=bar.start, sweep_at=bar.close_at,
                     sweep_low=bar.low, sweep_close=bar.close, atr15=bar.atr, prior_low=bar.prior_low,
                     prior_high=bar.prior_high, sweep_volume_ratio=bar.relative_volume,
                     sweep_rsi14=bar.rsi14, prior_two_heavy_bear=bar.prior_two_heavy_bear,
                     decline_atr=np.nan, penetration_atr=np.nan)
        rows.append(event)
        event['screen_status'] = 'warmup'
        if not math.isfinite(bar.prior_low) or not math.isfinite(bar.atr) or bar.atr <= 0:
            continue
        event['decline_atr'] = (bar.prior_high - bar.low) / bar.atr
        event['penetration_atr'] = (bar.prior_low - bar.low) / bar.atr
        event['screen_status'] = 'decline'
        if event['decline_atr'] < rules.decline_atr:
            continue
        event['screen_status'] = 'sweep'
        if bar.low >= bar.prior_low:
            continue
        event['screen_status'] = 'depth'
        if not rules.sweep_atr_min <= event['penetration_atr'] <= rules.sweep_atr_max:
            continue
        trailing = fifteen.iloc[bar.Index - rules.prior_low_bars:bar.Index]
        prior_bar = trailing.loc[trailing.low.eq(bar.prior_low)].iloc[-1]
        event.update(prior_low_at=prior_bar.close_at, prior_low_rsi14=prior_bar.rsi14)
        event['screen_status'] = 'volume'
        if not bar.relative_volume >= rules.volume_multiple:
            continue
        event['screen_status'] = 'support'
        end = supports.close_at.searchsorted(bar.start, side='right')
        recent = supports.iloc[max(0, end - rules.support_bars):end]
        if recent.empty:
            continue
        distances = (recent.low - bar.prior_low).abs()
        eligible = recent.loc[recent.confirmed_at.le(bar.start)
                              & recent.segment.eq(recent.segment.iat[-1])
                              & distances.le(rules.support_distance_atr * bar.atr)]
        if eligible.empty:
            continue
        support = eligible.loc[distances[eligible.index].eq(distances[eligible.index].min())].iloc[-1]
        event.update(support_start=support.start, support_confirmed_at=support.confirmed_at,
                     support_price=support.low, support_distance_atr=abs(support.low - bar.prior_low) / bar.atr)
        event['screen_status'] = 'pivot'
        end = swings.close_at.searchsorted(bar.start, side='right')
        history = swings.iloc[:end]
        if history.empty:
            continue
        confirmed = history.loc[history.confirmed_at.le(bar.start)
                                & history.segment.eq(history.segment.iat[-1])]
        if confirmed.empty:
            continue
        pivot = confirmed.iloc[-1]
        event.update(pivot_start=pivot.start, pivot_confirmed_at=pivot.confirmed_at, pivot_price=pivot.high,
                     screen_status='eligible')
    return rows


def follow_pattern(event, bar, previous_close, candle_15, rules):
    """Update an activated pattern using this close. Return an end status, if any."""
    at = bar.close_at
    if bar.unknown:
        return 'unknown_gap'

    if 'reclaim_at' not in event:
        deadline = event['sweep_at'] + (rules.reclaim_bars - 1) * FIFTEEN
        if candle_15 is not None and candle_15.close >= event['prior_low'] and at <= deadline:
            event.update(reclaim_at=at, reclaim_volume_ratio=candle_15.relative_volume, _volume_sum=0.0, _bars=0)
            return None
        if candle_15 is not None and at > event['sweep_at']:
            event['below_floor_closes'] += 1
        return 'reclaim_expired' if at >= deadline else None

    if bar.low < event['sweep_low']:
        return 'new_sweep_low'
    if 'breakout_at' not in event:
        deadline = event['reclaim_at'] + rules.breakout_minutes * MINUTE
        if not math.isnan(bar.close):
            event['_volume_sum'] += bar.volume
            event['_bars'] += 1
            pivot = event['pivot_price']
            if previous_close <= pivot < bar.close and at <= deadline:
                event.update(breakout_at=at, breakout_mean_volume=event['_volume_sum'] / event['_bars'],
                             _volume_sum=0.0, _bars=0)
                return None
        return 'breakout_expired' if at >= deadline else None

    deadline = event['breakout_at'] + rules.retest_minutes * MINUTE
    if not math.isnan(bar.close) and at <= deadline:
        pivot = event['pivot_price']
        touches = bar.low <= pivot + rules.retest_distance_atr * event['atr15']
        if 'retest_start' in event or bar.close < previous_close or touches:
            event.setdefault('retest_start', bar.start)
            event['retest_low'] = min(event.get('retest_low', math.inf), bar.low)
            event['_volume_sum'] += bar.volume
            event['_bars'] += 1
        if touches:
            average = event['_volume_sum'] / event['_bars']
            breakout_volume = event['breakout_mean_volume']
            event.update(retest_at=at, retest_mean_volume=average,
                         retest_volume_ratio=average / breakout_volume if breakout_volume else np.nan)
            if bar.close < pivot:
                return 'retest_closed_below_pivot'
            if not average < rules.retest_volume_ratio * breakout_volume:
                return 'retest_volume_too_high'
            event.update(setup_at=at, trigger=math.ceil(bar.high + rules.entry_buffer),
                         stop=math.floor(event['retest_low'] - rules.stop_buffer_atr * event['atr15']))
            return 'setup'
    return 'retest_expired' if at >= deadline else None


def scan_patterns(five, fifteen, candidates, audit, rules):
    higher = {bar.close_at: bar for bar in fifteen.itertuples()}
    by_available = {event['sweep_at']: event for event in candidates
                    if event['screen_status'] == 'eligible'}
    ends = dict(zip(audit.session, audit.end))
    for session, bars in five.groupby('session', sort=False):
        active, previous_close = None, np.nan
        last_at = session
        for bar in bars.itertuples():
            at = last_at = bar.close_at
            closed_15 = higher.get(at)
            if active is not None:
                status = follow_pattern(active, bar, previous_close, closed_15, rules)
                if status:
                    active.update(pattern_status=status, resolved_at=at)
                    active = None
            candidate = by_available.get(at)
            if candidate is not None:
                if active is not None:
                    candidate.update(pattern_status='pattern_in_progress', resolved_at=at)
                else:
                    active = candidate
                    active.update(activated_at=at, below_floor_closes=int(closed_15.close < active['prior_low']))
                    follow_pattern(active, bar, previous_close, closed_15, rules)
            if bar.unknown:
                previous_close = np.nan
            elif not math.isnan(bar.close):
                previous_close = bar.close
        if active is not None:
            status = 'session_end' if last_at >= ends[session] else 'snapshot_end'
            active.update(pattern_status=status, resolved_at=last_at)
    return candidates


def seek_entry(setup, bars, flat_at, rules):
    start, trigger, stop = setup['setup_at'], setup['trigger'], setup['stop']
    deadline = min(start + rules.entry_minutes * MINUTE, flat_at)
    for bar in bars.loc[start:deadline - MINUTE].itertuples():
        at = bar.Index
        if bar.open <= stop:
            return at, None, 'invalidated_at_open'
        if bar.open >= trigger:
            return at, bar.open, 'open'
        if bar.high >= trigger:
            return at, trigger, 'intraminute'
        if bar.low <= stop:
            return at, None, 'invalidated_before_entry'
    return deadline, None, 'entry_expired'


def close_trade(bars, at, opened, raw_entry, stop, flat_at, multiple, rules):
    entry = raw_entry + rules.slippage
    risk = entry - stop
    target = math.ceil(entry + multiple * risk)
    position = dict(stop=stop, target=target)
    deadline = min(at + rules.max_hold_minutes * MINUTE, flat_at)
    for bar in bars.loc[at:].itertuples():
        minute = bar.Index
        if minute == at and not opened:
            # The minute's open preceded the entry. If both levels traded, use the stop.
            result = (stop, 'stop') if bar.low <= stop else (
                (target, 'target') if bar.high >= target else None)
        else:
            result = protective_fill(position, bar, at_open=True)
            if result is None and minute >= deadline:
                result = bar.open, 'session_cutoff' if deadline == flat_at else 'time_limit'
            if result is None:
                result = protective_fill(position, bar)
        if result is not None:
            raw_exit, reason = result
            break
    else:
        raise AssertionError('Scorable session has no exit price')

    exit_price = raw_exit - rules.slippage
    tax = sum(math.floor(price * rules.point_value * rules.tax_rate + 0.5)
              for price in (entry, exit_price))
    commission = 2 * rules.commission
    net = (exit_price - entry) * rules.point_value - commission - tax
    return dict(entry_at=at, raw_entry=raw_entry, entry_price=entry,
                entry_precision='minute_open' if opened else 'within_minute',
                exit_at=minute, raw_exit=raw_exit, exit_price=exit_price, exit_reason=reason,
                exit_precision='within_minute' if reason in ('stop', 'target') else 'minute_open',
                target=target, risk_points=risk, commission_ntd=commission, tax_ntd=tax,
                slippage_ntd=2 * rules.slippage * rules.point_value, net_ntd=net,
                net_points=net / rules.point_value, net_r=net / (risk * rules.point_value))


ID_FIELDS = ['session', 'kind', 'sweep_at', 'reclaim_at', 'breakout_at', 'setup_at', 'trigger', 'stop']
DECISION_FIELDS = [*ID_FIELDS, 'target_r', 'order_status', 'order_resolved_at']
TRADE_FIELDS = [
    *ID_FIELDS, 'target_r', 'entry_at', 'entry_precision', 'raw_entry', 'entry_price', 'exit_at',
    'exit_precision', 'exit_reason', 'raw_exit', 'exit_price', 'target', 'risk_points',
    'commission_ntd', 'tax_ntd', 'slippage_ntd', 'net_ntd', 'net_points', 'net_r',
]


def fill_setups(events, paths, rules):
    decisions, trades = [], []
    for multiple in rules.targets_r:
        pending_through, last_exit, prior_session = None, None, None
        for event in events:
            if event.get('pattern_status') != 'setup':
                continue
            session, start = event['session'], event['setup_at']
            if session != prior_session:
                pending_through, last_exit, prior_session = None, None, session
            row = {key: event[key] for key in ID_FIELDS}
            row['target_r'] = multiple
            decision = dict(row, order_resolved_at=start)
            decisions.append(decision)
            if session not in paths:
                decision['order_status'] = 'unscorable_session'
                continue
            bars, flat_at = paths[session]
            if start >= flat_at:
                decision['order_status'] = 'after_entry_cutoff'
            elif last_exit is not None and start <= last_exit:
                decision['order_status'] = 'position_open_or_exited_this_minute'
            elif pending_through is not None and start <= pending_through:
                decision['order_status'] = 'entry_order_pending'
            else:
                at, raw_entry, reason = seek_entry(event, bars, flat_at, rules)
                decision.update(order_status=reason if raw_entry is None else 'filled', order_resolved_at=at)
                pending_through = at - MINUTE if reason == 'entry_expired' else at
                if raw_entry is not None:
                    trade = close_trade(bars, at, reason == 'open', raw_entry, event['stop'],
                                        flat_at, multiple, rules)
                    trades.append(dict(row, **trade))
                    last_exit = trade['exit_at']
    return pd.DataFrame(decisions, columns=DECISION_FIELDS), pd.DataFrame(trades, columns=TRADE_FIELDS)


def replay(frame, calendar, rules):
    audit, paths, candles = build_market(frame, calendar, rules)
    fifteen = features_15(candles[15], rules)
    supports = pivots(valid_bars(candles[60]), 'low', rules.pivot_side_bars)
    swings = pivots(valid_bars(candles[5]), 'high', rules.pivot_side_bars)
    candidates = screen_sweeps(fifteen, supports, swings, rules)
    events = scan_patterns(candles[5], fifteen, candidates, audit, rules)
    kinds = dict(zip(audit.session, audit.kind))
    for event in events:
        event['kind'] = kinds[event['session']]
        event['scorable'] = event['session'] in paths
    decisions, trades = fill_setups(events, paths, rules)
    visible = [{k: v for k, v in event.items() if not k.startswith('_')} for event in events]
    return audit, visible, decisions, trades


def summarize(trades, decisions):
    net = trades.net_ntd.to_numpy(dtype=float)
    equity = np.r_[0.0, net.cumsum()]
    wins, losses = net[net > 0], net[net < 0]
    return dict(trades=len(net), wins=len(wins), losses=len(losses),
                win_rate=len(wins) / len(net) if len(net) else None,
                net_ntd=float(net.sum()), net_points=float(trades.net_points.sum()),
                avg_net_r=float(trades.net_r.mean()) if len(net) else None,
                profit_factor=float(wins.sum() / -losses.sum()) if len(losses) else None,
                max_closed_drawdown_ntd=float((np.maximum.accumulate(equity) - equity).max()),
                exits=dict(Counter(trades.exit_reason)), orders=dict(Counter(decisions.order_status)))


def aggregate(events, decisions, trades, rules):
    result = {}
    for kind in ('all', 'day', 'night'):
        seen = [event for event in events if event['scorable'] and kind in ('all', event['kind'])]
        screens = Counter(event['screen_status'] for event in seen)
        remaining = len(seen)
        funnel = {'closed_15m': remaining}
        for gate in SCREEN_STAGES:
            remaining -= screens[gate]
            funnel[f'passed_{gate}'] = remaining
        funnel.update(activated=sum('activated_at' in event for event in seen),
                      reclaimed=sum('reclaim_at' in event for event in seen),
                      broke_structure=sum('breakout_at' in event for event in seen),
                      first_retest=sum('retest_at' in event for event in seen),
                      setups=sum('setup_at' in event for event in seen))
        part = trades if kind == 'all' else trades.loc[trades.kind.eq(kind)]
        attempts = decisions if kind == 'all' else decisions.loc[decisions.kind.eq(kind)]
        result[kind] = dict(
            funnel=funnel, screen_outcomes=dict(screens),
            pattern_outcomes=dict(Counter(event['pattern_status'] for event in seen if 'pattern_status' in event)),
            runs={str(multiple): summarize(part.loc[part.target_r.eq(multiple)],
                                          attempts.loc[attempts.target_r.eq(multiple)])
                  for multiple in rules.targets_r},
        )
    return result


def write_report(output, summary):
    market, results = summary['market'], summary['results']
    report_path = output.resolve()
    if report_path.is_relative_to(ROOT):
        report_path = report_path.relative_to(ROOT)
    lines = [
        '# 60 分支撐、15 分掃低、5 分反轉回測',
        '',
        f"TMFR1 全歷史快照共有 {market['minute_rows']:,} 根 1 分 K，"
        f"從 {market['first_minute']} 至 {market['last_minute']}（台北時間）。"
        f"評分時段共 {market['scorable_sessions']} 個，其中日盤 {market['day_sessions']}、"
        f"夜盤 {market['night_sessions']}。",
        '',
        '| 時段 | 目標 | 訊號 | 成交 | 勝率 | 淨點數 | 淨損益（NT$） | 平均淨 R | 獲利因子 | 最大已平倉回撤（NT$） |',
        '|---|---|---:|---:|---:|---:|---:|---:|---:|---:|',
    ]
    labels = {'all': '合計', 'day': '日盤', 'night': '夜盤'}
    for kind, part in results.items():
        for target, row in part['runs'].items():
            rate = '—' if row['win_rate'] is None else f"{row['win_rate']:.2%}"
            factor = '—' if row['profit_factor'] is None else f"{row['profit_factor']:.2f}"
            avg_r = '—' if row['avg_net_r'] is None else f"{row['avg_net_r']:+.2f}"
            lines.append(f"| {labels[kind]} | {target}R | {part['funnel']['setups']} | {row['trades']} | "
                         f"{rate} | {row['net_points']:+,.1f} | {row['net_ntd']:+,.0f} | {avg_r} | "
                         f"{factor} | {row['max_closed_drawdown_ntd']:,.0f} |")

    stages = {
        'closed_15m': '已收定 15 分 K', 'passed_warmup': '已暖機', 'passed_decline': '跌幅達 3 ATR',
        'passed_sweep': '跌破前 40 根低點', 'passed_depth': '跌破深度符合',
        'passed_volume': '掃低放量', 'passed_support': '符合 60 分 K 支撐',
        'passed_pivot': '有事前確認的 5 分 K 波段高點', 'activated': '開始追蹤',
        'reclaimed': '限時收復前低', 'broke_structure': '收盤突破波段高點',
        'first_retest': '首次碰到回測區', 'setups': '縮量回測成立',
    }
    lines.extend(['', '## 各階段通過數', '',
                  '| 階段 | 合計 | 日盤 | 夜盤 |', '|---|---:|---:|---:|'])
    for key, label in stages.items():
        counts = [f"{results[kind]['funnel'][key]:,}" for kind in labels]
        lines.append(f"| {label} | {' | '.join(counts)} |")
    lines.extend([
        '', '## 規則與資料邊界', '',
        '- 60 分與 5 分波段轉折採左右各兩根，兩根右側 K 收定後才可用；支撐與波段高點皆在掃低前鎖定。'
        '掃低放量、快速收復、結構突破及第一次縮量回測依序判定。突破段從收復後第一根 5 分 K 起算。',
        '- 進場門檻為訊號 K 高點加 1 點，有效 15 分鐘。停損為回測最低價下方 0.2 倍掃低前 ATR。'
        '最多持倉 120 分鐘，最晚於該時段收盤前 5 分鐘平倉。分鐘內順序不明時採停損優先。',
        '- 每次一口，每點以 NT$10 換算。每邊扣 2 點不利滑價、NT$20 手續費，另按模擬成交價 × NT$10 × '
        '0.00002 四捨五入估算期交稅。回撤按已平倉損益計算。',
        '- 10/28 前依本機觀察到的時段檢查分鐘覆蓋，之後使用專案日曆。'
        '未知缺口中斷暖機，該時段不計交易。只在完整分鐘覆蓋下聚合，不補造無成交價格。',
        '- 訊號表可檢查連續放量長黑、前低下方收盤次數、掃低與前低的 RSI、反彈及回測量價、'
        '回測是否跌回突破位。未使用經濟數據公布時間作篩選。',
        '', '## 重現', '',
        '在專案根目錄使用 `tss` 環境，指定新的輸出目錄。', '',
        '```powershell',
        'conda run -n tss python src/backtest_liquidity_sweep.py '
        f'--input-bars "{report_path.as_posix()}/input_bars.csv.gz" '
        f'--calendar "{report_path.as_posix()}/calendar_snapshot.ini" '
        '--output out/liquidity_sweep_replay',
        '```', '',
        '[逐筆交易](trades.csv) · [逐階段訊號與診斷](events.csv) · '
        '[委託模擬結果](orders.csv) · [時段覆蓋](sessions.csv) · [數字與參數](summary.json)', '',
    ])
    (output / 'report.md').write_text('\n'.join(lines), encoding='utf-8')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group()
    source.add_argument('--database', type=Path, default=ROOT / 'data/tmf.db')
    source.add_argument('--input-bars', type=Path)
    parser.add_argument('--calendar', type=Path, default=ROOT / 'config/market_calendar.ini')
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()

    raw = (pd.read_csv(args.input_bars, float_precision='round_trip') if args.input_bars
           else read_minutes(args.database))
    frame = normalize(raw.loc[raw.code.eq(CODE)])
    if frame.empty:
        raise ValueError(f'No {CODE} minutes in the supplied source')
    calendar_bytes = args.calendar.read_bytes()
    calendar = loads_config(calendar_bytes.decode('utf-8-sig'), args.calendar)
    rules = Rules()
    audit, events, decisions, trades = replay(frame, calendar, rules)
    scorable = audit.loc[audit.status.eq('scorable')]
    summary = dict(
        market=dict(code=CODE, timezone='Asia/Taipei', minute_rows=len(frame),
                    first_minute=frame.minute_start.iloc[0], last_minute=frame.minute_start.iloc[-1],
                    scorable_sessions=len(scorable), day_sessions=int(scorable.kind.eq('day').sum()),
                    night_sessions=int(scorable.kind.eq('night').sum()),
                    session_status=dict(Counter(audit.status))),
        rules=asdict(rules), results=aggregate(events, decisions, trades, rules),
        input_csv_sha256=hashlib.sha256(frame.to_csv(index=False).encode()).hexdigest(),
        calendar_sha256=hashlib.sha256(calendar_bytes).hexdigest(),
    )
    args.output.mkdir(parents=True, exist_ok=False)
    frame.to_csv(args.output / 'input_bars.csv.gz', index=False, compression={'method': 'gzip', 'mtime': 0})
    (args.output / 'calendar_snapshot.ini').write_bytes(calendar_bytes)
    audit.to_csv(args.output / 'sessions.csv', index=False)
    pd.DataFrame(events).to_csv(args.output / 'events.csv', index=False)
    decisions.to_csv(args.output / 'orders.csv', index=False)
    trades.to_csv(args.output / 'trades.csv', index=False)
    write_json(args.output / 'summary.json', summary)
    write_report(args.output, summary)
    print(f'Wrote {len(events)} screen rows and {len(trades)} trade rows to {args.output}')


if __name__ == '__main__':
    main()
