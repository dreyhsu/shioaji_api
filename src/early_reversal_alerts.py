"""Day-session early flush / spike 50% retracement observation alerts.

Every closed minute replays the session from its open through the same rules as
the research backtest, including its hypothetical position, so a restart or a
bar correction needs no saved state. Local unified data only; no order is placed.
"""
import math

import pandas as pd

import db
from alert_rules import Candidate

RULE = 'early_reversal'
MINUTE = pd.Timedelta(minutes=1)
SESSION_OPEN = (8, 45)
WATCH_MINUTES = 75     # 08:45-10:00; the entry minute must also start before 10:00
EXPIRE_MINUTES = 30    # bars without a new extreme before a move is dropped
HOLD_MINUTES = 60      # hypothetical position timeout
STOP_POINTS = 1        # beyond the extreme


def validate(settings):
    if not isinstance(settings, dict) or not isinstance(settings.get('enabled'), bool):
        raise ValueError(f'{RULE}.enabled must be boolean')
    value = settings.get('move_percent')
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(value) or value <= 0):
        raise ValueError(f'{RULE}.move_percent must be finite and positive')
    window = settings.get('window_minutes')
    if isinstance(window, bool) or not isinstance(window, int) or not 1 <= window <= 30:
        raise ValueError(f'{RULE}.window_minutes must be an integer from 1 to 30')


def _exit_index(bars, first, side, stop, target):
    """Last bar occupied by the hypothetical trade; None if it cannot be entered."""
    entry = bars[first][1]
    if (entry - stop) * side <= 0 or (target - entry) * side <= 0:
        return None
    last = first
    for index in range(first, len(bars)):
        minute, _, high, low, _ = bars[index]
        if minute >= bars[first][0] + HOLD_MINUTES:
            break
        last = index
        adverse, favourable = (low, high) if side > 0 else (high, low)
        if (adverse - stop) * side <= 0 or (favourable - target) * side >= 0:
            break
    return last


def signals(bars, *, move_percent=0.8, window_minutes=3):
    """Signals from ``(minute since open, open, high, low, close)`` closed bars.

    ``side`` is the reversal direction: 1 = long after a drop, -1 = short after a
    rise. A signal needs only bars up to its own close.
    """
    if not bars:
        return []
    threshold = move_percent / 100 * bars[0][1]
    moves, free, found = {1: None, -1: None}, 0, []
    for i, (minute, open_, high, low, close) in enumerate(bars):
        if minute >= WATCH_MINUTES:
            break
        for direction in (1, -1):   # direction of the fast move
            reach = high if direction > 0 else low
            far, near = (2, 3) if direction > 0 else (3, 2)
            move = moves[direction]
            if move is None:
                if i < free:
                    continue
                first = max(0, i - window_minutes + 1, free)
                window = bars[first:i + 1]
                pick = min if direction > 0 else max
                origin = pick(bar[near] for bar in window)
                extreme = (max if direction > 0 else min)(bar[far] for bar in window)
                if (reach - origin) * direction < threshold or reach != extreme:
                    continue
                start = first + [bar[near] for bar in window].index(origin)
                # One bar holding both ends must close in the move's direction.
                if start == i and (close - open_) * direction <= 0:
                    continue
                moves[direction] = (origin, reach, i, bars[start][0])
                continue
            origin, extreme, at, start = move
            if (reach - extreme) * direction > 0:
                extreme, at = reach, i
            level = extreme - .5 * (extreme - origin)
            if (close - level) * direction > 0:
                moves[direction] = None if i - at > EXPIRE_MINUTES else (origin, extreme, at, start)
                continue
            moves[direction] = None
            side = -direction
            next_minute = bars[i + 1][0] if i + 1 < len(bars) else minute + 1
            if i < free or next_minute >= WATCH_MINUTES:
                continue
            stop = extreme - side * STOP_POINTS
            if i + 1 < len(bars):
                last = _exit_index(bars, i + 1, side, stop, origin)
                if last is None:
                    continue
                free = last + 1
            elif (origin - close) * side <= 0:
                continue   # already beyond the target
            found.append(dict(minute=minute, side=side, origin=origin, extreme=extreme, level=level,
                              close=close, stop=stop, target=origin, start=start, extreme_minute=bars[at][0]))
    return found


def message(code, session, signal, settings):
    long = signal['side'] > 0
    title, move, cross = (('急跌後反彈過 50%・偏多觀察', '急跌', '站上') if long else
                          ('急漲後回落過 50%・偏空觀察', '急漲', '跌破'))
    size = abs(signal['extreme'] - signal['origin'])
    clock = lambda minute: f'{session + minute * MINUTE:%H:%M}'
    return (f'{code}｜早盤{title}\n'
            f'{move}：{signal["origin"]:,.0f}（{clock(signal["start"])}）→ '
            f'{signal["extreme"]:,.0f}（{clock(signal["extreme_minute"])}），{size:,.0f} 點\n'
            f'50% 價位：{signal["level"]:,.1f}\n'
            f'1m 收盤：{signal["close"]:,.0f}，已{cross} 50%\n'
            f'參考停損：{signal["stop"]:,.0f}（極值外 {STOP_POINTS} 點，距離 {abs(signal["close"] - signal["stop"]):,.0f} 點）\n'
            f'參考停利：{signal["target"]:,.0f}（急動起點，距離 {abs(signal["target"] - signal["close"]):,.0f} 點）\n'
            f'確認時間：{session + (signal["minute"] + 1) * MINUTE:%Y-%m-%d %H:%M}（Asia/Taipei）\n'
            f'門檻：{settings["window_minutes"]} 分鐘內 ≥ {settings["move_percent"]:g}%；回測最多持有 {HOLD_MINUTES} 分鐘\n'
            '僅為觀察通知，未下單。')


class EarlyReversalAlerts:
    def __init__(self, *, started_at):
        self.not_before = pd.Timestamp(started_at)
        self._last = None

    def suspend(self, now):
        """Signals that closed while paused or disconnected are never sent later."""
        self.not_before = max(self.not_before, pd.Timestamp(now))

    def step(self, conn, config, alerts, calendar, now, *, stream_ready, notifier,
             lag_seconds=180, close_delay_seconds=2):
        from monitor import claim_rule, enqueue_claimed_rule

        now = pd.Timestamp(now)
        if config.code != config.signal_code or config.mode == 'mock':
            return 0
        if (not config.enable_telegram or not alerts.telegram_enabled or not alerts.enabled(RULE)
                or not stream_ready or calendar is None or calendar.error or not calendar.covered(now)):
            self.suspend(now)
            return 0
        end = now.floor('min')
        session = next((left for left, right in calendar.sessions
                        if (left.hour, left.minute) == SESSION_OPEN and left < end <= right), None)
        if (session is None or end > session + WATCH_MINUTES * MINUTE
                or (now - end).total_seconds() < close_delay_seconds):
            return 0
        settings = dict(alerts.rule(RULE))
        token = (end, db.chart_versions(conn, config.code)[0], tuple(sorted(settings.items())))
        if token == self._last:
            return 0
        rows = conn.execute('SELECT minute_start,open,high,low,close FROM minute_bars '
                            'WHERE code=? AND minute_start>=? AND minute_start<? ORDER BY minute_start',
                            (config.code, str(session), str(end))).fetchall()
        bars, expected = [], 0
        empty = calendar.empty_minutes | calendar.empty_minutes_by_code.get(config.code, set())
        for row in rows:
            minute = int((pd.Timestamp(row[0]) - session) / MINUTE)
            while expected < minute and session + expected * MINUTE in empty:
                expected += 1
            values = tuple(float(value) for value in row[1:])
            if minute != expected or not all(math.isfinite(value) and value > 0 for value in values):
                break   # a gap could hide the extreme; evaluate only the complete prefix
            bars.append((minute, *values))
            expected += 1
        fired = 0
        for signal in signals(bars, move_percent=settings['move_percent'],
                              window_minutes=settings['window_minutes']):
            closed = session + (signal['minute'] + 1) * MINUTE
            if closed <= self.not_before or (now - closed).total_seconds() > lag_seconds:
                continue
            side = 'long' if signal['side'] > 0 else 'short'
            candidate = Candidate(RULE, f'early:{config.mode}:{closed:%Y-%m-%dT%H:%M}:{side}', True,
                                  message(config.code, session, signal, settings))
            alert_id = claim_rule(conn, config, alerts, candidate, closed)
            if alert_id is not None:
                fired += enqueue_claimed_rule(conn, config, candidate, alert_id, notifier=notifier)
        self._last = token
        return fired
