"""Local CRUD for notification drawings; never calls the trading service."""
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, StrictBool, field_validator, model_validator

import custom_boxes
import db


class CoreTrackingIn(BaseModel):
    model_config = {'extra': 'forbid'}
    direction: Literal['off', 'short', 'long']
    distance_points: float = Field(default=30., ge=0, allow_inf_nan=False)

    @field_validator('distance_points', mode='before')
    @classmethod
    def numeric_distance(cls, value):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError('提醒距離須為非負數值')
        return value


class CustomBoxIn(BaseModel):
    model_config = {'extra': 'forbid'}
    id: UUID
    code: str = Field(min_length=1, max_length=24, pattern=r'^[A-Za-z0-9_]+$')
    label: str = Field(default='通知箱體', max_length=40)
    top: float = Field(gt=0, allow_inf_nan=False)
    bottom: float = Field(gt=0, allow_inf_nan=False)
    start_time: int = Field(ge=0, le=253402300799, strict=True)
    end_time: int = Field(ge=0, le=253402300799, strict=True)
    timeframe: Literal['1m', '5m', '15m', '1h']
    enabled: StrictBool = True
    revision: int = Field(default=0, ge=0, strict=True)
    core_tracking: CoreTrackingIn | None = None

    @model_validator(mode='after')
    def geometry(self):
        if self.top <= self.bottom or self.end_time <= self.start_time:
            raise ValueError('箱頂須高於箱底，結束時間須晚於開始時間')
        if 'core_tracking' in self.model_fields_set and self.core_tracking is None:
            raise ValueError('底單追蹤設定不可為 null')
        return self


def create_router(context):
    router = APIRouter()

    @router.get('/api/custom-boxes')
    def list_boxes(code: str | None = None):
        ctx = context()
        with db.read_session(ctx['db_path']) as conn:
            return custom_boxes.load(conn, ctx['mode'], code or ctx['code'])

    @router.put('/api/custom-boxes/{box_id}')
    def save_box(box_id: UUID, body: CustomBoxIn):
        if box_id != body.id:
            raise HTTPException(422, '箱體 ID 不一致')
        ctx = context()
        stamp = str(ctx['now']())
        fields = ('code', 'label', 'top', 'bottom', 'start_time', 'end_time', 'timeframe', 'enabled')
        values = body.model_dump()
        values['enabled'] = int(body.enabled)
        with db.session(ctx['db_path']) as conn, conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute('SELECT * FROM custom_notification_boxes WHERE id=?', (str(box_id),)).fetchone()
            previous_tracking = custom_boxes.core_tracking(conn, str(box_id))
            tracking = body.core_tracking.model_dump() if body.core_tracking is not None else previous_tracking
            if row:
                if row['mode'] != ctx['mode'] or row['code'] != body.code:
                    raise HTTPException(409, '箱體商品或模式不一致')
                # A lost HTTP response may retry the exact same save.
                if (all(row[key] == values[key] for key in fields) and tracking == previous_tracking
                        and body.revision in (row['revision'], row['revision'] - 1)):
                    return custom_boxes.public_box(conn, row)
                if body.revision != row['revision']:
                    raise HTTPException(409, '箱體已更新，請重新載入')
                conn.execute('UPDATE custom_notification_boxes SET label=?,top=?,bottom=?,start_time=?,end_time=?, '
                    'timeframe=?,enabled=?,revision=revision+1,activated_at=?,updated_at=? WHERE id=?',
                    tuple(values[key] for key in fields[1:]) + (stamp, stamp, str(box_id)))
            else:
                if body.revision != 0:
                    raise HTTPException(404, '箱體已刪除，請重新載入')
                conn.execute('INSERT INTO custom_notification_boxes VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
                    (str(box_id), ctx['mode'], *(values[key] for key in fields), 1, stamp, stamp))
            conn.execute('INSERT INTO custom_box_core_tracking VALUES (?,?,?) '
                'ON CONFLICT(box_id) DO UPDATE SET direction=excluded.direction,distance_points=excluded.distance_points',
                (str(box_id), tracking['direction'], tracking['distance_points']))
            return custom_boxes.public_box(conn, conn.execute(
                'SELECT * FROM custom_notification_boxes WHERE id=?', (str(box_id),)).fetchone())

    @router.delete('/api/custom-boxes/{box_id}')
    def delete_box(box_id: UUID, revision: int):
        ctx = context()
        with db.session(ctx['db_path']) as conn, conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute('SELECT * FROM custom_notification_boxes WHERE id=? AND mode=?',
                               (str(box_id), ctx['mode'])).fetchone()
            if row is None:
                raise HTTPException(404, '箱體不存在')
            if row['revision'] != revision:
                raise HTTPException(409, '箱體已更新，請重新載入')
            conn.execute('DELETE FROM custom_box_core_tracking WHERE box_id=?', (str(box_id),))
            conn.execute('DELETE FROM custom_notification_boxes WHERE id=?', (str(box_id),))
        return {'deleted': str(box_id)}

    return router
