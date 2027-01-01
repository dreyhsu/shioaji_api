"""Replay the December 2026 four-candle reversal study using local minute bars."""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing
import hashlib
import math
from pathlib import Path
import sqlite3

import pandas as pd

from backtest_selloff_reclaim import FIVE, MINUTE, ROOT, evidence_sets, normalize, write_json
from config_io import loads_config
from session_bars import minute_bars_to_interval


WINDOWS = {
    'range_1': ('2026-12-03 08:45', '2026-12-16 09:00'),
    'range_2': ('2026-12-16 08:45', '2026-12-19 05:00'),
}
SIGNAL_CODE = 'TMFR1'
MONTHS = ('TMFL6', 'TMFA7')
ROLL = pd.Timestamp('2026-12-16 08:45')
STOP_BUFFER = 1
TARGET_R = 2
HOLD_MINUTES = 45
FLAT_MINUTES = 5
SLIPPAGE = 2
COMMISSION = 20
POINT_VALUE = 10
TAX_RATE = 0.00002
RUNS = {'long_only': (1,), 'short_only': (-1,), 'combined': (1, -1)}
LABELS = {'long_only': '只做多', 'short_only': '只做空', 'combined': '多空共用一個倉位'}
SIGNAL_FIELDS = ['range', 'session', 'contract', 'pattern_start', 'signal_at', 'side']
DECISION_FIELDS = [*SIGNAL_FIELDS, 'run', 'status']
TRADE_FIELDS = [
    *SIGNAL_FIELDS, 'run', 'entry_at', 'exit_at', 'exit_minute', 'exit_precision', 'exit_reason',
    'raw_entry', 'entry_price', 'raw_exit', 'exit_price', 'stop', 'target', 'risk_points',
    'slippage_ntd', 'commission_ntd', 'tax_ntd', 'net_ntd', 'net_points',
]


def read_minutes(db):
    start = pd.Timestamp(WINDOWS['range_1'][0])
    end = pd.Timestamp(WINDOWS['range_2'][1])
    with closing(sqlite3.connect(db.resolve().as_uri() + '?mode=ro', uri=True)) as conn:
        conn.execute('PRAGMA query_only=ON')
        return pd.read_sql_query(
            'SELECT code, minute_start, open, high, low, close, volume FROM minute_bars '
            'WHERE code IN (?,?,?) AND minute_start>=? AND minute_start<? '
            'ORDER BY code, minute_start',
            conn, params=(SIGNAL_CODE, *MONTHS, str(start), str(end)),
        )


def contract_for(session_start):
    return MONTHS[0] if session_start < ROLL else MONTHS[1]


def find_flips(bars, expected, empty, anchor):
    """Return (first candle open, fourth candle close, direction) for each pattern."""
    candles = minute_bars_to_interval(bars.reset_index(), 5).set_index('bar_start')
    starts = pd.date_range(anchor, expected[-1] + MINUTE, freq=FIVE, inclusive='left')
    coverage = pd.Series(expected.isin(bars.index) | expected.isin(empty), index=expected)
    covered = coverage.resample(FIVE, origin=anchor).sum().reindex(starts).eq(5)
    body = (candles.close - candles.open).reindex(starts).where(covered)
    previous = body.shift().rolling(3)
    longs = body.gt(0) & previous.max().lt(0)
    shorts = body.lt(0) & previous.min().gt(0)
    sides = longs.astype(int) - shorts.astype(int)
    return [(stamp - 3 * FIVE, stamp + FIVE, side)
            for stamp, side in sides.items() if side]


def replay_exit(bars, entry, end, flat_at, side, stop, target):
    deadline = min(entry + HOLD_MINUTES * MINUTE, flat_at)
    for stamp, bar in bars.loc[entry:].iterrows():
        if (bar.open - stop) * side <= 0:
            return stamp, stamp, 'minute_open', 'stop_gap', bar.open
        if (bar.open - target) * side >= 0:
            return stamp, stamp, 'minute_open', 'target_gap', target
        if stamp >= deadline:
            reason = 'session_cutoff' if deadline == flat_at else 'time_limit'
            return stamp, stamp, 'minute_open', reason, bar.open
        adverse, favorable = (bar.low, bar.high) if side == 1 else (bar.high, bar.low)
        if (adverse - stop) * side <= 0:
            return stamp, stamp, 'within_minute', 'stop', stop
        if (favorable - target) * side >= 0:
            return stamp, stamp, 'within_minute', 'target', target
    if end <= flat_at:
        last_minute = bars.index[-1]
        return last_minute + MINUTE, last_minute, 'minute_close', 'range_cutoff', bars.close.iat[-1]
    raise AssertionError('Scorable session has no exit price')


def fill_trade(signal, bars, end, flat_at, run):
    entry, side = signal['signal_at'], signal['side']
    structure = bars.loc[signal['pattern_start']:entry - MINUTE]
    if structure.empty:
        return None, 'no_stop_reference_price'
    if side == 1:
        stop = math.floor(structure.low.min() - STOP_BUFFER)
    else:
        stop = math.ceil(structure.high.max() + STOP_BUFFER)
    raw_entry = bars.at[entry, 'open']
    if (raw_entry - stop) * side <= 0:
        return None, 'opened_through_stop'

    entry_price = raw_entry + side * SLIPPAGE
    risk = (entry_price - stop) * side
    target = entry_price + side * TARGET_R * risk
    target = math.ceil(target) if side == 1 else math.floor(target)
    exit_at, exit_minute, precision, reason, raw_exit = replay_exit(
        bars, entry, end, flat_at, side, stop, target,
    )
    exit_price = raw_exit - side * SLIPPAGE
    tax = sum(math.floor(price * POINT_VALUE * TAX_RATE + 0.5)
              for price in (entry_price, exit_price))
    net = (exit_price - entry_price) * side * POINT_VALUE - 2 * COMMISSION - tax
    return dict(
        **signal, run=run, entry_at=entry, exit_at=exit_at, exit_minute=exit_minute,
        exit_precision=precision, exit_reason=reason, raw_entry=raw_entry, entry_price=entry_price,
        raw_exit=raw_exit, exit_price=exit_price, stop=stop, target=target, risk_points=risk,
        slippage_ntd=2 * SLIPPAGE * POINT_VALUE, commission_ntd=2 * COMMISSION, tax_ntd=tax,
        net_ntd=net, net_points=net / POINT_VALUE,
    ), 'filled'


def replay_session(signals, bars, end, flat_at, scorable, run):
    decisions, trades = [], []
    busy_through = None
    for signal in signals:
        if signal['side'] not in RUNS[run]:
            continue
        entry = signal['signal_at']
        if entry >= min(end, flat_at):
            status = 'after_entry_cutoff'
        elif not scorable:
            status = 'unscorable_execution_session'
        elif busy_through is not None and entry <= busy_through:
            status = 'position_open_or_exited_this_minute'
        elif entry not in bars.index:
            status = 'no_entry_price'
        else:
            trade, status = fill_trade(signal, bars, end, flat_at, run)
            if trade:
                trades.append(trade)
                busy_through = trade['exit_minute']
        decisions.append(dict(**signal, run=run, status=status))
    return decisions, trades


def replay(frame, calendar):
    by_code = {code: frame.loc[frame.code.eq(code)].set_index('minute_start')
               for code in (SIGNAL_CODE, *MONTHS)}
    evidence = evidence_sets(calendar)
    sessions = sorted((pd.Timestamp(row['start']), pd.Timestamp(row['end']))
                      for row in calendar['sessions'])
    coverage, decisions, trades = [], [], []
    for name, (start, end) in WINDOWS.items():
        start, end = pd.Timestamp(start), pd.Timestamp(end)
        if not pd.Timestamp(calendar['coverage_start']) <= start < end <= pd.Timestamp(
                calendar['coverage_end']):
            raise ValueError(f'{name} extends beyond the verified calendar')
        for anchor, session_end in sessions:
            left, right = max(start, anchor), min(end, session_end)
            if left >= right:
                continue
            expected = pd.date_range(left, right, freq=MINUTE, inclusive='left')
            code = contract_for(anchor)
            signal_bars = by_code[SIGNAL_CODE].loc[left:right - MINUTE]
            fill_bars = by_code[code].loc[left:right - MINUTE]
            flat_at = session_end - FLAT_MINUTES * MINUTE
            unknown_counts = {}
            for role, product, bars in [('signal', SIGNAL_CODE, signal_bars),
                                        ('execution', code, fill_bars)]:
                missing = set(expected.difference(bars.index))
                known = missing & evidence.get(product, set())
                unknown_counts[role] = len(missing - known)
                coverage.append(dict(range=name, session=anchor, start=left, end=right, role=role,
                                     code=product, expected=len(expected), observed=len(bars),
                                     confirmed_empty=len(known), unknown=unknown_counts[role]))
            scorable = not unknown_counts['execution'] and not fill_bars.empty and (
                right <= flat_at or fill_bars.index[-1] >= flat_at)
            signals = [dict(range=name, session=anchor, contract=code, pattern_start=first,
                            signal_at=closed, side=side)
                       for first, closed, side in find_flips(
                           signal_bars, expected, evidence.get(SIGNAL_CODE, set()), anchor)]
            for run in RUNS:
                attempts, fills = replay_session(signals, fill_bars, right, flat_at, scorable, run)
                decisions.extend(attempts)
                trades.extend(fills)
    return (pd.DataFrame(coverage), pd.DataFrame(decisions, columns=DECISION_FIELDS),
            pd.DataFrame(trades, columns=TRADE_FIELDS))


def summarize(trades):
    net = trades.net_ntd.astype(float)
    wins, losses = net[net > 0], net[net < 0]
    equity = net.cumsum()
    drawdown = equity.cummax().clip(lower=0) - equity
    return dict(trades=len(net), wins=len(wins), losses=len(losses),
                win_rate=len(wins) / len(net) if len(net) else None,
                net_points=float(net.sum()) / POINT_VALUE, net_ntd=float(net.sum()),
                profit_factor=float(wins.sum() / -losses.sum()) if len(losses) else None,
                max_closed_drawdown_ntd=float(drawdown.max()) if len(net) else 0.0,
                exits=dict(Counter(trades.exit_reason)))


def write_report(output, summary):
    output_path = output.resolve()
    if output_path.is_relative_to(ROOT):
        output_path = output_path.relative_to(ROOT)
    lines = [
        '# 5 分 K 三黑翻紅、三紅翻黑回測', '',
        '以 TMFR1 的四根相鄰收定 5 分 K 判定方向。第四根收定後以月份合約下一分鐘開盤模擬成交。'
        '12/16 08:45 從 TMFL6 切換至 TMFA7。兩段均以台北時間計算，各自從空倉開始。', '',
        '| 區間（台北時間） | 策略 | 訊號 | 成交 | 勝率 | 淨點數 | 淨損益（NT$） | 獲利因子 | 最大已平倉回撤（NT$） |',
        '|---|---|---:|---:|---:|---:|---:|---:|---:|',
    ]
    for name, window in summary['ranges'].items():
        bounds = ' 至 '.join(WINDOWS[name])
        for run, result in window['runs'].items():
            rate = '—' if result['win_rate'] is None else f"{result['win_rate']:.2%}"
            factor = '—' if result['profit_factor'] is None else f"{result['profit_factor']:.2f}"
            lines.append(
                f"| {bounds} | {LABELS[run]} | {result['signals']} | {result['trades']} | "
                f"{rate} | {result['net_points']:+,.1f} | {result['net_ntd']:+,.0f} | {factor} | "
                f"{result['max_closed_drawdown_ntd']:,.0f} |"
            )
    lines += ['', '## 行情與成交假設', '']
    for window in summary['ranges'].values():
        signal = window['coverage']['signal']
        execution = window['coverage']['execution']
        lines.append(f"- {window['start']} 至 {window['end']} 共 {window['sessions']} 個完整或部分時段，"
                     f"應有 {signal['expected']:,} 分鐘。訊號及成交商品的未知缺分鐘分別為 "
                     f"{signal['unknown']} 和 {execution['unknown']}。")
    lines += [
        '- 每次一口。停損設在形態區間外 1 點，停利為 2R，最多持倉 45 分鐘，並在時段收盤前 5 分鐘平倉。'
        '區間提前結束時用區間內最後實際分鐘收盤價。分鐘內同時碰到停利及停損，按停損成交。',
        '- 每點 NT$10，每邊 2 點不利滑價、NT$20 手續費。估算期交稅按每邊成交價 × NT$10 × 0.00002 四捨五入。'
        '勝率分母含損益兩平交易。回撤按已平倉淨值計算。',
        '', '## 重現', '',
        '在專案根目錄使用 `tss` 環境，並指定新的輸出目錄。', '',
        '```powershell',
        'conda run -n tss python src/backtest_five_minute_flip.py --input-bars '
        f'"{output_path.as_posix()}/input_bars.csv.gz" --calendar '
        f'"{output_path.as_posix()}/calendar_snapshot.ini" --output "out/{output.name}_replay"',
        '```', '',
        '[逐筆成交](trades.csv) · [訊號與跳過原因](decisions.csv) · '
        '[行情覆蓋](coverage.csv) · [參數與績效明細](summary.json)', '',
    ]
    (output / 'report.md').write_text('\n'.join(lines), encoding='utf-8')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group()
    source.add_argument('--database', type=Path, default=ROOT / 'data/tmf.db')
    source.add_argument('--input-bars', type=Path, help='Replay a saved minute-bar snapshot')
    parser.add_argument('--calendar', type=Path, default=ROOT / 'config/market_calendar.ini')
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()

    raw = (pd.read_csv(args.input_bars, float_precision='round_trip')
           if args.input_bars else read_minutes(args.database))
    frame = normalize(raw)
    if frame.empty:
        raise ValueError('No minute bars in either backtest range')
    calendar_bytes = args.calendar.read_bytes()
    calendar = loads_config(calendar_bytes.decode('utf-8-sig'), args.calendar)
    coverage, decisions, trades = replay(frame, calendar)

    args.output.mkdir(parents=True, exist_ok=False)
    snapshot = args.output / 'input_bars.csv.gz'
    frame.to_csv(snapshot, index=False, compression={'method': 'gzip', 'mtime': 0})
    (args.output / 'calendar_snapshot.ini').write_bytes(calendar_bytes)
    coverage.to_csv(args.output / 'coverage.csv', index=False)
    decisions.to_csv(args.output / 'decisions.csv', index=False)
    trades.to_csv(args.output / 'trades.csv', index=False)

    summary = dict(
        timezone='Asia/Taipei', input_csv_sha256=hashlib.sha256(frame.to_csv(index=False).encode()).hexdigest(),
        calendar_sha256=hashlib.sha256(calendar_bytes).hexdigest(),
        parameters=dict(signal_code=SIGNAL_CODE, execution_codes=MONTHS, rollover=ROLL, bar_minutes=5,
                        same_direction_bars=3, order_quantity=1, stop_buffer_points=STOP_BUFFER,
                        target_r=TARGET_R, max_hold_minutes=HOLD_MINUTES, flat_before_close_minutes=FLAT_MINUTES,
                        point_value_ntd=POINT_VALUE, slippage_per_side_points=SLIPPAGE,
                        commission_per_side_ntd=COMMISSION, tax_rate=TAX_RATE, tax_rounding='half_up_per_side'),
        ranges={},
    )
    for name, (start, end) in WINDOWS.items():
        window = coverage.loc[coverage['range'].eq(name)]
        results = {}
        for run in RUNS:
            fills = trades.loc[trades['range'].eq(name) & trades.run.eq(run)]
            attempts = decisions.loc[decisions['range'].eq(name) & decisions.run.eq(run)]
            results[run] = dict(**summarize(fills), signals=len(attempts),
                                decisions=dict(Counter(attempts.status)))
        summary['ranges'][name] = dict(
            start=start, end=end, sessions=int(window.session.nunique()), runs=results,
            coverage={role: part[['expected', 'observed', 'confirmed_empty', 'unknown']].sum().to_dict()
                      for role, part in window.groupby('role')},
        )
    write_json(args.output / 'summary.json', summary)
    write_report(args.output, summary)
    print(f'Wrote {len(trades)} trade rows across six runs to {args.output}')


if __name__ == '__main__':
    main()
