"""Early-session 50% retracement alerts: rule, gating and monitor wiring."""
import json

import pandas as pd
import pytest

import alert_rules as ar
from early_reversal_alerts import EarlyReversalAlerts, RULE, signals, validate
from test_monitor_notify import eventually
from test_monitor_recovery import runtime

OPEN = pd.Timestamp('2026-10-30 08:45')


def tape(sign=1):
    """20,000 flat, 200-point flush at minutes 5-6, then a close past 50%."""
    path = [(20000, 20000)] * 5 + [(20000, 19900), (19900, 19800), (19800, 19850), (19850, 19910)]
    result = []
    for minute, (open_, close) in enumerate(path):
        open_, close = (20000 + sign * (value - 20000) for value in (open_, close))
        result.append((minute, open_, max(open_, close), min(open_, close), close))
    return result


@pytest.mark.parametrize('sign', [1, -1])
def test_flush_and_spike_are_mirrored(sign):
    bars = tape(sign)
    assert signals(bars[:-1]) == []          # 50% not reached yet
    found, = signals(bars)
    assert (found['minute'], found['side']) == (8, sign)
    assert found['extreme'] == 20000 - sign * 200
    assert found['stop'] == found['extreme'] - sign
    assert found['target'] == 20000 and found['level'] == 20000 - sign * 100


def test_threshold_and_window():
    assert signals(tape(), move_percent=1.01) == []
    assert signals(tape(), window_minutes=1) == []


def test_move_expires_without_new_extreme():
    bars = tape()[:-1]
    flat = [(minute, 19850, 19850, 19850, 19850) for minute in range(8, 40)]
    assert signals(bars + flat + [(40, 19850, 19950, 19850, 19950)]) == []


def test_no_entry_from_ten_oclock():
    shift = lambda by: [(m, 20000, 20000, 20000, 20000) for m in range(by)] + [(m + by, *x) for m, *x in tape()]
    assert [s['minute'] for s in signals(shift(65))] == [73]   # entry 09:59
    assert signals(shift(66)) == []


def test_hypothetical_position_blocks_repeat_until_exit():
    held = tape() + [(9, 19910, 19910, 19910, 19910), (10, 19910, 19910, 19805, 19805),
                     (11, 19805, 19950, 19805, 19950)]
    assert len(signals(held)) == 1


@pytest.mark.parametrize('change', [{'enabled': 1}, {'move_percent': 0}, {'move_percent': True},
                                    {'move_percent': float('nan')}, {'window_minutes': 0}, {'window_minutes': 2.5}])
def test_invalid_settings(change):
    settings = dict(ar.DEFAULTS[RULE])
    validate(settings)
    with pytest.raises(ValueError):
        validate({**settings, **change})


def prepare(r, bars=None, *, started='2026-10-30 08:40', now='2026-10-30 08:54:03', enabled=True, live=True):
    r.now[0] = pd.Timestamp(now)
    r.mono[0] += 1
    r.item.since = OPEN
    r.config.enable_telegram = True
    r.config.alerts_config.write_text(json.dumps({RULE: {'enabled': enabled}}))
    r.item.early_reversal = EarlyReversalAlerts(started_at=started)
    calls = []
    r.item.notifier.send = lambda message: calls.append(message) or True
    r.put([dict(minute_start=OPEN + pd.Timedelta(minutes=m), open=o, high=h, low=l, close=c,
                volume=1, amount=0, complete=True) for m, o, h, l, c in (bars or tape())])
    r.live(**({} if live else {'state': 'disconnected'}))
    return calls


def claims(r):
    return r.conn.execute('SELECT COUNT(*) FROM telegram_alerts WHERE kind=?', (RULE,)).fetchone()[0]


def test_monitor_sends_once_across_cycles_and_restart(runtime):
    r = runtime
    calls = prepare(r)
    r.item.step()
    eventually(lambda: any('早盤急跌後反彈過 50%' in call for call in calls))
    text = next(call for call in calls if '早盤急跌' in call)
    assert '參考停損：19,799' in text and '參考停利：20,000' in text and '未下單' in text
    r.mono[0] += 1
    r.item.step()
    r.item.early_reversal = EarlyReversalAlerts(started_at='2026-10-30 08:40')
    r.mono[0] += 1
    r.item.step()
    assert claims(r) == 1


@pytest.mark.parametrize('case', [
    dict(enabled=False), dict(live=False),
    dict(started='2026-10-30 08:54:01'),            # closed before this process started
    dict(now='2026-10-30 08:58:03'),                # too old to act on
    dict(bars=[b for b in tape() if b[0] != 6]),    # gap may hide the extreme
])
def test_monitor_stays_silent(runtime, case):
    prepare(runtime, **case)
    runtime.item.step()
    assert claims(runtime) == 0


def test_other_product_is_ignored(runtime):
    prepare(runtime)
    runtime.config.signal_code = 'OTHER'
    runtime.item.step()
    assert claims(runtime) == 0
