"""Manual box-based core-entry reminders using the monitor's existing live feed."""
from html import escape
import math

from alert_rules import Candidate
from custom_box_near_alerts import CustomBoxNearAlerts

RULE = 'core_entry_watch'
DEFAULTS = dict(enabled=True, cooldown_minutes=15.)


def validate(settings):
    if not isinstance(settings, dict) or not isinstance(settings.get('enabled'), bool):
        raise ValueError(f'{RULE}.enabled must be boolean')
    cooldown = settings.get('cooldown_minutes')
    if (isinstance(cooldown, bool) or not isinstance(cooldown, (int, float))
            or not math.isfinite(cooldown) or cooldown < 15):
        raise ValueError(f'{RULE}.cooldown_minutes must be finite and at least 15')


def evaluate(box, price, quote_at, now, settings):
    tracking = box['core_tracking']
    direction = tracking['direction']
    if direction == 'off':
        return []
    side, label, point = ('top', '空方', '高點') if direction == 'short' else ('bottom', '多方', '低點')
    target, threshold = box[side], tracking['distance_points']
    distance = abs(price - target)
    if distance > threshold:
        return []
    message = (f'{escape(box["code"])}｜{label}底單追蹤｜接近追蹤{point}\n'
        f'通知箱體：{escape(box["label"])}｜來源圖：{box["timeframe"]}\n'
        f'追蹤{point}：{target:,.2f}｜即時價：{price:,.2f}\n'
        f'距離：{distance:,.2f} 點（門檻 ≤ {threshold:g} 點，上下皆提醒）\n'
        f'同箱同版本提醒間隔：{settings["cooldown_minutes"]:g} 分鐘\n'
        f'行情時間：{quote_at:%Y-%m-%d %H:%M:%S}\n'
        f'確認時間：{now:%Y-%m-%d %H:%M:%S}（Asia/Taipei）\n'
        '檢查底單計畫。僅為觀察通知，未下單。')
    return [Candidate(RULE, f'custom:{box["id"]}:v{box["revision"]}:{direction}', False, message)]


class CoreEntryWatchAlerts(CustomBoxNearAlerts):
    rule = RULE
    evaluate = staticmethod(evaluate)
