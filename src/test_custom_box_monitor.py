"""Real fetcher storage -> monitor -> fake Telegram, with no broker session."""
import pandas as pd
import pytest

from custom_box_alerts import CustomBoxAlerts
from test_custom_box_alerts import box, tape
from test_monitor_recovery import runtime
from test_monitor_notify import eventually


@pytest.mark.parametrize('healthy',[True,False])
def test_canonical_sync_wires_local_box_notifications_without_full_history(runtime,healthy):
    r=runtime
    r.now[0]=pd.Timestamp('2026-10-30 09:15:02');r.mono[0]+=1
    r.item.since=pd.Timestamp('2026-10-30 08:45')
    r.config.enable_telegram=True
    r.item.custom_box_alerts=CustomBoxAlerts(started_at='2026-10-30 08:40')
    calls=[]
    r.item.notifier.send=lambda message:calls.append(message) or True
    minutes=tape()
    minutes.minute_start-=pd.Timestamp('2026-12-04')-pd.Timestamp('2026-10-30')
    # An older gap degrades overall historical readiness; the two required 5m
    # candles are complete and should still produce the observation alert.
    minutes=minutes[minutes.minute_start!=pd.Timestamp('2026-10-30 08:46')]
    rows=[dict(row,volume=1,amount=0,complete=True) for row in minutes.to_dict('records')]
    r.put(rows)
    r.live(**({} if healthy else {'state':'disconnected'}))
    b=box();b.update(mode='simulation',activated_at='2026-10-30 08:40',updated_at='2026-10-30 08:40')
    r.conn.execute('INSERT INTO custom_notification_boxes VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',tuple(b.values()))
    r.conn.commit()
    r.item.step()
    assert not r.item.signals_ready
    if healthy:
        eventually(lambda:len(calls)==1)
        assert '箱頂外急返空單機會' in calls[0] and '311.00' in calls[0]
        assert r.conn.execute("SELECT COUNT(*) FROM telegram_alerts WHERE kind='custom_box_reversal'").fetchone()[0]==1
    else:
        assert calls==[]
        assert r.conn.execute("SELECT COUNT(*) FROM telegram_alerts WHERE kind='custom_box_reversal'").fetchone()[0]==0
