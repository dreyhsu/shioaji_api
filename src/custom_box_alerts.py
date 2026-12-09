"""Five-minute close-to-close reversals at user-defined box boundaries.

Only the local, complete live window is needed. No broker I/O, historical
replay, order execution, or full-history indicator warm-up is involved.
"""
from html import escape
import math

import pandas as pd

from alert_rules import Candidate
import custom_boxes

RULE = 'custom_box_reversal'
DEFAULTS = custom_boxes.ALERT_DEFAULTS
FIVE = pd.Timedelta(minutes=5)


def live_source_ready(quote, health, *, code, mode, source_db, now, stale_seconds):
    """Validate the existing tick owner's identity even with broker-only bars."""
    try:
        quote = dict(quote)
        if (not math.isfinite(float(quote['price'])) or float(quote['price']) <= 0
                or quote['code'] != code or quote['mode'] != mode
                or health['mode'] != mode or health['db_path'] != source_db
                or code not in health['codes'] or health['state'] != 'running'
                or not health['instance'] or health['generation'] is None
                or health.get('error') or health.get('audit_error')
                or health.get('recovery', {}).get('pending', False)
                or quote['instance'] != health['instance'] or quote['generation'] != health['generation']):
            return False
        return all(0 <= (pd.Timestamp(now)-pd.Timestamp(t)).total_seconds() <= stale_seconds
                   for t in (quote['quote_at'],quote['received_at'],health['heartbeat_at']))
    except (KeyError, TypeError, ValueError, OverflowError):
        return False


def validate(settings):
    if not isinstance(settings, dict):
        raise ValueError(f'{RULE} must be a section')
    for name in ('enabled', 'top_enabled', 'bottom_enabled'):
        if not isinstance(settings[name], bool):
            raise ValueError(f'{RULE}.{name} must be boolean')
    for name in ('reverse_points', 'reentry_points', 'strength_points', 'cooldown_minutes'):
        value = settings[name]
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(value) or value < 0
                or name == 'reverse_points' and value == 0):
            raise ValueError(f'{RULE}.{name} must be finite and nonnegative (reverse_points > 0)')
    window = settings['strength_window_minutes']
    if isinstance(window, bool) or not isinstance(window, int) or not 5 <= window <= 120 or window % 5:
        raise ValueError(f'{RULE}.strength_window_minutes must be a multiple of 5 from 5 to 120')


def candles(minutes, end, window):
    """Exact complete buckets; gaps never get bridged or filled."""
    result = {}
    for start in pd.date_range(end - pd.Timedelta(minutes=window + 5), end - FIVE, freq='5min'):
        expected = pd.date_range(start, periods=5, freq='min')
        frame = minutes[minutes.minute_start.isin(expected)].sort_values('minute_start')
        if len(frame) != 5 or not frame.minute_start.is_unique or set(frame.minute_start) != set(expected):
            continue
        values = frame[['open', 'high', 'low', 'close']]
        if not all(math.isfinite(float(x)) and float(x) > 0 for x in values.to_numpy().ravel()):
            continue
        if ((frame.high < frame[['open', 'close', 'low']].max(axis=1)).any()
                or (frame.low > frame[['open', 'close', 'high']].min(axis=1)).any()):
            continue
        result[start] = dict(open=float(frame.open.iloc[0]), high=float(frame.high.max()),
                             low=float(frame.low.min()), close=float(frame.close.iloc[-1]))
    return result


def evaluate(box, bars, end, settings):
    """Return one mirrored observation candidate, using confirmed 5m only."""
    current, previous = bars.get(end - FIVE), bars.get(end - 2 * FIVE)
    if not current or not previous:
        return None
    top, bottom = box['top'], box['bottom']
    close, old = current['close'], previous['close']
    if not bottom <= close <= top:
        return None
    if (settings['top_enabled'] and old > top and old - close >= settings['reverse_points']
            and top - close >= settings['reentry_points']):
        side, title, movement, depth, sign = 'top', '箱頂外急返空單機會', old - close, top - close, -1
    elif (settings['bottom_enabled'] and old < bottom and close - old >= settings['reverse_points']
            and close - bottom >= settings['reentry_points']):
        side, title, movement, depth, sign = 'bottom', '箱底外急返多單機會', close - old, close - bottom, 1
    else:
        return None
    window = settings['strength_window_minutes']
    starts = list(pd.date_range(end - pd.Timedelta(minutes=window + 5), end - FIVE, freq='5min'))
    net = sign * (close - bars[starts[0]]['close']) if all(t in bars for t in starts) else None
    strength = ('區間資料不足，未計算' if net is None else
                f'{net:,.2f} 點' + ('（強急返）' if net >= settings['strength_points'] else ''))
    label = escape(box['label'])
    message = (f'{escape(box["code"])}｜{title}\n'
        f'通知箱體：{label} · {bottom:,.2f}～{top:,.2f}（高 {top-bottom:,.2f} 點）\n'
        f'來源圖：{box["timeframe"]}｜確認週期：5m\n'
        f'前根收盤：{old:,.2f} → 本根收盤：{close:,.2f}\n'
        f'5 分鐘反向：{movement:,.2f} 點｜平均速度：{movement/5:,.2f} 點／分\n'
        f'回箱深度：{depth:,.2f} 點（箱高 {depth/(top-bottom)*100:.1f}%）\n'
        f'{window} 分鐘反向淨變動：{strength}\n'
        f'K 棒：{end-FIVE:%Y-%m-%d %H:%M}～{end:%H:%M}\n'
        f'確認時間：{end:%Y-%m-%d %H:%M}（Asia/Taipei）\n'
        f'門檻：5m 反向 ≥ {settings["reverse_points"]:g} 點；回箱 ≥ {settings["reentry_points"]:g} 點\n'
        '僅為觀察通知，未下單。')
    return Candidate(RULE, f'custom:{box["id"]}:v{box["revision"]}:{side}', False, message)


class CustomBoxAlerts:
    def __init__(self, *, started_at):
        self.not_before = pd.Timestamp(started_at)
        self._last = None

    def suspend(self, now):
        self.not_before = max(self.not_before, pd.Timestamp(now))

    def step(self, conn, config, alerts, calendar, now, *, stream_ready, notifier,
             lag_seconds=180, close_delay_seconds=2):
        from monitor import claim_rule, enqueue_claimed_rule

        now = pd.Timestamp(now)
        enabled = config.enable_telegram and alerts.telegram_enabled and alerts.enabled(RULE)
        if not enabled or not stream_ready:
            self.suspend(now)
            return 0
        if config.mode == 'mock' or calendar is None or not calendar.covered(now) or calendar.error:
            self.suspend(now)
            return 0
        end = now.floor('5min')
        age = (now - end).total_seconds()
        if age < close_delay_seconds or age > lag_seconds or end-FIVE < self.not_before:
            return 0
        # Both required candles must be within one verified trading session.
        if not any(left <= end - 2 * FIVE and end <= right for left, right in calendar.sessions):
            return 0
        boxes = custom_boxes.load(conn, config.mode, config.code, enabled_only=True)
        settings = dict(alerts.rule(RULE))
        token = (end, tuple((b['id'], b['revision']) for b in boxes), tuple(sorted(settings.items())))
        if token == self._last or not boxes:
            return 0
        since = end - pd.Timedelta(minutes=settings['strength_window_minutes'] + 5)
        minutes = pd.read_sql_query('SELECT minute_start,open,high,low,close FROM minute_bars '
            'WHERE code=? AND minute_start>=? AND minute_start<? ORDER BY minute_start', conn,
            params=(config.code, str(since), str(end)))
        minutes['minute_start'] = pd.to_datetime(minutes.minute_start)
        bars = candles(minutes, end, settings['strength_window_minutes'])
        if end-FIVE not in bars or end-2*FIVE not in bars:
            return 0  # allow a still-fresh late complete minute to arrive
        # Strength annotation cannot use data across an overnight/session break.
        session_start = next(left for left, right in calendar.sessions if left <= end-2*FIVE and end <= right)
        bars = {stamp: value for stamp, value in bars.items() if stamp >= session_start}
        jobs = []
        with conn:
            conn.execute('BEGIN IMMEDIATE')
            for box in boxes:
                # An edit/delete arriving during calculation invalidates that drawing.
                saved = conn.execute('SELECT revision,enabled FROM custom_notification_boxes WHERE id=?', (box['id'],)).fetchone()
                if not saved or not saved['enabled'] or saved['revision'] != box['revision']:
                    continue
                if end-FIVE < pd.Timestamp(box['activated_at']):
                    continue  # no partially pre-save candles or historical replay
                key = (config.mode, config.code, box['id'], box['revision'])
                row = conn.execute('SELECT last_bar FROM custom_box_alert_cursors WHERE mode=? AND code=? AND box_id=? AND revision=?', key).fetchone()
                if row and pd.Timestamp(row['last_bar']) >= end:
                    continue
                candidate = evaluate(box, bars, end, settings)
                conn.execute('INSERT INTO custom_box_alert_cursors VALUES (?,?,?,?,?) '
                             'ON CONFLICT(mode,code,box_id,revision) DO UPDATE SET last_bar=excluded.last_bar', (*key, str(end)))
                if candidate:
                    alert_id = claim_rule(conn, config, alerts, candidate, end, commit=False)
                    if alert_id is not None:
                        jobs.append((alert_id, candidate))
        self._last = token
        return sum(enqueue_claimed_rule(conn, config, candidate, alert_id, notifier=notifier)
                   for alert_id, candidate in jobs)
