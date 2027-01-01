"""Real fetcher storage -> monitor -> fake Telegram, with no broker session."""
import json
import pandas as pd
import pytest

from custom_box_alerts import CustomBoxAlerts
from test_custom_box_alerts import box, tape
from test_monitor_recovery import runtime
from test_monitor_notify import eventually


@pytest.mark.parametrize('source', ['valid', 'disconnected', 'generation', 'stale'])
@pytest.mark.parametrize('core', [False,True])
def test_live_box_near_uses_canonical_quote_and_source_gates(runtime, source, core):
    r = runtime
    r.now[0] = pd.Timestamp('2026-10-30 09:15:02')
    r.mono[0] += 1
    r.config.enable_telegram = True
    r.config.alerts_config.write_text(json.dumps({'custom_box_near': {
        'enabled': True, 'distance_points': 30, 'cooldown_minutes': 15}}))
    calls = []
    r.item.notifier.send = lambda message: calls.append(message) or True
    r.put()  # Deliberately leave a historical gap; proximity uses live price.
    r.live(**({'state': 'disconnected'} if source == 'disconnected' else {}))
    if source in {'generation', 'stale'}:
        r.store.quotes([dict(code='TMFR1', mode='simulation', price=20000, volume=1,
            quote_at=str(r.now[0] - pd.Timedelta(minutes=1) if source == 'stale' else r.now[0]),
            received_at=str(r.now[0]), instance='offline', generation=2 if source == 'generation' else 1)])
    b = box()
    b.update(mode='simulation', top=20020, bottom=19000,
             activated_at='2026-10-30 08:40', updated_at='2026-10-30 08:40')
    r.conn.execute('INSERT INTO custom_notification_boxes VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)', tuple(b.values()))
    if core:
        r.conn.execute('INSERT INTO custom_box_core_tracking VALUES (?,?,?)', (b['id'],'short',30))
    r.conn.commit()
    r.item.step()
    assert not r.item.signals_ready
    if source == 'valid':
        eventually(lambda: len(calls) == (2 if core else 1))
        assert '價格接近通知箱體箱頂' in calls[0] and '20.00 點' in calls[0]
        r.mono[0] += 1
        r.item.step()
        assert len(calls) == (2 if core else 1)
        if core: assert '空方底單追蹤｜接近追蹤高點' in calls[1]
    else:
        assert calls == []
    assert r.conn.execute("SELECT COUNT(*) FROM telegram_alerts WHERE kind='custom_box_near'").fetchone()[0] == int(source == 'valid')
    assert r.conn.execute("SELECT COUNT(*) FROM telegram_alerts WHERE kind='core_entry_watch'").fetchone()[0] == int(source == 'valid' and core)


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
