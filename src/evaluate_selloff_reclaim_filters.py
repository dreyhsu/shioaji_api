"""Compare two predeclared causal filters on the frozen November v1 snapshot."""
from __future__ import annotations

import argparse
from dataclasses import dataclass, replace
import html
import json
import math
from pathlib import Path

import numpy as np
import pandas as pd

import backtest_selloff_reclaim as bt
from config_io import read_config
from session_bars import minute_bars_to_interval

ROOT = Path(__file__).resolve().parent.parent
LABELS = {'original': '原版', 'trend_only': '只加十五分跌勢',
          'volume_only': '只加反轉前爆量', 'both': '兩條件都加'}


@dataclass(frozen=True)
class Filters:
    baseline_report: str = '../reports/selloff_reclaim_202611'
    trend_interval_minutes: int = 15
    trend_bars: int = 3
    trend_atr_length: int = 20
    trend_decline_atr: float = 1.5
    volume_baseline_bars: int = 20
    volume_spike_multiple: float = 2.0
    volume_green_only: bool = True
    exclude_signal_candle_volume: bool = True

    def validate(self):
        if (self.trend_interval_minutes != 15 or self.volume_green_only is not True
                or self.exclude_signal_candle_volume is not True):
            raise ValueError('This experiment supports closed 15m trends and pre-signal green volume only')
        for key in ['trend_bars', 'trend_atr_length', 'volume_baseline_bars']:
            if type(getattr(self, key)) is not int or getattr(self, key) < 2:
                raise ValueError(f'{key} must be an integer >= 2')
        for key in ['trend_decline_atr', 'volume_spike_multiple']:
            value = getattr(self, key)
            if not math.isfinite(value) or value <= 0:
                raise ValueError(f'{key} must be finite and positive')


def make_fifteen(frame, history, calendar, s, f):
    """Keep real minute counts; restart ATR only at unexplained gaps."""
    signal = frame[frame.code.eq(s.signal_code)]
    grouped = minute_bars_to_interval(signal, 15).set_index('timestamp')
    expected = [(t, str(start)) for start, end in history
                for t in pd.date_range(start, end, freq='15min', inclusive='left')]
    fifteen = grouped.reindex(pd.DatetimeIndex([t for t, _ in expected]))
    fifteen.index.name = 'timestamp'
    fifteen = fifteen.reset_index()
    fifteen['session_id'] = [sid for _, sid in expected]
    fifteen['minutes'] = fifteen.minutes.fillna(0).astype(int)
    observed = set(signal.minute_start)
    empty = bt.evidence_sets(calendar).get(s.signal_code, set()) - observed
    fifteen['confirmed_empty_minutes'] = [sum(t + n*bt.MINUTE in empty for n in range(15))
                                          for t in fifteen.timestamp]
    fifteen['coverage_minutes'] = fifteen.minutes + fifteen.confirmed_empty_minutes
    fifteen['complete'] = fifteen.coverage_minutes.eq(15) & fifteen.minutes.gt(0)
    fifteen['available_at'] = fifteen.timestamp + pd.Timedelta(minutes=15)
    seed, atr, previous_close = [], None, None
    atr_before, atr_values = [], []
    for row in fifteen.itertuples():
        if row.coverage_minutes != 15:
            seed, atr, previous_close = [], None, None
        if not row.complete:
            atr_before.append(np.nan)
            atr_values.append(np.nan)
            continue
        tr = row.high-row.low if previous_close is None else max(
            row.high-row.low, abs(row.high-previous_close), abs(row.low-previous_close))
        atr_before.append(atr if atr is not None else np.nan)
        if atr is None:
            seed.append(tr)
            if len(seed) == f.trend_atr_length:
                atr = sum(seed)/f.trend_atr_length
        else:
            atr = ((f.trend_atr_length-1)*atr+tr)/f.trend_atr_length
        atr_values.append(atr if atr is not None else np.nan)
        previous_close = row.close
    fifteen['atr_before'], fifteen['atr'] = atr_before, atr_values
    return fifteen


def complete_window(part, count, interval, session_id):
    return (len(part) == count and bool(part.complete.all())
            and bool(part.session_id.eq(session_id).all())
            and bool(part.timestamp.diff().dropna().eq(pd.Timedelta(minutes=interval)).all()))


def observe_signal(signal, five, fifteen, f):
    reference, red = pd.Timestamp(signal['reference_at']), pd.Timestamp(signal['signal_at'])
    sid = signal['session_id']
    # Tail expected buckets, not only valid ones: an unknown bucket cannot be skipped.
    trend = fifteen[(fifteen.available_at <= reference) & fifteen.session_id.eq(sid)].tail(f.trend_bars)
    trend_known = complete_window(trend, f.trend_bars, 15, sid)
    atr = float(trend.iloc[0].atr_before) if trend_known else np.nan
    trend_known = trend_known and np.isfinite(atr) and atr > 0
    close_declining = bool((trend.close.diff().dropna() < 0).all()) if trend_known else False
    decline = float(trend.iloc[0].open-trend.iloc[-1].close) if trend_known else np.nan
    trend_pass = bool(trend_known and close_declining and decline >= f.trend_decline_atr*atr)
    trend_status = 'pass' if trend_pass else ('fail' if trend_known else 'insufficient_data')

    prior = five[five.timestamp.lt(reference) & five.session_id.eq(sid)].tail(f.volume_baseline_bars)
    volume_known = complete_window(prior, f.volume_baseline_bars, 5, sid)
    volume_known = volume_known and prior.iloc[-1].timestamp + bt.FIVE == reference
    mean_volume = float(prior.volume.mean()) if volume_known else np.nan
    volume_known = volume_known and np.isfinite(mean_volume) and mean_volume > 0
    path = five[five.timestamp.ge(reference) & five.timestamp.lt(red)]
    expected_count = int((red-reference)/bt.FIVE)
    volume_known = (volume_known and expected_count > 0
                    and complete_window(path, expected_count, 5, sid))
    greens = path[path.close.lt(path.open)]
    spike_volume, spike_at = np.nan, None
    if volume_known and len(greens):
        peak = greens.loc[greens.volume.idxmax()]
        spike_volume, spike_at = float(peak.volume), peak.timestamp
    ratio = spike_volume/mean_volume if volume_known and np.isfinite(spike_volume) else np.nan
    volume_pass = bool(volume_known and np.isfinite(ratio) and ratio >= f.volume_spike_multiple)
    volume_status = 'pass' if volume_pass else ('fail' if volume_known else 'insufficient_data')
    closes = trend.close.tolist() if len(trend) else []
    return dict(**signal, trend_status=trend_status, trend_pass=trend_pass,
                trend_first_at=trend.iloc[0].timestamp if len(trend) else None,
                trend_available_at=trend.iloc[-1].available_at if len(trend) else None,
                trend_closes=' / '.join(f'{v:g}' for v in closes),
                trend_declining_closes=close_declining, trend_decline_points=decline,
                trend_atr_before_window=atr,
                trend_decline_atr=decline/atr if trend_known else np.nan,
                volume_status=volume_status, volume_pass=volume_pass,
                volume_baseline_mean=mean_volume, volume_peak_green=spike_volume,
                volume_peak_at=spike_at, volume_multiple=ratio,
                both_pass=trend_pass and volume_pass)


def signal_observations(signals, five, fifteen, f):
    return pd.DataFrame([observe_signal(row._asdict(), five, fifteen, f)
                         for row in signals.itertuples(index=False)])


def group_metrics(trades):
    before = trades[trades.opening_date.lt('2026-11-27')]
    example = trades[trades.opening_date.eq('2026-11-27')]
    return dict(before_2026_11_27=bt.summarize(before), opening_date_2026_11_27=bt.summarize(example),
                sessions={str(key): bt.summarize(part) for key, part in trades.groupby('session_kind')},
                weeks={str(key): bt.summarize(part) for key, part in trades.groupby(
                    pd.to_datetime(trades.opening_date).dt.to_period('W-SUN').astype(str))})


def filter_impact(original, filtered):
    retained = set(filtered.entry_at)
    removed = original[~original.entry_at.isin(retained)]
    return dict(removed_trades=len(removed), removed_wins=int(removed.net_ntd.gt(0).sum()),
                removed_losses=int(removed.net_ntd.lt(0).sum()), removed_net_ntd=float(removed.net_ntd.sum()),
                kept_original_trades=int(original.entry_at.isin(retained).sum()),
                newly_executable_trades=int((~filtered.entry_at.isin(set(original.entry_at))).sum()))


def comparison_frame(result, cost='baseline', collection='runs'):
    rows = []
    for key, label in LABELS.items():
        m = result[collection][key][cost]
        interval = m['win_rate_wilson_95']
        rows.append(dict(組別=label, 筆數=m['trades'], 勝=m['wins'], 負=m['losses'],
                         勝率百分比=m['win_rate']*100 if m['win_rate'] is not None else None,
                         勝率95區間=f'{interval[0]*100:.1f}–{interval[1]*100:.1f}%' if interval else '無交易',
                         淨損益元=m['net_ntd'], 平均每筆元=m['average_net_ntd'],
                         獲利因子=m['profit_factor'], 最大回撤元=m['maximum_drawdown_ntd']))
    return pd.DataFrame(rows)


def write_report(output, result, observations, ledgers):
    main = comparison_frame(result)
    stress = comparison_frame(result, 'stress')
    impacts = pd.DataFrame([dict(組別=LABELS[key], **value['impact'])
                            for key, value in result['runs'].items() if key != 'original'])
    common = comparison_frame(result, collection='common_eligible')
    excluded = pd.DataFrame(result['data_availability_exclusions'])
    details = observations.copy()
    cols = ['entry_at', 'reference_at', 'trend_status', 'trend_closes', 'trend_decline_atr',
            'volume_status', 'volume_multiple', 'volume_peak_at', 'baseline_net_ntd']
    details = details[cols].rename(columns=dict(entry_at='進場時點', reference_at='參考綠K',
        trend_status='十五分跌勢', trend_closes='十五分三根收盤', trend_decline_atr='跌幅除以事前ATR',
        volume_status='反轉前爆量', volume_multiple='綠K量除以事前均量', volume_peak_at='爆量綠K時點',
        baseline_net_ntd='原版淨損益元'))
    groups = []
    for name in ['before_2026_11_27', 'opening_date_2026_11_27']:
        rows = []
        for key in LABELS:
            value = result['runs'][key]['groups'][name]
            rows.append(dict(組別=LABELS[key], 筆數=value['trades'], 勝=value['wins'], 負=value['losses'],
                             勝率百分比=value['win_rate']*100 if value['win_rate'] is not None else None,
                             淨損益元=value['net_ntd']))
        groups.append(f'<h3>{"11/27 之前" if name.startswith("before") else "11/27 討論當日"}</h3>'+bt.table(pd.DataFrame(rows)))
    example = observations[observations.signal_at.between('2026-11-27 22:20', '2026-11-27 23:20')]
    trade_tables = []
    for key, label in LABELS.items():
        trade_tables.append(f'<h3>{label}</h3>'+bt.table(ledgers[key][[
            'entry_at', 'contract', 'entry_price', 'stop', 'target', 'exit_at', 'exit_reason', 'net_ntd']]))
    page = f'''<!doctype html><html lang="zh-Hant"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>十五分跌勢與爆量條件評估</title><style>{bt.STYLE}</style><main>
<h1>十五分跌勢與反轉前爆量：十一月比較</h1>
<p>同一 v1 凍結快照：{result['audit']['first_session']} 至 {result['audit']['last_session_end']}（終點不含） · 每次 1 口微台</p>
<p>同月探索性比較，合併組只有少數交易。請同時查看下方「資料都足夠時的公平比較」，
不要將均量資料不足排除的輸單當成爆量條件成功辨識，也不能把少數全勝當成可靠的未來勝率。</p>
<section><h2>固定條件</h2><p>A：參考綠 K 開始前已收定的最近 3 根十五分 K，收盤逐根下降，
第一根開盤至第三根收盤下跌至少 1.5 倍事前十五分 Wilder ATR(20)。</p>
<p>B：參考綠 K 至訊號紅 K 前，至少 1 根綠 K 的量 ≥ 參考綠 K 前 20 根五分 K 均量的 2 倍。
排除訊號紅 K 的量，不使用形成中的十五分 K。</p>
<p>進出場、停損、2R 停利、60 分鐘持有上限與成本均保留 v1。
<a href="protocol_snapshot.md">事先固定規則</a> · <a href="settings_snapshot.ini">本次 INI</a> ·
<a href="../selloff_reclaim_202611/report.html">原版報告與圖</a></p></section>
<section><h2>主測：單邊滑價 2 點</h2>{bt.table(main)}
<p>勝率以扣成本後淨損益大於 0 計。所有組別重新模擬單一持倉。
回撤以每分鐘收盤清算權益計，不是逐 tick 最壞回撤。</p></section>
<section><h2>壓力測試：單邊滑價 5 點</h2>{bt.table(stress)}</section>
<section><h2>被刪除的是贏單還是輸單？</h2>{bt.table(impacts)}
<p>removed_net_ntd 為被剔除交易原本的淨損益；負數表示刪掉這些交易減少了虧損。
若有新增可執行交易，不能只以交易表相減代替模擬。</p></section>
<section><h2>資料都足夠時的公平比較</h2><p>初次比較發現開盤後可能不足 20 根均量資料，因此追加這項診斷，
不修改兩個過濾條件：所有組別僅在 A、B 的必要資料都足夠的相同訊號範圍內重新模擬。
不把資料不足排除的虧單視為成功辨識的爆量反例。</p>{bt.table(common)}
<h3>因資料不足而排除的原版訊號</h3>{bt.table(excluded)}
<h3>已符合跌勢時，再加爆量所刪除的交易</h3>{bt.table(pd.DataFrame([result['incremental_volume_common']]))}
<p>removed_wins／removed_losses 為被刪除贏／輸單數；removed_net_ntd 若為正值，代表刪除的交易合計原本獲利，
不能只因勝率提高就稱為損益改善。</p></section>
<section><h2>已看過的案例依賴</h2>{''.join(groups)}
<p>這些是描述性分組，所有十一月結果均已被觀察，不是獨立樣本外測試。</p></section>
<section><h2>逐筆條件檢查</h2>{bt.table(details)}
<p>pass=通過；fail=有足夠資料但未通過；insufficient_data=資料不足。兩項必須都 pass 才進入合併組。</p></section>
<section><h2>11/27 案例特徵</h2>{bt.table(example[[
    'reference_at','signal_at','trend_first_at','trend_available_at','trend_closes','trend_decline_points',
    'trend_atr_before_window','trend_decline_atr','volume_baseline_mean','volume_peak_green','volume_multiple',
    'trend_status','volume_status']])}<p><a href="../selloff_reclaim_202611/trade_015.html">原案例交易圖</a></p></section>
<section><h2>各組完整交易</h2>{''.join(trade_tables)}</section>
<section><h2>限制與核對</h2><p>只固定比較這 4 組，未搜索較佳 ATR、倍量或根數。交易少，且非必然獨立；
改善同月損益不能證明未來有效。近期均量未做日內季節性調整，開盤或海外市場時點可能自然放量。
用急跌前跌勢過濾做多訊號，也可能同時選到更強的延續下跌，需看實際損益。</p>
<p>資料缺口與無成交證據沿用 v1；未知缺價不能推定成交。沒有券商登入、正式部署或策略參數套用。</p>
<a href="comparison.csv">四組統計</a> · <a href="signal_observations.csv">逐筆特徵與原版損益</a> ·
<a href="trades_all_runs.csv">所有模擬交易</a> · <a href="metrics.json">完整統計</a> ·
<a href="manifest.json">來源雜湊</a></section></main></html>'''
    (output/'report.html').write_text(page, encoding='utf-8')


def check_source(source):
    manifest = json.loads((source/'manifest.json').read_text(encoding='utf-8'))
    for key, name in [('input_sha256','input_bars.csv'), ('settings_sha256','settings_snapshot.ini'),
                      ('calendar_sha256','calendar_snapshot.ini'), ('protocol_sha256','protocol_snapshot.md')]:
        if bt.sha(source/name) != manifest[key]:
            raise ValueError(f'Frozen source hash changed: {name}')
    if bt.sha(ROOT/'src/backtest_selloff_reclaim.py') != manifest['implementation_sha256']:
        raise ValueError('Baseline implementation changed since v1; refusing silent baseline changes')
    for name, digest in manifest['dependency_sha256'].items():
        if bt.sha(ROOT/'src'/name) != digest:
            raise ValueError(f'Baseline dependency changed: {name}')


def evaluate(source, output, f):
    f.validate()
    source, output = Path(source), Path(output)
    check_source(source)
    s = bt.Settings(**read_config(source/'settings_snapshot.ini'))
    frame = bt.normalize(pd.read_csv(source/'input_bars.csv', float_precision='round_trip'))
    calendar = read_config(source/'calendar_snapshot.ini')
    sessions, pending, history, cutoff = bt.session_plan(calendar, frame, s)
    five = bt.make_five(frame, history, calendar, s)
    signals, _ = bt.find_signals(five, s)
    signals = signals[signals.session_id.isin({w['id'] for w in sessions})].copy()
    saved_signals = pd.read_csv(source/'signals.csv', parse_dates=['reference_at','signal_at','entry_at'])
    pd.testing.assert_frame_equal(signals.reset_index(drop=True), saved_signals, check_dtype=False)
    fifteen = make_fifteen(frame, history, calendar, s, f)
    observations = signal_observations(signals, five, fifteen, f)
    if observations.empty:
        raise ValueError('The frozen v1 source contains no signals to evaluate')
    audit = bt.audit_input(frame, calendar, sessions, pending, cutoff, s)
    execution_audit = {**audit, '_empty': bt.evidence_sets(calendar)}
    masks = dict(original=pd.Series(True, index=signals.index), trend_only=observations.trend_pass,
                 volume_only=observations.volume_pass, both=observations.both_pass)
    runs, common_runs, ledgers, common_ledgers, all_trades, curves, all_decisions = {}, {}, {}, {}, [], [], []
    original_metrics = json.loads((source/'metrics.json').read_text(encoding='utf-8'))
    known = (observations.trend_status.ne('insufficient_data')
             & observations.volume_status.ne('insufficient_data')).to_numpy()
    for scope, metrics, ledger, eligible in [
            ('all', runs, ledgers, np.ones(len(signals), dtype=bool)),
            ('common_eligible', common_runs, common_ledgers, known)]:
        for key in LABELS:
            selected = signals.loc[masks[key].to_numpy() & eligible].copy()
            metrics[key] = dict(selected_signals=len(selected))
            for cost, settings in [('baseline', s), ('stress', replace(s, slippage_per_side_points=s.stress_slippage_per_side_points))]:
                label = f'{key}_{cost}' if scope == 'all' else f'{scope}_{key}_{cost}'
                trades, equity, decisions = bt.simulate(frame, selected, sessions, execution_audit, settings, label)
                summary = bt.summarize(trades, equity)
                if scope == 'all' and key == 'original' and summary != original_metrics['runs'][cost]['all']:
                    raise AssertionError(f'Original {cost} metrics no longer reproduce v1')
                metrics[key][cost] = summary
                if cost == 'baseline':
                    ledger[key] = trades
                    metrics[key]['groups'] = group_metrics(trades)
                    metrics[key]['impact'] = filter_impact(ledger['original'], trades)
                all_trades.append(trades)
                curves.append(equity)
                decisions['variant'], decisions['cost'], decisions['scope'] = key, cost, scope
                all_decisions.append(decisions)
    baseline_net = ledgers['original'].set_index('entry_at').net_ntd.to_dict()
    observations['baseline_net_ntd'] = observations.entry_at.map(baseline_net)
    excluded = observations.loc[~known, ['reference_at','entry_at','trend_status','volume_status','baseline_net_ntd']]
    result = dict(audit=audit, baseline_signals=len(signals), runs=runs,
                  common_eligible=common_runs, common_eligible_signal_count=int(known.sum()),
                  data_availability_exclusions=excluded.to_dict('records'),
                  incremental_volume_common=filter_impact(common_ledgers['trend_only'], common_ledgers['both']),
                  filter_status_counts={key: observations[key].value_counts().to_dict()
                                        for key in ['trend_status','volume_status']},
                  baseline_metrics_reproduced=True,
                  limitations=['Exploratory comparison of four fixed variants on the same observed month.',
                               'No independent holdout; November 27 informed original strategy design.',
                               'Relative volume is not adjusted for intraday seasonality.'])
    bt.write_json(output/'metrics.json', result)
    observations.to_csv(output/'signal_observations.csv', index=False, float_format='%.17g')
    fifteen.to_csv(output/'fifteen_minute_features.csv', index=False, float_format='%.17g')
    comparison_frame(result).to_csv(output/'comparison.csv', index=False)
    comparison_frame(result, collection='common_eligible').to_csv(output/'comparison_common_eligible.csv', index=False)
    pd.concat(all_trades, ignore_index=True).to_csv(output/'trades_all_runs.csv', index=False)
    pd.concat(curves, ignore_index=True).to_csv(output/'equity_all_runs.csv', index=False)
    pd.concat(all_decisions, ignore_index=True).to_csv(output/'signal_decisions.csv', index=False)
    write_report(output, result, observations, ledgers)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, default=ROOT/'config/backtest_selloff_reclaim_filters.ini')
    parser.add_argument('--baseline-report', type=Path)
    parser.add_argument('--protocol', type=Path)
    parser.add_argument('--output', type=Path, default=ROOT/'reports/selloff_reclaim_filters_202611')
    args = parser.parse_args(argv)
    config = args.config.resolve()
    f = Filters(**read_config(config))
    f.validate()
    source = (args.baseline_report or config.parent/f.baseline_report).resolve()
    output = args.output.resolve()
    if output == source:
        raise ValueError('Cannot overwrite the original v1 report')
    output.mkdir(parents=True, exist_ok=True)
    protocol = args.protocol or ROOT/'doc/2026-11_selloff_reclaim_filters.md'
    (output/'settings_snapshot.ini').write_bytes(config.read_bytes())
    (output/'protocol_snapshot.md').write_bytes(Path(protocol).read_bytes())
    bt.write_json(output/'manifest.json', dict(
        implementation_sha256=bt.sha(__file__), baseline_report=str(source),
        source_hashes={name: bt.sha(source/name) for name in ['manifest.json','input_bars.csv',
            'calendar_snapshot.ini','settings_snapshot.ini','protocol_snapshot.md','metrics.json','signals.csv','trades.csv']},
        settings_sha256=bt.sha(config), protocol_sha256=bt.sha(protocol),
        replay='conda run -n tss python src/evaluate_selloff_reclaim_filters.py '
               '--config INPUT/settings_snapshot.ini --baseline-report ORIGINAL_V1_REPORT '
               '--protocol INPUT/protocol_snapshot.md --output NEW_OUTPUT'))
    result = evaluate(source, output, f)
    print(comparison_frame(result).to_string(index=False))
    print(f'Report: {output/"report.html"}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
