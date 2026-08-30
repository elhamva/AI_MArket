"""SQLite storage for items, their analyses, watchlists, and sent alerts.

Analysis results are stored twice on purpose: denormalized onto ``items`` for
cheap "what happened today" reads, and normalized into ``item_entities`` /
``item_layers`` so historical pattern analysis can group by entity or layer
without unpacking JSON.

Production notes
----------------
* Connections open in WAL mode with a busy timeout, so the web process can read
  while the scheduler writes instead of raising "database is locked".
* The schema is versioned through ``PRAGMA user_version`` and migrated forward
  on every connect, so deploying a new release never needs a manual step.
* An item that fails analysis records the failure and a try count; past
  :data:`MAX_ANALYSIS_ATTEMPTS` it stops being picked up, so one poisoned item
  cannot consume the analysis budget of every future run.
"""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, Iterator, List, Optional

from .models import Channel, ImpactAnalysis, Item, Layer, Watchlist

#: Bumped whenever MIGRATIONS gains an entry.
SCHEMA_VERSION = 2

#: How many times an item may fail analysis before it is left alone.
MAX_ANALYSIS_ATTEMPTS = 5

SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    source         TEXT    NOT NULL,
    url            TEXT    NOT NULL UNIQUE,
    title          TEXT    NOT NULL,
    summary        TEXT    NOT NULL DEFAULT '',
    published_at   TEXT,
    fetched_at     TEXT    NOT NULL,
    content_hash   TEXT    NOT NULL DEFAULT '',
    -- filled in by the impact analyzer agent
    event_type     TEXT,
    primary_layer  TEXT,
    impact_score   INTEGER,
    confidence     REAL,
    alert_copy     TEXT,
    analysis_json  TEXT,
    model          TEXT,
    analyzed_at    TEXT
);

CREATE INDEX IF NOT EXISTS idx_items_event_type ON items (event_type);
CREATE INDEX IF NOT EXISTS idx_items_analyzed_at ON items (analyzed_at);

CREATE TABLE IF NOT EXISTS item_entities (
    item_id     INTEGER NOT NULL REFERENCES items (id) ON DELETE CASCADE,
    name        TEXT    NOT NULL,
    name_lower  TEXT    NOT NULL,
    kind        TEXT    NOT NULL,
    role        TEXT    NOT NULL DEFAULT '',
    PRIMARY KEY (item_id, name_lower)
);

CREATE INDEX IF NOT EXISTS idx_item_entities_name ON item_entities (name_lower);

CREATE TABLE IF NOT EXISTS item_layers (
    item_id  INTEGER NOT NULL REFERENCES items (id) ON DELETE CASCADE,
    layer    TEXT    NOT NULL,
    rank     INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (item_id, layer)
);

CREATE INDEX IF NOT EXISTS idx_item_layers_layer ON item_layers (layer);

CREATE TABLE IF NOT EXISTS watchlists (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    TEXT    NOT NULL,
    keywords   TEXT    NOT NULL DEFAULT '[]',
    layers     TEXT    NOT NULL DEFAULT '[]',
    threshold  INTEGER NOT NULL DEFAULT 50,
    channel    TEXT    NOT NULL DEFAULT 'email',
    email      TEXT,
    phone      TEXT,
    active     INTEGER NOT NULL DEFAULT 1,
    created_at TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_watchlists_user ON watchlists (user_id);

CREATE TABLE IF NOT EXISTS alerts (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id      INTEGER NOT NULL REFERENCES items (id) ON DELETE CASCADE,
    watchlist_id INTEGER NOT NULL REFERENCES watchlists (id) ON DELETE CASCADE,
    user_id      TEXT    NOT NULL,
    channel      TEXT    NOT NULL,
    subject      TEXT    NOT NULL DEFAULT '',
    body         TEXT    NOT NULL,
    status       TEXT    NOT NULL,
    provider_ref TEXT,
    error        TEXT,
    created_at   TEXT    NOT NULL,
    sent_at      TEXT,
    UNIQUE (item_id, watchlist_id)
);

CREATE INDEX IF NOT EXISTS idx_alerts_user_sent ON alerts (user_id, sent_at);
"""

#: Schema changes that ``CREATE TABLE IF NOT EXISTS`` cannot express, keyed by
#: the version they bring the database up to. Applied in ascending order.
MIGRATIONS: Dict[int, List[str]] = {
    2: [
        "ALTER TABLE items ADD COLUMN analysis_attempts INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE items ADD COLUMN analysis_error TEXT",
        """
        CREATE TABLE IF NOT EXISTS feed_state (
            name             TEXT PRIMARY KEY,
            url              TEXT NOT NULL,
            etag             TEXT,
            last_modified    TEXT,
            last_fetched_at  TEXT,
            last_status      TEXT,
            consecutive_failures INTEGER NOT NULL DEFAULT 0
        )
        """,
    ],
}

SENT_STATUSES = ("sent", "console")


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect(db_path: str) -> sqlite3.Connection:
    if db_path != ":memory:":
        parent = os.path.dirname(os.path.abspath(db_path))
        os.makedirs(parent, exist_ok=True)
    # check_same_thread=False: the web process reads from request threads while
    # the scheduler thread writes. Each caller still opens its own connection.
    conn = sqlite3.connect(db_path, timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    # Readers never block the writer, and a writer waits rather than erroring.
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA synchronous = NORMAL")
    return conn


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}


def _apply_migration(conn: sqlite3.Connection, statement: str) -> None:
    """Run one migration step, tolerating a column another deploy already added."""
    try:
        conn.execute(statement)
    except sqlite3.OperationalError as exc:
        if "duplicate column name" not in str(exc).lower():
            raise


def migrate(conn: sqlite3.Connection) -> int:
    """Bring the database up to :data:`SCHEMA_VERSION`. Returns the new version."""
    current = int(conn.execute("PRAGMA user_version").fetchone()[0])
    for version in sorted(MIGRATIONS):
        if version <= current:
            continue
        for statement in MIGRATIONS[version]:
            _apply_migration(conn, statement)
        current = version
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    conn.commit()
    return SCHEMA_VERSION


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.commit()
    migrate(conn)


@contextmanager
def session(db_path: str) -> Iterator[sqlite3.Connection]:
    conn = connect(db_path)
    try:
        init_db(conn)
        yield conn
    finally:
        conn.close()


def healthcheck(conn: sqlite3.Connection) -> Dict[str, Any]:
    """Prove the database is readable and current. Raises if it is not."""
    version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    conn.execute("SELECT 1 FROM items LIMIT 1").fetchone()
    return {
        "schema_version": version,
        "expected_schema_version": SCHEMA_VERSION,
        "up_to_date": version == SCHEMA_VERSION,
        "journal_mode": conn.execute("PRAGMA journal_mode").fetchone()[0],
    }


# --------------------------------------------------------------------------
# items
# --------------------------------------------------------------------------


def upsert_item(conn: sqlite3.Connection, item: Item) -> Optional[int]:
    """Insert an item, returning its id. Returns None if the URL is already known."""
    cur = conn.execute(
        """
        INSERT OR IGNORE INTO items
            (source, url, title, summary, published_at, fetched_at, content_hash)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            item.source,
            item.url,
            item.title,
            item.summary,
            item.published_at,
            utcnow(),
            item.content_hash,
        ),
    )
    conn.commit()
    if cur.rowcount == 0:
        return None
    return int(cur.lastrowid)


def row_to_item(row: sqlite3.Row) -> Item:
    """Build an Item from an ``items`` row."""
    return Item(
        id=row["id"],
        source=row["source"],
        url=row["url"],
        title=row["title"],
        summary=row["summary"] or "",
        published_at=row["published_at"],
        content_hash=row["content_hash"] or "",
    )


def unanalyzed_items(
    conn: sqlite3.Connection, limit: int = 50, max_attempts: int = MAX_ANALYSIS_ATTEMPTS
) -> List[sqlite3.Row]:
    """Items still awaiting analysis, skipping ones that keep failing."""
    return list(
        conn.execute(
            """
            SELECT * FROM items
             WHERE analyzed_at IS NULL AND analysis_attempts < ?
             ORDER BY id ASC LIMIT ?
            """,
            (max_attempts, limit),
        )
    )


def record_analysis_failure(conn: sqlite3.Connection, item_id: int, error: str) -> int:
    """Count a failed attempt so a permanently broken item eventually drops out."""
    conn.execute(
        "UPDATE items SET analysis_attempts = analysis_attempts + 1, analysis_error = ? WHERE id = ?",
        (error[:500], item_id),
    )
    conn.commit()
    row = conn.execute("SELECT analysis_attempts FROM items WHERE id = ?", (item_id,)).fetchone()
    return int(row["analysis_attempts"]) if row else 0


def get_item(conn: sqlite3.Connection, item_id: int) -> Optional[sqlite3.Row]:
    return conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()


def save_analysis(
    conn: sqlite3.Connection,
    item_id: int,
    analysis: ImpactAnalysis,
    alert_copy: str,
    model: str,
) -> None:
    """Persist an analysis, denormalized onto items and normalized into children."""
    primary = analysis.primary_layer
    conn.execute(
        """
        UPDATE items
           SET event_type = ?, primary_layer = ?, impact_score = ?, confidence = ?,
               alert_copy = ?, analysis_json = ?, model = ?, analyzed_at = ?,
               analysis_error = NULL
         WHERE id = ?
        """,
        (
            analysis.event_type.value,
            primary.value if primary else None,
            analysis.impact_score,
            analysis.confidence,
            alert_copy,
            analysis.model_dump_json(),
            model,
            utcnow(),
            item_id,
        ),
    )
    conn.execute("DELETE FROM item_entities WHERE item_id = ?", (item_id,))
    conn.execute("DELETE FROM item_layers WHERE item_id = ?", (item_id,))
    for entity in analysis.entities:
        conn.execute(
            """
            INSERT OR REPLACE INTO item_entities (item_id, name, name_lower, kind, role)
            VALUES (?, ?, ?, ?, ?)
            """,
            (item_id, entity.name, entity.name.lower(), entity.kind.value, entity.role),
        )
    for rank, layer in enumerate(analysis.layers):
        conn.execute(
            "INSERT OR REPLACE INTO item_layers (item_id, layer, rank) VALUES (?, ?, ?)",
            (item_id, layer.value, rank),
        )
    conn.commit()


def item_entities(conn: sqlite3.Connection, item_id: int) -> List[str]:
    rows = conn.execute(
        "SELECT name FROM item_entities WHERE item_id = ?", (item_id,)
    ).fetchall()
    return [r["name"] for r in rows]


def item_layers(conn: sqlite3.Connection, item_id: int) -> List[Layer]:
    rows = conn.execute(
        "SELECT layer FROM item_layers WHERE item_id = ? ORDER BY rank", (item_id,)
    ).fetchall()
    return [Layer(r["layer"]) for r in rows]


def analyzed_items_without_alerts(conn: sqlite3.Connection, limit: int = 100) -> List[sqlite3.Row]:
    """Analyzed items that no alert row references yet."""
    return list(
        conn.execute(
            """
            SELECT i.* FROM items i
             WHERE i.analyzed_at IS NOT NULL
               AND NOT EXISTS (SELECT 1 FROM alerts a WHERE a.item_id = i.id)
             ORDER BY i.id ASC
             LIMIT ?
            """,
            (limit,),
        )
    )


def entity_history(conn: sqlite3.Connection, entity: str, limit: int = 20) -> List[sqlite3.Row]:
    """Past events for one entity - the payoff of storing entities normalized."""
    return list(
        conn.execute(
            """
            SELECT i.id, i.title, i.url, i.event_type, i.primary_layer,
                   i.impact_score, i.published_at, i.analyzed_at
              FROM items i
              JOIN item_entities e ON e.item_id = i.id
             WHERE e.name_lower = ?
             ORDER BY COALESCE(i.published_at, i.fetched_at) DESC
             LIMIT ?
            """,
            (entity.lower(), limit),
        )
    )


def list_signals(
    conn: sqlite3.Connection,
    limit: int = 50,
    offset: int = 0,
    layer: Optional[str] = None,
    event_type: Optional[str] = None,
    min_score: Optional[int] = None,
    entity: Optional[str] = None,
) -> List[sqlite3.Row]:
    """Analyzed items, newest first, for the dashboard and the read API."""
    where = ["i.analyzed_at IS NOT NULL"]
    args: List[Any] = []
    if layer:
        where.append("EXISTS (SELECT 1 FROM item_layers l WHERE l.item_id = i.id AND l.layer = ?)")
        args.append(layer)
    if event_type:
        where.append("i.event_type = ?")
        args.append(event_type)
    if min_score is not None:
        where.append("i.impact_score >= ?")
        args.append(min_score)
    if entity:
        where.append(
            "EXISTS (SELECT 1 FROM item_entities e WHERE e.item_id = i.id AND e.name_lower = ?)"
        )
        args.append(entity.lower())
    args.extend([limit, offset])
    return list(
        conn.execute(
            f"""
            SELECT i.* FROM items i
             WHERE {' AND '.join(where)}
             ORDER BY COALESCE(i.published_at, i.fetched_at) DESC, i.id DESC
             LIMIT ? OFFSET ?
            """,
            tuple(args),
        )
    )


def layer_counts(conn: sqlite3.Connection, since_hours: int = 168) -> Dict[str, int]:
    """Analyzed items per layer over a window - the dashboard's layer tiles."""
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=since_hours)).isoformat(
        timespec="seconds"
    )
    rows = conn.execute(
        """
        SELECT l.layer AS layer, COUNT(*) AS n
          FROM item_layers l JOIN items i ON i.id = l.item_id
         WHERE i.analyzed_at >= ?
         GROUP BY l.layer
        """,
        (cutoff,),
    ).fetchall()
    counts = {layer.value: 0 for layer in Layer}
    for row in rows:
        counts[row["layer"]] = int(row["n"])
    return counts


def top_entities(conn: sqlite3.Connection, limit: int = 10, since_hours: int = 168) -> List[Dict[str, Any]]:
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=since_hours)).isoformat(
        timespec="seconds"
    )
    rows = conn.execute(
        """
        SELECT e.name AS name, COUNT(*) AS n, MAX(i.impact_score) AS peak
          FROM item_entities e JOIN items i ON i.id = e.item_id
         WHERE i.analyzed_at >= ?
         GROUP BY e.name_lower
         ORDER BY n DESC, peak DESC
         LIMIT ?
        """,
        (cutoff, limit),
    ).fetchall()
    return [{"name": r["name"], "mentions": int(r["n"]), "peak_score": r["peak"]} for r in rows]


# --------------------------------------------------------------------------
# feed state (conditional GET)
# --------------------------------------------------------------------------


def get_feed_state(conn: sqlite3.Connection, name: str) -> Optional[sqlite3.Row]:
    return conn.execute("SELECT * FROM feed_state WHERE name = ?", (name,)).fetchone()


def save_feed_state(
    conn: sqlite3.Connection,
    name: str,
    url: str,
    *,
    etag: Optional[str] = None,
    last_modified: Optional[str] = None,
    status: str = "ok",
    failed: bool = False,
) -> None:
    """Remember validators so the next fetch can be a conditional GET."""
    previous = get_feed_state(conn, name)
    failures = (int(previous["consecutive_failures"]) if previous else 0) + 1 if failed else 0
    conn.execute(
        """
        INSERT INTO feed_state
            (name, url, etag, last_modified, last_fetched_at, last_status, consecutive_failures)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (name) DO UPDATE SET
            url = excluded.url,
            etag = COALESCE(excluded.etag, feed_state.etag),
            last_modified = COALESCE(excluded.last_modified, feed_state.last_modified),
            last_fetched_at = excluded.last_fetched_at,
            last_status = excluded.last_status,
            consecutive_failures = excluded.consecutive_failures
        """,
        (name, url, etag, last_modified, utcnow(), status, failures),
    )
    conn.commit()


def feed_states(conn: sqlite3.Connection) -> List[sqlite3.Row]:
    return list(conn.execute("SELECT * FROM feed_state ORDER BY name"))


# --------------------------------------------------------------------------
# watchlists
# --------------------------------------------------------------------------


def add_watchlist(conn: sqlite3.Connection, watchlist: Watchlist) -> int:
    cur = conn.execute(
        """
        INSERT INTO watchlists
            (user_id, keywords, layers, threshold, channel, email, phone, active, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            watchlist.user_id,
            json.dumps(watchlist.keywords),
            json.dumps([layer.value for layer in watchlist.layers]),
            watchlist.threshold,
            watchlist.channel.value,
            watchlist.email,
            watchlist.phone,
            1 if watchlist.active else 0,
            utcnow(),
        ),
    )
    conn.commit()
    return int(cur.lastrowid)


def _row_to_watchlist(row: sqlite3.Row) -> Watchlist:
    return Watchlist(
        id=row["id"],
        user_id=row["user_id"],
        keywords=json.loads(row["keywords"]),
        layers=[Layer(v) for v in json.loads(row["layers"])],
        threshold=row["threshold"],
        channel=Channel(row["channel"]),
        email=row["email"],
        phone=row["phone"],
        active=bool(row["active"]),
    )


def active_watchlists(conn: sqlite3.Connection) -> List[Watchlist]:
    rows = conn.execute("SELECT * FROM watchlists WHERE active = 1 ORDER BY id").fetchall()
    return [_row_to_watchlist(r) for r in rows]


def all_watchlists(conn: sqlite3.Connection) -> List[Watchlist]:
    rows = conn.execute("SELECT * FROM watchlists ORDER BY id").fetchall()
    return [_row_to_watchlist(r) for r in rows]


def get_watchlist(conn: sqlite3.Connection, watchlist_id: int) -> Optional[Watchlist]:
    row = conn.execute("SELECT * FROM watchlists WHERE id = ?", (watchlist_id,)).fetchone()
    return _row_to_watchlist(row) if row else None


def deactivate_watchlist(conn: sqlite3.Connection, watchlist_id: int) -> bool:
    cur = conn.execute("UPDATE watchlists SET active = 0 WHERE id = ?", (watchlist_id,))
    conn.commit()
    return cur.rowcount > 0


# --------------------------------------------------------------------------
# alerts
# --------------------------------------------------------------------------


def record_alert(
    conn: sqlite3.Connection,
    *,
    item_id: int,
    watchlist_id: int,
    user_id: str,
    channel: str,
    subject: str,
    body: str,
    status: str,
    provider_ref: Optional[str] = None,
    error: Optional[str] = None,
    sent: bool = False,
) -> Optional[int]:
    """Write an alert row. Returns None when this (item, watchlist) pair already exists."""
    cur = conn.execute(
        """
        INSERT OR IGNORE INTO alerts
            (item_id, watchlist_id, user_id, channel, subject, body, status,
             provider_ref, error, created_at, sent_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            item_id,
            watchlist_id,
            user_id,
            channel,
            subject,
            body,
            status,
            provider_ref,
            error,
            utcnow(),
            utcnow() if sent else None,
        ),
    )
    conn.commit()
    return int(cur.lastrowid) if cur.rowcount else None


def already_alerted(conn: sqlite3.Connection, item_id: int, watchlist_id: int) -> bool:
    row = conn.execute(
        "SELECT 1 FROM alerts WHERE item_id = ? AND watchlist_id = ?",
        (item_id, watchlist_id),
    ).fetchone()
    return row is not None


def last_sent_at(conn: sqlite3.Connection, user_id: str) -> Optional[datetime]:
    row = conn.execute(
        """
        SELECT MAX(sent_at) AS last FROM alerts
         WHERE user_id = ? AND sent_at IS NOT NULL AND status IN (?, ?)
        """,
        (user_id, *SENT_STATUSES),
    ).fetchone()
    if not row or not row["last"]:
        return None
    return datetime.fromisoformat(row["last"])


def within_rate_limit(
    conn: sqlite3.Connection, user_id: str, window_seconds: int, now: Optional[datetime] = None
) -> bool:
    """True when this user may receive another alert right now."""
    if window_seconds <= 0:
        return True
    last = last_sent_at(conn, user_id)
    if last is None:
        return True
    now = now or datetime.now(timezone.utc)
    return now - last >= timedelta(seconds=window_seconds)


def alerts_sent_since(
    conn: sqlite3.Connection, user_id: str, since: datetime
) -> int:
    row = conn.execute(
        """
        SELECT COUNT(*) AS n FROM alerts
         WHERE user_id = ? AND sent_at IS NOT NULL AND sent_at >= ? AND status IN (?, ?)
        """,
        (user_id, since.isoformat(timespec="seconds"), *SENT_STATUSES),
    ).fetchone()
    return int(row["n"])


def within_daily_cap(
    conn: sqlite3.Connection, user_id: str, cap: int, now: Optional[datetime] = None
) -> bool:
    """True while this user is under the rolling 24h ceiling. 0 disables the cap."""
    if cap <= 0:
        return True
    now = now or datetime.now(timezone.utc)
    return alerts_sent_since(conn, user_id, now - timedelta(hours=24)) < cap


def recent_alerts(conn: sqlite3.Connection, limit: int = 20) -> List[sqlite3.Row]:
    return list(
        conn.execute(
            """
            SELECT a.*, i.title, i.url FROM alerts a
              JOIN items i ON i.id = a.item_id
             ORDER BY a.id DESC LIMIT ?
            """,
            (limit,),
        )
    )


def stats(conn: sqlite3.Connection) -> Dict[str, Any]:
    def scalar(sql: str, args: Iterable[Any] = ()) -> int:
        return int(conn.execute(sql, tuple(args)).fetchone()[0])

    return {
        "items": scalar("SELECT COUNT(*) FROM items"),
        "analyzed": scalar("SELECT COUNT(*) FROM items WHERE analyzed_at IS NOT NULL"),
        "pending": scalar(
            "SELECT COUNT(*) FROM items WHERE analyzed_at IS NULL AND analysis_attempts < ?",
            (MAX_ANALYSIS_ATTEMPTS,),
        ),
        "abandoned": scalar(
            "SELECT COUNT(*) FROM items WHERE analyzed_at IS NULL AND analysis_attempts >= ?",
            (MAX_ANALYSIS_ATTEMPTS,),
        ),
        "watchlists": scalar("SELECT COUNT(*) FROM watchlists WHERE active = 1"),
        "alerts_sent": scalar(
            "SELECT COUNT(*) FROM alerts WHERE status IN ('sent', 'console')"
        ),
        "alerts_rate_limited": scalar("SELECT COUNT(*) FROM alerts WHERE status = 'rate_limited'"),
        "alerts_capped": scalar("SELECT COUNT(*) FROM alerts WHERE status = 'capped'"),
        "alerts_failed": scalar("SELECT COUNT(*) FROM alerts WHERE status = 'failed'"),
    }
