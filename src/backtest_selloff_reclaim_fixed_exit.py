"""Frozen original 15m-trend entries, reference-candle stop and fixed-point target.

Keeps the original research implementation unchanged for reproducible controls.
No broker imports, database writes, live orders or production configuration edits.
"""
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
import evaluate_selloff_reclaim_filters as ef

ROOT = Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class ExitRule:
    baseline_report: str = '../reports/selloff_reclaim_202611'
    filter_report: str = '../reports/selloff_reclaim_filters_202611'
    signal_variant: str = 'trend_only'
    stop_basis: str = 'reference_candle_low'
    stop_buffer_points: float = 0.
    target_points: float = 200.
    preserve_time_exits: bool = True

    def validate(self):
        if (self.signal_variant != 'trend_only' or self.stop_basis != 'reference_candle_low'
                or self.stop_buffer_points != 0 or self.preserve_time_exits is not True):
            raise ValueError('This experiment supports the original trend entries and exact green low only')
        if not math.isfinite(self.target_points) or self.target_points <= 0:
            raise ValueError('Target points must be finite and positive')


def entry_levels(lookup, empty, code, signal, raw_entry, s, rule, legacy=False):
    until = signal['entry_at'] if legacy else signal['reference_at']+bt.FIVE
    if until > signal['entry_at']:
        raise ValueError('Reference candle is not closed at entry')
    path = pd.date_range(signal['reference_at'],until,freq='min',inclusive='left')
    missing = [t for t in path if (code,t) not in lookup and t not in empty.get(code,set())]
    prices = [lookup[(code,t)] for t in path if (code,t) in lookup]
    if missing or not prices:
        return None,'unscorable_stop_history'
    low = min(row.low for row in prices)
    stop = (math.floor((low-s.stop_buffer_points)/s.tick_size+1e-10)*s.tick_size) if legacy else low
    entry = raw_entry+s.slippage_per_side_points
    if raw_entry <= stop or entry-stop <= 0:
        return None,'entry_gap_below_stop'
    offset = s.target_r*(entry-stop) if legacy else rule.target_points
    target = math.ceil((entry+offset)/s.tick_size-1e-10)*s.tick_size
    return dict(stop=float(stop),target=float(target),entry_price=float(entry),
                raw_entry=float(raw_entry),risk=float(entry-stop)),None


def simulate(frame,signals,sessions,audit,s,rule,label='fixed',legacy=False):
    """Same execution order as v1; only entry-level construction is a policy."""
    lookup={(row.code,row.minute_start):row for row in frame.itertuples(index=False)}
    signal_map={row.entry_at:row._asdict() for row in signals.itertuples(index=False)}
    empty=audit.get('_empty',{})
    unscorable=set(audit['unscorable_execution_sessions'])
    cash,position,last_exit=0.,None,None
    trades,equity,decisions=[],[],[]

    def close(stamp,raw,reason,precision):
        nonlocal cash,position,last_exit
        p=position
        price=raw-s.slippage_per_side_points
        taxes=p['entry_tax']+bt.tax(price,s)
        points=price-p['entry_price']
        net=points*s.point_value_ntd-2*s.commission_per_side_ntd-taxes
        cash+=points*s.point_value_ntd-s.commission_per_side_ntd-bt.tax(price,s)
        trades.append(dict(trade_id=len(trades)+1,run=label,opening_date=p['window']['opening_date'],
            session_kind=p['window']['kind'],contract=p['contract'],
            **{k:p['signal'][k] for k in ['reference_at','signal_at','entry_at','reference_atr','level','age','signal_close']},
            exit_at=stamp,exit_precision=precision,exit_reason=reason,raw_entry=p['raw_entry'],
            entry_price=p['entry_price'],raw_exit=float(raw),exit_price=float(price),stop=p['stop'],
            target=p['target'],risk_points=p['risk'],raw_gross_points=float(raw-p['raw_entry']),
            gross_points_after_slippage=float(points),slippage_ntd=2*s.slippage_per_side_points*s.point_value_ntd,
            commission_ntd=2*s.commission_per_side_ntd,tax_ntd=taxes,net_ntd=float(net),
            net_points=float(net/s.point_value_ntd),net_r=float(net/(p['risk']*s.point_value_ntd)),
            held_minutes=float((stamp-p['signal']['entry_at'])/bt.MINUTE)))
        position,last_exit=None,stamp

    for window in sessions:
        code=bt.contract_at(window['start'],s)
        if window['id'] in unscorable:
            for signal in signal_map.values():
                if signal['session_id']==window['id']:
                    decisions.append(dict(**signal,run=label,status='unscorable_execution_session'))
            continue
        previous_mark=cash
        for stamp in pd.date_range(window['start'],window['end'],freq='min',inclusive='left'):
            bar=lookup.get((code,stamp))
            signal=signal_map.get(stamp)
            if position is not None and bar is not None:
                hit=bt.protective_fill(position,bar,at_open=True)
                if hit:
                    close(stamp,*hit,'minute_open')
                elif stamp>=position['deadline']:
                    reason='session_end' if position['deadline']==window['flat_at'] else 'time_limit'
                    close(stamp,bar.open,reason,'minute_open')
            if signal is not None:
                if stamp>=window['flat_at']:
                    status='after_entry_cutoff'
                elif position is not None:
                    status='already_holding'
                elif last_exit==stamp:
                    status='same_minute_as_exit'
                elif bar is None:
                    status='no_actual_entry_price'
                else:
                    levels,status=entry_levels(lookup,empty,code,signal,bar.open,s,rule,legacy)
                    if levels is not None:
                        entry_tax=bt.tax(levels['entry_price'],s)
                        cash-=s.commission_per_side_ntd+entry_tax
                        position=dict(**levels,signal=signal,window=window,contract=code,entry_tax=entry_tax,
                            deadline=min(stamp+pd.Timedelta(minutes=s.max_hold_minutes),window['flat_at']))
                        status='entered'
                decisions.append(dict(**signal,run=label,status=status))
            if position is not None and bar is not None:
                hit=bt.protective_fill(position,bar)
                if hit:
                    close(stamp,*hit,'minute_open' if hit[1].endswith('_gap') else 'within_minute')
            if position is None:
                marked=cash
            elif bar is not None:
                liquidation=bar.close-s.slippage_per_side_points
                marked=cash+(liquidation-position['entry_price'])*s.point_value_ntd-s.commission_per_side_ntd-bt.tax(liquidation,s)
            else:
                marked=previous_mark
            equity.append(dict(run=label,minute_start=stamp,opening_date=window['opening_date'],
                session_kind=window['kind'],equity_ntd=float(marked),realized_cash_ntd=float(cash),observed_price=bar is not None))
            previous_mark=marked
        if position is not None:
            raise ValueError(f'No executable flat price at session end: {window["id"]}')
    trades=pd.DataFrame(trades,columns=bt.TRADE_COLUMNS)
    if not math.isclose(cash,float(trades.net_ntd.sum()),abs_tol=1e-7):
        raise AssertionError('Ledger does not reconcile')
    return trades,pd.DataFrame(equity),pd.DataFrame(decisions)


def table(frame):
    return frame.to_html(index=False,border=0,escape=True,na_rep='—',float_format=lambda v:f'{v:,.2f}') if len(frame) else '<p>無資料。</p>'


def comparison(result):
    rows=[]
    for variant,label in [('legacy','原出場：區間低點減1、2R'),('fixed','綠K低點、固定200點')]:
        for cost in ['baseline','stress']:
            m=result['runs'][variant][cost]
            rows.append(dict(組別=label,成本='主測2點滑價' if cost=='baseline' else '壓力5點滑價',
                筆數=m['trades'],勝=m['wins'],負=m['losses'],
                勝率百分比=m['win_rate']*100 if m['win_rate'] is not None else None,
                淨損益元=m['net_ntd'],平均每筆元=m['average_net_ntd'],獲利因子=m['profit_factor'],
                最大回撤元=m['maximum_drawdown_ntd']))
    return pd.DataFrame(rows)


def write_report(output,result,frame,five,trades):
    links=[]
    for t in trades.itertuples():
        begin,until=t.reference_at-12*bt.FIVE,t.exit_at+3*bt.FIVE
        sb=five[five.timestamp.between(begin,until)&five.complete]
        actual=frame[frame.code.eq(t.contract)&frame.minute_start.ge(begin)&frame.minute_start.lt(until+bt.FIVE)]
        ab=bt.minute_bars_to_interval(actual,5)
        signal=bt.candle_svg(sb,[('參考綠K高點',t.level)],[('參考綠K',t.reference_at),('訊號紅K',t.signal_at)])
        fill=bt.candle_svg(ab,[('進場',t.entry_price),('綠K低點停損',t.stop),('固定200點停利',t.target)],
                          [('進場',t.entry_at),('出場分鐘',t.exit_at.floor('5min'))])
        name=f'trade_{t.trade_id:03d}.html'
        page=f'''<!doctype html><html lang="zh-Hant"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>綠K低點、200點停利：交易 {t.trade_id}</title><style>{bt.STYLE}</style><main><a href="report.html">回報告</a>
<h1>#{t.trade_id} {t.entry_at} · 淨損益 NT${t.net_ntd:,.0f}</h1>
<section><h2>TMFR1 五分進場訊號</h2>{signal}</section>
<section><h2>{t.contract} 出場</h2><p>{t.exit_at}，{t.exit_reason}（{t.exit_precision}）。
固定200點是價格門檻，仍扣出場滑價、雙邊手續費與稅；碰價時間只確定到分鐘。</p>{fill}</section></main></html>'''
        (output/name).write_text(page,encoding='utf-8')
        links.append(f'<li><a href="{name}">{t.entry_at} {t.exit_reason} NT${t.net_ntd:,.0f}</a></li>')
    groups=[]
    for variant in ['legacy','fixed']:
        m=result['runs'][variant]['groups']['before_2026_11_27']
        groups.append(dict(組別=variant,筆數=m['trades'],勝=m['wins'],負=m['losses'],淨損益元=m['net_ntd']))
    exits=[]
    for variant in ['legacy','fixed']:
        exits.extend(dict(組別=variant,出場原因=reason,筆數=count)
                     for reason,count in result['runs'][variant]['baseline']['exit_reasons'].items())
    page=f'''<!doctype html><html lang="zh-Hant"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>原十五分跌勢版：綠K低點停損與200點停利</title><style>{bt.STYLE}</style><main>
<h1>原十五分跌勢版：綠K低點停損、200點停利</h1>
<p>{result['audit']['first_session']} 至 {result['audit']['last_session_end']}（終點不含），每次1口微台。
本次只改出場，保留原十五分跌勢組的進場；不加入長下影線、不採放寬到22筆版本。</p>
<section><h2>比較</h2>{table(comparison(result))}</section>
<section><h2>固定規則</h2><p>停損直接取參考綠K對應的實際月份合約五分鐘最低價，不另減1點，
不往後改取更低低點。停利為含進場滑價的成交價加200點。原60分鐘持有上限、時段結束前5分鐘平倉保留。</p>
<p>同分鐘同碰停損、停利，先算停損；跳空另處理。主測單邊滑價2點，壓力5點，均含原手續費與估計稅。
名目200點停利不等於扣成本後淨賺200點。</p>
<a href="protocol_snapshot.md">執行前規則</a> · <a href="settings_snapshot.ini">INI快照</a></section>
<section><h2>新規則全部交易</h2>{table(trades[['trade_id','reference_at','entry_at','entry_price','stop','target',
    'risk_points','exit_at','exit_reason','exit_price','net_ntd']])}<ol>{''.join(links)}</ol></section>
<section><h2>出場原因</h2>{table(pd.DataFrame(exits))}<h2>11/27之前</h2>{table(pd.DataFrame(groups))}</section>
<section><h2>限制與重現</h2><p>十一月已參與多次條件設計，這是樣本內探索性比較，非獨立驗證。
同一批進場訊號最多仍是原有機會，出場變更不保證增加至每月20筆。沒有券商登入、正式送單或設定套用。</p>
<a href="trades_all_runs.csv">全部交易</a> · <a href="comparison.csv">比較</a> · <a href="signals.csv">原進場訊號</a> ·
<a href="metrics.json">完整統計</a> · <a href="manifest.json">來源雜湊</a></section></main></html>'''
    (output/'report.html').write_text(page,encoding='utf-8')


def analyze(source,filter_source,output,rule):
    rule.validate()
    ef.check_source(source)
    s=bt.Settings(**read_config(source/'settings_snapshot.ini'))
    f=ef.Filters(**read_config(filter_source/'settings_snapshot.ini'))
    original=json.loads((filter_source/'metrics.json').read_text(encoding='utf-8'))
    frame=bt.normalize(pd.read_csv(source/'input_bars.csv',float_precision='round_trip'))
    calendar=read_config(source/'calendar_snapshot.ini')
    sessions,pending,history,cutoff=bt.session_plan(calendar,frame,s)
    five=bt.make_five(frame,history,calendar,s)
    all_signals,_=bt.find_signals(five,s)
    all_signals=all_signals[all_signals.session_id.isin({w['id'] for w in sessions})].copy()
    fifteen=ef.make_fifteen(frame,history,calendar,s,f)
    observations=ef.signal_observations(all_signals,five,fifteen,f)
    signals=all_signals.loc[observations.trend_pass.to_numpy()].copy()
    audit=bt.audit_input(frame,calendar,sessions,pending,cutoff,s)
    execution_audit={**audit,'_empty':bt.evidence_sets(calendar)}
    runs,ledgers,all_trades,all_equity,all_decisions={},{},[],[],[]
    for variant in ['legacy','fixed']:
        runs[variant]={}
        for cost,settings in [('baseline',s),('stress',replace(s,slippage_per_side_points=s.stress_slippage_per_side_points))]:
            label=f'{variant}_{cost}'
            trades,equity,decisions=simulate(frame,signals,sessions,execution_audit,settings,rule,label,legacy=variant=='legacy')
            m=bt.summarize(trades,equity)
            if variant=='legacy':
                old_trades,old_equity,old_decisions=bt.simulate(frame,signals,sessions,execution_audit,settings,label)
                pd.testing.assert_frame_equal(trades,old_trades)
                pd.testing.assert_frame_equal(equity,old_equity)
                pd.testing.assert_frame_equal(decisions,old_decisions)
                if m!=original['runs']['trend_only'][cost]:
                    raise AssertionError('Original 15m-trend baseline no longer reproduces')
            runs[variant][cost]=m
            if cost=='baseline':
                ledgers[variant]=trades
                runs[variant]['groups']=ef.group_metrics(trades)
            all_trades.append(trades)
            all_equity.append(equity)
            all_decisions.append(decisions)
    result=dict(audit=audit,signals=len(signals),runs=runs,original_control_reproduced=True,
                target_points=rule.target_points,stop_basis=rule.stop_basis,stop_buffer_points=rule.stop_buffer_points,
                limitations=['Already observed November data; no independent holdout.',
                             'The 60-minute and session-end exits are preserved.',
                             'Nominal target distance is not net profit after exit slippage and fees.'])
    bt.write_json(output/'metrics.json',result)
    comparison(result).to_csv(output/'comparison.csv',index=False)
    signals.to_csv(output/'signals.csv',index=False,float_format='%.17g')
    observations.to_csv(output/'signal_observations.csv',index=False,float_format='%.17g')
    ledgers['fixed'].to_csv(output/'trades.csv',index=False)
    pd.concat(all_trades,ignore_index=True).to_csv(output/'trades_all_runs.csv',index=False)
    pd.concat(all_equity,ignore_index=True).to_csv(output/'equity_all_runs.csv',index=False)
    pd.concat(all_decisions,ignore_index=True).to_csv(output/'signal_decisions.csv',index=False)
    write_report(output,result,frame,five,ledgers['fixed'])
    return result


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config',type=Path,default=ROOT/'config/backtest_selloff_reclaim_fixed_exit.ini')
    parser.add_argument('--baseline-report',type=Path)
    parser.add_argument('--filter-report',type=Path)
    parser.add_argument('--protocol',type=Path)
    parser.add_argument('--output',type=Path,default=ROOT/'reports/selloff_reclaim_green_low_target200_202611')
    args=parser.parse_args(argv)
    config=args.config.resolve()
    rule=ExitRule(**read_config(config))
    rule.validate()
    source=(args.baseline_report or config.parent/rule.baseline_report).resolve()
    filter_source=(args.filter_report or config.parent/rule.filter_report).resolve()
    output=args.output.resolve()
    if output in [source,filter_source]:
        raise ValueError('Cannot overwrite prior reports')
    output.mkdir(parents=True,exist_ok=True)
    protocol=args.protocol or ROOT/'doc/2026-11_selloff_reclaim_green_low_target200.md'
    (output/'settings_snapshot.ini').write_bytes(config.read_bytes())
    (output/'protocol_snapshot.md').write_bytes(Path(protocol).read_bytes())
    bt.write_json(output/'manifest.json',dict(implementation_sha256=bt.sha(__file__),baseline_report=str(source),
        filter_report=str(filter_source),settings_sha256=bt.sha(config),protocol_sha256=bt.sha(protocol),
        dependency_sha256={name:bt.sha(ROOT/'src'/name) for name in [
            'backtest_selloff_reclaim.py','evaluate_selloff_reclaim_filters.py','session_bars.py','config_io.py']},
        source_hashes={name:bt.sha(source/name) for name in ['manifest.json','input_bars.csv','settings_snapshot.ini','calendar_snapshot.ini']},
        filter_source_hashes={name:bt.sha(filter_source/name) for name in ['manifest.json','settings_snapshot.ini','metrics.json']},
        replay='conda run -n tss python src/backtest_selloff_reclaim_fixed_exit.py '
               '--config INPUT/settings_snapshot.ini --baseline-report ORIGINAL_V1_REPORT --filter-report ORIGINAL_FILTER_REPORT '
               '--protocol INPUT/protocol_snapshot.md --output NEW_OUTPUT'))
    result=analyze(source,filter_source,output,rule)
    print(comparison(result).to_string(index=False))
    print('Report:',output/'report.html')
    return 0


if __name__=='__main__':
    raise SystemExit(main())
