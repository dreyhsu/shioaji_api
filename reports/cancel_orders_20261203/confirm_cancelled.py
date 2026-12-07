"""One-time local correction, explicitly confirmed by the user in this session.

No broker imports, login, cancellation, service restart, or position changes.
Historical broker observations and the original unknown command remain intact.
"""
import json
import sqlite3
import urllib.request
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[2]
TARGETS = {
    '5abc8b0a-f3be-4176-a92f-988defff3e64': ('4b4ee000', 42100., 's00So'),
    'e37ee052-e435-440d-8bcd-c20e7f25806a': ('ed260b34', 41600., 'sA0Dj'),
}
at = datetime.now(ZoneInfo('Asia/Taipei')).isoformat()
snapshot = json.load(urllib.request.urlopen('http://127.0.0.1:8766/api/snapshot', timeout=12))
assert snapshot['mode'] == 'production'
assert Path(snapshot['db_path']).resolve() == (ROOT / 'data/tmf.db').resolve()
assert snapshot['status']['session_present'] and snapshot['status']['scheduled_open']
assert (datetime.now(ZoneInfo('Asia/Taipei')) - datetime.fromisoformat(
    snapshot['status']['last_position_sync_at']).replace(tzinfo=ZoneInfo('Asia/Taipei'))).total_seconds() < 15
c = sqlite3.connect(ROOT / 'data/tmf.db', timeout=5)
c.row_factory = sqlite3.Row
c.execute('BEGIN IMMEDIATE')
try:
    batch = dict(c.execute('SELECT * FROM broker_observation_batches WHERE code=? AND mode=? ORDER BY rowid DESC LIMIT 1',
        ('TMFR1', 'production')).fetchone())
    broker = json.loads(batch['document'])
    assert not broker['rejected_orders'] and not broker['truncated']
    assert broker['positions'] == snapshot['status']['broker_positions']
    assert not any(o['broker_trade_id'] in {v[0] for v in TARGETS.values()} for o in broker['orders'])
    evidence = dict(confirmation_source='user_broker_app', user_statement='券商自動取消',
        confirmed_at=at, broker_cancel_time=None, broker_cancel_time_note='使用者未提供券商實際取消時間',
        broker_batch=batch, snapshot_time=snapshot['updated_at'], before=[], after=[])
    for oid, (bid, price, ordno) in TARGETS.items():
        row = dict(c.execute('SELECT * FROM managed_orders WHERE id=?', (oid,)).fetchone())
        identity = dict(c.execute('SELECT * FROM broker_order_identities WHERE order_id=?',(oid,)).fetchone())
        core = dict(c.execute('SELECT * FROM core_positions WHERE origin_order_id=?',(oid,)).fetchone())
        doc = json.loads(core['document'])
        assert row['code']=='TMFR1' and row['simulation']==0 and row['contract_code']=='TMFL6'
        assert row['action']=='Sell' and row['quantity']==1 and row['price']==price
        assert row['entry_trade_id']==bid and row['entry_status']=='Submitted' and row['active']==1
        assert identity['ordno']==ordno and identity['account_key']==batch['account_key']
        for record in (row, doc):
            assert record['filled_quantity']==0 and not record['exit_trade_id'] and not record['exit_status']
            assert record['exit_filled_quantity']==0 and not record['external_exit_quantity']
        assert not c.execute('SELECT 1 FROM core_allocations WHERE order_id=? OR core_id=?',(oid,core['id'])).fetchone()
        evidence['before'].append(dict(order=row, strategy=core, identity=identity))
        changes=dict(entry_status='Cancelled',active=0,auto_exit=0,updated_at=at,
                     risk_revision=int(row['risk_revision'])+1)
        c.execute('UPDATE managed_orders SET entry_status=:entry_status,active=:active,auto_exit=:auto_exit,updated_at=:updated_at,risk_revision=:risk_revision WHERE id=:id',
                  dict(changes,id=oid))
        doc.update(changes)
        c.execute('UPDATE core_positions SET document=? WHERE id=?',(json.dumps(doc,ensure_ascii=False),core['id']))
        evidence['after'].append(dict(id=oid,**changes))
    backup = Path(__file__).with_name('confirmed_cancel_before_after.json')
    with backup.open('x',encoding='utf-8') as f:
        json.dump(evidence,f,ensure_ascii=False,indent=2)
    c.execute('INSERT INTO trade_reconciliation_events VALUES (?,?,?,?,?,?,?,?,?,?,?)',
        ('manual-broker-cancel-20261203','manual-broker-cancel-20261203','TMFR1','production',
         'order',','.join(TARGETS),'confirm_broker_auto_cancel',at,at,'confirmed',json.dumps(evidence,ensure_ascii=False)))
    c.commit()
    print(json.dumps(dict(state='confirmed',targets=list(TARGETS),evidence=str(backup)),ensure_ascii=False))
except BaseException:
    c.rollback()
    raise
finally:
    c.close()
