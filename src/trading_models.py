"""Shared request validation for Dashboard and the independent trade API."""
from typing import Literal
from pydantic import BaseModel, Field, StrictBool, model_validator
from place_order import validate_futures_order_types

class OrderIn(BaseModel):
    position_role: Literal['swing', 'core'] = 'swing'
    contract_code: str = Field(min_length=1, max_length=24)
    action: Literal["Buy", "Sell"]
    quantity: int = Field(ge=1, le=100, strict=True)
    price: float = Field(ge=0, allow_inf_nan=False)
    price_type: Literal["LMT", "MKT", "MKP"] = "LMT"
    order_type: Literal["ROD", "IOC", "FOK"] = "ROD"
    curve_id: int | None = None
    simulation: StrictBool
    confirmed: StrictBool = False

    @model_validator(mode="after")
    def validate_order_types(self):
        validate_futures_order_types(self.price_type, self.order_type)
        return self


class TradeLevelsIn(BaseModel):
    stop_price: float
    target_price: float | None = None


class TradeCurveIn(BaseModel):
    target_price: float


class TradeCurveSelectionIn(BaseModel):
    curve_id: int | None = None


class BoxExitIn(BaseModel):
    model_config = {'extra':'forbid'}
    contract_code: str = Field(min_length=1, max_length=24)
    top: float = Field(gt=0, allow_inf_nan=False, strict=True)
    bottom: float = Field(gt=0, allow_inf_nan=False, strict=True)
    start_time: int = Field(ge=0, strict=True)
    end_time: int = Field(ge=0, strict=True)
    timeframe: Literal['1m', '5m', '15m', '1h']
    retest_percent: float | None = Field(default=None, ge=0, le=100, allow_inf_nan=False, strict=True)

    @model_validator(mode='after')
    def validate_geometry(self):
        if self.top <= self.bottom or self.end_time <= self.start_time:
            raise ValueError('箱頂須高於箱底，結束時間須晚於開始時間')
        return self


class TradeRiskSettingsIn(BaseModel):
    take_profit_mode: Literal['standard', 'box'] | None = None
    box_exit: BoxExitIn | None = None
    curve_id: int | None = Field(default=None, ge=1)
    stop_price: float | None = Field(gt=0, allow_inf_nan=False)
    target_price: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    breakeven_enabled: StrictBool
    profit_lock_enabled: StrictBool | None = None
    core_profit_lock_trigger_points: float | None = Field(default=None, ge=0, allow_inf_nan=False, strict=True)
    core_profit_lock_giveback_ratio: float | None = Field(default=None, ge=0, le=1, allow_inf_nan=False, strict=True)
    core_supertrend_enabled: StrictBool | None = None
    breakeven_trigger_points: float | None = Field(default=None, ge=0, allow_inf_nan=False, strict=True)
    breakeven_offset_points: float | None = Field(default=None, ge=0, allow_inf_nan=False, strict=True)
    risk_revision: int = Field(ge=0, strict=True)
    confirmed: StrictBool = False


class PositionActionIn(BaseModel):
    position_revision: str = Field(min_length=1, max_length=64)
    confirmed: StrictBool = False


class CorePositionActionIn(PositionActionIn):
    expected_stop_price: float | None = Field(default=None,gt=0,allow_inf_nan=False)
    expected_atr: float | None = Field(default=None,ge=0,allow_inf_nan=False)
    supertrend_source_time: str | None = Field(default=None,min_length=1,max_length=64)


class SwingPositionActionIn(PositionActionIn):
    risk_revision: int = Field(ge=0, strict=True)
    expected_atr: float | None = Field(default=None, ge=0, allow_inf_nan=False)


class ContractSubscriptionIn(BaseModel):
    contract_code: str = Field(min_length=1, max_length=24)


class ExternalPositionIn(BaseModel):
    contract_code: str = Field(min_length=1, max_length=24)
    action: Literal['Buy', 'Sell']
    quantity: int = Field(ge=1, le=100, strict=True)
    simulation: StrictBool
    confirmed: StrictBool = False


class CurveEntryIn(BaseModel):
    position_role: Literal['swing', 'core'] = 'swing'
    action: Literal["Buy", "Sell"] = "Buy"
    curve_id: int = Field(gt=0, strict=True)
    contract_code: str = Field(min_length=1, max_length=24)
    quantity: int = Field(default=1, ge=1, le=100, strict=True)
    simulation: StrictBool
    confirmed: StrictBool = False


class ReconciliationPreviewIn(BaseModel):
    kind: Literal['order', 'curve', 'command', 'broker']
    target_id: str = Field(min_length=1, max_length=128)
    action: Literal['cancel_condition', 'confirm_no_order', 'cancel_working', 'close_expired',
                    'link_curve', 'resolve_command', 'sync', 'link_entry', 'link_exit']
    note: str = Field(default='', max_length=1000)
    checked_date: str | None = Field(default=None, pattern=r'^\d{4}-\d{2}-\d{2}$')
    attested: StrictBool = False
    linked_order_id: str | None = Field(default=None, max_length=128)
    broker_trade_id: str | None = Field(default=None, max_length=128)
    seqno: str | None = Field(default=None, max_length=64)
    ordno: str | None = Field(default=None, max_length=64)


class ReconciliationApplyIn(BaseModel):
    proposal_id: str = Field(min_length=1, max_length=128)
    confirmed: StrictBool = False


class ExpiredOrderCloseIn(BaseModel):
    target_id: str = Field(min_length=1, max_length=128)
    confirmed: StrictBool


