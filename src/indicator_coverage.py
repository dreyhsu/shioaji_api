"""Prove indicator interval coverage without filling no-trade price candles."""
from __future__ import annotations

import pandas as pd


def fields(frame, names):
    """Include coverage evidence in indicator cache keys when supplied."""
    return list(names) + (['coverage_minutes'] if 'coverage_minutes' in frame else [])


def annotate(bars, minutes, calendar, *, minute_bars=None, conn=None, code=None):
    """Keep actual counts/OHLCV; add the proven minute coverage separately.

    The caller must scope the calendar to the instrument. DB-backed fast paths
    read only affected intervals, never the entire minute history. An interval
    still needs an actual trade: this function never creates a price or bar.
    """
    result = bars.copy()
    result['coverage_minutes'] = result['minutes']
    if minute_bars is not None:
        duplicates = minute_bars.loc[minute_bars.minute_start.duplicated(keep=False), 'minute_start']
        for stamp in duplicates.unique():
            affected = (result.timestamp <= stamp) & (result.timestamp + pd.Timedelta(minutes=minutes) > stamp)
            result.loc[affected, 'coverage_minutes'] = 0
    if result.empty or calendar is None or calendar.error or not calendar.empty_minutes:
        return result
    width = pd.Timedelta(minutes=minutes)
    for index, bar in result.loc[result['minutes'].between(1, minutes - 1)
                                 & result['coverage_minutes'].gt(0)].iterrows():
        start, end = pd.Timestamp(bar.timestamp), pd.Timestamp(bar.timestamp) + width
        if not any(a <= start < end <= b for a, b in calendar.sessions):
            continue
        expected = set(pd.date_range(start, periods=minutes, freq='min'))
        known_empty = expected & calendar.empty_minutes
        if len(known_empty) + int(bar['minutes']) < minutes:
            continue
        if minute_bars is not None:
            actual = pd.DatetimeIndex(minute_bars.loc[
                (minute_bars.minute_start >= start) & (minute_bars.minute_start < end), 'minute_start'])
        elif conn is not None and code is not None:
            actual = pd.DatetimeIndex([row[0] for row in conn.execute(
                'SELECT minute_start FROM minute_bars WHERE code=? AND minute_start>=? AND minute_start<?',
                (code, str(start), str(end)))])
        else:
            continue
        # Count equality also rejects incomplete display slices and duplicates.
        if (actual.is_unique and len(actual) == int(bar['minutes'])
                and set(actual) <= expected and expected - set(actual) <= known_empty):
            result.at[index, 'coverage_minutes'] = minutes
    return result
