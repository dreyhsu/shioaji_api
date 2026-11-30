"""Offline reconstruction of entry context; never logs in or writes trading DBs."""
from pathlib import Path
import csv
import json
import sqlite3
import sys

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
OUT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / 'src'))
from session_bars import minute_bars_to_interval
from supertrend import confirmed_supertrend, wilder_rma
from supertrend_ai import confirmed_supertrend_ai
from market_health import SessionCalendar
from indicator_coverage import annotate


def local(value):
    stamp = pd.Timestamp(value)
    return stamp.tz_convert('Asia/Taipei').tz_localize(None) if stamp.tzinfo else stamp


def clean(value):
    if isinstance(value, dict):
        return {k: clean(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [clean(v) for v in value]
    if isinstance(value, pd.Timestamp):
        return str(value)
    if isinstance(value, (np.integer, np.floating)):
        value = value.item()
    return None if isinstance(value, float) and not np.isfinite(value) else value


def features(minutes, calendar):
    result = {}
    for width in (5, 15, 60):
        bars = minute_bars_to_interval(minutes, width)
        bars = annotate(bars, width, calendar, minute_bars=minutes)
        bars['available_at'] = bars.timestamp + pd.Timedelta(minutes=width)
        if width == 60:
            bars = confirmed_supertrend(bars, pd.Timestamp('2026-11-26'), width)
        elif width == 15:
            bars = confirmed_supertrend_ai(bars, pd.Timestamp('2026-11-26'))
        else:
            valid = bars.coverage_minutes.eq(width)
            gap = bars.session_id.eq(bars.session_id.shift()) & bars.timestamp.diff().ne(pd.Timedelta(minutes=width))
            groups = ((~valid) | gap).cumsum()
            for _, part in bars.loc[valid].groupby(groups[valid], sort=False):
                previous = part.close.shift()
                tr = pd.concat([part.high-part.low, (part.high-previous).abs(), (part.low-previous).abs()], axis=1).max(axis=1)
                bars.loc[part.index, 'atr14'] = wilder_rma(tr, 14)
                bars.loc[part.index, 'ma20'] = part.close.rolling(20).mean()
                bars.loc[part.index, 'std20'] = part.close.rolling(20).std(ddof=0)
            bars['bb_upper'] = bars.ma20 + 2*bars.std20
            bars['bb_lower'] = bars.ma20 - 2*bars.std20
        result[width] = bars
    return result


def chart(orders, frame, fs):
    import html
    import plotly.graph_objects as go
    import plotly.io as pio
    from plotly.subplots import make_subplots

    def candles(fig, data, stamp, entry, width, row, col):
        xs = list(range(len(data)))
        fig.add_trace(go.Candlestick(x=xs,open=data.open,high=data.high,low=data.low,close=data.close,
            text=[f'{r.timestamp}<br>O {r.open:,.0f} H {r.high:,.0f}<br>L {r.low:,.0f} C {r.close:,.0f}' for r in data.itertuples()],hoverinfo='text',name=f'{width}m',showlegend=False,
            increasing_line_color='#159678',decreasing_line_color='#c85258'),row=row,col=col)
        fig.add_trace(go.Scatter(x=[len(data)],y=[entry],mode='markers+text',text=[f'{entry:,.1f}'],
            textposition='middle right',textfont=dict(size=10,color='#7048a3'),marker=dict(color='#7048a3',size=9,symbol='diamond'),showlegend=False,
            hovertemplate=f'成交 {stamp}<br>價格 {entry}<extra></extra>'),row=row,col=col)
        fig.add_hline(y=entry,line_color='#8053bc',line_dash='dot',line_width=.7,row=row,col=col)
        if width == 5:
            for field, color in [('ma20','#be8525'), ('bb_upper','#8595a7'), ('bb_lower','#8595a7')]:
                fig.add_trace(go.Scatter(x=xs,y=data[field],mode='lines',line=dict(color=color,width=1),name=field,showlegend=False),row=row,col=col)
        ticks = np.linspace(0,len(data)-1,min(5,len(data)),dtype=int).tolist()
        fig.update_xaxes(tickvals=ticks,ticktext=[pd.Timestamp(data.iloc[i].timestamp).strftime('%m/%d %H:%M') for i in ticks],
            range=[-.8,len(data)+5],rangeslider_visible=False,tickfont=dict(size=9),row=row,col=col)
        fig.update_yaxes(tickfont=dict(size=10),row=row,col=col)

    titles = [f"{idx}. {local(o['entry_at']):%H:%M:%S} {'多' if o['action']=='Buy' else '空'} {o['filled_quantity']}口 @ {o['avg_fill_price']:,.1f}" for idx,o in enumerate(orders,1)]
    fig = make_subplots(rows=3,cols=3,subplot_titles=titles,horizontal_spacing=.055,vertical_spacing=.11)
    for idx, order in enumerate(orders):
        stamp = local(order['entry_at'])
        five = fs[5].loc[lambda d: d.available_at <= stamp].tail(40)
        candles(fig,five,stamp,order['avg_fill_price'],5,idx//3+1,idx%3+1)
    fig.update_layout(template='plotly_white',font=dict(family='Microsoft JhengHei, sans-serif'),height=1380,
        title=dict(text='11/25 進場前市場重建｜TMFL6 已收定 5 分 K<br><sup>紫菱形＝成交價；金線＝MA20；灰線＝布林通道(20,2)。休市以索引壓縮。未含進場後 K 棒。</sup>',x=.03),
        margin=dict(t=105,l=65,r=50,b=40))
    pio.write_html(fig,OUT/'entry_context_grid.html',include_plotlyjs=True,config={'responsive':True,'displaylogo':False})
    pieces = []
    for idx, order in enumerate(orders, 1):
        stamp = local(order['entry_at'])
        fig = make_subplots(rows=2,cols=1,subplot_titles=('已收定 1 分 K','已收定 5 分 K'),vertical_spacing=.12)
        for row, width in enumerate((1,5),1):
            data = frame.loc[frame.minute_start + pd.Timedelta(minutes=1) <= stamp].tail(90).rename(columns={'minute_start':'timestamp'}) if width == 1 else fs[5].loc[lambda d:d.available_at<=stamp].tail(48)
            candles(fig,data,stamp,order['avg_fill_price'],width,row,1)
        fig.update_layout(template='plotly_white',height=780,margin=dict(t=55,b=45,l=65,r=70),font=dict(family='Microsoft JhengHei, sans-serif'))
        pieces.append(f'<section id="entry-{idx}"><h2>{html.escape(titles[idx-1])}</h2>'+pio.to_html(fig,include_plotlyjs=True if idx==1 else False,full_html=False,config={'responsive':True,'displaylogo':False})+'</section>')
    source = '''<!doctype html><html lang="zh-Hant"><meta charset="utf-8"><title>11/25 逐筆進場市場重建</title>
<style>body{font:16px/1.7 "Microsoft JhengHei",sans-serif;margin:28px auto;max-width:1400px;padding:0 24px;color:#243449;background:#fff}h1,h2{line-height:1.4}section{margin:55px 0}nav a{margin-right:20px}p{max-width:1100px}</style>
<h1>2026/11/25 逐筆進場市場重建</h1>
<p>9 批成交時間均由已保存的券商明細配對核實。以下每張圖只顯示進場前已收定 K 棒；當根尚未收定的 K 棒不納入，成交價另以紫色菱形顯示。5 分圖含 MA20 與布林通道(20,2)，休市時間以索引壓縮。</p>
<p>行情使用目前 DB 的歷史修正版。計算依時間因果順序，不使用進場後價格；這不是當時 Dashboard 畫面或資料可得性的完整錄影。VWAP 僅為分鐘 HLC3×量的近似值。對機會品質的評語是結構判讀，未經同條件、固定出場規則及樣本外測試，不能換算成勝率。下表與圖均未依實際獲利排序。</p>
<div id="assessment"></div>
<nav>'''+''.join(f'<a href="#entry-{i}">{local(o["entry_at"]):%H:%M:%S}</a>' for i,o in enumerate(orders,1))+'</nav>'+''.join(pieces)+'</html>'
    assessment = json.loads((OUT/'market_assessments.json').read_text(encoding='utf-8'))
    rows = []
    csv_rows = []
    for order, item in zip(orders, assessment['assessments']):
        cells = [str(local(order['entry_at'])), '多' if order['action']=='Buy' else '空', str(order['filled_quantity']), str(order['avg_fill_price']), item['quality'],item['reason']]
        rows.append('<tr>'+''.join('<td style="padding:12px;border-bottom:1px solid #ddd;vertical-align:top">'+html.escape(x)+'</td>' for x in cells)+'</tr>')
        csv_rows.append(cells)
    table = '<p>'+html.escape(assessment['basis'])+'</p><table style="border-collapse:collapse"><thead><tr>'+''.join('<th>'+x+'</th>' for x in ['成交時間','方向','口數','均價','結構評估','進場前證據'])+'</tr></thead><tbody>'+''.join(rows)+'</tbody></table>'
    source=source.replace('<div id="assessment"></div>',table)
    (OUT/'entry_market_charts.html').write_text(source,encoding='utf-8')
    with (OUT/'entry_quality_assessment.csv').open('w',encoding='utf-8-sig',newline='') as f:
        writer=csv.writer(f)
        writer.writerow(['entry_at','side','quantity','entry_price','qualitative_assessment','pre_entry_evidence'])
        writer.writerows(csv_rows)


def main():
    c = sqlite3.connect(f'file:{(ROOT/"data/tmf.db").as_posix()}?mode=ro', uri=True)
    c.row_factory = sqlite3.Row
    c.execute('PRAGMA query_only=ON')
    c.execute('BEGIN')
    orders = [dict(r) for r in c.execute("SELECT o.*,b.ordno,b.entry_date FROM managed_orders o JOIN broker_order_identities b ON b.order_id=o.id WHERE o.simulation=0 AND o.created_at>='2026-11-25' AND o.created_at<'2026-11-26' ORDER BY o.created_at")]
    observations = []
    for table in ('broker_order_observations', 'broker_order_observation_history'):
        observations += [json.loads(r[0]) for r in c.execute(f'SELECT document FROM {table}')]
    for order in orders:
        matches = [d for d in observations if d.get('ordno') == order['ordno'] and d.get('entry_date') == order['entry_date'] and d.get('action') == order['action'] and d.get('filled_quantity') == order['filled_quantity'] and d.get('fills')]
        assert matches, order['id']
        obs = matches[-1]
        fills = obs['fills']
        assert sum(f[3] for f in fills) == order['filled_quantity']
        assert abs(sum(f[3]*f[4] for f in fills)/order['filled_quantity'] - order['avg_fill_price']) < .0001
        times = sorted(local(f[1]) for f in fills)
        assert times[0] == times[-1]
        order['entry_at'] = str(times[0])
        order['fill_evidence'] = fills
    calendar = SessionCalendar.load(ROOT/'config/market_calendar.ini')
    assert not calendar.error, calendar.error
    frames, contexts = {}, {}
    for code in ('TMFL6','TMFR1'):
        frame = pd.read_sql_query("SELECT * FROM minute_bars WHERE code=? AND minute_start<'2026-11-26' ORDER BY minute_start",c,params=(code,))
        frame.minute_start = pd.to_datetime(frame.minute_start)
        assert frame.minute_start.is_unique
        frames[code] = frame
        contexts[code] = features(frame, calendar.for_code(code))
        frame.to_csv(OUT/f'market_minutes_{code}.csv', index=False)
    results = []
    for order in orders:
        stamp = local(order['entry_at'])
        entry = order['avg_fill_price']
        row = dict(order_id=order['id'], entry_at=stamp, action=order['action'], quantity=order['filled_quantity'], entry_price=entry)
        for code in frames:
            frame = frames[code]
            closed = frame[frame.minute_start + pd.Timedelta(minutes=1) <= stamp]
            current_session = closed.iloc[-1].session_id
            session = closed[closed.session_id.eq(current_session)]
            last = closed.iloc[-1]
            expected = calendar.for_code(code).expected_minutes(session.minute_start.min(), stamp.floor('min'))
            missing = set(expected) - set(session.minute_start) - calendar.for_code(code).empty_minutes
            row[code] = dict(last_minute=last.minute_start, last_close=last.close, session_open=session.iloc[0].open, session_high=session.high.max(), session_low=session.low.min(), session_actual_minutes=len(session), unknown_missing_minutes=len(missing), session_vwap_approx=float(((session.high+session.low+session.close)/3*session.volume).sum()/session.volume.sum()))
            for n in (5,15,30,60):
                block = closed.tail(n)
                row[code][f'last{n}'] = dict(start=block.iloc[0].minute_start, high=block.high.max(), low=block.low.min(), change=block.iloc[-1].close-block.iloc[0].open, range=block.high.max()-block.low.min(), volume=float(block.volume.sum()))
            for width in (5,15,60):
                fs = contexts[code][width]
                known = fs[fs.available_at <= stamp]
                assert known.available_at.max() <= stamp
                cols = ['timestamp','available_at','open','high','low','close','minutes','coverage_minutes']
                cols += ['supertrend','supertrend_direction'] if width!=5 else ['atr14','ma20','bb_upper','bb_lower']
                row[code][f'closed_{width}m'] = known.iloc[-1][cols].to_dict()
                row[code][f'closed_{width}m_prior3'] = known.tail(3)[cols].to_dict('records')
        results.append(clean(row))
        print(json.dumps(clean(row),ensure_ascii=False),flush=True)
    (OUT/'entry_market_context.json').write_text(json.dumps(results,ensure_ascii=False,indent=2),encoding='utf-8')
    (OUT/'verified_entry_times.json').write_text(json.dumps(clean([{k:o[k] for k in ('id','entry_at','ordno','fill_evidence')} for o in orders]),ensure_ascii=False,indent=2),encoding='utf-8')
    c.close()
    chart(orders, frames['TMFL6'], contexts['TMFL6'])


if __name__ == '__main__':
    main()
