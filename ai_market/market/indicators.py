"""Technical indicators, computed here rather than taken from a vendor.

Every function is pure: candles in, numbers out. No network, no state, no
clock. That is what makes the strategy testable - the values below are checked
against hand-computed fixtures, so a wrong number fails a test instead of
quietly producing a confident-looking signal.

Conventions:
* Candles are ordered oldest to newest.
* A function returns ``None`` when there is not enough history, never a
  partial or padded value. A short series is a real condition on a newly
  listed instrument, and silently returning a wrong number there is worse
  than returning nothing.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional, Sequence

#: Wilder's default. The PDF specifies the 30/70 bands that go with it.
RSI_PERIOD = 14
OVERSOLD = 30.0
OVERBOUGHT = 70.0

#: The three averages named in the strategy document.
MA_PERIODS = (50, 100, 200)

#: Standard retracement ratios. 0.618 is the one the staged entry keys off.
FIB_RATIOS = (0.236, 0.382, 0.5, 0.618, 0.786)


@dataclass(frozen=True)
class Candle:
    """One OHLCV bar. ``ts`` is an ISO-8601 string; nothing here parses it."""

    ts: str
    open: float
    high: float
    low: float
    close: float
    volume: float


def closes(candles: Sequence[Candle]) -> List[float]:
    return [c.close for c in candles]


# -- moving averages -------------------------------------------------------


def sma(values: Sequence[float], period: int) -> Optional[float]:
    """Simple moving average of the last ``period`` values."""
    if period <= 0 or len(values) < period:
        return None
    return sum(values[-period:]) / period


def sma_series(values: Sequence[float], period: int) -> List[Optional[float]]:
    """SMA at every index, None until enough history exists."""
    if period <= 0:
        return [None] * len(values)
    out: List[Optional[float]] = [None] * len(values)
    if len(values) < period:
        return out
    window = sum(values[:period])
    out[period - 1] = window / period
    for i in range(period, len(values)):
        window += values[i] - values[i - period]
        out[i] = window / period
    return out


def ema(values: Sequence[float], period: int) -> Optional[float]:
    """Exponential moving average, seeded with the SMA of the first window."""
    if period <= 0 or len(values) < period:
        return None
    k = 2.0 / (period + 1)
    current = sum(values[:period]) / period
    for value in values[period:]:
        current = value * k + current * (1 - k)
    return current


# -- RSI -------------------------------------------------------------------


def rsi_series(values: Sequence[float], period: int = RSI_PERIOD) -> List[Optional[float]]:
    """Wilder's RSI at every index.

    Wilder smoothing, not a plain average of the last N changes - the two give
    visibly different numbers and every charting platform uses Wilder's, so
    matching it is what makes our RSI comparable to what the user sees.
    """
    out: List[Optional[float]] = [None] * len(values)
    if period <= 0 or len(values) <= period:
        return out

    gains = losses = 0.0
    for i in range(1, period + 1):
        change = values[i] - values[i - 1]
        gains += max(change, 0.0)
        losses += max(-change, 0.0)
    avg_gain, avg_loss = gains / period, losses / period
    out[period] = _rsi_from(avg_gain, avg_loss)

    for i in range(period + 1, len(values)):
        change = values[i] - values[i - 1]
        avg_gain = (avg_gain * (period - 1) + max(change, 0.0)) / period
        avg_loss = (avg_loss * (period - 1) + max(-change, 0.0)) / period
        out[i] = _rsi_from(avg_gain, avg_loss)
    return out


def _rsi_from(avg_gain: float, avg_loss: float) -> float:
    # An unbroken run of gains has no downside to divide by; RSI is 100 there.
    if avg_loss == 0:
        return 100.0 if avg_gain > 0 else 50.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


def rsi(values: Sequence[float], period: int = RSI_PERIOD) -> Optional[float]:
    series = rsi_series(values, period)
    return series[-1] if series else None


# -- stochastic ------------------------------------------------------------


@dataclass(frozen=True)
class Stochastic:
    k: float
    d: float

    @property
    def overbought(self) -> bool:
        return self.k >= 80.0

    @property
    def oversold(self) -> bool:
        return self.k <= 20.0


def stochastic(
    candles: Sequence[Candle], period: int = 14, smooth: int = 3
) -> Optional[Stochastic]:
    """Slow stochastic - the 'SK' of the strategy document.

    %K is smoothed by ``smooth`` periods (the 'slow' part) and %D is the
    average of the last three %K values.
    """
    if len(candles) < period + smooth + 2:
        return None

    raw: List[float] = []
    for end in range(period, len(candles) + 1):
        window = candles[end - period : end]
        high = max(c.high for c in window)
        low = min(c.low for c in window)
        close = window[-1].close
        # A flat window has no range to place the close within; 50 is neutral.
        raw.append(50.0 if high == low else 100.0 * (close - low) / (high - low))

    slow_k = sma_series(raw, smooth)
    k_values = [v for v in slow_k if v is not None]
    if len(k_values) < 3:
        return None
    return Stochastic(k=k_values[-1], d=sum(k_values[-3:]) / 3)


# -- fibonacci -------------------------------------------------------------


@dataclass(frozen=True)
class Fibonacci:
    swing_high: float
    swing_low: float
    uptrend: bool
    levels: dict

    def nearest(self, price: float) -> tuple:
        """(ratio, level) closest to ``price`` - the level a plan hangs off."""
        ratio, level = min(self.levels.items(), key=lambda kv: abs(kv[1] - price))
        return ratio, level


def fibonacci(candles: Sequence[Candle], lookback: int = 60) -> Optional[Fibonacci]:
    """Retracement levels across the most recent swing.

    Direction matters: in an uptrend the levels are drawn down from the high,
    in a downtrend up from the low. Getting that backwards puts every level on
    the wrong side of price.
    """
    if len(candles) < 2:
        return None
    window = candles[-lookback:] if len(candles) > lookback else list(candles)
    high = max(c.high for c in window)
    low = min(c.low for c in window)
    if high == low:
        return None

    high_index = max(range(len(window)), key=lambda i: window[i].high)
    low_index = min(range(len(window)), key=lambda i: window[i].low)
    uptrend = low_index < high_index  # the low came first, so price advanced

    span = high - low
    if uptrend:
        levels = {r: high - span * r for r in FIB_RATIOS}
    else:
        levels = {r: low + span * r for r in FIB_RATIOS}
    return Fibonacci(swing_high=high, swing_low=low, uptrend=uptrend, levels=levels)


# -- divergence ------------------------------------------------------------


@dataclass(frozen=True)
class Divergence:
    kind: str  # 'bullish' | 'bearish'
    price_first: float
    price_second: float
    indicator_first: float
    indicator_second: float

    @property
    def bearish(self) -> bool:
        return self.kind == "bearish"


def _pivots(values: Sequence[Optional[float]], width: int, high: bool) -> List[int]:
    """Indices that are a local extreme across +/- ``width`` bars."""
    found: List[int] = []
    for i in range(width, len(values) - width):
        centre = values[i]
        if centre is None:
            continue
        window = [v for v in values[i - width : i + width + 1] if v is not None]
        if len(window) < 2 * width:
            continue
        if (high and centre == max(window)) or (not high and centre == min(window)):
            found.append(i)
    return found


def divergence(
    candles: Sequence[Candle], period: int = RSI_PERIOD, width: int = 3
) -> Optional[Divergence]:
    """Regular RSI divergence over the last two swings.

    Bearish: price made a higher high while RSI made a lower high.
    Bullish: price made a lower low while RSI made a higher low.

    The strategy document asks for *daily* divergences specifically, so the
    caller passes daily candles; this function does not resample.
    """
    rsi_values = rsi_series(closes(candles), period)
    if sum(v is not None for v in rsi_values) < 2 * width + 2:
        return None

    highs = [c.high for c in candles]
    lows = [c.low for c in candles]

    high_pivots = _pivots(highs, width, high=True)
    if len(high_pivots) >= 2:
        a, b = high_pivots[-2], high_pivots[-1]
        ra, rb = rsi_values[a], rsi_values[b]
        if ra is not None and rb is not None and highs[b] > highs[a] and rb < ra:
            return Divergence("bearish", highs[a], highs[b], ra, rb)

    low_pivots = _pivots(lows, width, high=False)
    if len(low_pivots) >= 2:
        a, b = low_pivots[-2], low_pivots[-1]
        ra, rb = rsi_values[a], rsi_values[b]
        if ra is not None and rb is not None and lows[b] < lows[a] and rb > ra:
            return Divergence("bullish", lows[a], lows[b], ra, rb)
    return None


# -- volume ----------------------------------------------------------------


def volume_ratio(candles: Sequence[Candle], period: int = 20) -> Optional[float]:
    """Latest volume as a multiple of its ``period`` average. 1.0 is normal."""
    if len(candles) < period + 1:
        return None
    volumes = [c.volume for c in candles]
    average = sum(volumes[-period - 1 : -1]) / period
    if average == 0:
        return None
    return volumes[-1] / average
