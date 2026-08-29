"""Storage: dedupe, analysis persistence, and the historical-pattern queries."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from ai_market import db
from ai_market.models import Entity, EntityKind, EventType, Layer
from tests.conftest import make_analysis, make_item, make_watchlist


def test_duplicate_urls_are_ignored(conn):
    assert db.upsert_item(conn, make_item()) == 1
    assert db.upsert_item(conn, make_item()) is None
    assert db.stats(conn)["items"] == 1


def test_save_analysis_denormalizes_onto_items(conn, analysis):
    item_id = db.upsert_item(conn, make_item())
    db.save_analysis(conn, item_id, analysis, "copy", "claude-opus-5")

    row = db.get_item(conn, item_id)
    assert row["event_type"] == "regulatory_action"
    assert row["primary_layer"] == "hardware"
    assert row["impact_score"] == 80
    assert row["alert_copy"] == "copy"
    assert row["model"] == "claude-opus-5"
    assert row["analyzed_at"] is not None


def test_save_analysis_normalizes_entities_and_layers(conn, analysis):
    item_id = db.upsert_item(conn, make_item())
    db.save_analysis(conn, item_id, analysis, "copy", "claude-opus-5")

    assert db.item_entities(conn, item_id) == ["Nvidia"]
    assert db.item_layers(conn, item_id) == [Layer.HARDWARE, Layer.INFRASTRUCTURE]


def test_reanalysis_replaces_previous_entities(conn):
    item_id = db.upsert_item(conn, make_item())
    db.save_analysis(conn, item_id, make_analysis(), "copy", "claude-opus-5")
    db.save_analysis(
        conn,
        item_id,
        make_analysis(entities=[Entity(name="TSMC", kind=EntityKind.COMPANY, role="supplier")]),
        "copy",
        "claude-opus-5",
    )
    assert db.item_entities(conn, item_id) == ["TSMC"]


def test_analysis_round_trips_through_json(conn, analysis):
    item_id = db.upsert_item(conn, make_item())
    db.save_analysis(conn, item_id, analysis, "copy", "claude-opus-5")

    from ai_market.models import ImpactAnalysis

    restored = ImpactAnalysis.model_validate_json(db.get_item(conn, item_id)["analysis_json"])
    assert restored == analysis


def test_entity_history_groups_events_for_one_entity(conn):
    for i, event_type in enumerate([EventType.REGULATORY_ACTION, EventType.EARNINGS_SURPRISE]):
        item_id = db.upsert_item(conn, make_item(url=f"https://example.com/{i}"))
        db.save_analysis(conn, item_id, make_analysis(event_type=event_type), "copy", "m")

    history = db.entity_history(conn, "nvidia")
    assert len(history) == 2
    assert {row["event_type"] for row in history} == {"regulatory_action", "earnings_surprise"}
    assert db.entity_history(conn, "micron") == []


def test_unanalyzed_items_excludes_analyzed_ones(conn, analysis):
    first = db.upsert_item(conn, make_item(url="https://example.com/1"))
    db.upsert_item(conn, make_item(url="https://example.com/2"))
    db.save_analysis(conn, first, analysis, "copy", "m")

    pending = db.unanalyzed_items(conn)
    assert [row["url"] for row in pending] == ["https://example.com/2"]


def test_watchlist_round_trip(conn):
    watchlist_id = db.add_watchlist(conn, make_watchlist())
    stored = db.active_watchlists(conn)[0]
    assert stored.id == watchlist_id
    assert stored.keywords == ["Nvidia", "chip export ban"]
    assert stored.layers == [Layer.HARDWARE]
    assert stored.email == "ev@example.com"


def test_deactivated_watchlist_drops_out_of_active(conn):
    watchlist_id = db.add_watchlist(conn, make_watchlist())
    assert db.deactivate_watchlist(conn, watchlist_id) is True
    assert db.active_watchlists(conn) == []
    assert len(db.all_watchlists(conn)) == 1


def test_rate_limit_window(conn):
    item_id = db.upsert_item(conn, make_item())
    watchlist_id = db.add_watchlist(conn, make_watchlist())
    assert db.within_rate_limit(conn, "ev", 3600) is True

    db.record_alert(
        conn,
        item_id=item_id,
        watchlist_id=watchlist_id,
        user_id="ev",
        channel="email",
        subject="s",
        body="b",
        status="sent",
        sent=True,
    )
    now = datetime.now(timezone.utc)
    assert db.within_rate_limit(conn, "ev", 3600, now=now) is False
    assert db.within_rate_limit(conn, "ev", 3600, now=now + timedelta(hours=1, seconds=1)) is True
    assert db.within_rate_limit(conn, "other", 3600, now=now) is True
    assert db.within_rate_limit(conn, "ev", 0, now=now) is True


def test_failed_alert_does_not_start_the_rate_limit_window(conn):
    item_id = db.upsert_item(conn, make_item())
    watchlist_id = db.add_watchlist(conn, make_watchlist())
    db.record_alert(
        conn,
        item_id=item_id,
        watchlist_id=watchlist_id,
        user_id="ev",
        channel="email",
        subject="s",
        body="b",
        status="failed",
        error="boom",
    )
    assert db.within_rate_limit(conn, "ev", 3600) is True


def test_one_alert_row_per_item_and_watchlist(conn):
    item_id = db.upsert_item(conn, make_item())
    watchlist_id = db.add_watchlist(conn, make_watchlist())
    kwargs = dict(
        item_id=item_id,
        watchlist_id=watchlist_id,
        user_id="ev",
        channel="email",
        subject="s",
        body="b",
        status="sent",
        sent=True,
    )
    assert db.record_alert(conn, **kwargs) is not None
    assert db.record_alert(conn, **kwargs) is None
    assert db.already_alerted(conn, item_id, watchlist_id) is True
