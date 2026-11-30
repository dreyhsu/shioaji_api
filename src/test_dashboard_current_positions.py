"""Dashboard snapshots exclude history before rendering, without erasing it."""
import pytest

import db
import order_reconciliation as reconciliation
from position_manager import save_core
from test_independent_trade import rig
from test_core_positions import setup_core, place, command, current

pytestmark = pytest.mark.integration


@pytest.mark.parametrize('role', ['swing', 'core'])
def test_closed_positions_leave_snapshot_but_keep_history(rig, monkeypatch, role):
    r = rig
    setup_core(r, monkeypatch)
    physical = place(r, role=role)
    identity = physical.get('core_position_id') or physical['id']
    assert identity in {o['id'] for o in r.client.get('/api/snapshot').json()['orders']}
    assert command(r, current(r, identity))['state'] == 'succeeded'
    historical = current(r, identity)
    assert not historical['active'] and historical['manageable_quantity'] == 0
    history = reconciliation.list_records(r.path, r.service.code, 'simulation', tab='all', closed='1')
    assert physical['id'] in {item['id'] for item in history['items']}
    render = r.service._public_order
    def only_current(row):
        assert row['id'] != identity, 'closed history must not incur public-order work'
        return render(row)
    monkeypatch.setattr(r.service, '_public_order', only_current)
    r.runtime.save_snapshot()
    snapshot = r.client.get('/api/snapshot').json()
    assert snapshot['orders'] == snapshot['status']['orders'] == []
    with db.read_session(r.path) as conn:
        assert conn.execute('SELECT COUNT(*) FROM managed_orders').fetchone()[0] > 0
        if role == 'core':
            assert conn.execute('SELECT COUNT(*) FROM core_positions').fetchone()[0] > 0


@pytest.mark.parametrize('role', ['swing', 'core'])
def test_partial_and_inactive_remaining_positions_are_visible(rig, monkeypatch, role):
    r = rig
    setup_core(r, monkeypatch)
    physical = place(r, role=role, quantity=3)
    identity = physical.get('core_position_id') or physical['id']
    if role == 'core':
        row = r.service.positions.lookup(identity)
        row.update(exit_filled_quantity=1, external_exit_quantity=1, active=0)
        with db.session(r.path) as conn:
            save_core(conn, row)
            conn.commit()
    else:
        with db.session(r.path) as conn:
            conn.execute('UPDATE managed_orders SET exit_filled_quantity=1, external_exit_quantity=1, active=0 WHERE id=?', (identity,))
            conn.commit()
    rows = r.service.snapshot()['orders']
    position = next(o for o in rows if o['id'] == identity)
    assert position['manageable_quantity'] == 2
    assert position['external_exit_quantity'] == 1


def test_working_and_unknown_orders_stay_visible_without_fills(rig, monkeypatch):
    r = rig
    setup_core(r, monkeypatch)
    row = place(r)
    for status in ('Submitted', 'unknown'):
        with db.session(r.path) as conn:
            conn.execute('UPDATE managed_orders SET filled_quantity=0,entry_status=?,active=1 WHERE id=?',
                         (status, row['id']))
            conn.commit()
        shown = r.service.snapshot()['orders']
        assert len(shown) == 1 and shown[0]['entry_status'] == status
