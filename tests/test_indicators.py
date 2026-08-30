"""Indicator maths, anchored where possible to published reference values.

A wrong indicator does not crash - it produces a confident number that is
quietly incorrect and feeds a signal. So the anchor cases here are external:
Wilder's own worked RSI example, and hand-computable averages.
"""

from __future__ import annotations

import pytest

from ai_market.market.indicators import (
    Candle,
    closes,
    divergence,
    ema,
    fibonacci,
    rsi,
    rsi_series,
    sma,
    sma_series,
    stochastic,
    volume_ratio,
)

#: The series from Wilder, "New Concepts in Technical Trading Systems" (1978),
#: the example every charting platform is calibrated against.
WILDER = [
    44.34, 44.09, 44.15, 43.61, 44.33, 44.83, 45.10, 45.42, 45.84, 46.08,
    45.89, 46.03, 45.61, 46.28, 46.28, 46.00, 46.03, 46.41, 46.22, 45.64,
]


def candles(prices, volumes=None, spread=0.5):
    """Bars around a close series, with a plausible high/low band."""
    volumes = volumes or [1000.0] * len(prices)
    return [
        Candle(ts=f"2026-01-{i + 1:02d}", open=p, high=p + spread, low=p - spread, close=p, volume=v)
        for i, (p, v) in enumerate(zip(prices, volumes))
    ]


# -- moving averages -------------------------------------------------------


def test_sma_is_the_mean_of_the_last_period():
    assert sma([1, 2, 3, 4, 5], 5) == 3.0
    assert sma([1, 2, 3, 4, 5], 2) == 4.5


def test_sma_needs_a_full_window():
    assert sma([1, 2], 5) is None
    assert sma([], 3) is None
    assert sma([1, 2, 3], 0) is None


def test_sma_series_is_none_until_the_window_fills():
    assert sma_series([1, 2, 3, 4], 3) == [None, None, 2.0, 3.0]


def test_sma_series_matches_recomputing_each_window():
    """The rolling sum must not drift from the naive computation."""
    values = [float(i % 17) * 1.3 for i in range(200)]
    rolled = sma_series(values, 50)
    for i in range(49, len(values)):
        assert rolled[i] == pytest.approx(sum(values[i - 49 : i + 1]) / 50)


def test_ema_reacts_to_a_change_faster_than_sma():
    """On a constant-slope ramp both lag identically, so a ramp proves nothing.
    The property that separates them is responsiveness to a move."""
    ramp = [float(i) for i in range(1, 21)]
    assert ema(ramp, 5) == pytest.approx(sma(ramp, 5))

    jump = [10.0] * 20 + [20.0]
    assert ema(jump, 5) > sma(jump, 5)


def test_ema_needs_a_full_window():
    assert ema([1, 2], 5) is None


# -- RSI -------------------------------------------------------------------


def test_rsi_matches_wilders_published_example():
    series = rsi_series(WILDER)
    assert series[14] == pytest.approx(70.4642, abs=1e-3)
    assert series[15] == pytest.approx(66.2496, abs=1e-3)


def test_rsi_is_undefined_before_the_period_completes():
    series = rsi_series(WILDER)
    assert all(v is None for v in series[:14])


def test_rsi_of_an_unbroken_advance_is_100():
    assert rsi([float(i) for i in range(1, 40)]) == 100.0


def test_rsi_of_an_unbroken_decline_is_0():
    assert rsi([float(i) for i in range(40, 1, -1)]) == pytest.approx(0.0)


def test_rsi_of_a_flat_series_is_neutral():
    assert rsi([50.0] * 40) == 50.0


def test_rsi_needs_more_than_period_points():
    assert rsi([1.0] * 14) is None
    assert rsi([1.0] * 15) is not None


# -- stochastic ------------------------------------------------------------


def test_stochastic_is_high_when_price_closes_at_the_top_of_its_range():
    result = stochastic(candles([float(i) for i in range(1, 40)]))
    assert result is not None and result.k > 80 and result.overbought


def test_stochastic_is_low_when_price_closes_at_the_bottom_of_its_range():
    result = stochastic(candles([float(i) for i in range(40, 1, -1)]))
    assert result is not None and result.k < 20 and result.oversold


def test_stochastic_of_a_flat_market_is_neutral():
    result = stochastic(candles([10.0] * 40, spread=0.0))
    assert result is not None and result.k == pytest.approx(50.0)


def test_stochastic_needs_enough_history():
    assert stochastic(candles([1.0] * 10)) is None


# -- fibonacci -------------------------------------------------------------


def test_retracements_sit_between_the_swing_low_and_high():
    fib = fibonacci(candles([float(i) for i in range(1, 61)]))
    assert fib is not None
    for level in fib.levels.values():
        assert fib.swing_low <= level <= fib.swing_high


def test_an_uptrend_draws_levels_down_from_the_high():
    fib = fibonacci(candles([float(i) for i in range(1, 61)]))
    assert fib.uptrend is True
    # 0.618 of the way down from the high, not up from the low.
    span = fib.swing_high - fib.swing_low
    assert fib.levels[0.618] == pytest.approx(fib.swing_high - span * 0.618)


def test_a_downtrend_draws_levels_up_from_the_low():
    fib = fibonacci(candles([float(i) for i in range(60, 0, -1)]))
    assert fib.uptrend is False
    span = fib.swing_high - fib.swing_low
    assert fib.levels[0.618] == pytest.approx(fib.swing_low + span * 0.618)


def test_nearest_level_finds_the_one_a_plan_hangs_off():
    fib = fibonacci(candles([float(i) for i in range(1, 61)]))
    target = fib.levels[0.5]
    ratio, level = fib.nearest(target + 0.01)
    assert ratio == 0.5 and level == pytest.approx(target)


def test_a_flat_market_has_no_swing_to_retrace():
    assert fibonacci(candles([10.0] * 60, spread=0.0)) is None


# -- divergence ------------------------------------------------------------


def bearish_divergence_prices():
    """Fast rally, deep pullback, then a grinding advance to a *higher* high.

    The second leg has to exceed the first peak or there is no divergence to
    find - momentum weakening under a lower high is just a downtrend.
    """
    prices = [10.0]
    prices += [10 + i * 1.5 for i in range(1, 15)]   # fast rally, RSI peaks at 100
    prices += [31 - i * 1.3 for i in range(1, 10)]   # pullback
    for i in range(18):                              # zigzag up past the old high
        prices.append(prices[-1] + (1.5 if i % 3 else -0.8))
    last = prices[-1]
    prices += [last - 1.0, last - 2.2, last - 3.0, last - 4.1]
    return prices


def test_a_higher_price_high_against_a_lower_rsi_high_is_bearish():
    """The setup the strategy document treats as its strongest daily trigger."""
    result = divergence(candles(bearish_divergence_prices()))
    assert result is not None
    assert result.bearish
    assert result.price_second > result.price_first      # higher high in price
    assert result.indicator_second < result.indicator_first  # lower high in RSI


def test_a_steady_trend_has_no_divergence():
    assert divergence(candles([float(i) for i in range(1, 80)])) is None


def test_divergence_needs_enough_history():
    assert divergence(candles([1.0, 2.0, 3.0])) is None


# -- volume ----------------------------------------------------------------


def test_volume_ratio_reports_a_multiple_of_the_average():
    bars = candles([10.0] * 25, volumes=[100.0] * 24 + [250.0])
    assert volume_ratio(bars, period=20) == pytest.approx(2.5)


def test_normal_volume_is_about_one():
    bars = candles([10.0] * 25, volumes=[100.0] * 25)
    assert volume_ratio(bars, period=20) == pytest.approx(1.0)


def test_volume_ratio_needs_history_and_a_nonzero_average():
    assert volume_ratio(candles([10.0] * 5), period=20) is None
    assert volume_ratio(candles([10.0] * 25, volumes=[0.0] * 25), period=20) is None


def test_closes_extracts_the_close_series():
    assert closes(candles([1.0, 2.0, 3.0])) == [1.0, 2.0, 3.0]
