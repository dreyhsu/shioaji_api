"""Live proximity, durable 15-minute cooldown and observation-only gates."""
import json
import sqlite3
from types import SimpleNamespace as NS

import pandas as pd
import pytest

import alert_rules as ar
import custom_boxes
import db
import market_health as mh
from custom_box_near_alerts import CustomBoxNearAlerts, RULE, evaluate


@pytest.fixture
def rig(tmp_path):
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    conn.executescript(db.SCHEMA + custom_boxes.SCHEMA)
    conn.execute('INSERT INTO custom_notification_boxes VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
        ('box-1', 'production', 'TMFR1', '<box>', 40000., 39000., 1, 2, '1h', 1, 1,
         '2026-12-10 19:00:00', '2026-12-10 19:00:00'))
    conn.commit()
    path = tmp_path / 'alerts.json'
    path.write_text(json.dumps({RULE: dict(enabled=True, distance_points=30, cooldown_minutes=15)}))
    calendar = mh.SessionCalendar(dict(source='verified test', coverage_start='2026-12-10',
        coverage_end='2026-12-12', sessions=[dict(start='2026-12-10 15:00', end='2026-12-11 05:00')]))

    class Notifier:
        def __init__(self): self.jobs = []
        def submit(self, identity, message):
            assert not conn.in_transaction
            self.jobs.append((identity, message))
            return True

    r = NS(conn=conn, alerts=ar.AlertConfig(path), path=path, calendar=calendar,
           config=NS(code='TMFR1', mode='production', enable_telegram=True),
           evaluator=CustomBoxNearAlerts(started_at='2026-12-10 19:00'), notifier=Notifier())
    yield r
    conn.close()


def run(r, when='19:01:00', price=40020., **changes):
    now = pd.Timestamp('2026-12-10 ' + when)
    args = dict(quote=dict(price=price, quote_at=str(now)), stream_ready=True, notifier=r.notifier)
    args.update(changes)
    return r.evaluator.step(r.conn, r.config, r.alerts, r.calendar, now, **args)


@pytest.mark.parametrize('price,side,hit', [(39970,'top',True),(40030,'top',True),
    (40031,'top',False),(38970,'bottom',True),(39030,'bottom',True),(38969,'bottom',False),
    (39500,'top',False),(40000,'top',True)])
def test_both_sides_inside_outside_and_inclusive_threshold(rig, price, side, hit):
    assert run(rig, price=price) == int(hit)
    if hit:
        row = rig.conn.execute('SELECT * FROM telegram_alerts').fetchone()
        assert row['box_type'] == f'custom:box-1:v1:{side}'
        assert '&lt;box&gt;' in row['message'] and '未下單' in row['message']


def test_repeated_quotes_restart_cooldown_and_independent_sides(rig):
    r = rig
    assert run(r) == 1
    assert run(r) == 0
    assert run(r, '19:15:59') == 0
    # Restart reuses persisted cooldown; no candles/history are needed.
    r.evaluator = CustomBoxNearAlerts(started_at='2026-12-10 19:15:58')
    assert run(r, '19:15:59') == 0
    assert run(r, '19:16:00') == 1
    assert run(r, '19:16:01', price=39000) == 1
    assert run(r, '19:16:02') == 0
    assert len(r.notifier.jobs) == 3


@pytest.mark.parametrize('gate', ['disabled','master','cli','stream','mock','other_code',
    'other_mode','box_disabled','pre_save','pre_start','future','no_quote','outside_session'])
def test_live_gates_and_no_replay(rig, gate):
    r = rig
    args = {}
    if gate == 'disabled': r.alerts.data[RULE]['enabled'] = False
    if gate == 'master': r.alerts.data['telegram_enabled'] = False
    if gate == 'cli': r.config.enable_telegram = False
    if gate == 'stream': args['stream_ready'] = False
    if gate == 'mock': r.config.mode = 'mock'
    if gate == 'other_code': r.config.code = 'MXFL6'
    if gate == 'other_mode': r.config.mode = 'simulation'
    if gate == 'box_disabled': r.conn.execute('UPDATE custom_notification_boxes SET enabled=0')
    if gate == 'pre_save': r.conn.execute("UPDATE custom_notification_boxes SET activated_at='2026-12-10 19:01:00'")
    if gate == 'pre_start': args['quote'] = dict(price=40000, quote_at='2026-12-10 19:00:00')
    if gate == 'future': args['quote'] = dict(price=40000, quote_at='2026-12-10 19:02:00')
    if gate == 'no_quote': args['quote'] = None
    if gate == 'outside_session': r.calendar.sessions = []
    r.conn.commit()
    assert run(r, **args) == 0
    assert not r.notifier.jobs


def test_pause_rejects_old_quote_then_resumes_with_new_tick(rig):
    r = rig
    r.alerts.data[RULE]['enabled'] = False
    assert run(r) == 0
    r.alerts.data[RULE]['enabled'] = True
    assert run(r, '19:01:01', quote=dict(price=40000, quote_at='2026-12-10 19:01:00')) == 0
    assert run(r, '19:01:02') == 1


@pytest.mark.parametrize('field,value', [('enabled','yes'),('distance_points',-1),
    ('distance_points',float('nan')),('distance_points',True),('cooldown_minutes',-1)])
def test_invalid_config_keeps_complete_last_good(rig, field, value):
    r = rig
    r.path.write_text(json.dumps({RULE: {field:value}}))
    assert not r.alerts.reload() and r.alerts.last_error
    assert r.alerts.enabled(RULE) and r.alerts.cooldown_minutes(RULE) == 15


def test_both_edges_can_alert_for_a_narrow_box(rig):
    b = dict(id='narrow', revision=1, code='TMFR1', label='n', timeframe='1h', top=40000, bottom=39960)
    now = pd.Timestamp('2026-12-10 19:01')
    assert len(evaluate(b, 39980, now, now, rig.alerts.rule(RULE))) == 2
