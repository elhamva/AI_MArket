"""Assembles everything known about one instrument at one moment.

This is the object the analyst agent reasons over. It is deliberately *only*
measurements - no verdict, no score, no direction. Keeping the judgement out of
here means the agent's reasoning can be audited against the same numbers a
chart would show, and a disagreement is visible rather than baked in upstream.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence

from .indicators import (
    MA_PERIODS,
    OVERBOUGHT,
    OVERSOLD,
    Candle,
    closes,
    divergence,
    fibonacci,
    rsi,
    sma,
    stochastic,
    volume_ratio,
)
from .providers import MacroReading


@dataclass
class InstrumentSnapshot:
    symbol: str
    name: str
    market: str  # crypto | equities | macro
    price: float
    change_pct: Optional[float] = None
    technicals: Dict[str, Any] = field(default_factory=dict)
    macro: Dict[str, Any] = field(default_factory=dict)
    headlines: List[Dict[str, str]] = field(default_factory=list)
    bars: int = 0

    def as_prompt_facts(self) -> str:
        """A flat, unambiguous rendering for the model. No adjectives."""
        lines = [
            f"Instrument: {self.symbol} ({self.name}) - {self.market}",
            f"Last price: {self.price:,.4f}"
            + (f"  24h change: {self.change_pct:+.2f}%" if self.change_pct is not None else ""),
            f"Daily bars available: {self.bars}",
            "",
            "TECHNICAL MEASUREMENTS",
        ]
        for key, value in self.technicals.items():
            lines.append(f"- {key}: {value}")
        if self.macro:
            lines += ["", "MACRO READINGS"]
            for key, value in self.macro.items():
                lines.append(f"- {key}: {value}")
        if self.headlines:
            lines += ["", "RECENT HEADLINES"]
            for h in self.headlines:
                lines.append(f"- [{h.get('source', '?')}] {h.get('title', '')}")
        return "\n".join(lines)


def build_snapshot(
    symbol: str,
    name: str,
    market: str,
    candles: Sequence[Candle],
    change_pct: Optional[float] = None,
    macro: Optional[Sequence[MacroReading]] = None,
    headlines: Optional[List[Dict[str, str]]] = None,
) -> InstrumentSnapshot:
    """Compute every indicator the strategy names, and record what is missing.

    Indicators that cannot be computed are recorded as "insufficient history"
    rather than omitted: the agent needs to know a factor is absent, because
    an absent divergence is a different situation from a neutral one.
    """
    price_series = closes(candles)
    price = price_series[-1] if price_series else 0.0
    tech: Dict[str, Any] = {}

    value = rsi(price_series)
    if value is None:
        tech["RSI(14)"] = "insufficient history"
    else:
        state = "overbought" if value >= OVERBOUGHT else "oversold" if value <= OVERSOLD else "neutral"
        tech["RSI(14)"] = f"{value:.1f} ({state}; bands {OVERSOLD:.0f}/{OVERBOUGHT:.0f})"

    for period in MA_PERIODS:
        average = sma(price_series, period)
        if average is None:
            tech[f"SMA({period})"] = "insufficient history"
        else:
            side = "above" if price > average else "below"
            tech[f"SMA({period})"] = f"{average:,.4f} (price {side}, {abs(price / average - 1) * 100:.1f}% away)"

    st = stochastic(candles)
    tech["Stochastic SK"] = (
        f"K={st.k:.1f} D={st.d:.1f}"
        + (" (overbought)" if st.overbought else " (oversold)" if st.oversold else "")
        if st else "insufficient history"
    )

    fib = fibonacci(candles)
    if fib is None:
        tech["Fibonacci"] = "no measurable swing"
    else:
        ratio, level = fib.nearest(price)
        tech["Fibonacci"] = (
            f"swing {fib.swing_low:,.4f}->{fib.swing_high:,.4f} "
            f"({'uptrend' if fib.uptrend else 'downtrend'}); "
            f"0.618 at {fib.levels[0.618]:,.4f}; nearest level {ratio} at {level:,.4f}"
        )

    div = divergence(candles)
    tech["Daily divergence"] = (
        f"{div.kind}: price {div.price_first:,.4f}->{div.price_second:,.4f} "
        f"while RSI {div.indicator_first:.1f}->{div.indicator_second:.1f}"
        if div else "none detected"
    )

    ratio_ = volume_ratio(candles)
    tech["Volume vs 20d avg"] = f"{ratio_:.2f}x" if ratio_ is not None else "insufficient history"

    macro_map = {r.series: r.describe() for r in (macro or [])}

    return InstrumentSnapshot(
        symbol=symbol, name=name, market=market, price=price, change_pct=change_pct,
        technicals=tech, macro=macro_map, headlines=headlines or [], bars=len(candles),
    )
