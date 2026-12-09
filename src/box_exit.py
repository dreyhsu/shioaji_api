"""Opt-in, per-strategy box retest exits using the actual contract tick tape."""
from contextlib import closing
import math

from config_io import loads_config
import db
import market_health as mh


def defaults(service):
    try:
        raw = service.settings_path.read_text(encoding='utf-8')
        if raw == getattr(service,'_box_exit_config_raw',None):
            return dict(retest_percent=getattr(service,'_box_exit_default',33.),
                        config_error=getattr(service,'_box_exit_config_error',None))
        service._box_exit_config_raw=raw
        value = loads_config(raw,service.settings_path).get('box_exit', {}).get('retest_percent', 33)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not 0 <= value <= 100:
            raise ValueError('invalid box retest percent')
        service._box_exit_default = float(value)
        service._box_exit_config_error = None
    except (OSError, ValueError, TypeError, AttributeError):
        service._box_exit_config_error = 'invalid_config'
    return dict(retest_percent=getattr(service, '_box_exit_default', 33.),
                config_error=getattr(service, '_box_exit_config_error', None))


def boundary(row):
    box = row['box_exit']
    height = box['top'] - box['bottom']
    raw = (box['bottom'] + height * box['retest_percent'] / 100 if row['action'] == 'Sell'
           else box['top'] - height * box['retest_percent'] / 100)
    tick = float(row.get('contract_tick') or 1)
    return (math.ceil(raw / tick - 1e-9) if row['action'] == 'Sell'
            else math.floor(raw / tick + 1e-9)) * tick


def advance(row, price, stamp):
    """Arm only after a post-save breakout; retain an intermediate retest hit."""
    if row.get('take_profit_mode') != 'box' or price is None or row.get('box_exit_hit_at'):
        return {}
    box = row['box_exit']
    short = row['action'] == 'Sell'
    updates = {}
    if not row.get('box_breakout_at'):
        if not (price < box['bottom'] if short else price > box['top']):
            return updates
        updates['box_breakout_at'] = str(stamp)
    hit = price >= boundary(row) if short else price <= boundary(row)
    if hit:
        updates['box_exit_hit_at'] = str(stamp)
    return updates


def update_risk(service, row_id, *, take_profit_mode, box_exit, stop_price, target_price,
                curve_id, breakeven_enabled, profit_lock_enabled, risk_revision, confirmed,
                breakeven_trigger_points=None, breakeven_offset_points=None,
                core_supertrend_enabled=None, core_profit_lock_trigger_points=None,
                core_profit_lock_giveback_ratio=None):
    """Keep the existing stop and save mode, baseline and audit atomically."""
    from position_manager import group, save_core
    from trading import RiskConflict, RiskConfirmation, align_tick, crossed_exit
    from trading_models import BoxExitIn

    row = service._editable_risk_order(row_id)
    if risk_revision != row['risk_revision']:
        raise RiskConflict('此單風控版本已更新，請還原後重新核對')
    mode = take_profit_mode or row.get('take_profit_mode', 'standard')
    direction = 1 if row['action'] == 'Buy' else -1
    tick = float(row.get('contract_tick') or 1)
    stop = stop_price
    if stop is None and row.get('stop_price') is not None:
        raise ValueError('箱體模式須保留原 Stop')
    if stop is not None:
        if (isinstance(stop, bool) or not math.isfinite(stop) or stop <= 0
                or not math.isclose(stop, align_tick(stop, tick), abs_tol=tick*1e-7, rel_tol=0)):
            raise ValueError('Stop 須為有效且符合合約跳動單位的價格')
        if row.get('stop_price') is not None and direction * (stop-row['stop_price']) < -tick*1e-7:
            raise ValueError('切換箱體模式須保留或收緊原 Stop；不能同時放寬已生效保護')
    before = dict(row)
    desired = dict(row)
    if row.get('_core_position'):
        if stop != row.get('stop_price'):
            desired.update(core_stop_manual=True,core_manual_stop_price=stop,core_base_stop_price=stop)
            if core_supertrend_enabled is None:
                core_supertrend_enabled=False
        if core_supertrend_enabled is not None:
            if not isinstance(core_supertrend_enabled,bool):
                raise ValueError('SuperTrend 開關須為布林值')
            desired['core_supertrend_enabled']=core_supertrend_enabled
        for key,value in (('core_profit_lock_trigger_points',core_profit_lock_trigger_points),
                          ('core_profit_lock_giveback_ratio',core_profit_lock_giveback_ratio)):
            if value is not None:
                if isinstance(value,bool) or not math.isfinite(value) or value<0:
                    raise ValueError('底單回撤參數須為有效非負數')
                desired[key]=value
        service.positions.order_policy(desired)
    elif any(value is not None for value in (core_supertrend_enabled,core_profit_lock_trigger_points,core_profit_lock_giveback_ratio)):
        raise ValueError('底單專用參數不能套用波段單')
    if mode == 'box':
        geometry = BoxExitIn.model_validate(box_exit or row.get('box_exit') or {}).model_dump()
        if geometry['contract_code'] != row['contract_code']:
            raise ValueError('箱體必須使用此單實際月份合約，不能混用連續合約價格')
        if any(not math.isclose(geometry[key], align_tick(geometry[key],tick), abs_tol=tick*1e-7, rel_tol=0)
               for key in ('top','bottom')):
            raise ValueError('箱體上下緣須符合月份合約最小跳動單位')
        if geometry['retest_percent'] is None:
            geometry['retest_percent'] = defaults(service)['retest_percent']
        changed = row.get('take_profit_mode') != 'box' or geometry != row.get('box_exit')
        if row.get('take_profit_mode') != 'box':
            desired['box_previous_exit'] = {key: row.get(key) for key in (
                'target_price', 'curve_id', 'breakeven_enabled', 'profit_lock_enabled', 'core_target_manual')}
        desired.update(take_profit_mode='box', box_exit=geometry, target_price=None, curve_id=None,
                       breakeven_enabled=0, profit_lock_enabled=0)
        if row.get('_core_position'):
            desired['core_target_manual'] = True
        if changed:
            desired.update(box_breakout_at=None, box_exit_hit_at=None)
    elif mode == 'standard':
        if curve_id is not None:
            with db.read_session(service.db_path) as conn:
                if conn.execute("SELECT 1 FROM trendlines WHERE id=? AND code=? AND enabled=1 "
                                "AND kind IN ('line','curve')", (curve_id, row['code'])).fetchone() is None:
                    raise ValueError('停利線條不存在或已停用')
            target_price = None
        elif target_price is not None:
            if (not math.isfinite(target_price) or target_price <= 0
                    or not math.isclose(target_price, align_tick(target_price,tick), abs_tol=tick*1e-7, rel_tol=0)
                    or stop is not None and direction*(target_price-stop) <= 0):
                raise ValueError('Target 須符合合約跳動與停損停利價格順序')
        elif not row.get('_core_position'):
            raise ValueError('固定停利模式必須提供 Target')
        if row.get('_core_position') and (curve_id is not None or breakeven_enabled):
            raise ValueError('底單不設定畫線停利及固定點數保本')
        if row.get('_core_position') and profit_lock_enabled is False:
            raise ValueError('底單切回原模式須保留回撤保本')
        desired.update(take_profit_mode='standard', box_exit=None, box_breakout_at=None, box_exit_hit_at=None,
                       target_price=target_price, curve_id=curve_id, breakeven_enabled=int(breakeven_enabled),
                       profit_lock_enabled=int(profit_lock_enabled if profit_lock_enabled is not None else True),
                       profit_lock_started_at=mh.iso(service._now()), profit_lock_peak_points=0.,
                       profit_lock_triggered_at=None, profit_lock_price=None,
                       breakeven_triggered_at=None, breakeven_price=None)
        if row.get('_core_position'):
            desired['core_target_manual'] = True
        for key,value in (('breakeven_trigger_points',breakeven_trigger_points),
                          ('breakeven_offset_points',breakeven_offset_points)):
            if value is not None:
                if isinstance(value,bool) or not math.isfinite(value) or value<0:
                    raise ValueError('固定保本參數須為有效非負數')
                desired[key]=value
    else:
        raise ValueError('不支援的停利模式')
    desired.update(stop_price=stop, levels_customized=1, auto_exit=1)
    quote = service._fresh_risk_quote(row)
    if quote is not None and (crossed_exit(row['action'], quote, stop, desired['target_price'])
            or desired.get('box_exit_hit_at')) and not confirmed:
        raise RiskConfirmation('最新有效行情已達出場價，儲存後可能立即平倉，確認儲存？')
    if all(row.get(key) == value for key,value in desired.items()):
        return service._public_order(row)
    # A box is an explicit strategy rule, never a second risk engine on the
    # broker source. Establish ownership before the atomic mode save.
    if not row.get('_strategy_position'):
        service.positions.ensure_waves(groups={group(row)})
        row = service.positions.lookup(row_id)
        if row is None or row['risk_revision'] != risk_revision:
            raise RiskConflict('部位歸屬已更新，請重新核對')
        desired = {**row, **{key:value for key,value in desired.items()
                            if not key.startswith('_') and (key not in before or before[key] != value)}}
    now = mh.iso(service._now())
    desired.update(risk_revision=risk_revision+1, updated_at=now)
    with closing(db.connect(service.db_path)) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        stored = service.positions.lookup(row_id)
        if stored is None or stored['risk_revision'] != risk_revision or not stored['active']:
            raise RiskConflict('此單已更新或結案，請重新核對')
        save_core(conn, desired)
        service._risk_settings_saved(conn, row_id, now)
        conn.execute('DELETE FROM managed_profit_lock_ticks WHERE order_id=?', (row_id,))
        service.positions._event(conn, row_id, 'take_profit_mode_updated', before={key:row.get(key) for key in (
            'take_profit_mode','box_exit','stop_price','target_price','breakeven_enabled','profit_lock_enabled')},
            after={key:desired.get(key) for key in (
            'take_profit_mode','box_exit','stop_price','target_price','breakeven_enabled','profit_lock_enabled')})
    return service._public_order(service.positions.resolve(row_id))
