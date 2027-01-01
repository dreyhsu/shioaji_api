"""Broker order acceptance must not extend fill or market-data sessions."""
import pytest

from external_reconciliation import order_trading_day, trading_day
from market_health import SessionCalendar


def calendar():
    return SessionCalendar(dict(source='offline verified calendar fixture',
        coverage_start='2026-12-11', coverage_end='2026-12-15', sessions=[
            dict(start='2026-12-11 08:45', end='2026-12-11 13:45'),
            dict(start='2026-12-11 15:00', end='2026-12-12 05:00'),
            dict(start='2026-12-14 08:45', end='2026-12-14 13:45')]))


@pytest.mark.parametrize('stamp,expected', [
    ('2026-12-11 08:29:59', None),
    ('2026-12-11 08:30:00', '2026-12-11'),
    ('2026-12-11 08:42:59', '2026-12-11'),
    ('2026-12-11T00:42:59+00:00', '2026-12-11'),
    ('2026-12-11 08:45:00', '2026-12-11'),
    ('2026-12-11 13:45:00', None),
    ('2026-12-11 14:49:59', None),
    ('2026-12-11 14:50:00', '2026-12-14'),
    ('2026-12-11 14:59:59', '2026-12-14'),
    ('2026-12-11 15:00:00', '2026-12-14'),
    ('2026-12-12 03:00:00', '2026-12-14'),
    ('2026-12-12 08:42:59', None),
    ('2026-12-13 14:55:00', None),
    ('2026-12-14 08:30:00', '2026-12-14'),
    ('2026-12-15 08:42:59', None),
    (None, None),
])
def test_order_dates_use_only_verified_sessions_and_acceptance_windows(stamp, expected):
    assert order_trading_day(stamp, calendar()) == expected


@pytest.mark.parametrize('stamp', ['2026-12-11 08:42:59', '2026-12-11 14:55:00'])
def test_preopening_is_never_a_fill_time(stamp):
    assert trading_day(stamp, calendar()) is None
    assert order_trading_day(stamp, SessionCalendar()) is None


def test_preopening_requires_covered_timestamp_and_known_night_business_date():
    cal = calendar()
    cal.start = cal.sessions[0][0]
    assert order_trading_day('2026-12-11 08:42:59', cal) is None
    cal.sessions = cal.sessions[:2]
    assert order_trading_day('2026-12-11 14:55:00', cal) is None


def test_clipped_session_does_not_create_a_preopening_window():
    cal = SessionCalendar(dict(source='offline verified partial session fixture',
        coverage_start='2026-12-11', coverage_end='2026-12-12', sessions=[
            dict(start='2026-12-11 00:00', end='2026-12-11 05:00')]))
    assert order_trading_day('2026-12-10 23:55', cal) is None
