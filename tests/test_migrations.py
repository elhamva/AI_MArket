"""Schema versioning: an existing database must upgrade itself on connect."""

from __future__ import annotations

import sqlite3

import pytest

from ai_market import db
from tests.conftest import make_item

#: The v1 schema, as shipped before the production hardening. Recreated here so
#: the migration is tested against what is actually deployed, not against the
#: current DDL with a version number subtracted.
V1_SCHEMA = """
CREATE TABLE items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL, url TEXT NOT NULL UNIQUE, title TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '', published_at TEXT, fetched_at TEXT NOT NULL,
    content_hash TEXT NOT NULL DEFAULT '', event_type TEXT, primary_layer TEXT,
    impact_score INTEGER, confidence REAL, alert_copy TEXT, analysis_json TEXT,
    model TEXT, analyzed_at TEXT
);
CREATE TABLE item_entities (
    item_id INTEGER NOT NULL, name TEXT NOT NULL, name_lower TEXT NOT NULL,
    kind TEXT NOT NULL, role TEXT NOT NULL DEFAULT '', PRIMARY KEY (item_id, name_lower)
);
CREATE TABLE item_layers (
    item_id INTEGER NOT NULL, layer TEXT NOT NULL, rank INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (item_id, layer)
);
CREATE TABLE watchlists (
    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT NOT NULL,
    keywords TEXT NOT NULL DEFAULT '[]', layers TEXT NOT NULL DEFAULT '[]',
    threshold INTEGER NOT NULL DEFAULT 50, channel TEXT NOT NULL DEFAULT 'email',
    email TEXT, phone TEXT, active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL
);
CREATE TABLE alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT, item_id INTEGER NOT NULL,
    watchlist_id INTEGER NOT NULL, user_id TEXT NOT NULL, channel TEXT NOT NULL,
    subject TEXT NOT NULL DEFAULT '', body TEXT NOT NULL, status TEXT NOT NULL,
    provider_ref TEXT, error TEXT, created_at TEXT NOT NULL, sent_at TEXT,
    UNIQUE (item_id, watchlist_id)
);
"""


@pytest.fixture
def legacy_db(tmp_path):
    """A pre-migration database with one row already in it."""
    path = tmp_path / "legacy.db"
    conn = sqlite3.connect(path)
    conn.executescript(V1_SCHEMA)
    conn.execute(
        "INSERT INTO items (source, url, title, fetched_at) VALUES ('old', 'https://x/1', 'Old item', '2026-01-01T00:00:00+00:00')"
    )
    conn.commit()
    conn.close()
    return str(path)


def test_a_fresh_database_is_at_the_current_version(conn):
    assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
    assert db.healthcheck(conn)["up_to_date"] is True


def test_a_legacy_database_migrates_on_connect(legacy_db):
    with db.session(legacy_db) as conn:
        assert db.healthcheck(conn)["up_to_date"] is True
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(items)")}
        assert {"analysis_attempts", "analysis_error"} <= columns
        assert conn.execute("SELECT COUNT(*) FROM feed_state").fetchone()[0] == 0


def test_migrating_preserves_existing_rows(legacy_db):
    with db.session(legacy_db) as conn:
        row = conn.execute("SELECT title, analysis_attempts FROM items").fetchone()
    assert row["title"] == "Old item"
    assert row["analysis_attempts"] == 0  # the new column defaults, it does not null


def test_migration_is_idempotent(legacy_db):
    with db.session(legacy_db):
        pass
    with db.session(legacy_db) as conn:  # a second deploy of the same version
        assert db.healthcheck(conn)["up_to_date"] is True
        assert conn.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 1


def test_migrate_tolerates_a_column_another_process_already_added(legacy_db):
    """Two replicas starting at once must not crash the second one."""
    conn = sqlite3.connect(legacy_db)
    conn.execute("ALTER TABLE items ADD COLUMN analysis_attempts INTEGER NOT NULL DEFAULT 0")
    conn.commit()
    conn.close()

    with db.session(legacy_db) as conn:
        assert db.healthcheck(conn)["up_to_date"] is True


def test_wal_is_enabled_for_file_databases(tmp_path):
    with db.session(str(tmp_path / "wal.db")) as conn:
        assert db.healthcheck(conn)["journal_mode"] == "wal"


# -- the poisoned-item guard ----------------------------------------------


def test_repeated_failures_eventually_take_an_item_out_of_the_queue(conn):
    item_id = db.upsert_item(conn, make_item())

    for attempt in range(1, db.MAX_ANALYSIS_ATTEMPTS + 1):
        assert db.record_analysis_failure(conn, item_id, "upstream said no") == attempt

    assert db.unanalyzed_items(conn) == []
    assert db.stats(conn)["abandoned"] == 1
    assert db.stats(conn)["pending"] == 0


def test_an_item_below_the_attempt_limit_is_still_picked_up(conn):
    item_id = db.upsert_item(conn, make_item())
    db.record_analysis_failure(conn, item_id, "transient")

    assert [row["id"] for row in db.unanalyzed_items(conn)] == [item_id]
    assert db.stats(conn)["pending"] == 1


def test_a_successful_analysis_clears_the_recorded_error(conn, analysis):
    item_id = db.upsert_item(conn, make_item())
    db.record_analysis_failure(conn, item_id, "transient")

    db.save_analysis(conn, item_id, analysis, "copy", "claude-opus-5")

    assert db.get_item(conn, item_id)["analysis_error"] is None


# -- feed state ------------------------------------------------------------


def test_feed_state_records_validators_for_the_next_conditional_get(conn):
    db.save_feed_state(conn, "verge", "https://x/rss", etag='W/"abc"', last_modified="Fri, 29 Aug 2026 10:00:00 GMT")

    state = db.get_feed_state(conn, "verge")
    assert state["etag"] == 'W/"abc"'
    assert state["last_status"] == "ok"
    assert state["consecutive_failures"] == 0


def test_a_304_keeps_the_previously_stored_validators(conn):
    db.save_feed_state(conn, "verge", "https://x/rss", etag='W/"abc"')
    db.save_feed_state(conn, "verge", "https://x/rss", status="not_modified")

    state = db.get_feed_state(conn, "verge")
    assert state["etag"] == 'W/"abc"'  # not clobbered by the 304
    assert state["last_status"] == "not_modified"


def test_consecutive_failures_accumulate_and_reset(conn):
    db.save_feed_state(conn, "verge", "https://x/rss", status="http_500", failed=True)
    db.save_feed_state(conn, "verge", "https://x/rss", status="http_500", failed=True)
    assert db.get_feed_state(conn, "verge")["consecutive_failures"] == 2

    db.save_feed_state(conn, "verge", "https://x/rss", status="ok")
    assert db.get_feed_state(conn, "verge")["consecutive_failures"] == 0
