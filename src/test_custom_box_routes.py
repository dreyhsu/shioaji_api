from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pandas as pd
import pytest

from custom_box_routes import create_router
import db


@pytest.fixture
def rig(tmp_path):
    path=tmp_path/'market.db'
    with db.session(path): pass
    ctx=dict(db_path=path,mode='production',code='TMFR1',now=lambda:pd.Timestamp('2026-12-04 08:40'))
    app=FastAPI();app.include_router(create_router(lambda:ctx))
    return TestClient(app),ctx


def body(**updates):
    data=dict(id=str(uuid4()),code='TMFR1',label='950 點箱',top=42150,bottom=41200,
              start_time=1796287500,end_time=1796373900,timeframe='15m',enabled=True,revision=0)
    data.update(updates);return data


def test_crud_shared_frames_idempotency_and_conflict(rig):
    client,ctx=rig;b=body();url='/api/custom-boxes/'+b['id']
    first=client.put(url,json=b);assert first.status_code==200
    assert first.json()['revision']==1
    assert client.put(url,json=b).json()==first.json()
    assert client.get('/api/custom-boxes?code=TMFR1').json()==[first.json()]
    assert client.get('/api/custom-boxes?code=TMFL6').json()==[]
    ctx['mode']='simulation';assert client.get('/api/custom-boxes').json()==[]
    assert client.put(url,json=b).status_code==409
    ctx['mode']='production'
    assert client.put(url,json={**b,'top':42200}).status_code==409
    changed=client.put(url,json={**b,'revision':1,'top':42200,'enabled':False}).json()
    assert changed['revision']==2 and changed['enabled']==0
    assert client.delete(url+'?revision=1').status_code==409
    assert client.delete(url+'?revision=2').status_code==200
    assert client.get('/api/custom-boxes').json()==[]


@pytest.mark.parametrize('frame',['1m','5m','15m','1h'])
def test_each_chart_timeframe_can_save(rig,frame):
    client,_=rig;b=body(timeframe=frame)
    assert client.put('/api/custom-boxes/'+b['id'],json=b).json()['timeframe']==frame


@pytest.mark.parametrize('change',[dict(top=41200),dict(bottom=-1),dict(timeframe='30m'),
    dict(end_time=0),dict(enabled='true'),dict(revision=-1)])
def test_invalid_box_rejected(rig,change):
    client,_=rig;b=body(**change)
    assert client.put('/api/custom-boxes/'+b['id'],json=b).status_code==422


def test_only_current_save_changes_activation_and_no_position_mutation(rig):
    client,ctx=rig;b=body();url='/api/custom-boxes/'+b['id']
    first=client.put(url,json=b).json()
    ctx['now']=lambda:pd.Timestamp('2026-12-04 09:12')
    assert client.put(url,json=b).json()['activated_at']==first['activated_at']
    newer=client.put(url,json={**b,'revision':1,'bottom':41100}).json()
    assert newer['activated_at']=='2026-12-04 09:12:00'
    with db.read_session(ctx['db_path']) as conn:
        assert conn.execute('SELECT COUNT(*) FROM managed_orders').fetchone()[0]==0


def test_core_tracking_versions_retry_legacy_client_and_delete(rig):
    client,ctx=rig;b=body();url='/api/custom-boxes/'+b['id']
    first=client.put(url,json=b).json()
    assert first['core_tracking']==dict(direction='off',distance_points=30)
    updated={**b,'revision':1,'core_tracking':dict(direction='short',distance_points=45)}
    ctx['now']=lambda:pd.Timestamp('2026-12-04 09:12')
    saved=client.put(url,json=updated).json()
    assert saved['revision']==2 and saved['core_tracking']==updated['core_tracking']
    assert client.put(url,json=updated).json()==saved
    assert client.get('/api/custom-boxes').json()==[saved]
    assert client.put(url,json={**updated,'core_tracking':dict(direction='long',distance_points=0)}).status_code==409
    legacy=client.put(url,json={**b,'revision':2,'label':'legacy edit'}).json()
    assert legacy['core_tracking']==updated['core_tracking'] and legacy['revision']==3
    changed=client.put(url,json={**b,'revision':3,'core_tracking':dict(direction='long',distance_points=0)}).json()
    assert changed['revision']==4 and changed['core_tracking']['direction']=='long'
    with db.read_session(ctx['db_path']) as conn:
        assert conn.execute('SELECT COUNT(*) FROM managed_orders').fetchone()[0]==0
    assert client.delete(url+'?revision=4').status_code==200
    with db.read_session(ctx['db_path']) as conn:
        assert conn.execute('SELECT COUNT(*) FROM custom_box_core_tracking').fetchone()[0]==0


@pytest.mark.parametrize('tracking',[None,dict(direction='both'),dict(direction='short',distance_points=-1),
    dict(direction='short',distance_points=True),dict(direction='long',distance_points='30'),
    dict(direction='off',distance_points='NaN'),dict(direction='off',extra=True)])
def test_invalid_core_tracking_is_rejected(rig, tracking):
    client,_=rig;b=body(core_tracking=tracking)
    import json
    assert client.put('/api/custom-boxes/'+b['id'],content=json.dumps(b),
                      headers={'Content-Type':'application/json'}).status_code==422


@pytest.mark.parametrize('distance',[float('inf'),float('-inf'),float('nan')])
def test_core_tracking_rejects_nonfinite_numbers(distance):
    from custom_box_routes import CoreTrackingIn
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        CoreTrackingIn(direction='short',distance_points=distance)
