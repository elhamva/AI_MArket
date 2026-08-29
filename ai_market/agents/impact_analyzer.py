"""The impact analyzer agent.

One Claude call per item produces the whole structured verdict: which entities
the item is about, what kind of event it is, which layers of the AI stack it
touches, a one-sentence factual summary, and how consequential it is. That
replaces the older two-step classifier + activity-scoring agents - the layer
tag now falls out of the same pass that extracts the entities.
"""

from __future__ import annotations

import logging
from typing import Optional, Protocol

import anthropic

from ..config import Settings, get_settings
from ..models import ImpactAnalysis, Item

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = """\
You are the impact analyzer in an AI-market monitoring pipeline. You read one \
news item at a time and return a structured, factual reading of it.

The AI stack has four layers:
- hardware: chips, fabs, memory, lithography, packaging (Nvidia, AMD, TSMC, ASML, Micron, Samsung).
- infrastructure: cloud, data centers, power and networking for AI workloads (AWS, Azure, GCP, CoreWeave, utilities, colocation).
- models: frontier and open-weight model developers and their releases, benchmarks, pricing, funding (OpenAI, Anthropic, Google DeepMind, Meta, Mistral).
- applications: products built on top of models (Cursor, Perplexity, Notion AI, AI features inside existing software).

Event types:
- supply_disruption: production, capacity, shipment, or component availability is materially affected.
- regulatory_action: a government or regulator acts - export controls, fines, investigations, licences, legislation.
- earnings_surprise: reported results, guidance, or capex materially differ from what was expected.
- product_launch: a model, chip, or product is released, previewed, or withdrawn.
- partnership_funding: funding rounds, acquisitions, and commercial or compute partnerships.
- competitive_threat: one player's move directly pressures another's position.
- other: none of the above fits.

Rules:
- Extract only entities the item is materially about. Do not list companies that \
are merely mentioned for context or comparison.
- Pick exactly one event_type: the one the item is fundamentally reporting.
- List every layer the event touches, most affected first.
- The summary must be ONE sentence stating what happened, in the past tense, \
sourced entirely from the item. No speculation about share prices, market \
direction, or what investors should do. No "could", "may boost", "signals \
that". If the item is thin, say plainly what little it reports.
- impact_score judges the event's consequence for the affected layers, not the \
market's reaction: 0-20 routine, 21-50 notable, 51-80 significant, 81-100 \
sector-defining.
- If the item is not about the AI industry at all, use event_type "other", an \
empty entity list, and a low impact_score.
"""

USER_TEMPLATE = """\
Source: {source}
Published: {published}
Title: {title}

{body}
"""


class AnalyzerError(RuntimeError):
    """The item could not be analyzed."""


class AnalysisRefused(AnalyzerError):
    """The model declined to analyze the item."""


class AnalyzerConfigError(AnalyzerError):
    """The analyzer is misconfigured - retrying other items will not help."""


class Analyzer(Protocol):
    """The seam the pipeline depends on, so tests can supply a stub."""

    def analyze(self, item: Item) -> ImpactAnalysis: ...


class ImpactAnalyzer:
    def __init__(
        self,
        client: Optional[anthropic.Anthropic] = None,
        settings: Optional[Settings] = None,
    ) -> None:
        self.settings = settings or get_settings()
        self._client = client

    @property
    def client(self) -> anthropic.Anthropic:
        # Constructed lazily so importing the pipeline never requires credentials.
        if self._client is None:
            client = anthropic.Anthropic()
            if not (client.api_key or client.auth_token):
                raise AnalyzerConfigError(
                    "no Anthropic credentials found - set ANTHROPIC_API_KEY "
                    "(see .env.example) or run `ant auth login`"
                )
            self._client = client
        return self._client

    @property
    def model(self) -> str:
        return self.settings.model

    def analyze(self, item: Item) -> ImpactAnalysis:
        prompt = USER_TEMPLATE.format(
            source=item.source,
            published=item.published_at or "unknown",
            title=item.title,
            body=item.summary or "(no body text available - judge from the title alone)",
        )
        try:
            response = self.client.beta.messages.parse(
                model=self.model,
                max_tokens=self.settings.max_tokens,
                system=SYSTEM_PROMPT,
                messages=[{"role": "user", "content": prompt}],
                output_format=ImpactAnalysis,
                output_config={"effort": self.settings.effort},
                thinking={"type": "adaptive"},
                # Route around a safety refusal instead of dropping the item.
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
            )
        except anthropic.AuthenticationError as exc:
            raise AnalyzerConfigError(f"Anthropic rejected the credentials: {exc}") from exc
        except anthropic.NotFoundError as exc:
            raise AnalyzerError(f"model {self.model!r} not available: {exc}") from exc
        except anthropic.RateLimitError as exc:
            raise AnalyzerError(f"rate limited analyzing {item.url}: {exc}") from exc
        except anthropic.APIStatusError as exc:
            raise AnalyzerError(f"API error analyzing {item.url}: {exc}") from exc
        except anthropic.APIConnectionError as exc:
            raise AnalyzerError(f"connection error analyzing {item.url}: {exc}") from exc

        if response.stop_reason == "refusal":
            detail = getattr(response.stop_details, "explanation", None)
            raise AnalysisRefused(f"model refused to analyze {item.url}: {detail}")

        parsed = response.parsed_output
        if parsed is None:
            raise AnalyzerError(f"no structured output returned for {item.url}")
        return parsed
