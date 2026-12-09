"""Review/resolve the 2026-12-07 failed box save; never replay or edit risk.

Default is read-only. --apply appends a resolution only if the later audited
box save still matches the strategy. Original command, positions and claims
are preserved. Run with conda env tss from the repository root.
"""
import argparse
from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
import sqlite3
import uuid
from zoneinfo import ZoneInfo

COMMAND = '0d9a2116-ff27-4d7a-b751-bbfea22988e8'
TARGET = '44006555-5825-4637-9d15-8eefa0f073de'


def reconcile(path, apply=False):
    uri = Path(path).resolve().as_uri() + ('?mode=rw' if apply else '?mode=ro')
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as conn, conn:
        conn.row_factory = sqlite3.Row
        if apply:
            conn.execute('BEGIN IMMEDIATE')
        command = dict(conn.execute('SELECT * FROM trade_commands WHERE id=?', (COMMAND,)).fetchone())
        existing = conn.execute('SELECT * FROM trade_reconciliation_resolutions WHERE '
            "code=? AND mode=? AND kind='command' AND target_id=?",
            (command['code'], command['mode'], COMMAND)).fetchone()
        if existing:
            return dict(already_resolved=True, conclusion=existing['conclusion'])
        request = json.loads(command['request'])
        assert command['state'] == 'unknown' and command['mode'] == 'production'
        assert request['name'] == 'update_risk' and request['target'] == TARGET
        assert json.loads(command['result'])['error_type'] == 'AttributeError'
        stored = conn.execute('SELECT * FROM core_positions WHERE id=?', (TARGET,)).fetchone()
        assert stored and stored['code'] == command['code'] and not stored['simulation']
        strategy = json.loads(stored['document'])
        assert strategy['risk_revision'] > request['payload']['risk_revision']
        assert strategy['take_profit_mode'] == 'box'
        event = dict(conn.execute("SELECT * FROM position_events WHERE position_id=? "
            "AND event='take_profit_mode_updated' ORDER BY rowid DESC LIMIT 1", (TARGET,)).fetchone())
        assert event['occurred_at'] > command['updated_at']
        after = json.loads(event['document'])['after']
        assert all(strategy.get(key) == value for key, value in after.items())
        # A later atomic save owns the current settings; no inference about
        # whether the earlier failed operation partially ran is necessary.
        stamp = datetime.now(ZoneInfo('Asia/Taipei')).isoformat()
        evidence = dict(role='operator_reconciliation', mode=command['mode'],
            instance='manual-superseded-box-save', generation=None,
            command_before=command, later_save_event=event,
            current_risk_revision=strategy['risk_revision'],
            current_settings=after, broker_operation='none',
            risk_operation='none', replayed=False,
            note='User requested repair. Later audited box save supersedes this local risk update; '
                 'original unknown result and all risk/position/claim records are preserved.')
        if apply:
            identity = str(uuid.uuid4())
            conn.execute('INSERT INTO trade_reconciliation_events VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                (identity, COMMAND, command['code'], command['mode'], 'command', COMMAND,
                 'resolve_command', stamp, stamp, 'confirmed', json.dumps(evidence, ensure_ascii=False)))
            conn.execute('INSERT INTO trade_reconciliation_resolutions VALUES (?,?,?,?,?,?)',
                (command['code'], command['mode'], 'command', COMMAND, identity,
                 'superseded_by_audited_box_save'))
        return dict(applied=apply, command_id=COMMAND, later_save_at=event['occurred_at'],
                    preserved_risk_revision=strategy['risk_revision'], preserved_settings=after)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', default='data/tmf.db')
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    print(json.dumps(reconcile(args.db, args.apply), ensure_ascii=False, indent=2))
