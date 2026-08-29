"""Alert copy generation and the informational-framing guard.

This tool reports that activity was detected. It does not tell anyone what to
do about it. Every string that leaves the system passes through
``find_violations`` first; copy that trips the guard is replaced with a
deterministic factual line rather than being sent as written.
"""

from __future__ import annotations

import re
from typing import List, Optional

from ..models import ImpactAnalysis, Item

#: Language that would turn an informational signal into investment advice.
#: Matched case-insensitively against generated copy before dispatch.
FORBIDDEN_PATTERNS: List[tuple[str, str]] = [
    (r"\b(buy|sell|short|long)\s+(the\s+)?(stock|shares?|position|dip|it|now)\b", "trade instruction"),
    (r"\b(buy|sell|hold|accumulate|divest)\s+(?=[A-Z])", "trade instruction"),
    (r"\bprice\s+target\b", "price target"),
    (r"\b(over|under)valued\b", "valuation call"),
    (r"\b(bullish|bearish)\b", "directional call"),
    (r"\b(should|could|will|expect(?:ed)?\s+to)\s+(rise|fall|rally|surge|plunge|drop|soar|tank|climb)\b", "price speculation"),
    (r"\b(upside|downside)\s+(potential|risk)\b", "price speculation"),
    (r"\b(strong|weak)\s+(buy|sell)\b", "rating"),
    (r"\binvest(?:ment)?\s+(advice|recommendation)\b", "advice framing"),
    (r"\bwe\s+recommend\b", "advice framing"),
    (r"\b(get|jump)\s+in\s+(now|early)\b", "advice framing"),
    (r"\bmoon(ing|shot)?\b", "hype framing"),
]

_COMPILED = [(re.compile(pattern, re.IGNORECASE), label) for pattern, label in FORBIDDEN_PATTERNS]

DISCLAIMER = "Activity detected - informational signal only, not investment advice."

#: Used when both the model's sentence and the item title trip the guard.
NEUTRAL_SENTENCE = "See the linked source for details."


class ComplianceError(ValueError):
    """Raised when copy that must be clean is not."""


def find_violations(text: str) -> List[str]:
    """Return the labels of every advice-shaped pattern found in ``text``."""
    return sorted({label for pattern, label in _COMPILED if pattern.search(text)})


def assert_informational(text: str) -> None:
    """Raise unless ``text`` is free of advice-shaped language.

    The disclaimer is excluded from the scan - it says the opposite of what the
    patterns look for, but contains the same words.
    """
    violations = find_violations(text.replace(DISCLAIMER, " "))
    if violations:
        raise ComplianceError(f"copy reads as investment advice ({', '.join(violations)}): {text!r}")


#: Trailing periods that do not end a sentence.
_ABBREVIATIONS = {
    "approx.", "co.", "corp.", "dept.", "dr.", "e.g.", "est.", "etc.", "fig.",
    "gen.", "gov.", "govt.", "i.e.", "inc.", "jr.", "llc.", "ltd.", "mr.",
    "mrs.", "ms.", "no.", "prof.", "rep.", "sen.", "sr.", "st.", "vs.",
}

#: A run of single-letter initials, e.g. "U.S." or "J.R." - also not a sentence end.
_INITIALS_RE = re.compile(r"(?:\b[A-Za-z]\.){1,}$")


def _one_sentence(text: str) -> str:
    """Trim to the first real sentence, without breaking on 'U.S.' or 'Inc.'."""
    cleaned = " ".join(text.split())
    if not cleaned:
        return ""
    for match in re.finditer(r"[.!?](?=\s)", cleaned):
        prefix = cleaned[: match.end()]
        last_token = prefix.split()[-1].lower()
        if last_token in _ABBREVIATIONS or _INITIALS_RE.search(prefix):
            continue
        rest = cleaned[match.end() :].lstrip()
        # A real sentence break is followed by the start of another sentence.
        if rest and not (rest[0].isupper() or rest[0] in "\"\u201c("):
            continue
        return prefix
    if not cleaned.endswith((".", "!", "?")):
        cleaned += "."
    return cleaned


def _humanize(value: str) -> str:
    return value.replace("_", " ")


def _headline(analysis: ImpactAnalysis, item: Optional[Item] = None) -> str:
    """`[Entity] - [event type] - [layer]` from the analysis."""
    entity = analysis.entities[0].name if analysis.entities else "AI market"
    layer = analysis.primary_layer.value if analysis.primary_layer else "unclassified"
    return f"{entity} - {_humanize(analysis.event_type.value)} - {layer}"


def _factual_sentence(analysis: ImpactAnalysis, item: Optional[Item]) -> str:
    """The model's sentence, or a deterministic fallback if it reads as advice."""
    candidate = _one_sentence(analysis.summary)
    if candidate and not find_violations(candidate):
        return candidate
    if item is not None:
        fallback = _one_sentence(f"{item.source} reported: {item.title}")
        if fallback and not find_violations(fallback):
            return fallback
    return NEUTRAL_SENTENCE


def build_alert_copy(analysis: ImpactAnalysis, item: Optional[Item] = None) -> str:
    """Build the alert line: `[Entity] - [event type] - [layer]. [Fact.]`"""
    copy = f"{_headline(analysis)}. {_factual_sentence(analysis, item)}"
    assert_informational(copy)
    return copy


def build_subject(analysis: ImpactAnalysis) -> str:
    subject = f"AI market signal: {_headline(analysis)}"
    assert_informational(subject)
    return subject


def build_email_body(analysis: ImpactAnalysis, item: Item, copy: str) -> str:
    layers = ", ".join(layer.value for layer in analysis.layers) or "unclassified"
    entities = ", ".join(analysis.entity_names) or "none identified"
    body = "\n".join(
        [
            copy,
            "",
            f"Layers: {layers}",
            f"Entities: {entities}",
            f"Impact score: {analysis.impact_score}/100 (confidence {analysis.confidence:.2f})",
            f"Source: {item.source}",
            f"Link: {item.url}",
            "",
            DISCLAIMER,
        ]
    )
    assert_informational(body)
    return body


def build_sms_body(copy: str, item: Item, limit: int = 320) -> str:
    """SMS keeps the same framing, trimmed to fit a couple of segments."""
    tail = f" {item.url}"
    room = max(limit - len(tail) - len(DISCLAIMER) - 2, 60)
    trimmed = copy if len(copy) <= room else copy[: room - 1].rstrip() + "…"
    body = f"{trimmed}{tail} {DISCLAIMER}"
    assert_informational(body)
    return body
