"""Compare closed 15m lower highs, all-green candles and growing real bodies."""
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
import backtest_selloff_reclaim_fixed_exit as fx
from config_io import read_config
import evaluate_selloff_reclaim_filters as ef

ROOT=Path(__file__).resolve().parent.parent
LABELS={'old_close':'舊版收盤下降控制','green_high':'全綠且高點下降','green_high_growing':'全綠高點下降且實體逐根增長'}


@dataclass(frozen=True)
class Definition:
    baseline_report:str='../reports/selloff_reclaim_202611'
    fixed_exit_report:str='../reports/selloff_reclaim_green_low_target200_202611'
    trend_bars:int=3
    atr_length:int=20
    decline_atr:float=1.5
    require_all_green:bool=True
    require_descending_highs:bool=True
    body_growth_mode:str='bonus_and_strict_comparison'

    def validate(self):
        if (self.trend_bars!=3 or self.atr_length!=20 or self.require_all_green is not True
                or self.require_descending_highs is not True
                or self.body_growth_mode!='bonus_and_strict_comparison'):
            raise ValueError('This fixed comparison requires three green 15m bars, ATR20 and bonus/strict body variants')
        if not math.isfinite(self.decline_atr) or self.decline_atr<=0:
            raise ValueError('ATR decline must be finite and positive')


def observe(signal,fifteen,p):
    part=fifteen[(fifteen.available_at<=signal['reference_at'])
                 &fifteen.session_id.eq(signal['session_id'])].tail(3)
    known=ef.complete_window(part,3,15,signal['session_id'])
    atr=float(part.iloc[0].atr_before) if known else np.nan
    known=bool(known and np.isfinite(atr) and atr>0)
    all_green=bool(known and (part.close<part.open).all())
    lower_highs=bool(known and (part.high.diff().dropna()<0).all())
    lower_closes=bool(known and (part.close.diff().dropna()<0).all())
    decline=float(part.iloc[0].open-part.iloc[-1].close) if known else np.nan
    magnitude=bool(known and decline>=p.decline_atr*atr)
    old_pass=magnitude and lower_closes
    new_pass=magnitude and all_green and lower_highs
    body=part.open-part.close
    steps=int((body.diff().dropna()>0).sum()) if all_green else None
    growing=bool(new_pass and steps==2)
    values={}
    for i,row in enumerate(part.itertuples(),1):
        values.update({f'b{i}_at':row.timestamp,f'b{i}_open':row.open,f'b{i}_high':row.high,
                       f'b{i}_low':row.low,f'b{i}_close':row.close,f'b{i}_body':row.open-row.close})
    return dict(**signal,**values,trend_known=known,all_green=all_green,lower_highs=lower_highs,
        lower_closes=lower_closes,decline_points=decline,atr_before_window=atr,
        decline_atr=decline/atr if known else np.nan,body_growth_steps=steps,
        body_last_first_ratio=float(body.iloc[-1]/body.iloc[0]) if all_green else np.nan,
        old_close_pass=old_pass,green_high_pass=new_pass,green_high_growing_pass=growing,
        trend_available_at=part.iloc[-1].available_at if len(part) else None)


def comparison(result):
    rows=[]
    for key,label in LABELS.items():
        for cost in ['baseline','stress']:
            m=result['runs'][key][cost]
            rows.append(dict(組別=label,成本='主測2點滑價' if cost=='baseline' else '壓力5點滑價',
                筆數=m['trades'],勝=m['wins'],負=m['losses'],
                勝率百分比=m['win_rate']*100 if m['win_rate'] is not None else None,
                淨損益元=m['net_ntd'],平均每筆元=m['average_net_ntd'],最大回撤元=m['maximum_drawdown_ntd']))
    return pd.DataFrame(rows)


def write_report(output,result,observations,fifteen,five,ledgers):
    links=[]
    for key in ['green_high','green_high_growing']:
        for t in ledgers[key].itertuples():
            sig=observations[observations.entry_at.eq(t.entry_at)].iloc[0]
            prior=fifteen[(fifteen.available_at<=t.reference_at)
                &fifteen.session_id.eq(sig.session_id)&fifteen.complete].tail(12)
            chart15=bt.candle_svg(prior,marks=[(f'B{i}',sig[f'b{i}_at']) for i in [1,2,3]]).replace(
                'aria-label="五分 K 走勢"','aria-label="十五分 K 走勢"')
            sb=five[five.timestamp.between(t.reference_at-12*bt.FIVE,t.exit_at+3*bt.FIVE)&five.complete]
            chart5=bt.candle_svg(sb,[('參考綠K高點',t.level)],[('參考綠K',t.reference_at),('確認紅K',t.signal_at)])
            name=f'{key}_trade_{t.trade_id:03d}.html'
            evidence=pd.DataFrame([dict(K=f'B{i}',開始=sig[f'b{i}_at'],開=sig[f'b{i}_open'],
                高=sig[f'b{i}_high'],低=sig[f'b{i}_low'],收=sig[f'b{i}_close'],實體=sig[f'b{i}_body']) for i in [1,2,3]])
            page=f'''<!doctype html><html lang="zh-Hant"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(LABELS[key])} 交易 {t.trade_id}</title><style>{bt.STYLE}</style><main><a href="report.html">回報告</a>
<h1>{html.escape(LABELS[key])} · {t.entry_at} · 淨損益 NT${t.net_ntd:,.0f}</h1>
<section><h2>進場前已收定的十五分背景</h2><p>B1至B3的增長分數為 {sig.body_growth_steps:g}/2。
圖上只用參考綠K開始前已收定的十五分K；紅漲綠跌，棒體不包含影線。</p>{chart15}{fx.table(evidence)}</section>
<section><h2>五分突破訊號</h2>{chart5}<p>月份合約 {t.contract}，進場 {t.entry_price:g}、停損 {t.stop:g}、停利 {t.target:g}。
出場 {t.exit_at}（{t.exit_precision}），{t.exit_reason}。停損／停利使用月份價，圖為TMFR1訊號。</p></section></main></html>'''
            (output/name).write_text(page,encoding='utf-8')
            links.append(f'<li><a href="{name}">{html.escape(LABELS[key])} {t.entry_at}，實體分數{sig.body_growth_steps:g}，NT${t.net_ntd:,.0f}</a></li>')
    detail=observations[['entry_at','reference_at','all_green','lower_highs','lower_closes','decline_atr',
        'b1_body','b2_body','b3_body','body_growth_steps','green_high_pass','green_high_growing_pass']]
    growth=pd.DataFrame([dict(增長分數=score,**m) for score,m in result['body_score_breakdown'].items()])
    trade_tables=''.join(f'<h3>{html.escape(LABELS[key])}</h3>'+fx.table(t[['reference_at','entry_at','entry_price',
        'stop','target','exit_at','exit_reason','net_ntd']]) for key,t in ledgers.items())
    page=f'''<!doctype html><html lang="zh-Hant"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>十五分綠K高點下降與實體增長</title><style>{bt.STYLE}</style><main>
<h1>十五分K：全綠、高點下降、實體增長</h1>
<p>{result['audit']['first_session']} 至 {result['audit']['last_session_end']}（終點不含）。每次1口微台，
參考綠K低點停損、固定200點停利、60分鐘上限保留。不是放寬到22筆的版本。</p>
<section><h2>比較</h2>{fx.table(comparison(result))}
<p>最大回撤是累計策略清算權益從高點到低點，不是單筆虧損。零交易的勝率留空，不能當成0%或100%。</p></section>
<section><h2>本輪條件</h2><p>參考綠K開始前，最近3根已收定同時段十五分K都為綠K，且 H1&gt;H2&gt;H3；
第一根開盤到第三根收盤下跌至少1.5倍事前十五分ATR(20)。</p>
<p>實體 D=O−C，影線不算。D2&gt;D1與D3&gt;D2各1分。新背景主組只作加分記錄，
另列強制2分組，不因事後看到結果就把加分改成必要條件。</p>
<a href="protocol_snapshot.md">執行前定義</a> · <a href="settings_snapshot.ini">INI</a></section>
<section><h2>所有原始突破訊號的十五分檢查</h2>{fx.table(detail)}</section>
<section><h2>新背景組內的增長分數</h2>{fx.table(growth)}
<p>這是已執行交易的描述性分組，並非刪除其他交易後重新模擬的獨立策略。</p></section>
<section><h2>逐筆十五分背景與五分進場圖</h2><ol>{''.join(links) or '<li>新背景無可執行交易。</li>'}</ol></section>
<section><h2>各組全部交易</h2>{trade_tables}</section>
<section><h2>限制</h2><p>已看過的十一月與11/27案例，不是獨立驗證。更精確的結構條件可能讓樣本更少，
不能保證每月20筆。沒有新增參數搜尋、券商登入、正式送單或設定套用。</p>
<a href="signal_observations.csv">十五分逐棒OHLC與實體</a> · <a href="comparison.csv">統計比較</a> ·
<a href="trades_all_runs.csv">全部交易</a> · <a href="metrics.json">完整統計</a> ·
<a href="manifest.json">來源雜湊</a></section></main></html>'''
    (output/'report.html').write_text(page,encoding='utf-8')


def analyze(source,previous,output,p):
    p.validate()
    ef.check_source(source)
    old_manifest=json.loads((previous/'manifest.json').read_text(encoding='utf-8'))
    if bt.sha(ROOT/'src/backtest_selloff_reclaim_fixed_exit.py')!=old_manifest['implementation_sha256']:
        raise ValueError('Fixed-exit implementation changed')
    for name,digest in old_manifest['dependency_sha256'].items():
        if bt.sha(ROOT/'src'/name)!=digest:
            raise ValueError(f'Frozen dependency changed: {name}')
    s=bt.Settings(**read_config(source/'settings_snapshot.ini'))
    rule=fx.ExitRule(**read_config(previous/'settings_snapshot.ini'))
    rule.validate()
    f=ef.Filters(trend_bars=p.trend_bars,trend_atr_length=p.atr_length,trend_decline_atr=p.decline_atr)
    frame=bt.normalize(pd.read_csv(source/'input_bars.csv',float_precision='round_trip'))
    calendar=read_config(source/'calendar_snapshot.ini')
    sessions,pending,history,cutoff=bt.session_plan(calendar,frame,s)
    five=bt.make_five(frame,history,calendar,s)
    fifteen=ef.make_fifteen(frame,history,calendar,s,f)
    signals,_=bt.find_signals(five,s)
    signals=signals[signals.session_id.isin({w['id'] for w in sessions})].copy()
    observations=pd.DataFrame([observe(row._asdict(),fifteen,p) for row in signals.itertuples(index=False)])
    audit=bt.audit_input(frame,calendar,sessions,pending,cutoff,s)
    execution_audit={**audit,'_empty':bt.evidence_sets(calendar)}
    control=json.loads((previous/'metrics.json').read_text(encoding='utf-8'))
    runs,ledgers,all_trades,all_equity,all_decisions={},{},[],[],[]
    for key in LABELS:
        selected=signals.loc[observations[f'{key}_pass'].to_numpy()].copy()
        runs[key]=dict(selected_signals=len(selected))
        for cost,settings in [('baseline',s),('stress',replace(s,slippage_per_side_points=s.stress_slippage_per_side_points))]:
            t,e,d=fx.simulate(frame,selected,sessions,execution_audit,settings,rule,f'{key}_{cost}')
            m=bt.summarize(t,e)
            if key=='old_close' and m!=control['runs']['fixed'][cost]:
                raise AssertionError('Previous 7-trade fixed-exit control did not reproduce')
            runs[key][cost]=m
            t['body_growth_steps']=t.entry_at.map(observations.set_index('entry_at').body_growth_steps)
            if cost=='baseline':
                ledgers[key]=t
                runs[key]['groups']=ef.group_metrics(t)
            d['variant'],d['cost']=key,cost
            all_trades.append(t)
            all_equity.append(e)
            all_decisions.append(d)
    score_breakdown={str(score):bt.summarize(ledgers['green_high'][ledgers['green_high'].body_growth_steps.eq(score)])
                     for score in [0,1,2]}
    result=dict(audit=audit,raw_signals=len(signals),runs=runs,body_score_breakdown=score_breakdown,
                old_control_reproduced=True,growth_is_optional_in_main_variant=True,
                limitations=['Observed-month exploratory comparison; no independent holdout.',
                             'Body growth is a bonus in the new main variant, a hard filter only in the separate comparison.'])
    bt.write_json(output/'metrics.json',result)
    comparison(result).to_csv(output/'comparison.csv',index=False)
    observations.to_csv(output/'signal_observations.csv',index=False,float_format='%.17g')
    fifteen.to_csv(output/'fifteen_minute_features.csv',index=False,float_format='%.17g')
    pd.concat(all_trades,ignore_index=True).to_csv(output/'trades_all_runs.csv',index=False)
    pd.concat(all_equity,ignore_index=True).to_csv(output/'equity_all_runs.csv',index=False)
    pd.concat(all_decisions,ignore_index=True).to_csv(output/'signal_decisions.csv',index=False)
    write_report(output,result,observations,fifteen,five,ledgers)
    return result


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config',type=Path,default=ROOT/'config/backtest_selloff_reclaim_green15.ini')
    parser.add_argument('--baseline-report',type=Path)
    parser.add_argument('--fixed-exit-report',type=Path)
    parser.add_argument('--protocol',type=Path)
    parser.add_argument('--output',type=Path,default=ROOT/'reports/selloff_reclaim_descending_green15_202611')
    args=parser.parse_args(argv)
    config=args.config.resolve()
    p=Definition(**read_config(config))
    p.validate()
    source=(args.baseline_report or config.parent/p.baseline_report).resolve()
    previous=(args.fixed_exit_report or config.parent/p.fixed_exit_report).resolve()
    output=args.output.resolve()
    if output in [source,previous]:
        raise ValueError('Cannot overwrite earlier reports')
    output.mkdir(parents=True,exist_ok=True)
    protocol=args.protocol or ROOT/'doc/2026-11_selloff_reclaim_descending_green15.md'
    (output/'settings_snapshot.ini').write_bytes(config.read_bytes())
    (output/'protocol_snapshot.md').write_bytes(Path(protocol).read_bytes())
    bt.write_json(output/'manifest.json',dict(implementation_sha256=bt.sha(__file__),baseline_report=str(source),
        fixed_exit_report=str(previous),settings_sha256=bt.sha(config),protocol_sha256=bt.sha(protocol),
        dependency_sha256={name:bt.sha(ROOT/'src'/name) for name in ['backtest_selloff_reclaim.py',
            'backtest_selloff_reclaim_fixed_exit.py','evaluate_selloff_reclaim_filters.py','session_bars.py','config_io.py']},
        source_hashes={name:bt.sha(source/name) for name in ['manifest.json','input_bars.csv','settings_snapshot.ini','calendar_snapshot.ini']},
        control_hashes={name:bt.sha(previous/name) for name in ['manifest.json','settings_snapshot.ini','metrics.json']},
        replay='conda run -n tss python src/evaluate_selloff_reclaim_green15.py --config INPUT/settings_snapshot.ini '
               '--baseline-report ORIGINAL_V1_REPORT --fixed-exit-report PREVIOUS_FIXED_EXIT_REPORT '
               '--protocol INPUT/protocol_snapshot.md --output NEW_OUTPUT'))
    result=analyze(source,previous,output,p)
    print(comparison(result).to_string(index=False))
    print('Report:',output/'report.html')
    return 0


if __name__=='__main__':
    raise SystemExit(main())
