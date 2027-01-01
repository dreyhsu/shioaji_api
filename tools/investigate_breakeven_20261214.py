"""Read-only forensic replay of the 2026-12-14 realized-P&L planner.

No trading service or broker SDK is instantiated. Broker lot quantities are
reconstructed from the last persisted pre-exit observation and local entry lots;
the original per-lot API response was not archived.
"""
import json
from pathlib import Path
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
import external_reconciliation as er
import market_health as mh


def main():
    cutoff = '2026-12-14 10:31:05'
    with sqlite3.connect((ROOT / 'data/tmf.db').as_uri() + '?mode=ro', uri=True) as conn:
        conn.row_factory = sqlite3.Row
        history = [dict(r) for r in conn.execute(
            'SELECT * FROM managed_orders WHERE simulation=0 AND created_at<?', (cutoff,))]
        # Restore the two live physical entry lots from their first later audit.
        restored = {}
        for r in conn.execute('SELECT document FROM position_sync_events WHERE reconciled_at>=? ORDER BY reconciled_at', (cutoff,)):
            event = json.loads(r[0])
            before = event.get('before', {})
            if event.get('kind') == 'broker_position_authority' and before.get('id') not in restored:
                restored[before['id']] = before
        history = [{**r, **restored.get(r['id'], {})} for r in history]
        active = [r for r in history if r['code'] == 'TMFR1' and r['active']]
        pending = [dict(r) for r in conn.execute('''SELECT o.* FROM managed_orders o
            JOIN pnl_order_metadata m ON m.order_id=o.id WHERE o.code='TMFR1' AND o.simulation=0
            AND o.external_exit_quantity>0 AND m.exit_error='broker_position_sync_pending_realized_detail'
            AND m.updated_at<?''', (cutoff,))]
        identities = {r['order_id']: dict(r) for r in conn.execute('SELECT * FROM broker_order_identities')}
        fills = {}
        for r in conn.execute('''SELECT f.* FROM pnl_fills f JOIN managed_orders o ON o.id=f.order_id
            WHERE o.simulation=0 AND f.phase='entry' AND f.broker_trade_id=o.entry_trade_id AND o.created_at<?''', (cutoff,)):
            fills.setdefault(r['order_id'], []).append(dict(r))
        used = {r[0] for r in conn.execute('SELECT evidence_key FROM external_close_reconciliations WHERE reconciled_at<?', (cutoff,))}
        batch = conn.execute('SELECT document FROM broker_observation_batches WHERE observed_at<? ORDER BY rowid DESC LIMIT 1',
                             (cutoff.replace(' ', 'T'),)).fetchone()
        tape = [dict(t) for t in conn.execute("""SELECT received_at, quote_at, price FROM market_risk_ticks
            WHERE code='TMFL6' AND mode='production' AND received_at BETWEEN '2026-12-14 10:31:01.168572'
            AND '2026-12-14 10:32:08.081315' ORDER BY received_at, seq""")]
    observation = json.loads(batch[0])
    actual = {(r['contract_code'], r['action']): r['quantity'] for r in observation['positions']}
    event = next(json.loads(line) for line in (ROOT / 'data/logs/trade_events.jsonl').read_text(encoding='utf8').splitlines()
                 if '2026-12-14 10:31:06.673311' in line and 'external_close_checked' in line)
    account, details = event['account_key'], event['details']
    # Existing lots have no quantity or identity change between the persisted
    # 09:51 observation and the first system exit at 10:32.
    entry_lots = {}
    for row in active:
        qty = row['filled_quantity'] - row['exit_filled_quantity']
        if qty <= 0:
            continue
        ident = identities[row['id']]
        key = row['contract_code'], row['action'], ident['entry_date'], ident['ordno']
        entry_lots[key] = dict(quantity=qty, details=[dict(price=row['avg_fill_price'], quantity=qty, entry_quantity=qty)])
    calendar = mh.SessionCalendar.load(ROOT / 'config/market_calendar.ini')
    assert not calendar.error, calendar.error
    pending_ids = {r['id'] for r in pending}
    rows = list({**{r['id']: r for r in active}, **{r['id']: r for r in pending}}.values())
    planning = []
    for row in rows:
        candidate = dict(row)
        if row['id'] in pending_ids and not row.get('exit_trade_id'):
            candidate.update(active=1, exit_filled_quantity=0, external_exit_quantity=0, exit_status=None)
        planning.append(candidate)

    captures = []
    def capture(frame, kind, value):
        if frame.f_code is er.plan_external_closes.__code__ and kind == 'exception':
            captures.append(dict(error_type=value[0].__name__, error=str(value[1]),
                planned_totals=[dict(code=k[0], action=k[1], quantity=v) for k, v in frame.f_locals.get('totals', {}).items()],
                repairs=[dict(id=r['before']['id'], code=r['before']['contract_code'], quantity=r['changes']['external_exit_quantity'])
                         for r in frame.f_locals.get('repairs', [])]))
        return capture

    result = dict(actual=[dict(code=k[0], action=k[1], quantity=v) for k, v in actual.items()],
                  pending_old_orders=[dict(id=r['id'], code=r['contract_code'], action=r['action'], quantity=r['filled_quantity']) for r in pending])
    try:
        sys.settrace(capture)
        er.plan_external_closes(planning, history, fills, identities, details, actual, account, calendar,
                                used, entry_lots=entry_lots)
        result['with_pending_history'] = 'passed'
    except er.ReconciliationPending as error:
        result['with_pending_history'] = str(error)
    finally:
        sys.settrace(None)
    result['exception_evidence'] = captures
    result['last_received_ticks_by_local_time'] = {
        t: next(tick for tick in reversed(tape) if tick['received_at'] <= '2026-12-14 ' + t)
        for t in ('10:31:05.347218', '10:31:05.931859', '10:31:06.673311', '10:32:06.608411', '10:32:08.081315')}
    result['first_return_to_entry_price'] = next(tick for tick in tape if tick['price'] >= 37300)
    controls = er.plan_external_closes(active, history, fills, identities, details, actual, account, calendar,
                                      used, entry_lots=entry_lots)
    result['current_positions_only'] = dict(passed=True, repairs=len(controls))
    troublesome = 'e84ff50a-fce9-471e-bf7c-c6cc5aba4b58'
    # Counterfactual only: the live account was not flat at 10:31.
    backfill = er.plan_external_closes(pending, history, fills, identities, details, {}, account, calendar,
                                       used, entry_lots={}, backfill_only=True)
    deferred = pending_ids - {r['before']['id'] for r in backfill}
    if len(pending) != 6 or len(backfill) != 5 or deferred != {troublesome} or not all(
            set(r['changes']) == {'avg_exit_price'} for r in backfill):
        raise RuntimeError('Historical inputs or planner results changed. Preserve the prior replay.')
    result['hypothetical_flat_backfill'] = dict(enriched=len(backfill), deferred=sorted(deferred),
                                                position_changes=0)
    clean_planning = [r for r in planning if r['id'] != troublesome]
    controls = er.plan_external_closes(clean_planning, history, fills, identities, details, actual, account, calendar,
                                      used, entry_lots=entry_lots)
    result['exclude_single_incomplete_historical_order'] = dict(passed=True, repairs=len(controls))
    try:
        er.plan_external_closes(planning, history, fills, identities, details, actual, account, calendar, used,
                                entry_lots=None)
        result['without_reconstructed_lots'] = 'passed'
    except er.ReconciliationPending as error:
        result['without_reconstructed_lots'] = str(error)
    # Show which historical records cannot be fully matched by the saved detail.
    result['history_detail_coverage'] = []
    for row in pending:
        ident = identities.get(row['id'], {})
        matching = [d for d in details if (d['code'], d['direction'], d['entry_date'], d['entry_seqno']) ==
                    (row['contract_code'], row['action'], ident.get('entry_date'), ident.get('ordno'))]
        result['history_detail_coverage'].append(dict(id=row['id'], code=row['contract_code'],
            entry_quantity=row['filled_quantity'], matched_exit_quantity=sum(d['quantity'] for d in matching)))
    output = ROOT / 'reports/breakeven_20261214_planner_replay.json'
    output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n', encoding='utf8')
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
