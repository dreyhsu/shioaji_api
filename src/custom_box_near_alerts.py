"""Live-price proximity reminders for saved observation boxes."""
from html import escape
import math

import pandas as pd

from alert_rules import Candidate
import custom_boxes

RULE = 'custom_box_near'


def validate(settings):
    if not isinstance(settings, dict) or not isinstance(settings.get('enabled'), bool):
        raise ValueError(f'{RULE}.enabled must be boolean')
    for name in ('distance_points', 'cooldown_minutes'):
        value = settings.get(name)
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(value) or value < 0):
            raise ValueError(f'{RULE}.{name} must be finite and nonnegative')


def evaluate(box, price, quote_at, now, settings):
    """Both sides include the boundary and may be approached from outside."""
    candidates = []
    for side, label in (('top', '箱頂'), ('bottom', '箱底')):
        boundary = box[side]
        distance = abs(price - boundary)
        if distance > settings['distance_points']:
            continue
        message = (f'{escape(box["code"])}｜價格接近通知箱體{label}\n'
            f'通知箱體：{escape(box["label"])} · {box["bottom"]:,.2f}～{box["top"]:,.2f}\n'
            f'來源圖：{box["timeframe"]}｜實際判斷：有效即時價\n'
            f'即時價：{price:,.2f}｜{label}：{boundary:,.2f}\n'
            f'距離：{distance:,.2f} 點（門檻 ≤ {settings["distance_points"]:g} 點）\n'
            f'同箱同側提醒間隔：{settings["cooldown_minutes"]:g} 分鐘\n'
            f'行情時間：{quote_at:%Y-%m-%d %H:%M:%S}\n'
            f'確認時間：{now:%Y-%m-%d %H:%M:%S}（Asia/Taipei）\n'
            '僅為觀察通知，未下單。')
        candidates.append(Candidate(RULE, f'custom:{box["id"]}:v{box["revision"]}:{side}', False, message))
    return candidates


class CustomBoxNearAlerts:
    rule = RULE
    evaluate = staticmethod(evaluate)

    def __init__(self, *, started_at):
        self.not_before = pd.Timestamp(started_at)

    def suspend(self, now):
        self.not_before = max(self.not_before, pd.Timestamp(now))

    def step(self, conn, config, alerts, calendar, now, *, quote, stream_ready, notifier):
        from monitor import claim_rule, enqueue_claimed_rule
        import db

        now = pd.Timestamp(now)
        rule = self.rule
        if (not config.enable_telegram or not alerts.telegram_enabled or not alerts.enabled(rule)
                or not stream_ready or config.mode == 'mock' or calendar is None
                or calendar.error or not calendar.covered(now)
                or not any(left <= now < right for left, right in calendar.sessions)):
            self.suspend(now)
            return 0
        # stream_ready is checked by monitor against the existing fetcher owner,
        # generation, mode, market/receipt times and heartbeat. Never query broker.
        if quote is None:
            return 0
        price, quote_at = float(quote['price']), pd.Timestamp(quote['quote_at'])
        if not math.isfinite(price) or price <= 0 or not self.not_before < quote_at <= now:
            return 0
        settings = alerts.rule(rule)
        jobs = []
        for box in custom_boxes.load(conn, config.mode, config.code, enabled_only=True):
            if quote_at <= pd.Timestamp(box['activated_at']):
                continue
            for candidate in self.evaluate(box, price, quote_at, now, settings):
                # Do not take a write lock for every tick during the cooldown.
                last = db.last_alert_at(conn, config.code, candidate.key, rule)
                if last is not None and now - last < pd.Timedelta(minutes=settings['cooldown_minutes']):
                    continue
                with conn:
                    conn.execute('BEGIN IMMEDIATE')
                    saved = conn.execute('SELECT revision,enabled FROM custom_notification_boxes WHERE id=?',
                                         (box['id'],)).fetchone()
                    if not saved or not saved['enabled'] or saved['revision'] != box['revision']:
                        continue
                    if (rule == 'core_entry_watch'
                            and custom_boxes.core_tracking(conn, box['id']) != box['core_tracking']):
                        continue
                    alert_id = claim_rule(conn, config, alerts, candidate, now, commit=False)
                    if alert_id is not None:
                        jobs.append((alert_id, candidate))
        return sum(enqueue_claimed_rule(conn, config, candidate, alert_id, notifier=notifier)
                   for alert_id, candidate in jobs)
