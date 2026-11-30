"""Fixed, offline frequency experiment including red and green lower-wick setups."""
from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, fields, replace
import html
import json
import math
from pathlib import Path

import numpy as np
import pandas as pd

import backtest_selloff_reclaim as bt
from config_io import dumps_config, read_config
import evaluate_selloff_reclaim_filters as ef

ROOT = Path(__file__).resolve().parent.parent
KINDS = {'body_green': '大實體綠K', 'wick_green': '綠K長下影', 'wick_red': '紅K長下影'}


@dataclass(frozen=True)
class Research:
    baseline_report: str = '../reports/selloff_reclaim_202611'
    target_trades: int = 20
    target_min: int = 16
    target_max: int = 24
    wick_atr: float = .75
    wick_range_ratio: float = .40
    wick_max_body_ratio: float = .40
    wick_close_location: float = .55

    def validate(self):
        if not all(type(getattr(self, k)) is int for k in ['target_min','target_trades','target_max']):
            raise ValueError('Frequency targets must be integers')
        if not 0 < self.target_min <= self.target_trades <= self.target_max:
            raise ValueError('Invalid frequency target band')
        for k in ['wick_atr','wick_range_ratio','wick_max_body_ratio','wick_close_location']:
            value = getattr(self,k)
            if not math.isfinite(value) or value <= 0 or (k != 'wick_atr' and value > 1):
                raise ValueError(f'Invalid wick setting: {k}')


@dataclass(frozen=True)
class Candidate:
    id: str
    label: str
    setup_mode: str = 'body'
    require_trend: bool = True
    decline_atr: float = 4.
    green_body_atr: float = 1.
    red_body_atr: float = .5
    green_body_ratio: float = .6
    red_body_ratio: float = .6
    reference_wait_bars: int = 6
    trend_decline_atr: float = 1.5

    def validate(self, base):
        if not self.id or any(c not in 'abcdefghijklmnopqrstuvwxyz0123456789_' for c in self.id):
            raise ValueError('Candidate IDs must be simple unique ASCII names')
        if self.setup_mode not in ['body','wick','either'] or type(self.require_trend) is not bool:
            raise ValueError('Invalid setup mode or trend flag')
        if not math.isfinite(self.trend_decline_atr) or self.trend_decline_atr <= 0:
            raise ValueError('Invalid trend threshold')
        strategy_settings(base,self).validate()


def strategy_settings(base, candidate):
    return replace(base, **{k: getattr(candidate,k) for k in [
        'decline_atr','green_body_atr','red_body_atr','green_body_ratio','red_body_ratio','reference_wait_bars']})


def changed_fields(candidate):
    anchor = Candidate(id='anchor',label='anchor')
    return [f.name for f in fields(candidate) if f.name not in ['id','label']
            and getattr(candidate,f.name) != getattr(anchor,f.name)]


def reference_features(five, candidate, p):
    five = five.copy()
    span = (five.high-five.low).replace(0,np.nan)
    five['lower_wick'] = five[['open','close']].min(axis=1)-five.low
    five['lower_wick_ratio'] = five.lower_wick/span
    five['close_location'] = (five.close-five.low)/span
    wick = (five.complete & five.atr_before.gt(0) & five.body.ne(0)
            & five.low.lt(five.context_low)
            & five.decline_points.ge(candidate.decline_atr*five.atr_before)
            & five.lower_wick.ge(p.wick_atr*five.atr_before)
            & five.lower_wick_ratio.ge(p.wick_range_ratio)
            & five.body_ratio.le(p.wick_max_body_ratio)
            & five.close_location.ge(p.wick_close_location))
    body = five.reference_eligible.copy()
    five['body_reference_eligible'], five['wick_reference_eligible'] = body, wick
    selected_body = body if candidate.setup_mode in ['body','either'] else pd.Series(False,index=five.index)
    selected_wick = wick if candidate.setup_mode in ['wick','either'] else pd.Series(False,index=five.index)
    five['reference_eligible'] = selected_body | selected_wick
    five['reference_kind'] = np.where(selected_body, 'body_green', np.where(
        selected_wick, np.where(five.body.lt(0),'wick_green','wick_red'), 'none'))
    return five


def signals_with_kinds(five, settings):
    signals, events = bt.find_signals(five,settings)
    if len(signals):
        signals['reference_body'] = signals.reference_body.abs()
    kinds = five.set_index('timestamp').reference_kind.to_dict()
    signals['reference_kind'] = signals.reference_at.map(kinds)
    return signals,events


def select_candidate(runs,p):
    eligible = []
    for order,(key,run) in enumerate(runs.items()):
        m = run['baseline']
        qualifies = (run['candidate']['require_trend'] and p.target_min <= m['trades'] <= p.target_max
                     and m['net_ntd'] > 0 and run['stress']['net_ntd'] > 0
                     and run['groups']['before_2026_11_27']['net_ntd'] > 0)
        run['meets_frequency_band'] = p.target_min <= m['trades'] <= p.target_max
        run['eligible_for_further_validation'] = bool(qualifies)
        if qualifies:
            eligible.append((len(run['changed_fields']),abs(m['trades']-p.target_trades),order,key))
    selected = min(eligible)[-1] if eligible else None
    nearest = min((abs(v['baseline']['trades']-p.target_trades),len(v['changed_fields']),i,k)
                  for i,(k,v) in enumerate(runs.items()) if v['candidate']['require_trend'])[-1]
    return selected,nearest


def comparison(result):
    return pd.DataFrame([dict(
        ID=key, 組別=run['candidate']['label'], 參考棒=run['references'], 突破訊號=run['raw_signals'],
        十五分後訊號=run['accepted_signals'], 實際筆數=run['baseline']['trades'],
        勝率百分比=run['baseline']['win_rate']*100 if run['baseline']['win_rate'] is not None else None,
        淨損益元=run['baseline']['net_ntd'], 平均每筆元=run['baseline']['average_net_ntd'],
        最大回撤元=run['baseline']['maximum_drawdown_ntd'], 壓力淨損益元=run['stress']['net_ntd'],
        符合頻率=run['meets_frequency_band'], 可續測候選=run['eligible_for_further_validation'])
        for key,run in result['runs'].items()])


def table(frame):
    return frame.to_html(index=False,border=0,escape=True,na_rep='—',
                         float_format=lambda v:f'{v:,.2f}') if len(frame) else '<p>無資料。</p>'


def write_report(output,result,frame,features,ledgers):
    chosen = result['selected_candidate'] or result['nearest_frequency_candidate']
    selected = result['selected_candidate']
    run = result['runs'][chosen]
    trades = ledgers[chosen]
    five = features[chosen]
    links = []
    for t in trades.itertuples():
        begin,until = t.reference_at-12*bt.FIVE,t.exit_at+3*bt.FIVE
        signal_bars = five[five.timestamp.between(begin,until) & five.complete]
        actual = frame[frame.code.eq(t.contract) & frame.minute_start.ge(begin) & frame.minute_start.lt(until+bt.FIVE)]
        monthly = bt.minute_bars_to_interval(actual,5)
        kind = KINDS[t.reference_kind]
        chart = bt.candle_svg(signal_bars,[('候選高點',t.level)],[(kind,t.reference_at),('確認紅K',t.signal_at)])
        fill_chart = bt.candle_svg(monthly,[('進場',t.entry_price),('停損',t.stop),('停利',t.target)],
                                  [('進場',t.entry_at),('出場分鐘',t.exit_at.floor('5min'))])
        name = f'{chosen}_trade_{t.trade_id:03d}.html'
        page = f'''<!doctype html><html lang="zh-Hant"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(chosen)} 交易 {t.trade_id}</title><style>{bt.STYLE}</style><main><a href="report.html">回報告</a>
<h1>#{t.trade_id} {t.entry_at} · {kind} · 淨損益 NT${t.net_ntd:,.0f}</h1>
<section><h2>TMFR1 五分訊號</h2><p>紅漲綠跌，開始時間標記。候選本身收定後才等待突破，沒有同根進場。</p>{chart}</section>
<section><h2>{t.contract} 成交與風控</h2><p>出場 {t.exit_at}，原因 {t.exit_reason}（{t.exit_precision}）。
碰價出場只知一分鐘範圍，不是精確 tick 時間。</p>{fill_chart}</section></main></html>'''
        (output/name).write_text(page,encoding='utf-8')
        links.append(f'<li><a href="{name}">{t.entry_at} {kind} NT${t.net_ntd:,.0f}</a></li>')
    title = f'符合事先標準、可續測的候選：{selected}' if selected else '本輪沒有同時符合頻率與損益要求的候選'
    key_metrics = run['baseline']
    diagnostic = '' if selected else '<p>下面僅展示按筆數最接近目標的診斷組，不是合格策略。</p>'
    per_week = []
    for key,value in result['runs'].items():
        for week,m in value['groups']['weeks'].items():
            per_week.append(dict(ID=key,週=week,筆數=m['trades'],勝=m['wins'],負=m['losses'],淨損益元=m['net_ntd']))
    reference_breakdown = pd.DataFrame([dict(ID=k,型態=KINDS[kind],筆數=count)
        for k,v in result['runs'].items() for kind,count in v['executed_reference_kinds'].items()])
    page = f'''<!doctype html><html lang="zh-Hant"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>每月約二十筆與長下影線研究</title><style>{bt.STYLE}</style><main>
<h1>急跌止跌：增加交易機會與紅／綠長下影</h1>
<p>{result['audit']['first_session']} 至 {result['audit']['last_session_end']}（終點不含） ·
{result['opening_dates']} 個開盤日期 · 每次 1 口微台</p>
<section><h2>{html.escape(title)}</h2><p>目標帶為已觀測期間實際 {result['target_min']}–{result['target_max']} 筆；
不強制交易、不外推未發生收益。只有這個月的探索性結果，不能保證未來每月同樣筆數或獲利。</p>
<p>合格候選按改動欄位較少、筆數較接近 20、預先固定順序選擇，不挑最高勝率／利潤。
若無合格者，不能將虧損診斷組視為成功。</p></section>
<section><h2>12 組完整比較</h2>{table(comparison(result))}
<p>參考棒與突破訊號不等於實際交易；重疊持倉、時段限制仍有效。所有組重新模擬，沒有相加重複交易。</p></section>
<section><h2>長下影線如何定義</h2><p>下影至少 0.75 倍事前五分 ATR(20)、占全棒至少 40%，
實體占比不超過 40%，收盤位置至少距低點 55%。紅 K、綠 K 都可，完全十字先排除。
仍須創前 12 根新低並達該組跌幅；後續紅 K 收定突破候選最高價，下一根開盤才做多。</p>
<p>候選參考先更新，不能同根兼任突破。未放寬缺棒、形成中 K 或月份價格規則；爆量只觀察，不擋進場。</p>
<p><a href="protocol_snapshot.md">執行前完整規則</a> · <a href="settings_snapshot.ini">固定的 12 組 INI</a> ·
<a href="candidate_settings/{chosen}.ini">展示組參數快照</a></p></section>
<section><h2>展示組：{html.escape(chosen)}</h2>{diagnostic}
<p>{key_metrics['trades']} 筆，{key_metrics['wins']} 勝 {key_metrics['losses']} 負，
淨損益 NT${key_metrics['net_ntd']:,.0f}，最大回撤 NT${key_metrics['maximum_drawdown_ntd']:,.0f}。
回撤以逐分鐘收盤清算價計；即使結案多數獲利，持有中仍可能大幅回撤。</p>
{table(pd.DataFrame([dict(欄位=k,數值=str(v)) for k,v in run['candidate'].items()]))}
{table(trades[['trade_id','reference_kind','reference_at','entry_at','entry_price','stop','target','exit_at','exit_reason','net_ntd']])}
<h3>所有交易圖</h3><ol>{''.join(links)}</ol></section>
<section><h2>實際成交的參考型態</h2>{table(reference_breakdown)}
<p>不因同一候選可被稱為兩種型態而重複算交易；若大實體與下影皆符合，類型標記優先為大實體。</p></section>
<section><h2>逐週結果</h2>{table(pd.DataFrame(per_week))}</section>
<section><h2>限制與重現</h2><p>十一月與 11/27 案例已參與規則設計，並非獨立驗證。
放寬條件可能增加繼續下跌時接刀；沒有證明可靠的未來勝率。原停損、2R 停利及 60 分鐘上限不變，
主測單邊滑價 2 點，壓力 5 點，均含原手續費與估計稅。不登入券商、不套用正式風控。</p>
<p><a href="comparison.csv">完整比較</a> · <a href="signal_observations.csv">訊號／下影／十五分特徵</a> ·
<a href="trades_all_runs.csv">全部交易</a> · <a href="metrics.json">統計</a> ·
<a href="manifest.json">來源雜湊</a></p></section></main></html>'''
    (output/'report.html').write_text(page,encoding='utf-8')


def research(source,output,p,candidates):
    source,output = Path(source),Path(output)
    p.validate()
    ef.check_source(source)
    base = bt.Settings(**read_config(source/'settings_snapshot.ini'))
    for c in candidates:
        c.validate(base)
    if len(set(c.id for c in candidates)) != len(candidates):
        raise ValueError('Duplicate candidate IDs')
    frame = bt.normalize(pd.read_csv(source/'input_bars.csv',float_precision='round_trip'))
    calendar = read_config(source/'calendar_snapshot.ini')
    sessions,pending,history,cutoff = bt.session_plan(calendar,frame,base)
    audit = bt.audit_input(frame,calendar,sessions,pending,cutoff,base)
    session_ids = {w['id'] for w in sessions}
    execution_audit = {**audit,'_empty':bt.evidence_sets(calendar)}
    filters = ef.Filters()
    fifteen = ef.make_fifteen(frame,history,calendar,base,filters)
    original = json.loads((source/'metrics.json').read_text(encoding='utf-8'))
    prior_filters = ROOT/'reports/selloff_reclaim_filters_202611/metrics.json'
    prior = json.loads(prior_filters.read_text(encoding='utf-8')) if prior_filters.is_file() else None
    runs,features,ledgers,all_trades,all_signals,all_equity,all_decisions = {},{},{},[],[],[],[]
    config_dir = output/'candidate_settings'
    config_dir.mkdir(parents=True,exist_ok=True)
    for c in candidates:
        s = strategy_settings(base,c)
        f = replace(filters,trend_decline_atr=c.trend_decline_atr)
        five = reference_features(bt.make_five(frame,history,calendar,s),c,p)
        signals,_ = signals_with_kinds(five,s)
        signals = signals[signals.session_id.isin(session_ids)].copy()
        observations = ef.signal_observations(signals,five,fifteen,f)
        if len(observations):
            accepted = observations.trend_pass.to_numpy() if c.require_trend else np.ones(len(signals),dtype=bool)
            selected = signals.loc[accepted].copy()
            observations['accepted_by_trend'] = accepted
            observations['candidate'] = c.id
            reference_rows = five.set_index('timestamp')
            for key in ['lower_wick','lower_wick_ratio','body_ratio','close_location']:
                observations[f'reference_{key}'] = observations.reference_at.map(reference_rows[key])
            all_signals.append(observations)
        else:
            selected = signals
        runs[c.id] = dict(candidate=asdict(c),changed_fields=changed_fields(c),
            references=int((five.reference_eligible & five.session_id.isin(session_ids)).sum()),
            raw_signals=len(signals),accepted_signals=len(selected))
        for cost,settings in [('baseline',s),('stress',replace(s,slippage_per_side_points=s.stress_slippage_per_side_points))]:
            trades,equity,decisions = bt.simulate(frame,selected,sessions,execution_audit,settings,f'{c.id}_{cost}')
            trades['reference_kind'] = trades.reference_at.map(five.set_index('timestamp').reference_kind)
            metric = bt.summarize(trades,equity)
            if c.id == 'original' and metric != original['runs'][cost]['all']:
                raise AssertionError('Original control does not reproduce v1')
            if c.id == 'trend_anchor' and prior is not None and metric != prior['runs']['trend_only'][cost]:
                raise AssertionError('Trend control does not reproduce previous filter study')
            runs[c.id][cost] = metric
            decisions['candidate'],decisions['cost'] = c.id,cost
            all_decisions.append(decisions)
            all_trades.append(trades)
            all_equity.append(equity)
            if cost == 'baseline':
                ledgers[c.id] = trades
                runs[c.id]['groups'] = ef.group_metrics(trades)
                runs[c.id]['executed_reference_kinds'] = trades.reference_kind.value_counts().to_dict()
        features[c.id] = five
        snapshot = dict(strategy=asdict(s),filters=asdict(f),research=asdict(p),candidate=asdict(c))
        (config_dir/f'{c.id}.ini').write_text(dumps_config(snapshot,header='離線研究候選快照；不套用正式交易。'),encoding='utf-8')
    selected,nearest = select_candidate(runs,p)
    result = dict(audit=audit,opening_dates=len({w['opening_date'] for w in sessions}),
                  target_min=p.target_min,target_trades=p.target_trades,target_max=p.target_max,
                  selected_candidate=selected,nearest_frequency_candidate=nearest,runs=runs,
                  controls_reproduced=True,
                  limitations=['All variants are exploratory on an already observed month.',
                               'Target count is descriptive, not a guarantee of future monthly frequency.',
                               'No additional configurations were appended after observing these results.'])
    bt.write_json(output/'metrics.json',result)
    comparison(result).to_csv(output/'comparison.csv',index=False)
    pd.concat(all_trades,ignore_index=True).to_csv(output/'trades_all_runs.csv',index=False)
    pd.concat(all_equity,ignore_index=True).to_csv(output/'equity_all_runs.csv',index=False)
    pd.concat(all_decisions,ignore_index=True).to_csv(output/'signal_decisions.csv',index=False)
    pd.concat(all_signals,ignore_index=True).to_csv(output/'signal_observations.csv',index=False)
    fifteen.to_csv(output/'fifteen_minute_features.csv',index=False,float_format='%.17g')
    write_report(output,result,frame,features,ledgers)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config',type=Path,default=ROOT/'config/backtest_selloff_reclaim_frequency.ini')
    parser.add_argument('--baseline-report',type=Path)
    parser.add_argument('--protocol',type=Path)
    parser.add_argument('--output',type=Path,default=ROOT/'reports/selloff_reclaim_frequency_202611')
    args = parser.parse_args(argv)
    config = args.config.resolve()
    raw = read_config(config)
    candidates = [Candidate(**row) for row in raw.pop('candidates')]
    p = Research(**raw)
    p.validate()
    source = (args.baseline_report or config.parent/p.baseline_report).resolve()
    output = args.output.resolve()
    if output == source:
        raise ValueError('Cannot overwrite original report')
    output.mkdir(parents=True,exist_ok=True)
    protocol = args.protocol or ROOT/'doc/2026-11_selloff_reclaim_frequency.md'
    (output/'settings_snapshot.ini').write_bytes(config.read_bytes())
    (output/'protocol_snapshot.md').write_bytes(Path(protocol).read_bytes())
    bt.write_json(output/'manifest.json',dict(implementation_sha256=bt.sha(__file__),
        baseline_report=str(source),settings_sha256=bt.sha(config),protocol_sha256=bt.sha(protocol),
        dependency_sha256={name:bt.sha(ROOT/'src'/name) for name in [
            'backtest_selloff_reclaim.py','evaluate_selloff_reclaim_filters.py','session_bars.py','config_io.py']},
        source_hashes={name:bt.sha(source/name) for name in [
            'manifest.json','input_bars.csv','calendar_snapshot.ini','settings_snapshot.ini','metrics.json']},
        replay='conda run -n tss python src/research_selloff_reclaim_frequency.py '
               '--config INPUT/settings_snapshot.ini --baseline-report ORIGINAL_V1_REPORT '
               '--protocol INPUT/protocol_snapshot.md --output NEW_OUTPUT'))
    result = research(source,output,p,candidates)
    print(comparison(result).to_string(index=False))
    print('Selected:',result['selected_candidate'])
    print('Nearest frequency:',result['nearest_frequency_candidate'])
    print('Report:',output/'report.html')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
