"""Account polling budgets with real reconciliation and an offline broker."""
from dataclasses import replace
from types import SimpleNamespace as NS
import pandas as pd
import pytest

import db
from broker_queries import BrokerQueryCounter
from test_independent_trade import rig, request
from test_broker_sync import app, fill, sync
from trade_service import OrderSession, _accounting_trade_versions


def counts(r):
    return r.service.accounting_queries.snapshot()['by_method']


def test_query_instrumentation_preserves_disabled_optional_broker_methods():
    api = OrderSession(NS(list_position_detail=None), None)
    assert api.list_position_detail is None


def test_trade_version_freezes_dict_fill_evidence_without_reacting_to_ordering():
    first = NS(seq='a', quantity=1, price=20000)
    second = NS(seq='b', quantity=1, price=20000)
    trade = NS(order=NS(id='order'), status=NS(deal_quantity=2, deals={'a': first, 'b': second}))
    before = _accounting_trade_versions({'order': trade})
    trade.status.deals = {'b': second, 'a': first}
    assert _accounting_trade_versions({'order': trade}) == before
    first.seq = 'new-fill'
    assert _accounting_trade_versions({'order': trade}) != before


def test_pending_order_repairs_do_not_repeat_unchanged_accounting(rig):
    r = rig
    request(r, payload=dict(contract_code='TMF209912', action='Buy', quantity=1,
        price=19000, price_type='LMT', order_type='ROD', simulation=True, confirmed=True))
    r.runtime.step()
    r.runtime.step()  # consume the new order from the SDK cache
    baseline = counts(r)
    status_calls = []
    r.broker.update_status = lambda *a, **k: status_calls.append(1)
    for _ in range(60):
        r.mono[0] += 2
        r.runtime.step()
        r.client.get('/api/snapshot')
    assert len(status_calls) == 60
    assert counts(r) == baseline
    assert r.service._broker_ready


def test_periodic_positions_and_margin_have_independent_schedules(rig):
    r = rig
    r.runtime.step()
    initial = counts(r)
    assert initial == {'list_positions': 2, 'margin': 1}
    for _ in range(9):
        r.mono[0] += 60
        r.runtime.step()
    assert counts(r) == initial
    r.mono[0] += 60
    r.runtime.step()
    assert counts(r) == {'list_positions': 4, 'margin': 1}
    r.mono[0] += 300
    r.runtime.step()
    assert counts(r) == {'list_positions': 4, 'margin': 2}


def test_app_fill_and_price_change_immediately_recheck_both_lot_snapshots(rig):
    r = rig
    trade = app(r)
    sync(r)
    baseline = counts(r).get('list_positions', 0)
    fill(r, trade, 1)
    r.service._sync_managed_orders()  # SDK cache changed before any poll is due
    assert r.service._broker_ready, r.service._reconcile_error
    assert counts(r)['list_positions'] == baseline + 2
    assert counts(r)['list_position_detail'] == 2
    assert r.service._active_orders()[0]['filled_quantity'] == 1
    trade.status.modified_price = 19500
    r.service._sync_managed_orders()
    assert counts(r)['list_positions'] == baseline + 4
    assert counts(r)['list_position_detail'] == 4
    assert r.service._active_orders()[0]['price'] == 19500
    r.service._sync_managed_orders()
    assert counts(r)['list_positions'] == baseline + 4


def test_accounting_failure_keeps_gate_closed_and_retries_only_after_cooldown(rig):
    r = rig
    def failed(*a, **k):
        raise RuntimeError('offline accounting failure')
    r.broker.list_positions = failed
    r.runtime.step()
    assert not r.service._broker_ready
    for _ in range(119):
        r.mono[0] += .5
        r.service._sync_managed_orders()
    assert counts(r)['list_positions'] == 1
    r.mono[0] += .5
    r.service._sync_managed_orders()
    assert counts(r)['list_positions'] == 2
    assert not r.service._broker_ready
    # An explicit pre-action reconciliation must never reuse failed evidence.
    r.service._sync_managed_orders(force=True)
    assert counts(r)['list_positions'] == 3
    assert not r.service._broker_ready


def test_each_new_order_rechecks_inventory_within_periodic_cache_window(rig):
    r = rig
    r.runtime.step()
    baseline = counts(r)['list_positions']
    request(r, identity='first')
    r.runtime.step()
    after = counts(r)['list_positions']
    assert after >= baseline + 2
    request(r, identity='second')
    r.runtime.step()
    assert counts(r)['list_positions'] >= after + 2
    assert len(r.broker.trades) == 2


def test_counters_persist_separate_modes_and_roll_at_taipei_midnight(tmp_path):
    path = tmp_path / 'counts.db'
    with db.session(path):
        pass
    now = [pd.Timestamp('2026-12-04 15:59:59+00:00')]
    counter = BrokerQueryCounter(path, 'production', clock=lambda: now[0])
    counter.record('list_positions')
    counter.record('list_position_detail')
    assert counter.snapshot()['day'] == '2026-12-04'
    restarted = BrokerQueryCounter(path, 'production', clock=lambda: now[0])
    assert restarted.snapshot()['total'] == 2
    simulation = BrokerQueryCounter(path, 'simulation', clock=lambda: now[0])
    assert simulation.snapshot()['total'] == 0
    now[0] += pd.Timedelta(seconds=1)
    assert restarted.snapshot()['day'] == '2026-12-05'
    assert restarted.snapshot()['total'] == 0
    restarted.record('margin')
    assert restarted.snapshot()['by_method'] == {'margin': 1}


def test_realized_queries_only_run_for_missing_inventory_and_empty_results_wait(rig):
    r = rig
    request(r)
    r.runtime.step()
    r.runtime.step()
    r.broker.list_profit_loss = lambda *a, **k: []
    r.broker.list_profit_loss_detail = lambda *a, **k: []
    r.service._sync_managed_orders(force=True)
    assert 'list_profit_loss' not in counts(r)
    r.broker.position = 0
    r.service._sync_managed_orders(force=True)
    assert counts(r)['list_profit_loss'] == 1
    assert not r.service._broker_ready  # an empty report cannot prove a close
    for _ in range(3):
        r.service._sync_managed_orders(force=True)
    assert counts(r)['list_profit_loss'] == 1
    r.mono[0] += r.service.health_settings.realized_sync_seconds - 1
    r.service._sync_managed_orders(force=True)
    assert counts(r)['list_profit_loss'] == 1
    r.mono[0] += 1
    r.service._sync_managed_orders(force=True)
    assert counts(r)['list_profit_loss'] == 2
    assert not r.service._broker_ready


def test_counter_storage_failure_does_not_prevent_broker_reads(rig):
    r = rig
    r.runtime.step()
    with db.session(r.path) as conn:
        conn.execute("""CREATE TRIGGER fail_query_counter BEFORE INSERT ON broker_accounting_queries
            BEGIN SELECT RAISE(ABORT, 'offline counter storage failure'); END""")
        conn.commit()
    r.service._sync_managed_orders(force=True)
    assert r.service._broker_ready
    stats = r.service.accounting_queries.snapshot()
    assert stats['error'] == 'IntegrityError' and stats['unrecorded_attempts'] == 2


def test_core_stop_does_not_force_repeated_failed_accounting_every_tick(rig, monkeypatch):
    from test_core_positions import setup_core, place
    r = rig
    setup_core(r, monkeypatch)
    place(r, role='core')
    r.service.settings_path.write_text('{"auto_exit_enabled":true}', encoding='utf-8')
    r.update(close=19000, tick=19000)
    baseline = counts(r)['list_positions']
    def failed(*a, **k):
        raise RuntimeError('offline accounting failure')
    r.broker.list_positions = failed
    r.service._reconcile_required = True
    r.service._broker_ready = False
    r.mono[0] += r.service.health_settings.accounting_retry_seconds
    for _ in range(4):
        r.runtime.step()
    assert counts(r)['list_positions'] == baseline + 1
    assert not r.service._broker_ready
    assert len(r.broker.trades) == 1


@pytest.mark.parametrize('field', ['position_sync_seconds', 'accounting_retry_seconds',
                                 'margin_sync_seconds', 'realized_sync_seconds'])
@pytest.mark.parametrize('value', [0, -1, True, float('inf'), float('nan')])
def test_accounting_intervals_must_be_positive_finite(field, value):
    from market_health import HealthSettings
    with pytest.raises(ValueError):
        replace(HealthSettings(), **{field: value})
