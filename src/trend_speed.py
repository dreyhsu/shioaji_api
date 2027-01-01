"""Incremental Trend Speed Analyzer © Zeiierman.

Adapted from the Pine v6 script and the November HTML port.
Licensed under CC BY-NC-SA 4.0 (https://creativecommons.org/licenses/by-nc-sa/4.0/).
"""

from dataclasses import dataclass, field
from math import floor


LIME = (0, 230, 118)
RED = (242, 54, 69)
PALE_GREEN = (130, 255, 195)
PALE_RED = (247, 140, 140)


def _rgb(channels):
    return "rgb({},{},{})".format(*channels)


def _gradient(fraction, start, end, left):
    weight = 1 if fraction is None else max(0, min(1, (fraction - left) * 2))
    return _rgb(floor(a + weight * (b - a) + 0.5) for a, b in zip(start, end))


def _append(window, value, size):
    window.append(value)
    if len(window) > size:
        del window[0]


def _wma(window, size):
    sample = window[-size:]
    if len(sample) < size or None in sample:
        return None
    return sum(value * weight for weight, value in zip(range(size, 0, -1), reversed(sample))) / (size * (size + 1) / 2)


@dataclass
class TrendSpeed:
    bars: int = 0
    previous_close: float | None = None
    ema: float | None = None
    smooth_open: float = 0.0
    smooth_close: float = 0.0
    abs_closes: list = field(default_factory=list)
    changes: list = field(default_factory=list)
    speeds: list = field(default_factory=list)
    hull: list = field(default_factory=list)

    def step(self, open_price, close):
        change = abs(close - (self.previous_close or 0))
        _append(self.abs_closes, abs(close), 200)
        _append(self.changes, change, 200)
        scale = max(self.abs_closes)
        length = 5 + (close + scale) / (2 * scale) * 45 if scale else 50
        alpha = min(1, (2 / (length + 1)) * (1 + 5 * change / (max(self.changes) or 1)))
        self.ema = close if self.ema is None else alpha * close + (1 - alpha) * self.ema

        if self.bars < 10:
            self.smooth_open += open_price
            self.smooth_close += close
            if self.bars == 9:
                self.smooth_open /= 10
                self.smooth_close /= 10
        else:
            self.smooth_open = (self.smooth_open * 9 + open_price) / 10
            self.smooth_close = (self.smooth_close * 9 + close) / 10
        body = self.smooth_close - self.smooth_open if self.bars >= 9 else None
        speed = self.speeds[-1] if self.speeds else None

        if self.previous_close is not None:
            # Both comparisons use the current EMA, as in the original script.
            crossed_up = close > self.ema >= self.previous_close
            crossed_down = close < self.ema <= self.previous_close
            # At a cross the prior bar's speed is also carried into the current
            # bar. This includes the preceding cross itself for adjacent crosses.
            if crossed_up or crossed_down:
                speed = body

        speed = speed + body if speed is not None and body is not None else None
        _append(self.speeds, speed, 100)
        fast, slow = _wma(self.speeds, 2), _wma(self.speeds, 5)
        _append(self.hull, 2 * fast - slow if slow is not None else None, 2)

        recent = [value for value in self.speeds if value is not None]
        low, high = (min(recent), max(recent)) if recent else (0, 0)
        fraction = (speed - low) / (high - low) if speed is not None and high != low else None
        color = _gradient(fraction, RED, PALE_RED, 0) if speed is not None and speed < 0 else _gradient(fraction, PALE_GREEN, LIME, 0.5)
        rising = self.previous_close is not None and (2 * close + self.previous_close) / 3 > self.ema
        self.previous_close = close
        self.bars += 1
        return dict(trend=self.ema, speed=_wma(self.hull, 2), trend_color=_rgb(LIME if rising else RED), speed_color=color)
