"""Core reminders share live gates while preserving independent alert claims."""
import json

import pandas as pd
import pytest

import custom_boxes
from core_entry_watch import CoreEntryWatchAlerts, RULE
from custom_box_near_alerts import CustomBoxNearAlerts
from test_custom_box_near_alerts import rig, run


@pytest.fixture
def watch(rig):
    rig.evaluator = CoreEntryWatchAlerts(started_at='2026-12-10 19:00')
    rig.conn.execute('INSERT INTO custom_box_core_tracking VALUES (?,?,?)', ('box-1', 'short', 30.))
    rig.conn.commit()
    return rig


@pytest.mark.parametrize('direction,price,hit', [
    ('short',39970,True),('short',40000,True),('short',40030,True),('short',40031,False),
    ('short',39969,False),('short',39000,False),
    ('long',38970,True),('long',39000,True),('long',39030,True),('long',39031,False),
    ('long',38969,False),('long',40000,False),('off',40000,False)])
def test_symmetric_inclusive_proximity_and_manual_direction(watch, direction, price, hit):
    r = watch
    r.conn.execute('UPDATE custom_box_core_tracking SET direction=?', (direction,))
    r.conn.commit()
    assert run(r, price=price) == int(hit)
    if hit:
        message = r.notifier.jobs[0][1]
        assert ('空方底單追蹤｜接近追蹤高點' if direction == 'short' else '多方底單追蹤｜接近追蹤低點') in message
        assert all(text in message for text in ('&lt;box&gt;', '檢查底單計畫', '未下單', 'Asia/Taipei', '30 點'))
        assert r.conn.execute('SELECT kind FROM telegram_alerts').fetchone()[0] == RULE


def test_independent_existing_alerts_restart_cooldown_and_outside_range(watch):
    r = watch
    core = r.evaluator
    assert run(r) == 1
    r.evaluator = CustomBoxNearAlerts(started_at='2026-12-10 19:00')
    assert run(r) == 1  # Both original and core notification must be kept.
    r.evaluator = CoreEntryWatchAlerts(started_at='2026-12-10 19:01:01')
    assert run(r, '19:15:59') == 0
    assert run(r, '19:16:00', price=40031) == 0
    assert run(r, '19:16:01') == 1
    assert run(r, '19:16:01') == 0
    r.evaluator = core
    assert run(r, '19:31:01') == 1
    assert len(r.notifier.jobs) == 4


def test_per_box_distance_zero_and_existing_boxes_default_off(watch):
    r = watch
    r.alerts.data['custom_box_near']['distance_points'] = 200
    r.conn.execute('UPDATE custom_box_core_tracking SET distance_points=0')
    r.conn.execute('INSERT INTO custom_notification_boxes SELECT '
        "'box-2',mode,code,label,top,bottom,start_time,end_time,timeframe,enabled,revision,activated_at,updated_at "
        'FROM custom_notification_boxes')
    r.conn.commit()
    assert run(r, price=40001) == 0
    assert run(r, '19:01:01', price=40000) == 1
    boxes = custom_boxes.load(r.conn, 'production', 'TMFR1')
    assert boxes[1]['core_tracking'] == dict(direction='off', distance_points=30.)


@pytest.mark.parametrize('gate', ['rule','master','cli','stream','mock','other_code','other_mode',
    'box_disabled','pre_save','pre_start','future','no_quote','outside_session','before_pause'])
def test_live_gates_no_replay_and_pause_boundary(watch, gate):
    r = watch
    args = {}
    if gate == 'rule': r.alerts.data[RULE]['enabled'] = False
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
    if gate == 'before_pause': r.evaluator.suspend(pd.Timestamp('2026-12-10 19:01:00'))
    r.conn.commit()
    assert run(r, **args) == 0
    assert not r.notifier.jobs


def test_resume_needs_new_quote_and_new_version_uses_new_boundary(watch):
    r = watch
    r.alerts.data[RULE]['enabled'] = False
    assert run(r) == 0
    r.alerts.data[RULE]['enabled'] = True
    assert run(r, '19:01:01', quote=dict(price=40000,quote_at='2026-12-10 19:01:00')) == 0
    assert run(r, '19:01:02') == 1
    r.conn.execute("UPDATE custom_notification_boxes SET revision=2,top=41000,activated_at='2026-12-10 19:02:00'")
    r.conn.commit()
    assert run(r, '19:02:00', price=41000) == 0
    assert run(r, '19:02:01', price=40000) == 0
    assert run(r, '19:02:02', price=41000) == 1


@pytest.mark.parametrize('field,value', [('enabled','yes'),('cooldown_minutes',14.9),
    ('cooldown_minutes',float('inf')),('cooldown_minutes',True)])
def test_invalid_rule_keeps_last_good(watch, field, value):
    r = watch
    r.path.write_text(json.dumps({RULE: {field:value}}))
    assert not r.alerts.reload()
    assert r.alerts.enabled(RULE) and r.alerts.cooldown_minutes(RULE) == 15


def test_legacy_database_without_tracking_table_stays_readable(watch):
    r = watch
    r.conn.execute('DROP TABLE custom_box_core_tracking')
    r.conn.commit()
    assert run(r) == 0
    assert custom_boxes.load(r.conn, 'production', 'TMFR1')[0]['core_tracking']['direction'] == 'off'


def test_changed_tracking_during_evaluation_cannot_claim_old_message(watch):
    r = watch
    evaluate = r.evaluator.evaluate
    def changed(*args):
        result = evaluate(*args)
        r.conn.execute("UPDATE custom_box_core_tracking SET direction='long'")
        r.conn.commit()
        return result
    r.evaluator.evaluate = changed
    assert run(r) == 0
    assert r.conn.execute('SELECT COUNT(*) FROM telegram_alerts').fetchone()[0] == 0
