"""Dashboard display settings. Public settings contain no filesystem paths."""
from config_io import read_config
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator


Timeframe = Literal['1m', '5m', '15m', '1h']


class TimeframeConfig(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)
    load_bars: int = Field(default=300, ge=1, le=10000, strict=True)
    visible_bars: int = Field(default=120, ge=1, le=10000, strict=True)

    @model_validator(mode='after')
    def validate_window(self):
        if self.visible_bars > self.load_bars:
            raise ValueError('visible_bars must not exceed load_bars')
        return self


class DashboardConfig(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)
    host: Literal['127.0.0.1', '::1'] = '127.0.0.1'
    port: int = Field(default=8765, ge=1, le=65535, strict=True)
    default_timeframe: Literal['1m', '5m', '15m', '1h'] = '1h'
    default_entry_quantity: int = Field(default=2, ge=1, le=100, strict=True)
    history_days: int = Field(default=30, ge=1, le=365, strict=True)
    initial_bars: int = Field(default=120, ge=1, le=10000, strict=True)
    timeframes: dict[Timeframe, TimeframeConfig] = Field(default_factory=dict)
    refresh_seconds: float = Field(default=60, gt=0, allow_inf_nan=False)
    cache_seconds: float = Field(default=5, gt=0, allow_inf_nan=False)
    curve_hover_pixels: float = Field(default=8, gt=0, le=30, allow_inf_nan=False)

    @classmethod
    def load(cls, path):
        return cls.model_validate(read_config(path))

    def public(self):
        result = self.model_dump(exclude={'host', 'port', 'cache_seconds'})
        result['timeframes'] = {frame: self.window(frame).model_dump()
                                for frame in ('1m', '5m', '15m', '1h')}
        return result

    def window(self, timeframe: Timeframe) -> TimeframeConfig:
        return self.timeframes.get(timeframe) or TimeframeConfig(
            load_bars=max(300, self.initial_bars), visible_bars=self.initial_bars)
