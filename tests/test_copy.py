"""The informational-framing guard is the compliance surface: everything that
leaves the system passes through it."""

from __future__ import annotations

import pytest

from ai_market.alerts.copy import (
    ComplianceError,
    build_alert_copy,
    build_email_body,
    build_sms_body,
    build_subject,
    find_violations,
)
from ai_market.models import EventType
from tests.conftest import make_analysis, make_item


def test_alert_copy_matches_required_format(analysis, item):
    copy = build_alert_copy(analysis, item)
    assert copy.startswith("Nvidia - regulatory action - hardware. ")
    assert copy.endswith(".")


def test_copy_keeps_only_the_first_sentence(item):
    analysis = make_analysis(
        summary="Micron cut guidance. Analysts were surprised. More detail followed."
    )
    copy = build_alert_copy(analysis, item)
    assert copy.count("Analysts") == 0
    assert copy.endswith("Micron cut guidance.")


def test_abbreviations_do_not_end_the_sentence(item):
    analysis = make_analysis(summary="The U.S. Commerce Department revoked two export licences.")
    assert build_alert_copy(analysis, item).endswith("revoked two export licences.")


@pytest.mark.parametrize(
    "advice",
    [
        "Investors should buy the dip on this news.",
        "We recommend accumulating shares ahead of earnings.",
        "The stock looks undervalued and shares will rally.",
        "Bullish setup; price target raised.",
    ],
)
def test_advice_language_is_detected(advice):
    assert find_violations(advice)


def test_factual_copy_passes_the_guard(analysis, item):
    assert find_violations(build_alert_copy(analysis, item)) == []


def test_advice_summary_falls_back_to_the_headline_fact(item):
    analysis = make_analysis(summary="Nvidia shares will surge; investors should buy the dip.")
    copy = build_alert_copy(analysis, item)
    assert "buy" not in copy.lower()
    assert item.title in copy


def test_fallback_survives_an_advice_shaped_title():
    analysis = make_analysis(summary="Traders should buy the dip now.")
    item = make_item(title="Why analysts say you should buy Nvidia stock")
    copy = build_alert_copy(analysis, item)
    assert find_violations(copy) == []
    assert copy.endswith("See the linked source for details.")


def test_email_body_carries_the_disclaimer_and_link(analysis, item):
    body = build_email_body(analysis, item, build_alert_copy(analysis, item))
    assert "not investment advice" in body
    assert item.url in body
    assert "Impact score: 80/100" in body


def test_sms_body_stays_short_and_framed(analysis, item):
    body = build_sms_body(build_alert_copy(analysis, item), item)
    assert len(body) <= 320
    assert "not investment advice" in body
    assert item.url in body


def test_missing_entities_and_layers_still_produce_valid_copy():
    analysis = make_analysis(
        entities=[], layers=[], event_type=EventType.OTHER, summary="A conference was announced."
    )
    copy = build_alert_copy(analysis)
    assert copy.startswith("AI market - other - unclassified.")


def test_subject_is_guarded():
    assert build_subject(make_analysis()).startswith("AI market signal: Nvidia")


def test_guard_raises_on_unfixable_copy(monkeypatch):
    import ai_market.alerts.copy as copy_module

    monkeypatch.setattr(copy_module, "NEUTRAL_SENTENCE", "You should buy Nvidia now.")
    with pytest.raises(ComplianceError):
        build_alert_copy(make_analysis(summary="Buy the dip now."), make_item(title="Buy Nvidia now"))
