"""Alert-firing rules: event type gate, watchlist match, layer filter, threshold."""

from __future__ import annotations

import pytest

from ai_market.alerts.matcher import match_watchlist, matched_terms
from ai_market.models import EventType, Layer
from tests.conftest import make_analysis, make_item, make_watchlist


def test_regulatory_action_on_a_watched_entity_fires(analysis, item, watchlist):
    decision = match_watchlist(watchlist, analysis, item)
    assert decision
    assert "Nvidia" in decision.matched_terms


@pytest.mark.parametrize(
    "event_type",
    [EventType.REGULATORY_ACTION, EventType.SUPPLY_DISRUPTION, EventType.EARNINGS_SURPRISE],
)
def test_market_relevant_event_types_fire(event_type, item, watchlist):
    assert match_watchlist(watchlist, make_analysis(event_type=event_type), item)


@pytest.mark.parametrize(
    "event_type",
    [
        EventType.PRODUCT_LAUNCH,
        EventType.PARTNERSHIP_FUNDING,
        EventType.COMPETITIVE_THREAT,
        EventType.OTHER,
    ],
)
def test_other_event_types_are_analyzed_but_stay_quiet(event_type, item, watchlist):
    decision = match_watchlist(watchlist, make_analysis(event_type=event_type), item)
    assert not decision
    assert "not alertable" in decision.reason


def test_entity_outside_the_watchlist_does_not_fire(item):
    watchlist = make_watchlist(keywords=["Micron"])
    analysis = make_analysis(summary="Export controls were expanded for accelerator vendors.")
    item = make_item(title="US expands accelerator export controls", summary="No vendor named.")
    assert not match_watchlist(watchlist, analysis, item)


def test_keyword_matches_item_text_not_only_entities():
    watchlist = make_watchlist(keywords=["chip export ban"])
    item = make_item(title="New chip export ban announced", summary="Details pending.")
    assert match_watchlist(watchlist, make_analysis(), item)


def test_keyword_matching_respects_word_boundaries():
    watchlist = make_watchlist(keywords=["AI"])
    item = make_item(title="Dubai datacenter deal", summary="A Dubai project broke ground.")
    analysis = make_analysis(entities=[])
    assert not match_watchlist(watchlist, analysis, item)


def test_empty_keyword_list_matches_any_entity(item):
    watchlist = make_watchlist(keywords=[])
    assert match_watchlist(watchlist, make_analysis(), item)


def test_layer_filter_excludes_untouched_layers(item):
    watchlist = make_watchlist(layers=[Layer.APPLICATIONS])
    decision = match_watchlist(watchlist, make_analysis(layers=[Layer.HARDWARE]), item)
    assert not decision
    assert "watched layers" in decision.reason


def test_no_layer_filter_means_all_layers(item):
    watchlist = make_watchlist(layers=[])
    assert match_watchlist(watchlist, make_analysis(layers=[Layer.MODELS]), item)


def test_threshold_gates_low_impact_events(item):
    watchlist = make_watchlist(threshold=70)
    decision = match_watchlist(watchlist, make_analysis(impact_score=40), item)
    assert not decision
    assert "below threshold" in decision.reason


def test_inactive_watchlist_never_fires(item):
    assert not match_watchlist(make_watchlist(active=False), make_analysis(), item)


def test_matched_terms_are_case_insensitive():
    watchlist = make_watchlist(keywords=["nVIDia"])
    assert matched_terms(watchlist, make_analysis()) == ["nVIDia"]
