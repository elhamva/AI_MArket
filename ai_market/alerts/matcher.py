"""Deciding whether an analyzed item should alert a given watchlist.

An alert fires when all of these hold:
  1. the item's event_type is market-relevant (regulatory_action,
     supply_disruption, earnings_surprise),
  2. an extracted entity - or a keyword in the item's text - matches the
     user's watchlist,
  3. the item touches one of the layers the user follows (or the user set
     no layer filter), and
  4. the impact score clears the user's threshold.

Rate limiting is deliberately not part of this decision: matching is a pure
function of the item and the watchlist, and the dispatcher owns delivery policy.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable, List, Optional, Sequence

from ..models import ALERTABLE_EVENT_TYPES, ImpactAnalysis, Item, Layer, Watchlist


@dataclass
class MatchDecision:
    matched: bool
    reason: str
    matched_terms: List[str]

    def __bool__(self) -> bool:  # lets callers write `if decision:`
        return self.matched


def _keyword_hit(term: str, haystacks: Sequence[str]) -> bool:
    """Word-boundary match so 'AI' does not fire on 'Dubai'."""
    pattern = re.compile(rf"(?<!\w){re.escape(term.strip())}(?!\w)", re.IGNORECASE)
    return any(pattern.search(text) for text in haystacks if text)


def matched_terms(
    watchlist: Watchlist,
    analysis: ImpactAnalysis,
    item: Optional[Item] = None,
) -> List[str]:
    """Watchlist keywords that hit either an extracted entity or the item text."""
    if not watchlist.keywords:
        return []
    entity_names = analysis.entity_names
    text_fields = list(entity_names)
    if item is not None:
        text_fields.extend([item.title, item.summary])
    hits = []
    for keyword in watchlist.keywords:
        if not keyword.strip():
            continue
        if _keyword_hit(keyword, text_fields):
            hits.append(keyword)
    return hits


def _layers_overlap(watchlist_layers: Iterable[Layer], item_layers: Iterable[Layer]) -> bool:
    watched = set(watchlist_layers)
    if not watched:
        return True  # no layer filter means every layer qualifies
    return bool(watched & set(item_layers))


def match_watchlist(
    watchlist: Watchlist,
    analysis: ImpactAnalysis,
    item: Optional[Item] = None,
) -> MatchDecision:
    if not watchlist.active:
        return MatchDecision(False, "watchlist inactive", [])

    if analysis.event_type not in ALERTABLE_EVENT_TYPES:
        return MatchDecision(False, f"event type {analysis.event_type.value} is not alertable", [])

    hits = matched_terms(watchlist, analysis, item)
    if watchlist.keywords and not hits:
        return MatchDecision(False, "no watchlist keyword matched", [])

    if not _layers_overlap(watchlist.layers, analysis.layers):
        watched = ", ".join(layer.value for layer in watchlist.layers)
        return MatchDecision(False, f"item does not touch watched layers ({watched})", [])

    if analysis.impact_score < watchlist.threshold:
        return MatchDecision(
            False,
            f"impact score {analysis.impact_score} below threshold {watchlist.threshold}",
            hits,
        )

    detail = f"keywords {hits}" if hits else "no keyword filter"
    return MatchDecision(True, f"{analysis.event_type.value} matched ({detail})", hits)
