"""Hourly-trend / five-minute SMA pullback observations; no I/O."""
from __future__ import annotations

import math

import pandas as pd

from alert_rules import Candidate
from supertrend import confirmed_supertrend
import indicator_coverage as coverage

RULE = 'supertrend_bollinger_pullback'
MINUTE = pd.Timedelta(minutes=1)


def closed_starts(calendar, now, minutes, count):
    """Expected complete buckets, crossing only verified session breaks."""
    width = pd.Timedelta(minutes=minutes)
    result = []
    for start, end in reversed(calendar.sessions):
        available = min(end, now)
        number = max(0, (available - start) // width)
        for i in range(number - 1, -1, -1):
            result.append(start + i * width)
            if len(result) == count:
                return list(reversed(result))
    return []


class PullbackAlerts:
    def __init__(self):
        self._bars = self._calendar = self._bucket = None
        self._middle = self._middle_at = None
        self._hour_key = self._hours = None

    def candidates(self, bars, hourly, quote, health, calendar, now, config, *,
                   code, mode, source_db, stale_seconds):
        now = pd.Timestamp(now)
        if (not config.telegram_enabled or not config.enabled(RULE) or mode == 'mock'
                or bars.empty or hourly.empty or not calendar.covered(now)):
            return []
        active = next(((a, b) for a, b in calendar.sessions if a <= now < b), None)
        if active is None or quote is None or not health:
            return []
        try:
            price = float(quote['price'])
            if (not math.isfinite(price) or price <= 0
                    or quote['code'] != code or quote['mode'] != mode
                    or health['mode'] != mode or health['db_path'] != source_db
                    or code not in health['codes'] or health['state'] != 'running'
                    or not health['instance'] or health['generation'] is None
                    or health.get('error') or health.get('audit_error')
                    or health.get('recovery', {}).get('pending', False)
                    or quote['instance'] != health['instance']
                    or quote['generation'] != health['generation']):
                return []
            times = [pd.Timestamp(quote['quote_at']), pd.Timestamp(quote['received_at']),
                     pd.Timestamp(health['heartbeat_at'])]
            if (any(pd.isna(t) or not 0 <= (now - t).total_seconds() <= stale_seconds for t in times)
                    or times[0] < active[0]):
                return []
        except (KeyError, TypeError, ValueError, OverflowError):
            return []

        # Reuse the SMA during quote-only cycles. Replacing the canonical frame
        # invalidates corrections; a bucket boundary invalidates forming bars.
        bucket = (active[0], (now - active[0]) // pd.Timedelta(minutes=5))
        if bars is not self._bars or calendar is not self._calendar or bucket != self._bucket:
            self._bars, self._calendar, self._bucket = bars, calendar, bucket
            self._middle = self._middle_at = None
            starts = closed_starts(calendar, now, 5, 20)
            if starts:
                expected = pd.DatetimeIndex([s + i * MINUTE for s in starts for i in range(5)])
                values = bars.loc[bars['minute_start'].isin(expected)].sort_values('minute_start')
                if (values.minute_start.is_unique
                        and set(expected) - set(values.minute_start) <= calendar.empty_minutes
                        and all(math.isfinite(float(v)) and float(v) > 0
                                for v in values[['open', 'high', 'low', 'close']].to_numpy().ravel())):
                    closes = [values.loc[(values.minute_start >= s)
                              & (values.minute_start < s + 5 * MINUTE), 'close'] for s in starts]
                    # Confirmed no-trade minutes have no OHLC. Use each bucket's
                    # last actual trade; an entirely empty bucket has no close.
                    if all(not close.empty for close in closes):
                        self._middle = float(pd.Series([close.iloc[-1] for close in closes]).mean())
                        self._middle_at = starts[-1] + 5 * MINUTE
        if self._middle is None:
            return []

        closed = hourly.loc[hourly.timestamp + pd.Timedelta(hours=1) <= now]
        if closed.empty:
            return []
        closed = coverage.annotate(closed, 60, calendar, minute_bars=bars)
        key = pd.util.hash_pandas_object(
            closed[coverage.fields(closed, ['timestamp', 'session_id', 'high', 'low', 'close', 'minutes'])],
            index=True).to_numpy().tobytes()
        if key != self._hour_key:
            self._hours = confirmed_supertrend(closed, now)
            self._hour_key = key
        reading = self._hours.iloc[-1]
        expected_hour = closed_starts(calendar, now, 60, 1)
        if (not expected_hour or reading.available_at != expected_hour[-1] + pd.Timedelta(hours=1)
                or pd.isna(reading.supertrend) or not math.isfinite(float(reading.supertrend))
                or reading.supertrend <= 0 or pd.isna(reading.supertrend_direction)
                or reading.supertrend_direction not in (-1, 1)):
            return []
        direction = int(reading.supertrend_direction)
        if (price - self._middle) * direction >= 0:
            return []  # strictly below in uptrend, strictly above in downtrend
        trend, side, relation = ('多頭', '偏多', '低於') if direction == 1 else ('空頭', '偏空', '高於')
        return [Candidate(
            rule=RULE, key=f'pullback:v1:{mode}:1h:5m', once=False,
            message=(f'{code}｜順勢回檔・可能進場點提醒（{side}觀察）\n'
                     f'1h SuperTrend：{trend}（ATR 10／倍數 3，已收定）\n'
                     f'即時價格：{price:,.2f}，{relation} 5m 布林中線\n'
                     f'5m 布林中線：{self._middle:,.2f}（20 根完整收定 K 的 SMA）\n'
                     f'1h 指標收定：{reading.available_at:%Y-%m-%d %H:%M}\n'
                     f'5m 指標收定：{self._middle_at:%Y-%m-%d %H:%M}\n'
                     f'行情時間：{times[0]:%Y-%m-%d %H:%M:%S}\n'
                     f'提醒時間：{now:%Y-%m-%d %H:%M:%S}（Asia/Taipei）\n'
                     f'符合條件時每 {config.cooldown_minutes(RULE):g} 分鐘最多提醒一次；僅供進場觀察。'))]
