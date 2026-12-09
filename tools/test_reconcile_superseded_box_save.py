import json
import sqlite3

import pytest

from reconcile_superseded_box_save import COMMAND, TARGET, reconcile


def fixture_db(path):
    with sqlite3.connect(path) as c:
        c.executescript('''
        CREATE TABLE trade_commands(id,code,mode,request,state,result,updated_at);
        CREATE TABLE core_positions(id,code,simulation,document);
        CREATE TABLE position_events(id,position_id,event,occurred_at,document);
        CREATE TABLE trade_reconciliation_events(id,command_id,code,mode,kind,target_id,
            action,started_at,completed_at,state,document);
        CREATE TABLE trade_reconciliation_resolutions(code,mode,kind,target_id,event_id,conclusion);
        ''')
        c.execute('INSERT INTO trade_commands VALUES (?,?,?,?,?,?,?)',
            (COMMAND, 'TMFR1', 'production', json.dumps(dict(name='update_risk',
                target=TARGET, payload=dict(risk_revision=3))), 'unknown',
             json.dumps(dict(error_type='AttributeError')), '2026-12-07 14:19:31'))
        after = dict(take_profit_mode='box', stop_price=39300,
                     box_exit=dict(bottom=39023, top=39857))
        c.execute('INSERT INTO core_positions VALUES (?,?,?,?)',
            (TARGET, 'TMFR1', 0, json.dumps(dict(after, risk_revision=5))))
        c.execute('INSERT INTO position_events VALUES (?,?,?,?,?)',
            ('later-save', TARGET, 'take_profit_mode_updated', '2026-12-07 14:46:01',
             json.dumps(dict(after=after))))


def test_append_only_resolution_is_idempotent_and_default_read_only(tmp_path):
    path = tmp_path / 'isolated.db'
    fixture_db(path)
    with sqlite3.connect(path) as c:
        before = [c.execute('SELECT * FROM '+table).fetchall() for table in
                  ('trade_commands', 'core_positions', 'position_events')]
    assert reconcile(path)['applied'] is False
    assert reconcile(path, True)['applied'] is True
    assert reconcile(path, True)['already_resolved'] is True
    with sqlite3.connect(path) as c:
        assert before == [c.execute('SELECT * FROM '+table).fetchall() for table in
                          ('trade_commands', 'core_positions', 'position_events')]
        assert c.execute('SELECT count(*) FROM trade_reconciliation_events').fetchone()[0] == 1


def test_changed_strategy_refuses_resolution(tmp_path):
    path = tmp_path / 'isolated.db'
    fixture_db(path)
    with sqlite3.connect(path) as c:
        row = json.loads(c.execute('SELECT document FROM core_positions').fetchone()[0])
        row['stop_price'] = 39284
        c.execute('UPDATE core_positions SET document=?', (json.dumps(row),))
    with pytest.raises(AssertionError):
        reconcile(path, True)
    with sqlite3.connect(path) as c:
        assert c.execute('SELECT count(*) FROM trade_reconciliation_events').fetchone()[0] == 0
