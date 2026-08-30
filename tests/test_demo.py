"""Demo fixtures must be obviously synthetic, and must satisfy the same guards."""

from __future__ import annotations

from ai_market import db, demo
from ai_market.alerts.copy import build_alert_copy, find_violations
from ai_market.models import ALERTABLE_EVENT_TYPES, Layer


def test_seeding_inserts_analyzed_signals(conn):
    assert demo.seed(conn) == len(demo.sample_data())

    stats = db.stats(conn)
    assert stats["items"] == stats["analyzed"] == len(demo.sample_data())
    assert stats["pending"] == 0


def test_seeding_twice_adds_nothing(conn):
    demo.seed(conn)
    assert demo.seed(conn) == 0


def test_every_demo_row_is_labelled_as_synthetic(conn):
    demo.seed(conn)

    for row in db.list_signals(conn, limit=100):
        assert row["source"] == demo.DEMO_SOURCE
        assert row["model"] == demo.DEMO_MODEL
        assert row["url"].startswith("https://example.com/demo/")


def test_the_sample_covers_all_four_layers():
    covered = {layer for _item, analysis in demo.sample_data() for layer in analysis.layers}
    assert covered == set(Layer)


def test_the_sample_includes_alertable_and_quiet_events():
    """Both branches of the alert rule need to be visible in a demo."""
    events = {analysis.event_type for _item, analysis in demo.sample_data()}
    assert events & ALERTABLE_EVENT_TYPES
    assert events - ALERTABLE_EVENT_TYPES


def test_demo_copy_passes_the_compliance_guard():
    for item, analysis in demo.sample_data():
        copy = build_alert_copy(analysis, item)
        assert find_violations(copy) == []


def test_demo_signals_are_readable_by_the_history_query(conn):
    demo.seed(conn)
    history = db.entity_history(conn, "Nvidia")
    assert history and history[0]["event_type"] == "regulatory_action"
