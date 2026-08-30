"""The analyst agent: turns measurements into a reasoned, auditable read.

What this agent is for: a user clicks NVDA and wants to know what the case is,
what the case against is, and what would have to be true for the read to be
wrong. Not a verdict - a written argument they can check.

Two design rules make it auditable rather than persuasive:

* every claim must cite the measurement it rests on, by name, from the
  snapshot. A point that cannot cite one is not allowed to be made;
* the agent must fill in ``case_against`` and ``risks`` even when the technical
  picture is one-sided. A model asked only "why buy" will always find reasons;
  requiring the other side is what keeps it honest.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Callable, List, Optional

import anthropic
from pydantic import BaseModel, Field

from ..config import Settings, get_settings
from ..market.snapshot import InstrumentSnapshot
from ..retry import retry_call
from .impact_analyzer import (
    AnalyzerConfigError,
    AnalyzerError,
    TransientAnalyzerError,
)

logger = logging.getLogger(__name__)


class Point(BaseModel):
    """One argument, tied to the measurement that supports it."""

    claim: str = Field(description="One sentence. What the evidence shows, stated plainly.")
    evidence: str = Field(
        description=(
            "The exact measurement from the snapshot this rests on, named and "
            "quoted, e.g. 'RSI(14): 71.2 (overbought)'. Never invent a number."
        )
    )


class InstrumentRead(BaseModel):
    """The analyst's structured argument about one instrument."""

    summary: str = Field(description="Two sentences at most: what the setup currently is.")
    case_for: List[Point] = Field(
        default_factory=list, description="Points supporting a constructive read."
    )
    case_against: List[Point] = Field(
        default_factory=list,
        description=(
            "Points against it. Must not be empty: if the picture looks one-sided, "
            "state what is stretched, unconfirmed, or absent."
        ),
    )
    risks: List[Point] = Field(
        default_factory=list,
        description="What would hurt, and the measurement that flags it.",
    )
    invalidation: str = Field(
        description=(
            "The specific, observable condition that would make this read wrong - "
            "a level, a crossing, a divergence resolving. Not a vague caveat."
        )
    )
    conflicts: List[str] = Field(
        default_factory=list,
        description="Where the indicators disagree with each other. Say so plainly.",
    )
    directional_read: str = Field(
        description="One of: constructive, deteriorating, mixed, no_edge."
    )
    confidence: float = Field(ge=0.0, le=1.0, description="Confidence in the reading of the evidence, not in any outcome.")


SYSTEM_PROMPT = """\
You are a market analyst. You are given measurements for one instrument and you \
write a reasoned, auditable read of them.

Absolute rules:
- Use ONLY the measurements provided. Never introduce a number, level, or fact \
that is not in the snapshot. If something needed is absent, say it is absent.
- Every point must cite the specific measurement it rests on, named and quoted \
from the snapshot.
- case_against must never be empty. If the technical picture is one-sided, the \
honest points are what is stretched, what is unconfirmed by volume, what is \
absent, and what the macro backdrop argues.
- Name conflicts explicitly. Overbought RSI against a rising trend is a real \
disagreement, not something to average away.
- invalidation must be a concrete observable condition, not "if conditions change".
- Do not give instructions to trade. Do not state or imply a price target, an \
expected return, or what someone should do. Describe the evidence and what it \
would take to change the read. The reader decides.
- Plain language. No hedging filler, no enthusiasm, no jargon for its own sake.
"""


class StrategyAnalyst:
    """One structured Claude call per instrument."""

    def __init__(
        self,
        client: Optional[anthropic.Anthropic] = None,
        settings: Optional[Settings] = None,
        sleep: Optional[Callable[[float], None]] = None,
    ) -> None:
        self.settings = settings or get_settings()
        self._client = client
        self._sleep = sleep or time.sleep

    @property
    def client(self) -> anthropic.Anthropic:
        if self._client is None:
            client = anthropic.Anthropic()
            if not (client.api_key or client.auth_token):
                raise AnalyzerConfigError(
                    "no Anthropic credentials found - set ANTHROPIC_API_KEY (see .env.example)"
                )
            self._client = client
        return self._client

    @property
    def model(self) -> str:
        return self.settings.model

    def analyze(self, snapshot: InstrumentSnapshot) -> InstrumentRead:
        prompt = (
            f"{snapshot.as_prompt_facts()}\n\n"
            "Write the read. Cite a named measurement for every point."
        )
        response = retry_call(
            lambda: self._call(prompt, snapshot.symbol),
            attempts=self.settings.analyzer_attempts,
            base_delay=self.settings.analyzer_backoff,
            retry_on=(TransientAnalyzerError,),
            description=f"analysis of {snapshot.symbol}",
            sleep=self._sleep,
        )
        if response.stop_reason == "refusal":
            detail = getattr(response.stop_details, "explanation", None)
            raise AnalyzerError(f"model declined to analyze {snapshot.symbol}: {detail}")
        parsed = response.parsed_output
        if parsed is None:
            raise AnalyzerError(f"no structured output for {snapshot.symbol}")
        return parsed

    def _call(self, prompt: str, symbol: str) -> Any:
        try:
            return self.client.beta.messages.parse(
                model=self.model,
                max_tokens=self.settings.max_tokens,
                system=SYSTEM_PROMPT,
                messages=[{"role": "user", "content": prompt}],
                output_format=InstrumentRead,
                output_config={"effort": "medium"},
                thinking={"type": "adaptive"},
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
            )
        except anthropic.AuthenticationError as exc:
            raise AnalyzerConfigError(f"Anthropic rejected the credentials: {exc}") from exc
        except anthropic.NotFoundError as exc:
            raise AnalyzerConfigError(f"model {self.model!r} not available: {exc}") from exc
        except anthropic.RateLimitError as exc:
            raise TransientAnalyzerError(f"rate limited analyzing {symbol}: {exc}") from exc
        except anthropic.APIStatusError as exc:
            status = getattr(exc, "status_code", 0) or 0
            if status >= 500 or status in (408, 409):
                raise TransientAnalyzerError(f"upstream {status} analyzing {symbol}: {exc}") from exc
            raise AnalyzerError(f"API error analyzing {symbol}: {exc}") from exc
        except anthropic.APIConnectionError as exc:
            raise TransientAnalyzerError(f"connection error analyzing {symbol}: {exc}") from exc
