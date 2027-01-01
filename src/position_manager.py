"""Logical core positions and durable, single-attempt protective/manual exits.

Broker entry books remain in managed_orders. Core allocations only reserve a
subset of those real lots; they never manufacture fills or broker entry costs.
All methods are called under the trading owner's lock, on its single worker.
"""
from contextlib import closing
import hashlib
import json
import math
import uuid

import pandas as pd

import db
from config_io import loads_config
import market_health as mh
import session_bars as sb
from profit_lock import ProfitLockPolicy
from supertrend import confirmed_supertrend
import indicator_coverage as coverage

SCHEMA = '''
CREATE TABLE IF NOT EXISTS core_positions (
 id TEXT PRIMARY KEY, code TEXT NOT NULL, simulation INTEGER NOT NULL,
 origin_order_id TEXT NOT NULL UNIQUE, document TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_core_scope ON core_positions(code,simulation);
CREATE TABLE IF NOT EXISTS core_allocations (
 core_id TEXT NOT NULL, order_id TEXT NOT NULL, quantity INTEGER NOT NULL CHECK(quantity>0),
 PRIMARY KEY(core_id,order_id));
CREATE INDEX IF NOT EXISTS idx_core_order ON core_allocations(order_id);
CREATE TABLE IF NOT EXISTS position_exit_attempts (
 id TEXT PRIMARY KEY, position_id TEXT NOT NULL, code TEXT NOT NULL, simulation INTEGER NOT NULL,
 state TEXT NOT NULL, broker_trade_id TEXT, document TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_position_exit_scope ON position_exit_attempts(code,simulation,state);
CREATE INDEX IF NOT EXISTS idx_position_exit_broker ON position_exit_attempts(broker_trade_id);
CREATE INDEX IF NOT EXISTS idx_position_exit_owner ON position_exit_attempts(position_id);
CREATE INDEX IF NOT EXISTS idx_position_exit_pending ON position_exit_attempts(code,simulation)
 WHERE state NOT IN ('settled','cancelled');
CREATE TABLE IF NOT EXISTS position_events (
 id TEXT PRIMARY KEY, position_id TEXT NOT NULL, event TEXT NOT NULL,
 occurred_at TEXT NOT NULL, document TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS position_exit_fills (
 attempt_id TEXT NOT NULL,fill_key TEXT NOT NULL,filled_at TEXT NOT NULL,fill_date TEXT NOT NULL,
 quantity INTEGER NOT NULL,price REAL NOT NULL,PRIMARY KEY(attempt_id,fill_key));
CREATE TABLE IF NOT EXISTS managed_tick_exit_hits (order_id TEXT PRIMARY KEY,reason TEXT NOT NULL,hit_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS managed_tick_risk_rules (order_id TEXT PRIMARY KEY,saved_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS managed_curve_exit_ticks (order_id TEXT PRIMARY KEY,tick_seq INTEGER NOT NULL,quote_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS core_stop_levels (core_id TEXT NOT NULL,effective_at TEXT NOT NULL,price REAL NOT NULL,
 PRIMARY KEY(core_id,effective_at));
'''

TERMINAL = {'Filled', 'Cancelled', 'Failed', 'Rejected'}
UNRESOLVED = {'submitting', 'unknown', 'waiting_cancel', 'Submitted', 'PendingSubmit', 'PartFilled'}


def remaining(row):
    return max(0, int(row.get('filled_quantity') or 0) - int(row.get('exit_filled_quantity') or 0))


def group(row):
    return row['contract_code'], row['action']


def version(row):
    """Quantity/ownership token: tick-driven stop revisions do not invalidate it."""
    values = [row['id'], row.get('position_role', 'swing'), row.get('entry_status'),
              row.get('manageable_quantity', remaining(row)), row.get('allocation_version', 0),
              row.get('exit_status'), row.get('exit_trade_id')]
    return hashlib.sha256(json.dumps(values).encode()).hexdigest()[:24]


def save_core(conn, row):
    transient = {'manageable_quantity','position_revision','broker_backing_lots','strategy_entry_price','close_attempt','core_position_id','core_reserved_quantity'}
    document = {k: v for k, v in row.items() if not k.startswith('_') and k not in transient}
    encoded = json.dumps(document, ensure_ascii=False, allow_nan=False)
    old = conn.execute('SELECT document FROM core_positions WHERE id=?',(row['id'],)).fetchone()
    if old and old[0] == encoded:
        return
    conn.execute('UPDATE core_positions SET document=? WHERE id=?',
                 (encoded, row['id']))


class PositionManager:
    def __init__(self, service):
        self.s = service
        self._st_cache = {}
        self._st_failures = {}
        self._wave_atr_cache = None
        self._policy_valid = (None, ProfitLockPolicy(1000., ((0., .5),)))
        self.config_error = None
        self.error = None

    def _scope(self):
        return self.s.code, int(self.s.simulation)

    def offline_book(self):
        return self.s.api_factory is not None and not callable(getattr(self.s._api,'list_position_detail',None))

    def cores(self, *, include_closed=False, include_remaining=False, include_filled_expired=False):
        with db.read_session(self.s.db_path) as conn:
            suffix = (" AND (json_extract(document,'$.active')=1 OR id IN (SELECT id FROM core_positions "
                      "WHERE code=? AND simulation=? ORDER BY rowid DESC LIMIT 30)) ORDER BY rowid DESC") if include_closed else " AND json_extract(document,'$.active')=1 ORDER BY rowid"
            if include_remaining and not include_closed:
                suffix = (" AND (json_extract(document,'$.active')=1 OR "
                          "COALESCE(json_extract(document,'$.filled_quantity'),0)>"
                          "COALESCE(json_extract(document,'$.exit_filled_quantity'),0)) ORDER BY rowid")
            if include_filled_expired and not include_closed:
                suffix = """ AND (json_extract(document,'$.active')=1 OR
                    (json_extract(document,'$.entry_expired_at') IS NOT NULL AND EXISTS (
                        SELECT 1 FROM managed_orders m WHERE m.id=core_positions.origin_order_id
                        AND m.code=core_positions.code AND m.simulation=core_positions.simulation
                        AND m.active=1 AND m.filled_quantity>m.exit_filled_quantity))) ORDER BY rowid"""
            rows = conn.execute('SELECT document FROM core_positions WHERE code=? AND simulation=?' + suffix,
                                self._scope()*2 if include_closed else self._scope()).fetchall()
        return [self._strategy(json.loads(r[0])) for r in rows]

    @staticmethod
    def _strategy(row):
        return {**row,'_strategy_position':True,'_core_position':row.get('position_role','core')=='core'}

    def lookup(self, identity):
        with db.read_session(self.s.db_path) as conn:
            stored=conn.execute('SELECT document FROM core_positions WHERE id=? AND code=? AND simulation=?',
                                (identity,*self._scope())).fetchone()
        return self._strategy(json.loads(stored[0])) if stored else None

    def manages_order(self, identity):
        """A broker source stays strategy-owned even after its strategy closes."""
        with db.read_session(self.s.db_path) as conn:
            return conn.execute('SELECT 1 FROM core_positions WHERE origin_order_id=? AND code=? '
                                'AND simulation=?', (identity, *self._scope())).fetchone() is not None

    def ensure_waves(self, groups=None):
        """Give companion waves stable economics before any broker lot moves."""
        strategies=self.cores()
        groups={group(r) for r in strategies} if groups is None else groups
        if not groups:
            return
        with db.read_session(self.s.db_path) as conn:
            represented={r[0] for r in conn.execute('SELECT origin_order_id FROM core_positions WHERE code=? AND simulation=?',self._scope())}
        for source in self.s._active_orders():
            if (source['id'] in represented or group(source) not in groups or source.get('broker_octype')=='Cover'
                    or source.get('exit_trade_id') or source.get('exit_status') or source['entry_status'] in {'unknown','submitting'}):
                continue
            row=dict(source,position_role='swing',origin_order_id=source['id'],account_key=self.source_account_key(source),
                     source_filled_seen=int(source['filled_quantity']),filled_quantity=remaining(source),
                     quantity=source['quantity']-int(source.get('exit_filled_quantity') or 0),
                     exit_filled_quantity=0,external_exit_quantity=0,avg_exit_price=None,allocation_version=0,_strategy_position=True,
                     _core_position=False)
            with closing(db.connect(self.s.db_path)) as conn,conn:
                conn.execute('INSERT INTO core_positions VALUES (?,?,?,?,?)',
                    (row['id'],*self._scope(),source['id'],json.dumps({k:v for k,v in row.items() if not k.startswith('_')},ensure_ascii=False)))
                if remaining(source):
                    conn.execute('INSERT INTO core_allocations VALUES (?,?,?)',(row['id'],source['id'],remaining(source)))
                self._event(conn,row['id'],'wave_strategy_created',origin_order_id=source['id'])

    def attempts(self):
        with db.read_session(self.s.db_path) as conn:
            rows = conn.execute('SELECT document FROM position_exit_attempts WHERE code=? AND simulation=? '
                                "AND state NOT IN ('settled','cancelled') ORDER BY rowid", self._scope()).fetchall()
        return [json.loads(r[0]) for r in rows]

    def known_ids(self, identities=None):
        with db.read_session(self.s.db_path) as conn:
            if identities is not None:
                result=set();identities=list(identities)
                for start in range(0,len(identities),200):
                    batch=identities[start:start+200];marks=','.join('?' for _ in batch)
                    result.update(r[0] for r in conn.execute('SELECT broker_trade_id FROM position_exit_attempts WHERE code=? AND simulation=? AND broker_trade_id IN ('+marks+')',(*self._scope(),*batch)))
                return result
            return {r[0] for r in conn.execute('SELECT broker_trade_id FROM position_exit_attempts '
                    'WHERE code=? AND simulation=? AND broker_trade_id IS NOT NULL', self._scope())}

    def _event(self, conn, identity, event, **details):
        details=dict(role='trade',mode=getattr(self.s,'_ledger_mode','simulation' if self.s.simulation else 'production'),
            instance=getattr(getattr(self.s,'latency',None),'instance','offline'),generation=self.s._generation,**details)
        conn.execute('INSERT INTO position_events VALUES (?,?,?,?,?)',
                     (uuid.uuid4().hex, identity, event, mh.iso(self.s._now()),
                      json.dumps(details, ensure_ascii=False, allow_nan=False)))

    def policy(self):
        try:
            raw = self.s.settings_path.read_text(encoding='utf-8-sig')
            if raw != self._policy_valid[0]:
                config = loads_config(raw, self.s.settings_path).get('core_position', {})
                if not isinstance(config, dict):
                    raise ValueError('invalid core config')
                if set(config)-{'profit_lock_trigger_points','profit_lock_giveback_ratio'}:
                    raise ValueError('unsupported core config fields')
                policy = ProfitLockPolicy.from_config(dict(
                    profit_lock_trigger_points=config.get('profit_lock_trigger_points', 1000.),
                    profit_lock_tiers=[dict(from_points=0, giveback_ratio=config.get('profit_lock_giveback_ratio', .5))]))
                self._policy_valid = raw, policy
            self.config_error = None
        except (OSError, ValueError, TypeError, AttributeError, OverflowError) as error:
            self.config_error = 'settings_unavailable' if isinstance(error, OSError) else 'invalid_config'
        return self._policy_valid[1]

    def order_policy(self, row, *, default=None):
        """Use saved per-position overrides, otherwise keep dynamic core defaults."""
        default = self.policy() if default is None else default
        return ProfitLockPolicy.from_config(dict(
            profit_lock_trigger_points=row.get('core_profit_lock_trigger_points', default.trigger_points),
            profit_lock_tiers=[dict(from_points=0, giveback_ratio=row.get(
                'core_profit_lock_giveback_ratio', default.tiers[0][1]))]))

    def supertrend(self, contract_code):
        """Cache closed-hour inputs, not a moving partial hour or display series."""
        code = getattr(self.s, 'bar_codes', {}).get(contract_code, contract_code)
        now = pd.Timestamp(self.s._now())
        with db.read_session(self.s.db_path) as conn:
            conn.execute('BEGIN')
            revision = conn.execute('SELECT revision FROM market_data_versions WHERE code=?', (code,)).fetchone()
            # Re-read on minute revisions to detect corrections. Calculation is
            # cached against the CLOSED hourly OHLC/count digest below.
            calendar = self.s._calendar.for_code(code)
            token = (revision[0] if revision else None, now.floor('min'), frozenset(calendar.empty_minutes))
            old = self._st_cache.get(code)
            if old and old[0] == token:
                return old[2]
            failed=self._st_failures.get(code)
            if failed and failed[0]==token:
                raise ValueError(failed[1])
            derived=conn.execute('SELECT * FROM dashboard_derived_versions WHERE code=?',(code,)).fetchone()
            summary=conn.execute('SELECT COUNT(*),MIN(minute_start),MAX(minute_start) FROM minute_bars WHERE code=?',(code,)).fetchone()
            hours=db.load_hourly_bars(conn,code)
            fast=bool(derived and revision and derived['revision']==revision[0]
                and derived['minute_count']==summary[0] and derived['first_minute']==summary[1]
                and derived['last_minute']==summary[2] and derived['hourly_count']==len(hours)
                and not hours.empty and hours['minutes'].between(1,60).all()
                and int(hours['minutes'].sum())==summary[0]
                and hours.iloc[0].timestamp==sb.hour_start_of(pd.Timestamp(summary[1]))
                and hours.iloc[-1].timestamp==sb.hour_start_of(pd.Timestamp(summary[2])))
            minutes=None if fast else db.load_minute_bars(conn, code)
            if not fast and not minutes.empty:
                hours = sb.minute_bars_to_hourly(minutes)
            if not hours.empty:
                hours = coverage.annotate(hours, 60, calendar, minute_bars=minutes, conn=conn, code=code)
        def unavailable(message):
            self._st_failures[code]=(token,message)
            raise ValueError(message)
        if not fast:
            if minutes.empty:
                unavailable('月份合約完整 1h SuperTrend 尚未就緒')
        hours = hours[hours.timestamp + pd.Timedelta(hours=1) <= now].copy()
        if hours.empty or int(hours.iloc[-1]['coverage_minutes']) != 60:
            unavailable('月份合約最新收定 1h 不完整，SuperTrend 更新暫停')
        # A missing latest hour cannot silently carry an earlier trend forward.
        anchor = sb.hour_start_of(now)
        expected = anchor - pd.Timedelta(hours=1) if anchor is not None else None
        if expected is not None and sb.session_fields(expected) is not None and hours.iloc[-1].timestamp < expected:
            unavailable('月份合約最新收定 1h 缺少，SuperTrend 更新暫停')
        digest = hashlib.sha256(pd.util.hash_pandas_object(
            hours[coverage.fields(hours, ['timestamp','open','high','low','close','minutes'])], index=False).values.tobytes()).hexdigest()
        if old and old[1] == digest:
            result = old[2]
        else:
            calculated = confirmed_supertrend(hours, now)
            last = calculated.iloc[-1]
            if pd.isna(last.supertrend):
                unavailable('月份合約 1h SuperTrend 暖機或缺口修復尚未完成')
            result = dict(value=float(last.supertrend), direction=int(last.supertrend_direction),
                          source_time=mh.iso(last.timestamp), available_at=mh.iso(last.available_at), code=code)
        self._st_cache[code] = token, digest, result
        self._st_failures.pop(code,None)
        return result

    def initial_stop(self, contract_code, action, *, allow_pending=False):
        from trading import align_tick
        try:
            result = self.supertrend(contract_code)
        except ValueError:
            if not allow_pending:
                raise
            return None, None
        direction = 1 if action == 'Buy' else -1
        quote = self.s._fresh_risk_quote({'contract_code': contract_code})
        if quote is None or direction * (quote - result['value']) <= 0:
            raise ValueError('底單缺少有效月份 tick，或行情已越過 SuperTrend 停損')
        tick = float(getattr(self.s._find_contract(contract_code), 'tick', 1) or 1)
        if not math.isfinite(tick) or tick<=0 or not math.isfinite(result['value']) or result['value']<=0:
            raise ValueError('底單 SuperTrend 價格或合約跳動單位無效')
        return align_tick(result['value'], tick, direction), result

    def core_entry_atr(self):
        """Authoritative preview shared with order execution, cached by data revision."""
        with db.read_session(self.s.db_path) as conn:
            revision = conn.execute('SELECT revision FROM market_data_versions WHERE code=?', (self.s.code,)).fetchone()
        token = (revision[0] if revision else None, pd.Timestamp(self.s._now()).floor('min'))
        cached = getattr(self, '_core_atr_cache', None)
        if cached is None or cached[0] != token:
            try:
                value = float(self.s._entry_atr())
            except (RuntimeError, ValueError):
                value = 0.
            self._core_atr_cache = token, value if math.isfinite(value) and value > 0 else 0.
        return self._core_atr_cache[1]

    def atr_core_levels(self, row, *, lock_atr=False):
        """New core profile: freeze ATR once, retain tighter saved protection."""
        from trading import align_tick
        row = dict(row)
        if not row.get('avg_fill_price'):
            return row
        direction = 1 if row['action'] == 'Buy' else -1
        atr = float(row.get('atr') or 0)
        if not row.get('core_atr_locked_at') and lock_atr:
            atr = self.core_entry_atr()
            if math.isfinite(atr) and atr > 0:
                row.update(atr=atr, core_atr_locked_at=mh.iso(self.s._now()))
        if not row.get('core_atr_locked_at'):
            row['core_atr_error'] = '1h ATR 待初始化；保留既有停損，回撤保護仍使用有效 tick'
            return row
        tick = float(row.get('contract_tick') or 1)
        entry = float(row['avg_fill_price'])
        stop = (row.get('core_manual_stop_price') if row.get('core_stop_manual')
                else align_tick(entry - direction * 2 * atr, tick, direction))
        base = self.base_stop(row)
        if base is not None:
            stop = max(stop, base) if direction > 0 else min(stop, base)
        row['core_base_stop_price'] = stop
        for floor in (row.get('stop_price'), row.get('breakeven_price'), row.get('profit_lock_price')):
            if floor is not None:
                stop = max(stop, floor) if direction > 0 else min(stop, floor)
        row.update(stop_price=stop, target_price=(row.get('target_price') if row.get('core_target_manual')
                   else align_tick(entry + direction * 10 * atr, tick)),
                   core_atr_error=None, core_fixed_entry_price=entry)
        return row

    def atr_core_supertrend(self, row):
        """Only a matching trend tightens the ATR core; the ATR buffer is frozen."""
        from trading import align_tick
        row = dict(row)
        if not row.get('core_atr_locked_at') or row.get('core_supertrend_enabled') is False:
            return row
        try:
            st = self.supertrend(row['contract_code'])
            direction = 1 if row['action'] == 'Buy' else -1
            row['supertrend'] = st
            if st['direction'] != direction:
                row['supertrend_error'] = '1h SuperTrend 方向不同，保留既有停損與固定停利'
                return row
            value = float(st['value']) - direction * row['atr']
            if not math.isfinite(value) or value <= 0:
                raise ValueError('SuperTrend 加 ATR 緩衝後停損價格無效')
            candidate = align_tick(value, float(row.get('contract_tick') or 1), direction)
            base = self.base_stop(row)
            row['core_base_stop_price'] = candidate if base is None else max(base, candidate) if direction > 0 else min(base, candidate)
            stop = row.get('stop_price')
            row.update(stop_price=candidate if stop is None else max(stop, candidate) if direction > 0 else min(stop, candidate),
                       supertrend_error=None)
        except ValueError as error:
            row['supertrend_error'] = str(error)
        return row

    def base_stop(self, row):
        """Older cores kept hourly/manual stop history separate from tick locks."""
        if 'core_base_stop_price' in row:
            return row['core_base_stop_price']
        if row.get('profit_lock_price') is not None and row.get('profit_lock_price') == row.get('stop_price'):
            with db.read_session(self.s.db_path) as conn:
                level = conn.execute('SELECT price FROM core_stop_levels WHERE core_id=? ORDER BY effective_at DESC LIMIT 1',
                                     (row['id'],)).fetchone()
            if level:
                return level['price']
            return None
        return row.get('stop_price')

    def save_atr_core_levels(self, conn, row, previous):
        """Publish new prices with activation times, without repricing older ticks."""
        now = mh.iso(self.s._now())
        changed = any(row.get(key) != previous.get(key) for key in
                      ('stop_price', 'target_price', 'core_atr_locked_at'))
        if changed:
            row.update(previous_stop_price=previous.get('stop_price'), stop_effective_at=now,
                       risk_revision=int(previous.get('risk_revision') or 0) + 1, updated_at=now)
            if row.get('target_price') != previous.get('target_price'):
                conn.execute('INSERT OR REPLACE INTO managed_deferred_risk VALUES (?,?,?,?)',
                             (row['id'], now, previous.get('stop_price'), previous.get('target_price')))
            if row.get('stop_price') is not None:
                conn.execute('INSERT OR REPLACE INTO core_stop_levels VALUES (?,?,?)',
                             (row['id'], now, row['stop_price']))
            self._event(conn, row['id'], 'core_atr_levels_updated', atr=row['atr'],
                        atr_locked_at=row.get('core_atr_locked_at'), stop_price=row.get('stop_price'),
                        target_price=row.get('target_price'), previous_stop=previous.get('stop_price'),
                        previous_target=previous.get('target_price'))
        save_core(conn, row)

    def preview(self):
        results = {}
        for code in self.s._wanted:
            try:
                results[code] = self.supertrend(code)
            except ValueError as error:
                results[code] = dict(error=str(error))
        for alias,canonical in self.s._quote_aliases.items():
            if canonical in results:
                results[alias] = results[canonical]
        return results

    def allocated(self):
        with db.read_session(self.s.db_path) as conn:
            return {r[0]: r[1] for r in conn.execute('SELECT order_id,SUM(quantity) FROM core_allocations GROUP BY order_id')}

    def wave_quantity(self, row):
        return max(0, remaining(row) - self.allocated().get(row['id'], 0))

    def describe(self, row):
        row = dict(row)
        if not row.get('_strategy_position'):
            row=self.lookup(row['id']) or row
        is_core = bool(row.get('_core_position'))
        strategy=bool(row.get('_strategy_position'))
        row['position_role'] = 'core' if is_core else 'swing'
        row['strategy_managed']=strategy
        row['manageable_quantity'] = remaining(row) if strategy else self.wave_quantity(row)
        row['core_reserved_quantity'] = 0 if strategy else remaining(row)-row['manageable_quantity']
        with db.read_session(self.s.db_path) as conn:
            allocations = conn.execute('SELECT a.order_id,a.quantity,o.avg_fill_price AS broker_entry_price '
                'FROM core_allocations a JOIN managed_orders o ON o.id=a.order_id WHERE a.core_id=? ORDER BY o.created_at,o.id',
                (row['id'],)).fetchall() if strategy else []
        row['broker_backing_lots'] = [dict(r) for r in allocations]
        row['strategy_entry_price'] = row.get('avg_fill_price')
        if strategy and not row.get('external_exit_quantity') and row.get('exit_filled_quantity'):
            with db.read_session(self.s.db_path) as conn:
                fills=[json.loads(r[0]) for r in conn.execute('SELECT document FROM position_exit_attempts WHERE position_id=? AND code=? AND simulation=?',(row['id'],*self._scope()))]
            fills=[a for a in fills if a.get('filled_quantity')]
            if sum(a['filled_quantity'] for a in fills)==row['exit_filled_quantity'] and all(a['average_price'] is not None for a in fills):
                row['avg_exit_price']=sum(a['filled_quantity']*a['average_price'] for a in fills)/row['exit_filled_quantity']
        if not strategy:
            with db.read_session(self.s.db_path) as conn:
                origin=conn.execute('SELECT id FROM core_positions WHERE origin_order_id=? AND code=? AND simulation=?',(row['id'],*self._scope())).fetchone()
            if origin:
                row['core_position_id'] = origin[0]
            with db.read_session(self.s.db_path) as conn:
                assigned=[tuple(r) for r in conn.execute('SELECT core_id,quantity FROM core_allocations WHERE order_id=? ORDER BY core_id',(row['id'],))]
            row['allocation_version']=hashlib.sha256(json.dumps(assigned).encode()).hexdigest()[:16]
        attempts = [a for a in self.attempts() if a['position_id'] == row['id']]
        if attempts:
            row['close_attempt'] = attempts[-1]
        else:
            with db.read_session(self.s.db_path) as conn:
                last = conn.execute('SELECT document FROM position_exit_attempts WHERE position_id=? AND code=? AND simulation=? ORDER BY rowid DESC LIMIT 1',
                                    (row['id'],*self._scope())).fetchone()
            if last:
                row['close_attempt'] = json.loads(last[0])
        row['position_revision'] = version(row)
        return row

    def resolve(self, identity):
        core = self.lookup(identity)
        row = core or self.s._active_order(identity)
        if not row:
            raise KeyError('找不到管理部位')
        return self.describe(row)

    def create_core(self, source, stop, st, *, conversion=False, risk_preview=None):
        from trading import RiskConflict
        existing=self.lookup(source['id'])
        if existing and existing.get('_core_position'):
            raise RiskConflict('此單已建立底單策略')
        now = mh.iso(self.s._now())
        origin=source.get('origin_order_id',source['id'])
        origin_row=self.s._active_order(origin)
        row = dict(source, id=source['id'] if existing else 'core_' + uuid.uuid4().hex, origin_order_id=origin,
            account_key=self.account_key(),
            position_role='core', order_origin='core_strategy', stop_price=source.get('stop_price') if conversion else None, target_price=None,
            core_risk_version=2, atr=0., core_atr_locked_at=None, core_atr_error=None,
            stop_atr_multiplier=2., target_atr_multiplier=10.,
            curve_id=None, curve_armed=0, breakeven_enabled=0, profit_lock_enabled=1,
            profit_lock_peak_points=0., profit_lock_price=None, profit_lock_triggered_at=None,
            profit_lock_started_at=now if source.get('avg_fill_price') is not None else None,
            exit_trade_id=None, exit_status=None, exit_filled_quantity=0, external_exit_quantity=0, avg_exit_price=None,
            triggered_at=None, trigger_reason=None, error=None, auto_exit=1, levels_customized=1,
            quantity=remaining(source) if conversion else source['quantity'], filled_quantity=remaining(source),
            source_filled_seen=int(origin_row.get('filled_quantity') or 0),
            allocation_version=0, supertrend=st,
            supertrend_error=None if st else '月份合約 1h SuperTrend 待初始化；回撤保護仍使用有效 tick',
            stop_effective_at=now, previous_stop_price=stop, created_at=now, updated_at=now,
            risk_revision=int(source.get('risk_revision') or 0)+1, active=1, _core_position=True,_strategy_position=True)
        if row.get('take_profit_mode') == 'box':
            # An explicitly saved exit mode follows the strategy role change.
            row.update(core_target_manual=True,profit_lock_enabled=0)
        if conversion:
            floors = [source.get('breakeven_price'), source.get('profit_lock_price')]
            for floor in floors:
                if floor is not None:
                    row['stop_price'] = floor if row['stop_price'] is None else max(row['stop_price'], floor) if row['action'] == 'Buy' else min(row['stop_price'], floor)
        if not row.get('avg_fill_price') or not math.isfinite(row['avg_fill_price']) or row['avg_fill_price']<=0:
            row['avg_fill_price']=None
            row['profit_lock_started_at']=None
        row['core_base_stop_price'] = row.get('stop_price')
        if risk_preview is not None:
            row.update(atr=risk_preview.get('atr', 0.), core_atr_locked_at=risk_preview.get('core_atr_locked_at'))
        row = self.atr_core_supertrend(self.atr_core_levels(row, lock_atr=True))
        row.update(previous_stop_price=row['stop_price'])
        with closing(db.connect(self.s.db_path)) as conn, conn:
            if existing:
                save_core(conn,row)
            else:
                conn.execute('INSERT INTO core_positions VALUES (?,?,?,?,?)',
                    (row['id'], *self._scope(), origin, json.dumps({k:v for k,v in row.items() if not k.startswith('_')}, ensure_ascii=False)))
            if remaining(source) and not existing:
                conn.execute('INSERT INTO core_allocations VALUES (?,?,?)', (row['id'], source['id'], remaining(source)))
            if row['stop_price'] is not None:
                conn.execute('INSERT INTO core_stop_levels VALUES (?,?,?)',(row['id'],now,row['stop_price']))
            conn.execute('INSERT OR REPLACE INTO managed_tick_risk_rules VALUES (?,?)',(row['id'],now))
            conn.execute('DELETE FROM managed_tick_exit_hits WHERE order_id=?',(row['id'],))
            conn.execute('DELETE FROM managed_profit_lock_ticks WHERE order_id=?',(row['id'],))
            if conversion:
                conn.execute('DELETE FROM managed_pending_atr WHERE order_id=?', (origin,))
            self._event(conn, row['id'], 'core_created', origin_order_id=source['id'], stop_price=row['stop_price'],
                        source=row.get('supertrend'), conversion=conversion, core_risk_version=2,
                        atr=row['atr'], atr_locked_at=row.get('core_atr_locked_at'), target_price=row.get('target_price'))
        return row

    def convert(self, identity, *, position_revision, confirmed=False, expected_stop_price=None, expected_atr=None, supertrend_source_time=None):
        from trading import RiskConflict, RiskConfirmation
        row = self.resolve(identity)
        if row['position_revision'] != position_revision:
            raise RiskConflict('部位口數或歸屬已變更，請重新核對')
        if row['position_role'] == 'core':
            return self.s._public_order(row)
        self._guard(row)
        if row.get('exit_status') or row.get('triggered_at') or self.has_pending(row):
            raise RiskConflict('此部位已有平倉流程，不能切換底單')
        if remaining(row) <= 0 or row['entry_status'] not in TERMINAL:
            raise ValueError('既有單須有已確認部位，且進場委託已結束才能切換底單')
        preview = dict(row, atr=0., core_atr_locked_at=None)
        preview = self.atr_core_supertrend(self.atr_core_levels(preview, lock_atr=True))
        effective, st = preview.get('stop_price'), preview.get('supertrend')
        stop = effective
        if ((expected_stop_price is not None and (effective is None or not math.isclose(effective,expected_stop_price,rel_tol=0,abs_tol=1e-7)))
                or expected_atr is not None and not math.isclose(preview.get('atr', 0.),expected_atr,rel_tol=0,abs_tol=1e-7)
                or supertrend_source_time is not None and (st or {}).get('source_time')!=supertrend_source_time):
            raise RiskConflict('底單預覽的 ATR、SuperTrend 或保護價已更新，請重新核對')
        if not confirmed:
            raise RiskConfirmation('套用底單：鎖定 1h ATR，停損 2 ATR、停利 10 ATR；取消畫線停利及固定保本，保留較嚴格停損與回撤保護；確認套用？')
        return self.s._public_order(self.create_core(row, stop, st, conversion=True, risk_preview=preview))

    def swing_preview(self, row):
        """Use the latest closed-hour ATR, keeping every stronger saved floor."""
        from trading import align_tick, stop_target_prices
        atr = self.core_entry_atr()
        stop, target = row.get('stop_price'), row.get('target_price')
        if atr > 0:
            candidate, target = stop_target_prices(row['action'], float(row['avg_fill_price']), atr, .5, 2.)
            tick = float(row.get('contract_tick') or 1)
            candidate, target = align_tick(candidate, tick), align_tick(target, tick)
            stop = candidate if stop is None else max(stop, candidate) if row['action']=='Buy' else min(stop, candidate)
        for floor in (row.get('breakeven_price'), row.get('profit_lock_price')):
            if floor is not None:
                stop = floor if stop is None else max(stop, floor) if row['action']=='Buy' else min(stop, floor)
        return dict(atr=atr, stop_price=stop, target_price=None if row.get('take_profit_mode')=='box' else target,
                    pending_atr=atr <= 0)

    def convert_to_swing(self, identity, *, position_revision, risk_revision, confirmed=False, expected_atr=None):
        """Change the strategy role in place; broker lots and economics stay owned."""
        from trading import RiskConflict, RiskConfirmation
        row = self.resolve(identity)
        if row['position_revision'] != position_revision or row['risk_revision'] != risk_revision:
            raise RiskConflict('部位或風控已更新，請重新核對後再轉為波段單')
        if not row.get('_core_position'):
            raise RiskConflict('此單目前不是底單，請重新整理')
        self._guard(row)
        with db.read_session(self.s.db_path) as conn:
            hit = conn.execute('SELECT 1 FROM managed_tick_exit_hits WHERE order_id=?', (identity,)).fetchone()
            lock_hit = conn.execute('SELECT hit_at FROM managed_profit_lock_ticks WHERE order_id=?', (identity,)).fetchone()
        if (row.get('exit_status') or row.get('exit_trade_id') or row.get('triggered_at')
                or row.get('box_exit_hit_at') or self.has_pending(row) or hit or (lock_hit and lock_hit['hit_at'])):
            raise RiskConflict('此部位已有出場觸發或平倉流程，不能轉為波段單')
        if not row.get('active') or remaining(row) <= 0 or row['entry_status'] not in TERMINAL:
            raise ValueError('須有已確認的剩餘部位，且進場委託已結束才能轉為波段單')
        preview = self.swing_preview(row)
        if expected_atr is not None and not math.isclose(preview['atr'], expected_atr, rel_tol=0, abs_tol=1e-7):
            raise RiskConflict('波段預覽的 1h ATR 已更新，請重新核對')
        if not confirmed:
            raise RiskConfirmation('轉為波段單：以最新 1h ATR 套用 0.5 ATR 停損／2 ATR 停利，保留較嚴格保護、成本與最高浮盈，停用底單 SuperTrend；'
                                   '原模式啟用波段固定保本與分段回撤，箱體模式保留已儲存箱體；確認套用？')
        now = mh.iso(self.s._now())
        box_mode = row.get('take_profit_mode') == 'box'
        desired = dict(row, position_role='swing', _core_position=False,
                       core_supertrend_enabled=False, supertrend=None, supertrend_error=None, core_atr_error=None,
                       atr=preview['atr'], stop_price=preview['stop_price'], target_price=preview['target_price'],
                       stop_atr_multiplier=.5, target_atr_multiplier=2., levels_customized=int(not preview['pending_atr']),
                       breakeven_enabled=int(not box_mode), profit_lock_enabled=int(not box_mode),
                       risk_revision=risk_revision+1, updated_at=now)
        keys = ('position_role', 'risk_revision', 'stop_price', 'target_price', 'atr',
                'breakeven_enabled', 'breakeven_price', 'breakeven_triggered_at',
                'breakeven_trigger_points', 'breakeven_offset_points',
                'profit_lock_enabled', 'profit_lock_peak_points', 'profit_lock_price',
                'profit_lock_triggered_at', 'profit_lock_started_at', 'core_supertrend_enabled',
                'core_profit_lock_trigger_points', 'core_profit_lock_giveback_ratio',
                'take_profit_mode', 'box_exit', 'box_breakout_at', 'avg_fill_price',
                'stop_atr_multiplier', 'target_atr_multiplier',
                'filled_quantity', 'exit_filled_quantity', 'external_exit_quantity')
        policy = None if box_mode else self.s._profit_lock_policy().public()
        with closing(db.connect(self.s.db_path)) as conn, conn:
            save_core(conn, desired)
            self.s._risk_settings_saved(conn, identity, now)
            conn.execute('INSERT OR REPLACE INTO managed_tick_risk_rules VALUES (?,?)', (identity, now))
            self._event(conn, identity, 'position_role_changed',
                        before={key: row.get(key) for key in keys}, after={key: desired.get(key) for key in keys},
                        broker_backing_lots=row['broker_backing_lots'], effective_at=now, profit_lock_policy=policy)
        return self.s._public_order(desired)

    def _guard(self, row, allowed_attempt=None):
        s = self.s
        s.ensure_connected()
        s._validate_connected_mode()
        if row.get('_strategy_position') and row.get('account_key') != self.account_key():
            raise ValueError('底單策略帳戶與目前交易帳戶不符')
        if hasattr(s, 'load_quotes'):
            s.load_quotes()
        if hasattr(s, 'window') and s.window() is None:
            raise ValueError('目前不在可交易時段')
        if s._recovery.pending or (s._position_checks_enabled() and not s._broker_ready):
            raise ValueError('券商委託／部位核對尚未完成')
        if self.error:
            raise ValueError(self.error)
        if any(a['id']!=allowed_attempt and a['state'] in {'unknown','submitting'} for a in self.attempts()):
            raise ValueError('既有平倉結果未知，請先核對')
        if s._fresh_risk_quote(row) is None:
            raise ValueError('月份合約有效 tick 或即時來源健康尚未就緒')
        from order_reconciliation import pending_command
        with db.read_session(s.db_path) as conn:
            if conn.execute("SELECT 1 FROM sqlite_master WHERE name='trade_commands'").fetchone() and pending_command(
                    conn, s.code, getattr(s,'_ledger_mode','simulation' if s.simulation else 'production')):
                raise ValueError('既有交易指令結果未知，請先核對')
        reserved = getattr(s, '_external_close_reserved', None)
        if callable(reserved) and reserved(row):
            raise ValueError('券商已有同方向平倉掛單，等待核對')

    def has_pending(self, row):
        return any(group(a) == group(row) for a in self.attempts())

    def try_auto_close(self, row, reason):
        try:
            self.close(row['id'], confirmed=True, reason=reason)
        except (ValueError, KeyError) as error:
            # Only trace known local guard reasons, never arbitrary SDK text.
            cause = {
                '券商已有同方向平倉掛單，等待核對': 'app_cover_pending',
                '月份合約有效 tick 或即時來源健康尚未就緒': 'quote_not_ready',
                '既有交易指令結果未知，請先核對': 'command_unknown',
                '既有平倉結果未知，請先核對': 'exit_unknown',
                '此商品方向已有平倉處理中或結果待核對': 'exit_pending',
                '目前不在可交易時段': 'outside_session',
            }.get(str(error), type(error).__name__)
            if self.s._position_checks_enabled() and not self.s._broker_ready:
                cause = 'broker_not_ready'
            self.s._record_exit_block(row, reason, cause)

    def close(self, identity, *, position_revision=None, confirmed=False, reason='manual'):
        from trading import RiskConflict, RiskConfirmation
        s = self.s
        if reason != 'manual' and s._position_checks_enabled() and not s._broker_ready:
            raise ValueError('券商委託／部位核對尚未完成，等待核對後再自動出場')
        # Reconcile before validating the confirmation, never trust UI quantity.
        s._sync_managed_orders(force=True)
        row = self.resolve(identity)
        if position_revision is not None and version(row) != position_revision:
            raise RiskConflict('部位口數或歸屬已變更，請重新確認平倉')
        self._guard(row)
        if not confirmed:
            raise RiskConfirmation('確認以市價 IOC 平掉此單全部剩餘口數？')
        if not row.get('_strategy_position'):
            self.ensure_waves(groups={group(row)})
            row=self.resolve(identity)
        if self.has_pending(row):
            raise RiskConflict('此商品方向已有平倉處理中或結果待核對')
        if row.get('exit_trade_id') or row.get('exit_status'):
            raise RiskConflict('既有平倉委託尚未釐清，不能重複送出')
        if row.get('broker_octype') == 'Cover' or not row.get('active') or row['manageable_quantity'] <= 0:
            raise ValueError('此單沒有可平倉的剩餘部位')
        physical = s._active_orders()
        if any(group(p) == group(row) and (p.get('exit_status') in UNRESOLVED or p.get('exit_trade_id')
                and p.get('exit_status') not in TERMINAL) for p in physical):
            raise RiskConflict('同方向另有未結束平倉委託')
        allocations = {r['order_id']:r['quantity'] for r in row['broker_backing_lots']} if row.get('_strategy_position') else {identity: row['manageable_quantity']}
        sources = [p for p in physical if p['id'] in allocations and p['entry_status'] not in TERMINAL]
        attempt = dict(id=uuid.uuid4().hex, position_id=identity, code=s.code, simulation=int(s.simulation),
            contract_code=row['contract_code'], action=row['action'], reason=reason, quantity=row['manageable_quantity'],
            position_role=row['position_role'], state='waiting_cancel' if sources else 'submitting',
            broker_trade_id=None, filled_quantity=0, settled_quantity=0, average_price=None,
            created_at=mh.iso(s._now()), source_ids=list(allocations), before={p['id']:remaining(p) for p in physical if group(p)==group(row)},
            avg_fill_price=row.get('avg_fill_price'), account_key=self.account_key(), source_filled={p['id']:p['filled_quantity'] for p in physical if group(p)==group(row)})
        self._save_attempt(attempt, insert=True)
        if sources:
            trades = s._trades_by_id(force=True)
            try:
                for source in sources:
                    trade = trades.get(source['entry_trade_id'])
                    if trade is None:
                        raise RuntimeError('missing entry trade')
                    s._api.cancel_order(trade)
            except Exception:
                attempt['state'] = 'unknown'
                self._save_attempt(attempt)
                raise RuntimeError('取消餘量結果待核對，不自動重送') from None
        else:
            self._send(attempt)
        return dict(id=identity, close_attempt=attempt, state=attempt['state'])

    def account_key(self):
        import external_reconciliation as er
        return er.account_key(self.s._api.futopt_account)

    def source_account_key(self, source):
        """Risk editing after scheduled logout uses the original broker identity."""
        if self.s._api is not None:
            return self.account_key()
        with db.read_session(self.s.db_path) as conn:
            identity = conn.execute(
                'SELECT account_key, broker_trade_id FROM broker_order_identities WHERE order_id=?',
                (source['id'],)).fetchone()
        if (identity and identity['account_key'] and source.get('entry_trade_id')
                and identity['broker_trade_id'] == source['entry_trade_id']):
            return identity['account_key']
        from trading import RiskConflict
        raise RiskConflict('盤後缺少可核對的原單帳戶證據；請待 trade 登入後再儲存箱體')

    def _save_attempt(self, a, *, insert=False, fills=None):
        with closing(db.connect(self.s.db_path)) as conn, conn:
            if not insert:
                old=conn.execute('SELECT document FROM position_exit_attempts WHERE id=?',(a['id'],)).fetchone()
                if old and json.loads(old[0])==a:
                    return
            if insert:
                # Serialize the claim across all positions of this code/side.
                conn.execute('BEGIN IMMEDIATE')
                for r in conn.execute("SELECT document FROM position_exit_attempts WHERE code=? AND simulation=? AND state NOT IN ('settled','cancelled')", self._scope()):
                    if group(json.loads(r[0])) == group(a):
                        from trading import RiskConflict
                        raise RiskConflict('同方向已有平倉 claim')
                conn.execute('INSERT INTO position_exit_attempts VALUES (?,?,?,?,?,?,?)',
                    (a['id'], a['position_id'], *self._scope(), a['state'], a.get('broker_trade_id'), json.dumps(a, ensure_ascii=False)))
            else:
                conn.execute('UPDATE position_exit_attempts SET state=?,broker_trade_id=?,document=? WHERE id=?',
                    (a['state'], a.get('broker_trade_id'), json.dumps(a, ensure_ascii=False), a['id']))
            if fills:
                conn.executemany('INSERT OR REPLACE INTO position_exit_fills VALUES (?,?,?,?,?,?)',
                                 [(a['id'],*fill) for fill in fills])
            self._event(conn, a['position_id'], 'exit_attempt', attempt_id=a['id'], state=a['state'],
                        filled_quantity=a['filled_quantity'], broker_trade_id=a.get('broker_trade_id'),fills=fills)

    def _send(self, a):
        from trading import _trade_id, _trade_status
        s = self.s
        row = self.resolve(a['position_id'])
        try:
            self._guard(row,allowed_attempt=a['id'])
            if a['reason']=='curve' and hasattr(s,'_manual_order_market_error') and s._manual_order_market_error(s.code):
                raise ValueError('畫線出場的訊號商品有效 tick 尚未就緒')
        except ValueError:
            if a['state'] != 'waiting_cancel':
                a['state'] = 'cancelled'
                self._save_attempt(a)
            raise
        a['quantity'] = row['manageable_quantity']
        if not a['quantity']:
            a['state'] = 'cancelled'
            self._save_attempt(a)
            return
        a['state'] = 'submitting'
        self._save_attempt(a)  # durable BEFORE broker I/O
        previous_signal=getattr(s,'_exit_signal_quote_code',None)
        s._exit_signal_quote_code=s.code if a['reason']=='curve' else None
        latency=getattr(s,'latency',None)
        began=latency.record('sdk_order_started',order_id=a['position_id'],phase='exit',generation=s._generation) if latency else None
        try:
            order = s._sdk.Order(action=s._sdk.Action.Sell if row['action']=='Buy' else s._sdk.Action.Buy,
                price=0, quantity=a['quantity'], price_type=s._sdk.FuturesPriceType.MKT,
                order_type=s._sdk.OrderType.IOC, octype=s._sdk.FuturesOCType.Cover, account=s._api.futopt_account)
            kwargs = {'timeout':s.health_settings.api_timeout_ms} if s.api_factory is None else {}
            trade = s._api.place_order(s._find_contract(row['contract_code']), order, **kwargs)
            identity = _trade_id(trade)
            if not identity:
                raise RuntimeError('missing broker ID')
            a.update(broker_trade_id=str(identity), state=_trade_status(trade))
            self._save_attempt(a)
            if latency:
                latency.record('sdk_order_completed',started=began,order_id=a['position_id'],phase='exit',
                               broker_trade_id=str(identity),state=a['state'],generation=s._generation)
            s._reconcile_required = True
        except Exception:
            a['state'] = 'unknown'
            self._save_attempt(a)
            s._broker_ready = False
            s._reconcile_required = True
            if latency:
                latency.record('sdk_order_failed',started=began,order_id=a['position_id'],phase='exit',generation=s._generation)
            raise RuntimeError('平倉結果待核對，不自動重送') from None
        finally:
            s._exit_signal_quote_code=previous_signal

    def observe(self, trades):
        from trading import _fill_summary, _trade_status
        s = self.s
        observations={a['id']:a for a in self.attempts()}
        # Like the broker book's fill recovery, revisit only IDs present in
        # the existing SDK cache. A terminal order can receive late fill detail.
        identities=list(trades)
        with db.read_session(s.db_path) as conn:
            for start in range(0,len(identities),200):
                batch=identities[start:start+200]
                marks=','.join('?' for _ in batch)
                for r in conn.execute('SELECT document FROM position_exit_attempts WHERE code=? AND simulation=? AND broker_trade_id IN ('+marks+')',(*self._scope(),*batch)):
                    a=json.loads(r[0]);observations[a['id']]=a
        for a in observations.values():
            if a['account_key'] != self.account_key():
                self.error = '平倉 claim 帳戶不符，請核對'
                continue
            trade = trades.get(a.get('broker_trade_id'))
            if trade is None:
                if a['state'] == 'submitting':
                    a['state'] = 'unknown'
                    self._save_attempt(a)
                continue
            count, avg = _fill_summary(trade, confirmed_price_only=True)
            status = _trade_status(trade)
            from pnl_calendar import normalized_fills
            try:
                fills=normalized_fills(trade)
                if sum(f[3] for f in fills)!=count:
                    fills=[]
            except (ValueError,TypeError,OverflowError,OSError):
                fills=[]
            digest=hashlib.sha256(json.dumps(fills).encode()).hexdigest() if fills else None
            if count < a['filled_quantity'] or count > a['quantity']:
                self.error = '平倉成交口數不一致，請核對'
                continue
            previous_status=a.get('broker_status',a['state'])
            if (count,avg,status,digest) != (a['filled_quantity'],a['average_price'],previous_status,a.get('fill_digest')):
                state='settled' if a['state']=='settled' and count==a['settled_quantity'] and status in TERMINAL else status
                a.update(filled_quantity=count, average_price=avg, state=state,broker_status=status,fill_digest=digest)
                self._save_attempt(a,fills=fills)
                s._reconcile_required = True
                if count:
                    s.entry_notifier.notify_exit(dict(id='position-exit:'+a['id'], code=s.code, contract_code=a['contract_code'],
                        action=a['action'], quantity=a['quantity'], filled_quantity=a['quantity'], exit_filled_quantity=count,
                        avg_fill_price=a['avg_fill_price'], avg_exit_price=avg, created_at=a['created_at'],
                        trigger_reason=a['reason'], simulation=int(s.simulation), curve_id=None,
                        updated_at=mh.iso(s._now()),exit_trade_id=a['broker_trade_id'],strategy_reference=True))

    def reconcile(self, trades, *, authoritative):
        """Commit logical fills, allocations and attempt settlement atomically.

        Only verified broker lots enter this method in production. The explicit
        injected offline broker has a deterministic book, updated in the SAME
        transaction as its logical executions so replay cannot double-count.
        """
        if not authoritative:
            return
        s = self.s
        attempts, cores = self.attempts(), self.cores(include_filled_expired=True)
        attempt_before={a['id']:dict(a) for a in attempts}
        if not attempts and not cores:
            self.error = None
            return
        self.error = None
        physical = {r['id']: r for r in s._active_orders()}
        with db.read_session(s.db_path) as conn:
            old_allocations = {}
            for r in conn.execute('SELECT a.* FROM core_allocations a JOIN core_positions c ON c.id=a.core_id WHERE c.code=? AND c.simulation=?',self._scope()):
                old_allocations.setdefault(r['core_id'],{})[r['order_id']]=r['quantity']
            identities = {r['origin_order_id'] for r in cores}
            identities.update(i for mapping in old_allocations.values() for i in mapping)
            identities.update(i for attempt in attempts for i in attempt['before'])
            all_rows = dict(physical)
            if identities:
                marks=','.join('?' for _ in identities)
                all_rows.update({r['id']:dict(r) for r in conn.execute(
                    'SELECT * FROM managed_orders WHERE code=? AND simulation=? AND id IN ('+marks+')',
                    (*self._scope(),*identities))})
        core_map = {r['id']:dict(r) for r in cores}
        new_fill_origins=set()
        # Confirmed late entry fills are idempotent by cumulative quantity. Save
        # before continuing an accepted cancellation so its cover includes them.
        for core in core_map.values():
            if core.get('account_key') != self.account_key():
                self.error='底單策略帳戶不符，請核對'
                return
            source=all_rows.get(core['origin_order_id'])
            if source:
                if core.get('avg_fill_price') is None and source.get('avg_fill_price') and source['avg_fill_price']>0:
                    core['avg_fill_price']=source['avg_fill_price']
                    core['profit_lock_started_at']=mh.iso(s._now())
                added=max(0,int(source['filled_quantity'])-core['source_filled_seen'])
                if added:
                    if core.get('entry_expired_at') and remaining(source):
                        core['active'] = 1
                    new_fill_origins.add(core['origin_order_id'])
                    core['filled_quantity']+=added
                    core['source_filled_seen']=int(source['filled_quantity'])
                    if source.get('avg_fill_price') and source['avg_fill_price']>0:
                        core['avg_fill_price']=source['avg_fill_price']
                    core['profit_lock_started_at']=core.get('profit_lock_started_at') or mh.iso(s._now())
                    if (not core.get('_core_position') and not core.get('levels_customized')
                            and core.get('avg_fill_price') and core.get('atr')):
                        from trading import order_stop_target_prices,align_tick
                        stop,target=order_stop_target_prices(core)
                        tick=float(core.get('contract_tick') or 1)
                        core.update(stop_price=align_tick(stop,tick),target_price=None if core.get('curve_id') else align_tick(target,tick))
                core['entry_trade_id']=source['entry_trade_id']
                core['entry_status']=source['entry_status']
                with closing(db.connect(s.db_path)) as conn,conn:
                    if core.get('_core_position') and core.get('core_risk_version') == 2:
                        previous = dict(core)
                        core.update(self.atr_core_supertrend(self.atr_core_levels(core, lock_atr=True)))
                        self.save_atr_core_levels(conn, core, previous)
                    else:
                        save_core(conn,core)
        changed_physical={}
        settled=[]
        movable=set()
        blocked=set()
        uncertain=set()
        for attempt in attempts:
            pair=group(attempt)
            if attempt['state']=='waiting_cancel':
                sources=[all_rows[i] for i in attempt['source_ids'] if i in all_rows]
                if sources and all(row['entry_status'] in TERMINAL for row in sources):
                    try:
                        self._send(attempt)
                    except (ValueError,RuntimeError):
                        pass
                # Reserve this direction until the next verified observation.
                blocked.add(pair)
                continue
            if attempt['state'] in {'unknown','submitting'}:
                blocked.add(pair)
                uncertain.add(pair)
                continue
            if attempt['state']=='Filled' and attempt['filled_quantity']!=attempt['quantity']:
                blocked.add(pair)
                uncertain.add(pair)
                continue
            delta=attempt['filled_quantity']-attempt['settled_quantity']
            # Open-position lots can change before the SDK execution report.
            # A zero/newly unchanged fill count is not proof of an App close.
            # Keep the old allocations until both cumulative views agree.
            if not self.offline_book():
                current=sum(remaining(r) for r in all_rows.values() if group(r)==pair)
                added=sum(max(0,r['filled_quantity']-attempt.get('source_filled',{}).get(i,0))
                          for i,r in all_rows.items() if group(r)==pair
                          and (i in attempt.get('source_filled',{}) or i in physical))
                reduction=sum(attempt['before'].values())+added-current
                if reduction!=attempt['filled_quantity']:
                    blocked.add(pair)
                    uncertain.add(pair)
                    continue
            if attempt['filled_quantity'] and attempt['average_price'] is None:
                blocked.add(pair)
                uncertain.add(pair)
                continue
            if not delta and attempt['state'] not in TERMINAL:
                blocked.add(pair)
                continue
            staged={i:dict(r) for i,r in all_rows.items()}
            if delta and self.offline_book():
                left=delta
                for identity in attempt['source_ids']:
                    row=staged.get(identity)
                    if row is None:
                        continue
                    count=min(left,remaining(row))
                    if count:
                        row['exit_filled_quantity']+=count
                        row['active']=int(remaining(row)>0)
                        row['avg_exit_price']=None
                        left-=count
                    if not left:
                        break
                if left:
                    blocked.add(pair)
                    uncertain.add(pair)
                    continue
            if delta:
                current=sum(remaining(r) for r in staged.values() if group(r)==pair)
                added=sum(max(0,r['filled_quantity']-attempt.get('source_filled',{}).get(i,0))
                          for i,r in staged.items() if group(r)==pair
                          and (i in attempt.get('source_filled',{}) or i in physical))
                reduction=sum(attempt['before'].values())+added-current
                if reduction!=attempt['filled_quantity']:
                    blocked.add(pair)
                    uncertain.add(pair)
                    continue
                core=core_map.get(attempt['position_id'])
                if core is not None:
                    if delta>remaining(core):
                        blocked.add(pair)
                        uncertain.add(pair)
                        continue
                    previous=core['exit_filled_quantity']
                    average=attempt['average_price']
                    # Values from other attempts are actual broker exit prices.
                    # Missing external prices remain explicitly unavailable.
                    if previous and core.get('avg_exit_price') is not None and average is not None:
                        core['avg_exit_price']=(core['avg_exit_price']*previous+average*delta)/(previous+delta)
                    else:
                        core['avg_exit_price']=average if not previous else None
                    core['exit_filled_quantity']+=delta
                    core['allocation_version']+=1
                movable.add(pair)
                if self.offline_book():
                    for identity,row in staged.items():
                        if row['exit_filled_quantity']!=all_rows[identity]['exit_filled_quantity']:
                            changed_physical[identity]=row
                    all_rows=staged
                attempt['settled_quantity']=attempt['filled_quantity']
            if attempt['state'] in TERMINAL:
                attempt['state']='settled'
            settled.append(attempt)
        used={}
        allocations={}
        candidates=sorted(all_rows.values(),key=lambda r:(r['created_at'],r['id']))
        ordered_strategies=sorted(core_map.values(),key=lambda r:(not r.get('_core_position'),r['created_at'],r['id']))
        for core in ordered_strategies:
            old=old_allocations.get(core['id'],{})
            if group(core) in blocked:
                allocations[core['id']]=old
                for identity,count in old.items():
                    used[identity]=used.get(identity,0)+count
                continue
            need=remaining(core)
            backing={}
            preferred=list(old)
            if core['origin_order_id'] not in preferred and core['origin_order_id'] in new_fill_origins:
                preferred.append(core['origin_order_id'])
            ordered=[all_rows[i] for i in preferred if i in all_rows]
            if group(core) in movable:
                ordered.extend(r for r in candidates if r['id'] not in preferred)
            for row in ordered:
                if group(row)!=group(core) or row.get('broker_octype')=='Cover':
                    continue
                count=min(need,max(0,remaining(row)-used.get(row['id'],0)))
                if count:
                    backing[row['id']]=count
                    used[row['id']]=used.get(row['id'],0)+count
                    need-=count
            if need:
                # With no owned wave exit this is a verified App reduction;
                # it reduces the core instead of silently borrowing another lot.
                core['exit_filled_quantity']+=need
                core['external_exit_quantity']=int(core.get('external_exit_quantity') or 0)+need
                core['avg_exit_price']=None
            source=all_rows.get(core['origin_order_id'])
            pending_fills=bool(source and source['entry_status']=='Filled' and core['source_filled_seen']<source['quantity'])
            core['active']=int(remaining(core)>0 or core['entry_status'] not in TERMINAL or pending_fills)
            allocations[core['id']]=backing
        self.error='平倉或承接結果待核對，不自動重送' if uncertain else None
        if (not changed_physical
                and all(core_map[row['id']]==row for row in cores)
                and all(allocations.get(row['id'],{})==old_allocations.get(row['id'],{}) for row in cores)
                and all(attempt_before[a['id']]==a for a in settled)):
            return
        with closing(db.connect(s.db_path)) as conn,conn:
            conn.execute('BEGIN IMMEDIATE')
            for identity,row in changed_physical.items():
                conn.execute('UPDATE managed_orders SET exit_filled_quantity=?,active=?,avg_exit_price=NULL,risk_revision=risk_revision+1 WHERE id=?',
                    (row['exit_filled_quantity'],row['active'],identity))
            for core in core_map.values():
                old=old_allocations.get(core['id'],{})
                backing=allocations.get(core['id'],old)
                if backing!=old:
                    core['allocation_version']+=1
                    self._event(conn,core['id'],'core_allocation_changed',before=old,after=backing,
                        reason='system_wave_exit' if group(core) in movable else 'broker_position_authority')
                    conn.execute('DELETE FROM core_allocations WHERE core_id=?',(core['id'],))
                    conn.executemany('INSERT INTO core_allocations VALUES (?,?,?)',
                                     [(core['id'],i,n) for i,n in backing.items()])
                save_core(conn,core)
            for attempt in settled:
                encoded=json.dumps(attempt,ensure_ascii=False)
                old=conn.execute('SELECT document FROM position_exit_attempts WHERE id=?',(attempt['id'],)).fetchone()
                if old and json.loads(old[0])==attempt:
                    continue
                conn.execute('UPDATE position_exit_attempts SET state=?,document=? WHERE id=?',
                             (attempt['state'],encoded,attempt['id']))
                self._event(conn,attempt['position_id'],'exit_reconciled',attempt_id=attempt['id'],
                            filled_quantity=attempt['settled_quantity'],state=attempt['state'])

    def protect(self, *, ticks_only=False):
        from trading import align_tick
        s = self.s
        for row in self.cores():
            if not row['active'] or not remaining(row) or self.has_pending(row):
                continue
            if ticks_only:
                if not s._defer_fast_exit(row):
                    self._protect_tick(row)
                continue
            if (not row.get('_core_position') and not row.get('atr') and not row.get('levels_customized')
                    and row.get('avg_fill_price')):
                from trading import order_stop_target_prices
                with db.read_session(s.db_path) as conn:
                    revision=conn.execute('SELECT revision FROM market_data_versions WHERE code=?',(s.code,)).fetchone()
                token=(revision[0] if revision else None,pd.Timestamp(s._now()).floor('min'))
                cached=self._wave_atr_cache
                if cached is None or cached[0]!=token:
                    try:
                        atr=float(s._risk_context(s.code)[0])
                    except (RuntimeError,ValueError):
                        atr=None
                    self._wave_atr_cache=token,atr
                atr=self._wave_atr_cache[1]
                if atr is not None and math.isfinite(atr) and atr > 0:
                    previous = dict(row)
                    stop,target=order_stop_target_prices(row,atr=atr)
                    direction=1 if row['action']=='Buy' else -1
                    for floor in (row.get('breakeven_price'),row.get('profit_lock_price'),row.get('stop_price')):
                        if floor is not None:
                            stop=max(stop,floor) if direction>0 else min(stop,floor)
                    row.update(atr=atr,stop_price=align_tick(stop,row['contract_tick']),
                               target_price=None if row.get('curve_id') or row.get('take_profit_mode')=='box' else align_tick(target,row['contract_tick']),
                               risk_revision=row['risk_revision']+1,atr_initialized_at=mh.iso(s._now()))
                    with closing(db.connect(s.db_path)) as conn,conn:
                        conn.execute('INSERT OR REPLACE INTO managed_deferred_risk VALUES (?,?,?,?)',
                            (row['id'], mh.iso(s._now()), previous.get('stop_price'), previous.get('target_price')))
                        save_core(conn,row)
                        self._event(conn,row['id'],'swing_atr_initialized',atr=atr,
                            previous_stop=previous.get('stop_price'),previous_target=previous.get('target_price'),
                            stop_price=row['stop_price'],target_price=row['target_price'])
            if row.get('_core_position') and row.get('core_risk_version') == 2:
                previous = dict(row)
                # Retry missing ATR on minute/data revisions; a successful
                # snapshot is never recalculated.
                row = self.atr_core_supertrend(self.atr_core_levels(row, lock_atr=True))
                with closing(db.connect(s.db_path)) as conn, conn:
                    self.save_atr_core_levels(conn, row, previous)
            elif row.get('_core_position') and row.get('core_supertrend_enabled') is not False:
                try:
                    old_stop = row['stop_price']
                    st = self.supertrend(row['contract_code'])
                    direction = 1 if row['action']=='Buy' else -1
                    candidate = align_tick(st['value'],float(row.get('contract_tick') or 1),direction)
                    # Initialization checks the actual stop price, independently
                    # of the indicator's trend direction. Once installed, a
                    # tightening ST may cross the tick and trigger the stop.
                    if row.get('supertrend') is None:
                        candidate, st = self.initial_stop(row['contract_code'], row['action'])
                    stop = candidate if row['stop_price'] is None else max(row['stop_price'],candidate) if direction>0 else min(row['stop_price'],candidate)
                    base = self.base_stop(row)
                    row['core_base_stop_price'] = candidate if base is None else max(base,candidate) if direction>0 else min(base,candidate)
                    row.update(supertrend=st,supertrend_error=None)
                    if stop != row['stop_price']:
                        row.update(previous_stop_price=row['stop_price'],stop_price=stop,
                                   stop_effective_at=mh.iso(s._now()),risk_revision=row['risk_revision']+1)
                except ValueError as error:
                    row['supertrend_error'] = str(error)
                with closing(db.connect(s.db_path)) as conn, conn:
                    save_core(conn,row)
                    if row.get('stop_effective_at') and row['stop_price'] != old_stop:
                        conn.execute('INSERT OR IGNORE INTO core_stop_levels VALUES (?,?,?)',
                                     (row['id'],row['stop_effective_at'],row['stop_price']))
            self._protect_tick(row)

    def _protect_tick(self, row):
        s = self.s
        quote = s._fresh_risk_quote(row)
        if quote is None:
            return
        if hasattr(s,'load_quotes'):
            from tick_protection import apply_contract
            row = apply_contract(s,row,128 if row.get('curve_id') else 256)
            with db.read_session(s.db_path) as conn:
                hit = conn.execute('SELECT reason FROM managed_tick_exit_hits WHERE order_id=?',(row['id'],)).fetchone()
            reason = hit['reason'] if hit else s._exit_signal(row,quote) if row.get('curve_id') else None
        else:
            row=s._apply_breakeven(row,quote)
            reason=s._exit_signal(row,quote)
            with closing(db.connect(s.db_path)) as conn, conn:
                save_core(conn,row)
        if reason and reason != 'curve_unavailable' and row['auto_exit'] and s.auto_exit_enabled():
            self.try_auto_close(row, reason)

    def update_risk(self, identity, **payload):
        from trading import RiskConflict, RiskConfirmation, align_tick, crossed_exit
        row = self.resolve(identity)
        if not row.get('_core_position') or not row['active'] or self.has_pending(row):
            raise RiskConflict('此底單目前不能修改出場')
        if payload['risk_revision'] != row['risk_revision']:
            raise RiskConflict('底單保護價已更新，請重新核對')
        if payload.get('curve_id') is not None or payload.get('breakeven_enabled'):
            raise ValueError('底單不設定畫線停利及固定點數保本')
        if payload.get('profit_lock_enabled') is False:
            raise ValueError('底單回撤保本須保持啟用，可逐單調整允許回吐比例')
        stop = None if payload['stop_price'] is None else float(payload['stop_price'])
        tick=float(row.get('contract_tick') or 1)
        target = payload.get('target_price')
        direction=1 if row['action']=='Buy' else -1
        if stop is None and row.get('stop_price') is not None:
            raise ValueError('已有底單 Stop 不可清空，請輸入停損價格')
        for value in (stop, target):
            if value is not None and (isinstance(value, bool) or not math.isfinite(value) or value<=0
                    or not math.isclose(value,align_tick(value,tick),abs_tol=tick*1e-7,rel_tol=0)):
                raise ValueError('停損／停利須為有效且符合合約跳動單位的價格')
        desired = dict(row)
        before_policy = self.order_policy(row)
        for key in ('core_profit_lock_trigger_points', 'core_profit_lock_giveback_ratio'):
            value = payload.get(key)
            if value is not None:
                if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
                    raise ValueError('底單回撤設定須為有效非負數')
                desired[key] = value
        policy = self.order_policy(desired, default=before_policy)
        st_enabled = payload.get('core_supertrend_enabled')
        if st_enabled is not None and not isinstance(st_enabled, bool):
            raise ValueError('SuperTrend 追蹤開關須為布林值')
        stop_changed = stop != row.get('stop_price')
        if stop_changed:
            desired.update(core_stop_manual=True, core_manual_stop_price=stop, core_base_stop_price=stop)
            if st_enabled is None:
                st_enabled = False
        if st_enabled is not None:
            desired['core_supertrend_enabled'] = st_enabled
        if target != row.get('target_price'):
            desired['core_target_manual'] = True
        policy_changed = policy != before_policy
        # Only an explicit per-order save may rebase protection. Dynamic config
        # reloads and ordinary tick updates retain the existing tightening rule.
        if policy_changed:
            desired['profit_lock_price'] = None
            if not stop_changed and row.get('profit_lock_price') == row.get('stop_price'):
                stop = self.base_stop(row)
                if stop is None:
                    # Legacy records do not separate their original stop from
                    # the lock. Preserve that floor until the user edits Stop.
                    stop = row.get('stop_price')
        desired.update(stop_price=stop, target_price=target)
        if stop_changed and not policy_changed:
            # A manual Stop can move the base, while the independently enabled
            # retracement policy continues to contribute its own protection.
            desired['profit_lock_price'] = row.get('profit_lock_price')
        quote=self.s._fresh_risk_quote(row)
        desired.update(self.s._profit_lock_updates(desired, None, policy=policy))
        stop = desired.get('stop_price')
        if target is not None and stop is not None and direction*(target-stop) <= 0:
            raise ValueError('多單 Stop 須低於 Target；空單 Stop 須高於 Target')
        loosened = (row.get('stop_price') is not None and stop is not None
                    and direction*(stop-row['stop_price']) < -tick*1e-7)
        if loosened and not payload.get('confirmed'):
            raise RiskConfirmation(f'此修改會放寬底單 Stop：{row["stop_price"]:g} → {stop:g}；允許回吐 {policy.tiers[0][1]*100:g}%。確認套用此單？')
        if quote is not None and crossed_exit(row['action'],quote,stop,target) and not payload.get('confirmed'):
            raise RiskConfirmation('最新行情已達新停損／停利價，儲存後可能立即出場，確認儲存？')
        if desired == row:
            return self.s._public_order(row)
        now=mh.iso(self.s._now())
        desired.update(previous_stop_price=row['stop_price'],stop_effective_at=now,
                       risk_revision=row['risk_revision']+1,updated_at=now)
        with closing(db.connect(self.s.db_path)) as conn,conn:
            save_core(conn,desired)
            if stop is not None:
                conn.execute('INSERT OR REPLACE INTO core_stop_levels VALUES (?,?,?)',(row['id'],now,stop))
            self.s._risk_settings_saved(conn, identity, now)
            if policy_changed:
                conn.execute('UPDATE managed_profit_lock_ticks SET hit_at=NULL WHERE order_id=?', (identity,))
            self._event(conn,identity,'core_risk_settings_updated',
                before={key: row.get(key) for key in ('stop_price','target_price','profit_lock_price','core_supertrend_enabled')},
                after={key: desired.get(key) for key in ('stop_price','target_price','profit_lock_price','core_supertrend_enabled')},
                previous_giveback_ratio=before_policy.tiers[0][1], giveback_ratio=policy.tiers[0][1],
                trigger_points=policy.trigger_points, loosened=loosened, confirmed=bool(payload.get('confirmed')))
        return self.s._public_order(desired)

