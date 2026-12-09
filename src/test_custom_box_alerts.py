"""Real 12/4 close sequence, mirrored signals, complete windows and durable claims."""
import json
import sqlite3
from types import SimpleNamespace as NS

import pandas as pd
import pytest

import alert_rules as ar
import custom_boxes
from custom_box_alerts import CustomBoxAlerts, DEFAULTS, RULE, candles, evaluate, live_source_ready
import db
import market_health as mh


def box(**updates):
    return dict(id='box-1', mode='production', code='TMFR1', label='<my box>',
        top=42150., bottom=41200., start_time=1, end_time=2, timeframe='1h', enabled=1,
        revision=1, activated_at='2026-12-04 08:40:00', updated_at='2026-12-04 08:40:00', **updates)


def tape():
    rows = []
    # The actual six 5m O/H/L/C values queried from the canonical broker bars.
    values = [(42356,42495,42264,42404),(42402,42450,42333,42418),
              (42420,42500,42376,42496),(42500,42573,42246,42275),
              (42275,42409,42200,42346),(42343,42345,42013,42035)]
    for stamp, (o,h,l,c) in zip(pd.date_range('2026-12-04 08:45',periods=6,freq='5min'),values):
        for i in range(5):
            rows.append(dict(minute_start=stamp+pd.Timedelta(minutes=i),open=o,high=h,low=l,close=c))
    return pd.DataFrame(rows)


def test_dec4_baseline_no_early_signal_and_0915_short():
    minutes=tape()
    for when in ('09:05','09:10'):
        end=pd.Timestamp('2026-12-04 '+when)
        assert evaluate(box(),candles(minutes,end,15),end,DEFAULTS) is None
    end=pd.Timestamp('2026-12-04 09:15')
    hit=evaluate(box(),candles(minutes,end,15),end,DEFAULTS)
    assert hit and '箱頂外急返空單機會' in hit.message
    for text in ('311.00','62.20','115.00','461.00','強急返','09:15','&lt;my box&gt;'):
        assert text in hit.message
    assert hit.key=='custom:box-1:v1:top'


def test_mirrored_long_and_strength_optional():
    minutes=tape()
    for left,right in [('open','open'),('high','low'),('low','high'),('close','close')]:
        # Mirror around the midpoint of the same box.
        minutes[left]=83350-tape()[right]
    end=pd.Timestamp('2026-12-04 09:15')
    bars=candles(minutes,end,15)
    hit=evaluate(box(),bars,end,DEFAULTS)
    assert hit and '箱底外急返多單機會' in hit.message and hit.key.endswith(':bottom')
    del bars[end-pd.Timedelta(minutes=20)]
    assert '資料不足' in evaluate(box(),bars,end,DEFAULTS).message


@pytest.mark.parametrize('delta,depth,expected', [(150,50,True),(149,50,False),(150,49,False)])
def test_inclusive_thresholds(delta,depth,expected):
    end=pd.Timestamp('2026-12-04 09:15')
    cur=42150-depth
    bars={end-pd.Timedelta(minutes=10):dict(close=cur+delta),end-pd.Timedelta(minutes=5):dict(close=cur)}
    assert bool(evaluate(box(),bars,end,DEFAULTS))==expected


def test_wick_reentry_and_traversing_whole_box_do_not_confirm():
    end=pd.Timestamp('2026-12-04 09:15')
    bars=candles(tape(),end,15)
    bars[end-pd.Timedelta(minutes=5)]['close']=42170
    assert not evaluate(box(),bars,end,DEFAULTS)
    bars[end-pd.Timedelta(minutes=5)]['close']=41000
    assert not evaluate(box(),bars,end,DEFAULTS)


@pytest.mark.parametrize('damage', ['missing','duplicate','nan'])
def test_bad_minute_window_is_not_complete(damage):
    minutes=tape()
    if damage=='missing': minutes=minutes.drop(27)
    elif damage=='duplicate': minutes=pd.concat([minutes,minutes.iloc[[27]]])
    else: minutes.loc[27,'close']=float('nan')
    end=pd.Timestamp('2026-12-04 09:15')
    assert not evaluate(box(),candles(minutes,end,15),end,DEFAULTS)


@pytest.mark.parametrize('field,value', [('reverse_points',0),('reverse_points',True),
    ('reentry_points',-1),('strength_points',float('inf')),('strength_window_minutes',7),
    ('strength_window_minutes',True),('strength_window_minutes',125),('top_enabled','false')])
def test_config_invalid_keeps_previous(tmp_path,field,value):
    path=tmp_path/'alerts.json'
    path.write_text(json.dumps({RULE:dict(reverse_points=175)}))
    config=ar.AlertConfig(path)
    path.write_text(json.dumps({RULE:{field:value}}))
    assert not config.reload() and config.last_error
    assert config.rule(RULE)['reverse_points']==175


@pytest.fixture
def rig(tmp_path):
    conn=sqlite3.connect(':memory:');conn.row_factory=sqlite3.Row
    conn.executescript(custom_boxes.SCHEMA)
    conn.executescript(db.SCHEMA)
    conn.execute('INSERT INTO custom_notification_boxes VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',tuple(box().values()))
    minutes=tape();minutes.minute_start=minutes.minute_start.astype(str)
    for row in minutes.to_dict('records'):
        conn.execute('INSERT INTO minute_bars(code,minute_start,open,high,low,close) VALUES (?,?,?,?,?,?)',
                     ('TMFR1',row['minute_start'],row['open'],row['high'],row['low'],row['close']))
    conn.commit()
    path=tmp_path/'alerts.ini'
    path.write_text('[settings]\ntelegram_enabled = true\n',encoding='utf-8')
    alerts=ar.AlertConfig(path)
    calendar=mh.SessionCalendar(dict(source='verified test',coverage_start='2026-12-04',coverage_end='2026-12-05',
        sessions=[dict(start='2026-12-04 08:45',end='2026-12-04 13:45')]))
    class Notifier:
        def __init__(self): self.jobs=[]
        def submit(self,identity,message):
            # Submission must observe a committed claim, never an open write lock.
            assert not conn.in_transaction
            self.jobs.append((identity,message));return True
    r=NS(conn=conn,config=NS(code='TMFR1',mode='production',enable_telegram=True),alerts=alerts,
         calendar=calendar,now=pd.Timestamp('2026-12-04 09:15:02'),notifier=Notifier(),
         evaluator=CustomBoxAlerts(started_at='2026-12-04 08:40'))
    yield r
    conn.close()


def run(r,**updates):
    args=dict(stream_ready=True,notifier=r.notifier,lag_seconds=180)
    args.update(updates)
    return r.evaluator.step(r.conn,r.config,r.alerts,r.calendar,r.now,**args)


def test_committed_dedup_restart_and_no_correction_replay(rig):
    r=rig
    assert run(r)==1 and run(r)==0
    r.evaluator=CustomBoxAlerts(started_at='2026-12-04 08:40')
    assert run(r)==0
    assert r.conn.execute('SELECT COUNT(*) FROM telegram_alerts').fetchone()[0]==1
    assert r.conn.execute('SELECT last_bar FROM custom_box_alert_cursors').fetchone()[0]=='2026-12-04 09:15:00'


@pytest.mark.parametrize('condition',['forming','stale','startup','disabled','box_paused','saved_midbar','stream','missing','other_mode'])
def test_live_gates(rig,condition):
    r=rig;args={}
    if condition=='forming': r.now=pd.Timestamp('2026-12-04 09:14:59')
    if condition=='stale': r.now=pd.Timestamp('2026-12-04 09:18:01')
    if condition=='startup': r.evaluator=CustomBoxAlerts(started_at=r.now)
    if condition=='disabled': r.alerts.data['telegram_enabled']=False
    if condition=='box_paused': r.conn.execute('UPDATE custom_notification_boxes SET enabled=0')
    if condition=='saved_midbar': r.conn.execute("UPDATE custom_notification_boxes SET activated_at='2026-12-04 09:12:00'")
    if condition=='stream': args['stream_ready']=False
    if condition=='missing': r.conn.execute("DELETE FROM minute_bars WHERE minute_start='2026-12-04 09:12:00'")
    if condition=='other_mode': r.config.mode='simulation'
    r.conn.commit()
    assert run(r,**args)==0 and not r.notifier.jobs


def test_pause_resume_does_not_replay_same_candle(rig):
    r=rig;r.alerts.data['telegram_enabled']=False
    assert run(r)==0
    r.alerts.data['telegram_enabled']=True
    assert run(r)==0


def test_failed_cycle_recovery_does_not_replay(rig):
    r=rig;r.evaluator.suspend(pd.Timestamp('2026-12-04 09:14'))
    assert run(r)==0


def test_unrelated_older_history_gap_does_not_block(rig):
    r=rig
    r.conn.execute("DELETE FROM minute_bars WHERE minute_start<'2026-12-04 09:05:00'")
    r.conn.commit()
    assert run(r)==1
    assert '資料不足' in r.notifier.jobs[0][1]


@pytest.mark.parametrize('damage',['none','owner','generation','mode','stale','future','error'])
def test_current_source_identity(damage):
    now=pd.Timestamp('2026-12-04 09:15:02')
    quote=dict(code='TMFR1',mode='production',price=42035,quote_at=str(now),received_at=str(now),instance='tick',generation=2)
    health=dict(mode='production',db_path='source.db',codes=['TMFR1'],state='running',instance='tick',generation=2,heartbeat_at=str(now))
    if damage=='owner': quote['instance']='old'
    if damage=='generation': quote['generation']=1
    if damage=='mode': quote['mode']='simulation'
    if damage=='stale': quote['quote_at']=str(now-pd.Timedelta(seconds=31))
    if damage=='future': quote['received_at']=str(now+pd.Timedelta(seconds=1))
    if damage=='error': health['error']='session_down'
    assert live_source_ready(quote,health,code='TMFR1',mode='production',source_db='source.db',now=now,stale_seconds=30)==(damage=='none')
