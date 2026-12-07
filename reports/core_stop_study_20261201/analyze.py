"""Read-only historical study; never imports a broker or writes a market DB."""
from pathlib import Path
import json
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'src'))
import numpy as np
import pandas as pd
import db
import indicator_coverage as coverage
import session_bars as sb
from market_health import SessionCalendar
from supertrend import calculate_supertrend, confirmed_supertrend

OUT = Path(__file__).resolve().parent
CODE = 'TMFL6'
ENTRY = pd.Timestamp('2026-11-27 23:00:00')
END = pd.Timestamp('2026-12-01 12:00:00')


def inputs():
    conn = sqlite3.connect((ROOT / 'data/tmf.db').as_uri() + '?mode=ro', uri=True)
    conn.row_factory = sqlite3.Row
    minutes = db.load_minute_bars(conn, CODE)
    minutes = minutes.loc[minutes.minute_start < END].copy()
    calendar = SessionCalendar.load(ROOT / 'config/market_calendar.ini').for_code(CODE)
    assert calendar.error is None
    hours = coverage.annotate(sb.minute_bars_to_hourly(minutes), 60, calendar, minute_bars=minutes)
    hours = hours.loc[hours.timestamp + pd.Timedelta(hours=1) <= END].copy()
    complete = hours.coverage_minutes.eq(60) & hours.minutes.gt(0)
    gaps = hours.session_id.eq(hours.session_id.shift()) & hours.timestamp.diff().ne(pd.Timedelta(hours=1))
    groups = ((~complete) | gaps).cumsum()
    for multiplier in (3., 4.):
        for field in ('atr', 'supertrend', 'supertrend_direction'):
            hours[f'{field}_{int(multiplier)}'] = np.nan
        for _, block in hours.loc[complete].groupby(groups[complete], sort=False):
            values = calculate_supertrend(block, atr_length=10, multiplier=multiplier)
            for field in ('atr', 'supertrend', 'supertrend_direction'):
                hours.loc[values.index, f'{field}_{int(multiplier)}'] = values[field].astype(float)
    reference = confirmed_supertrend(hours, END)
    assert np.allclose(reference.supertrend, hours.supertrend_3, equal_nan=True)
    hours['available_at'] = hours.timestamp + pd.Timedelta(hours=1, seconds=2)
    hours.to_csv(OUT / 'hourly_indicators.csv', index=False)
    minutes.loc[minutes.minute_start >= '2026-11-26'].to_csv(OUT / 'minute_path.csv', index=False)
    facts = {}
    for entry in (pd.Timestamp('2026-11-26 01:00:00'), pd.Timestamp('2026-11-26 13:00:00'), ENTRY):
        path = minutes.loc[minutes.minute_start >= entry]
        initial = hours.loc[hours.available_at <= entry].iloc[-1]
        facts[str(entry)] = dict(entry_minute_open=float(path.iloc[0].open),
            low=float(path.low.min()), low_minute=str(path.loc[path.low.idxmin(), 'minute_start']),
            high=float(path.high.max()), high_minute=str(path.loc[path.high.idxmax(), 'minute_start']),
            end_close=float(path.iloc[-1].close), st=float(initial.supertrend_3),
            atr10=float(initial.atr_3), direction=int(initial.supertrend_direction_3))
    expected = calendar.expected_minutes(ENTRY, END)
    actual = set(minutes.loc[minutes.minute_start >= ENTRY, 'minute_start'])
    facts['coverage'] = dict(unknown_missing_minutes=len(expected - actual),
        last_minute=str(minutes.minute_start.max()), empty_evidence_minutes=len(calendar.empty_minutes),
        warmed_history_start=str(minutes.minute_start.min()))
    print(json.dumps(facts, ensure_ascii=False, indent=2), flush=True)
    (OUT / 'path_facts.json').write_text(json.dumps(facts, ensure_ascii=False, indent=2), encoding='utf8')
    conn.close()
    return minutes, hours, facts


def load_ticks():
    """Use received-time boundaries and the code/mode/seq index, never a full scan."""
    cache = OUT / 'tick_path.npz'
    if cache.exists():
        data = np.load(cache)
        return {key: data[key] for key in data.files}
    conn = sqlite3.connect((ROOT / 'data/tmf.db').as_uri() + '?mode=ro', uri=True)
    start_seq = conn.execute('''SELECT seq FROM market_risk_ticks
        WHERE code=? AND mode='production' AND received_at>=? AND received_at<?
        ORDER BY received_at,seq LIMIT 1''', (CODE, str(ENTRY), str(ENTRY + pd.Timedelta(minutes=1)))).fetchone()[0]
    end_seq = conn.execute('''SELECT seq FROM market_risk_ticks
        WHERE code=? AND mode='production' AND received_at>=? AND received_at<?
        ORDER BY received_at DESC,seq DESC LIMIT 1''', (CODE, str(END - pd.Timedelta(minutes=1)), str(END))).fetchone()[0]
    head = conn.execute("SELECT seq FROM market_risk_tick_heads WHERE code=? AND mode='production'", (CODE,)).fetchone()[0]
    assert end_seq <= head, 'Historical tape must be monitor-published'
    print('Loading indexed historical ticks', start_seq, end_seq, flush=True)
    arrays = dict(stamp=[], price=[])
    total = rejected = 0
    last = np.iinfo(np.int64).min
    sql = '''SELECT quote_at,received_at,price FROM market_risk_ticks
        WHERE code=? AND mode='production' AND seq>=? AND seq<=? ORDER BY seq'''
    for chunk in pd.read_sql_query(sql, conn, params=(CODE, start_seq, end_seq), chunksize=50000):
        q = pd.to_datetime(chunk.quote_at, format='mixed').astype('int64').to_numpy()
        r = pd.to_datetime(chunk.received_at, format='mixed').astype('int64').to_numpy()
        p = chunk.price.to_numpy(dtype=float)
        previous = np.maximum.accumulate(np.r_[last, q])[:-1]
        keep = ((q >= ENTRY.value) & (q < END.value) & (r >= ENTRY.value) & (r < END.value)
                & (r-q >= -5_000_000_000) & (r-q <= 10_000_000_000)
                & (q >= previous) & np.isfinite(p) & (p > 0))
        total += len(q)
        rejected += int((~keep).sum())
        if keep.any():
            arrays['stamp'].append(q[keep])
            arrays['price'].append(p[keep])
        last = max(last, int(q.max()))
    conn.close()
    arrays = {key: np.concatenate(value) for key, value in arrays.items()}
    arrays['raw_count'] = np.array(total)
    arrays['rejected_count'] = np.array(rejected)
    np.savez_compressed(cache, **arrays)
    print('Loaded', total, 'ticks, rejected', rejected, flush=True)
    return arrays


def replay(hours, ticks):
    prices, stamps = ticks['price'], ticks['stamp']
    entry = float(prices[0])
    peak_price = np.maximum.accumulate(prices)
    peak_profit = peak_price - entry
    st_times = hours.available_at.astype('int64').to_numpy()
    which = np.searchsorted(st_times, stamps, side='right') - 1
    assert which.min() >= 0
    entry_hour = hours.iloc[which[0]]
    atr0 = float(entry_hour.atr_3)
    cases = []
    for buffer in (0, 50, 100, 150, 200, 300):
        cases.append(dict(name=f'ST3 minus {buffer} points', kind='points', buffer=buffer, trigger=1000, giveback=.5))
    for buffer in (.25, .5, .75, 1.):
        cases.append(dict(name=f'ST3 minus {buffer} ATR', kind='atr', buffer=buffer, trigger=1000, giveback=.5))
    cases.extend([
        dict(name='ST4 only + existing lock', kind='st4', buffer=0, trigger=1000, giveback=.5),
        dict(name='ST3 - 0.5 ATR; trigger 1500, giveback 60%', kind='atr', buffer=.5, trigger=1500, giveback=.6),
        dict(name='ST3 - 0.5 ATR; trigger 2000, giveback 60%', kind='atr', buffer=.5, trigger=2000, giveback=.6),
        dict(name='ST3 - 0.5 ATR; lock off (diagnostic)', kind='atr', buffer=.5, trigger=float('inf'), giveback=.5),
        dict(name='ST3 - 1 ATR; lock off (diagnostic)', kind='atr', buffer=1., trigger=float('inf'), giveback=.5),
        dict(name='Entry - 1.5 ATR; then high-water - 3 ATR', kind='chandelier', buffer=3., trigger=1500, giveback=.6),
    ])
    results = []
    traces = {}
    for case in cases:
        st = hours.supertrend_4.to_numpy()[which] if case['kind']=='st4' else hours.supertrend_3.to_numpy()[which]
        atr = hours.atr_3.to_numpy()[which]
        if case['kind'] == 'points':
            raw = st - case['buffer']
        elif case['kind'] == 'chandelier':
            raw = np.maximum(entry - 1.5 * atr0, peak_price - case['buffer'] * atr)
        else:
            raw = st - case['buffer'] * atr
        raw = np.where(np.isfinite(raw), np.ceil(raw - 1e-9), -np.inf)
        trend_stop = np.maximum.accumulate(raw)
        lock = np.where(peak_profit >= case['trigger'], np.ceil(entry + peak_profit * (1-case['giveback']) - 1e-9), -np.inf)
        stop = np.maximum.accumulate(np.maximum(trend_stop, lock))
        hits = np.flatnonzero(prices <= stop)
        k = int(hits[0]) if len(hits) else len(prices)-1
        exited = bool(len(hits))
        first_lock = np.flatnonzero(np.isfinite(lock[:k+1]))
        result = dict(name=case['name'], entry=entry, initial_stop=float(stop[0]),
            initial_risk_points=entry-float(stop[0]), exited=exited,
            exit_at=str(pd.Timestamp(stamps[k])) if exited else None,
            exit_tick=float(prices[k]) if exited else None,
            trigger_stop=float(stop[k]) if exited else None,
            exit_reason=('profit_lock' if lock[k]>=trend_stop[k] else 'trend_stop') if exited else None,
            pnl_points=float(prices[k]-entry), mfe=float(peak_profit[k]),
            mae=float(max(0, entry-prices[:k+1].min())),
            max_drawdown_points=float((peak_price[:k+1]-prices[:k+1]).max()),
            stop_at_end=float(stop[k]),
            lock_activated_at=str(pd.Timestamp(stamps[first_lock[0]])) if len(first_lock) else None)
        results.append(result)
        traces[case['name']] = stop
    frame = pd.DataFrame(results)
    frame.to_csv(OUT / 'scenario_results.csv', index=False)
    print(frame.to_string(index=False), flush=True)
    # Minute-level equality is independent evidence for tick tape price coverage.
    full = dict(entry_at=str(pd.Timestamp(stamps[0])), entry=entry, end_tick_at=str(pd.Timestamp(stamps[-1])),
        end_tick=float(prices[-1]), high=float(prices.max()), high_at=str(pd.Timestamp(stamps[prices.argmax()])),
        low=float(prices.min()), low_at=str(pd.Timestamp(stamps[prices.argmin()])),
        max_drawdown_points=float((peak_price-prices).max()),
        max_drawdown_at=str(pd.Timestamp(stamps[np.argmax(peak_price-prices)])),
        tick_count=len(prices), raw_count=int(ticks['raw_count']), rejected_count=int(ticks['rejected_count']),
        entry_atr10=atr0, entry_st=float(entry_hour.supertrend_3))
    # Minimum constant buffer for survival is hindsight diagnostic, not a fitted setting.
    running_st=np.maximum.accumulate(hours.supertrend_3.to_numpy()[which])
    valid=running_st-prices
    full['minimum_fixed_buffer_hindsight']=max(0,float(valid.max())+1)
    full['worst_st_breach_at']=str(pd.Timestamp(stamps[valid.argmax()]))
    (OUT / 'tick_facts.json').write_text(json.dumps(full, indent=2), encoding='utf8')
    print('TICK_FACTS', json.dumps(full, indent=2), flush=True)
    return results, traces


def plot(minutes, ticks, results, traces):
    import plotly.graph_objects as go
    from plotly.subplots import make_subplots
    plotted_sessions = minutes.loc[minutes.minute_start >= ENTRY, 'session_id'].unique()
    vwap_inputs = minutes.loc[minutes.session_id.isin(plotted_sessions)].copy()
    for session, group in vwap_inputs.groupby('session_id', sort=False):
        assert group.iloc[0].minute_start == sb.session_anchor(session), 'VWAP requires the session opening history'
    unit_price = vwap_inputs.amount / vwap_inputs.volume
    assert (vwap_inputs.volume.gt(0) & unit_price.between(vwap_inputs.low-.01, vwap_inputs.high+.01)).all(), 'Invalid amount/volume for VWAP'
    vwap_inputs['session_volume'] = vwap_inputs.groupby('session_id', sort=False).volume.cumsum()
    vwap_inputs['session_amount'] = vwap_inputs.groupby('session_id', sort=False).amount.cumsum()
    vwap_inputs['session_vwap'] = vwap_inputs.session_amount / vwap_inputs.session_volume
    for _, group in vwap_inputs.groupby('session_id', sort=False):
        assert np.isclose(group.iloc[0].session_vwap, group.iloc[0].amount/group.iloc[0].volume)
        assert np.isclose(group.iloc[-1].session_vwap, group.amount.sum()/group.volume.sum())
    vwap_inputs[['minute_start','session_id','session_vwap','session_amount','session_volume']].to_csv(OUT/'session_vwap.csv',index=False)
    path = vwap_inputs.loc[vwap_inputs.minute_start >= ENTRY].reset_index(drop=True)
    times = path.minute_start.astype('int64').to_numpy()
    idx = np.searchsorted(ticks['stamp'], times + 60_000_000_000, side='left')-1
    idx = np.clip(idx, 0, len(ticks['stamp'])-1)
    x = np.arange(len(path))
    labels = path.minute_start.dt.strftime('%m/%d %H:%M').to_numpy()
    fig = make_subplots(rows=2, cols=1, vertical_spacing=.13, row_heights=[.66,.34],
        subplot_titles=['11/27 23:00 至 12/1 12:00：休市時間壓縮', '進場後 15 分鐘：緩衝與第一次洗盤'])
    fig.add_trace(go.Scatter(x=x, y=path.close, name='月份合約 1 分 K 收盤',
        customdata=labels, hovertemplate='%{customdata}<br>價格 %{y:,.0f}<extra></extra>',
        line=dict(color='#334155',width=1)),row=1,col=1)
    for number, (_, group) in enumerate(path.groupby('session_id',sort=False)):
        fig.add_trace(go.Scatter(x=group.index.to_numpy(),y=group.session_vwap,
            name='VWAP（日／夜盤各自重置）',legendgroup='session-vwap',showlegend=number==0,
            customdata=group.minute_start.dt.strftime('%m/%d %H:%M').to_numpy(),
            hovertemplate='%{customdata}<br>時段 VWAP %{y:,.2f}<extra></extra>',
            line=dict(color='#d97706',width=2)),row=1,col=1)
    for name,color,label in [('ST3 minus 0.5 ATR','#059669','ST − 0.5 ATR＋原回撤保護'),
                             ('ST3 minus 100 points','#2563eb','ST − 100 點＋原回撤保護')]:
        fig.add_trace(go.Scatter(x=x,y=traces[name][idx],name=label,customdata=labels,
            hovertemplate='%{customdata}<br>停損 %{y:,.0f}<extra></extra>',
            line=dict(color=color,width=1.8,shape='hv')),row=1,col=1)
    fig.add_hline(y=38666,line_dash='dot',line_color='#94a3b8',row=1,col=1)
    locations=[0]+[i for i in range(1,len(path)) if path.loc[i,'session_id']!=path.loc[i-1,'session_id']]+[len(path)-1]
    fig.update_xaxes(tickmode='array',tickvals=locations,ticktext=[labels[i] for i in locations],row=1,col=1)
    zoom=path.iloc[:15]
    fig.add_trace(go.Candlestick(x=np.arange(len(zoom)),open=zoom.open,high=zoom.high,low=zoom.low,close=zoom.close,
        name='進場後 1 分 K',increasing_line_color='#dc2626',decreasing_line_color='#059669'),row=2,col=1)
    fig.add_trace(go.Scatter(x=np.arange(len(zoom)),y=zoom.session_vwap,
        name='VWAP（日／夜盤各自重置）',legendgroup='session-vwap',showlegend=False,
        customdata=zoom.minute_start.dt.strftime('%m/%d %H:%M').to_numpy(),
        hovertemplate='%{customdata}<br>時段 VWAP %{y:,.2f}<extra></extra>',
        line=dict(color='#d97706',width=2)),row=2,col=1)
    for name,color,label in [('ST3 minus 0 points','#dc2626','原停損 38,567'),
                             ('ST3 minus 100 points','#2563eb','ST − 100 點：38,467'),
                             ('ST3 minus 0.5 ATR','#059669','ST − 0.5 ATR：約 38,410')]:
        result=next(r for r in results if r['name']==name)
        fig.add_trace(go.Scatter(x=[0,14],y=[result['initial_stop']]*2,name=label,
            mode='lines',line=dict(color=color,dash='dash',width=1.7)),row=2,col=1)
    fig.add_annotation(x=5,y=38482,text='23:05 最低 38,482',showarrow=True,ax=90,ay=-35,row=2,col=1)
    fig.update_xaxes(tickmode='array',tickvals=[0,5,10,14],ticktext=['23:00','23:05','23:10','23:14'],
        rangeslider_visible=False,row=2,col=1)
    fig.update_layout(title='TMFL6 底單多單：SuperTrend 緩衝與 VWAP（歷史觸價試算）',height=850,
        template='plotly_white',font=dict(family='Microsoft JhengHei, sans-serif'),
        margin=dict(l=70,r=25,t=110,b=80),legend=dict(orientation='h',y=-.10),
        annotations=list(fig.layout.annotations)+[dict(text='VWAP＝時段累計 amount ÷ 累計 volume，自開盤累計；未模擬成交滑價或當時服務中斷。',
            xref='paper',yref='paper',x=0,y=1.10,showarrow=False,xanchor='left',font=dict(size=12,color='#64748b'))])
    fig.update_yaxes(title_text='價格（點）')
    fig.write_html(OUT/'comparison.html',include_plotlyjs=True,full_html=True)

def verify(minutes, hours, ticks):
    minute_ns = ticks['stamp'] // 60_000_000_000 * 60_000_000_000
    stamps, starts = np.unique(minute_ns, return_index=True)
    tape = pd.DataFrame(dict(minute_start=pd.to_datetime(stamps),
        tick_low=np.minimum.reduceat(ticks['price'],starts),
        tick_high=np.maximum.reduceat(ticks['price'],starts)))
    bars = minutes.loc[minutes.minute_start>=ENTRY, ['minute_start','low','high']]
    joined = bars.merge(tape,on='minute_start',how='outer',indicator=True)
    matched = joined.loc[joined['_merge']=='both']
    exceptions = joined.loc[(joined['_merge']!='both') | (joined.low!=joined.tick_low) | (joined.high!=joined.tick_high)]
    exceptions.to_csv(OUT/'tick_minute_exceptions.csv',index=False)
    # Bound every minute conservatively: make its high and any new closed-hour
    # stop available BEFORE its low. If even that stop is never touched, missing
    # tick ordering and these few tape differences cannot change survival.
    path=minutes.loc[minutes.minute_start>=ENTRY].reset_index(drop=True)
    times=(path.minute_start + pd.Timedelta(minutes=1)-pd.Timedelta(nanoseconds=1)).astype('int64').to_numpy()
    which=np.searchsorted(hours.available_at.astype('int64').to_numpy(),times,side='right')-1
    st=hours.supertrend_3.to_numpy()[which]
    atr=hours.atr_3.to_numpy()[which]
    peak=np.maximum.accumulate(path.high.to_numpy())-float(ticks['price'][0])
    lock=np.where(peak>=1000,np.ceil(float(ticks['price'][0])+peak*.5),-np.inf)
    conservative={}
    initial=hours.loc[hours.available_at<=ENTRY].iloc[-1]
    for name,candidate,initial_level in [
            ('ST minus 100 points',st-100,initial.supertrend_3-100),
            ('ST minus 0.5 ATR',st-.5*atr,initial.supertrend_3-.5*initial.atr_3),
            ('ST minus 1 ATR',st-atr,initial.supertrend_3-initial.atr_3)]:
        candidate[0]=max(candidate[0],initial_level)
        levels=np.maximum.accumulate(np.maximum(np.ceil(candidate-1e-9),lock))
        crossed=path.low.to_numpy()<=levels
        conservative[name]=dict(possible_crossing_minutes=int(crossed.sum()),minimum_clearance_points=float((path.low.to_numpy()-levels).min()))
    metadata = dict(code=CODE, mode='historical production data only', timezone='Asia/Taipei',
        entry=str(ENTRY), cutoff_exclusive=str(END), db_access='SQLite mode=ro; unified DB only',
        tick_price_minutes=len(tape), stored_price_minutes=len(bars),
        minute_without_ticks=int((joined['_merge']=='left_only').sum()),
        tick_minute_without_bar=int((joined['_merge']=='right_only').sum()),
        minute_low_mismatches=int((matched.low != matched.tick_low).sum()),
        minute_high_mismatches=int((matched.high != matched.tick_high).sum()),
        conservative_minute_verification=conservative,
        bar_availability='hour end plus 2 seconds; only proven complete bars; ATR(10) Wilder RMA',
        stops='long only; ceil to 1 point; ratchet upward only; tick touch exits',
        profit_lock='peak since entry; activate at +1000 inclusive; retain 50%; ceil protection upward',
        reference_price='first stored eligible trade tick; not a claimed broker fill',
        vwap='cumulative minute amount / cumulative minute volume; reset at 08:45 day open and 15:00 night open; no midnight reset; includes session history before entry',
        limitations=['One selected historical winning episode; not out-of-sample validation.',
            'Recorded price path with current corrected historical bars; not a reconstruction of historical service health.',
            'No broker sessions, orders, position changes, slippage, fees, taxes, or actual fills.',
            'Cutoff is user-specified; it does not identify the end of a trend in real time.'])
    (OUT/'methodology.json').write_text(json.dumps(metadata,ensure_ascii=False,indent=2),encoding='utf8')
    print('VERIFICATION',json.dumps(metadata,ensure_ascii=False),flush=True)


if __name__ == '__main__':
    minutes, hours, facts = inputs()
    ticks = load_ticks()
    results, traces = replay(hours, ticks)
    plot(minutes, ticks, results, traces)
    verify(minutes, hours, ticks)
