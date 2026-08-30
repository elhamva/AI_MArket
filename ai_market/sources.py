"""Ingestion: pull items from RSS/Atom feeds and normalize them.

Feeds are the cheapest useful signal source and need no API keys. Add your own
with ``--feed NAME=URL``; the rest of the pipeline does not care where an item
came from.

Production notes
----------------
* HTTP is done with ``requests`` and an explicit timeout rather than handing a
  URL to feedparser, which has no timeout and will hang a run indefinitely on a
  feed host that accepts the connection and then stalls.
* Fetches are conditional. Stored ETag / Last-Modified validators turn an
  unchanged feed into a 304 with no body, which is both faster and the polite
  way to poll someone else's server every 15 minutes.
* A feed that fails is logged and skipped. One dead host must not stop the run.
"""

from __future__ import annotations

import hashlib
import html
import logging
import re
import sqlite3
from typing import Dict, Iterable, List, Optional, Tuple

import feedparser
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from . import db
from .config import Settings, get_settings
from .models import Item

logger = logging.getLogger(__name__)

#: Default feeds, chosen to cover all four layers plus regulatory activity.
DEFAULT_FEEDS: Dict[str, str] = {
    "techcrunch-ai": "https://techcrunch.com/category/artificial-intelligence/feed/",
    "ars-technica": "https://feeds.arstechnica.com/arstechnica/index",
    "the-verge": "https://www.theverge.com/rss/index.xml",
    "toms-hardware": "https://www.tomshardware.com/feeds/all",
    "federal-register-ai": (
        "https://www.federalregister.gov/api/v1/documents.rss"
        "?conditions%5Bterm%5D=artificial+intelligence"
    ),
    "federal-register-semiconductors": (
        "https://www.federalregister.gov/api/v1/documents.rss"
        "?conditions%5Bterm%5D=semiconductor"
    ),
}

_TAG_RE = re.compile(r"<[^>]+>")
#: Tags are replaced by a space, which can leave " ." where a tag hugged punctuation.
_SPACE_BEFORE_PUNCT_RE = re.compile(r"\s+([.,;:!?%)\]])")


def strip_html(raw: str) -> str:
    text = " ".join(html.unescape(_TAG_RE.sub(" ", raw or "")).split())
    return _SPACE_BEFORE_PUNCT_RE.sub(r"\1", text)


def content_hash(title: str, summary: str) -> str:
    return hashlib.sha256(f"{title}\n{summary}".encode("utf-8")).hexdigest()


def build_session(settings: Optional[Settings] = None) -> requests.Session:
    """A pooled session that retries throttling and 5xx at the transport layer."""
    settings = settings or get_settings()
    session = requests.Session()
    retry = Retry(
        total=2,
        backoff_factor=1.0,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset({"GET"}),
        raise_on_status=False,
        respect_retry_after_header=True,
    )
    adapter = HTTPAdapter(max_retries=retry, pool_maxsize=8)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.headers.update({"User-Agent": settings.user_agent, "Accept": "application/rss+xml, application/atom+xml, application/xml;q=0.9, */*;q=0.8"})
    return session


def _entry_to_item(entry: object, source: str, max_chars: int) -> Optional[Item]:
    get = getattr
    link = (get(entry, "link", "") or "").strip()
    title = strip_html(get(entry, "title", "") or "")
    if not link or not title:
        return None
    body = get(entry, "summary", "") or ""
    contents = get(entry, "content", None)
    if contents:
        body = contents[0].get("value", body) if isinstance(contents[0], dict) else body
    summary = strip_html(body)[:max_chars]
    published = get(entry, "published", None) or get(entry, "updated", None)
    return Item(
        source=source,
        url=link,
        title=title,
        summary=summary,
        published_at=published,
        content_hash=content_hash(title, summary),
    )


def _conditional_headers(conn: Optional[sqlite3.Connection], name: str) -> Dict[str, str]:
    if conn is None:
        return {}
    state = db.get_feed_state(conn, name)
    if state is None:
        return {}
    headers = {}
    if state["etag"]:
        headers["If-None-Match"] = state["etag"]
    if state["last_modified"]:
        headers["If-Modified-Since"] = state["last_modified"]
    return headers


def _http_fetch(
    name: str,
    url: str,
    conn: Optional[sqlite3.Connection],
    settings: Settings,
    session: Optional[requests.Session],
) -> Tuple[Optional[bytes], str]:
    """Fetch the feed body. Returns (body, status); body is None when there is nothing new."""
    own_session = session is None
    session = session or build_session(settings)
    try:
        response = session.get(
            url,
            headers=_conditional_headers(conn, name),
            timeout=settings.http_timeout,
        )
    except requests.RequestException as exc:
        logger.warning("feed %s unreachable: %s", name, exc)
        if conn is not None:
            db.save_feed_state(conn, name, url, status=f"error: {exc.__class__.__name__}", failed=True)
        return None, "error"
    finally:
        if own_session:
            session.close()

    if response.status_code == 304:
        logger.debug("feed %s unchanged (304)", name)
        if conn is not None:
            db.save_feed_state(conn, name, url, status="not_modified")
        return None, "not_modified"

    if response.status_code >= 400:
        logger.warning("feed %s returned %s", name, response.status_code)
        if conn is not None:
            db.save_feed_state(conn, name, url, status=f"http_{response.status_code}", failed=True)
        return None, f"http_{response.status_code}"

    if conn is not None:
        db.save_feed_state(
            conn,
            name,
            url,
            etag=response.headers.get("ETag"),
            last_modified=response.headers.get("Last-Modified"),
            status="ok",
        )
    return response.content, "ok"


def fetch_feed(
    name: str,
    url: str,
    limit: int = 25,
    max_chars: int = 4000,
    *,
    conn: Optional[sqlite3.Connection] = None,
    settings: Optional[Settings] = None,
    session: Optional[requests.Session] = None,
) -> List[Item]:
    """Fetch one feed. Network and parse failures yield an empty list, not an exception.

    Passing ``conn`` enables conditional GET; without it every fetch is a full one.
    A non-HTTP ``url`` (a local path, used by the tests and by ``--feed``) is
    handed straight to feedparser.
    """
    settings = settings or get_settings()

    if url.startswith(("http://", "https://")):
        body, _status = _http_fetch(name, url, conn, settings, session)
        if body is None:
            return []
        source: object = body
    else:
        source = url

    try:
        parsed = feedparser.parse(source)
    except Exception as exc:  # feedparser is broad about what it raises
        logger.warning("feed %s failed to parse: %s", name, exc)
        return []

    if getattr(parsed, "bozo", 0) and not parsed.entries:
        logger.warning("feed %s unavailable: %s", name, getattr(parsed, "bozo_exception", ""))
        return []

    items: List[Item] = []
    for entry in parsed.entries[:limit]:
        item = _entry_to_item(entry, name, max_chars)
        if item is not None:
            items.append(item)
    logger.info("feed %s: %d items", name, len(items))
    return items


def fetch_all(
    feeds: Optional[Dict[str, str]] = None,
    limit_per_feed: int = 25,
    *,
    conn: Optional[sqlite3.Connection] = None,
    settings: Optional[Settings] = None,
) -> List[Item]:
    feeds = feeds if feeds is not None else DEFAULT_FEEDS
    settings = settings or get_settings()
    items: List[Item] = []
    session = build_session(settings)
    try:
        for name, url in feeds.items():
            items.extend(
                fetch_feed(
                    name,
                    url,
                    limit=limit_per_feed,
                    conn=conn,
                    settings=settings,
                    session=session,
                )
            )
    finally:
        session.close()
    return items


def parse_feed_args(pairs: Iterable[str]) -> Dict[str, str]:
    """Turn ``NAME=URL`` CLI arguments into a feed mapping."""
    feeds: Dict[str, str] = {}
    for pair in pairs:
        name, _, url = pair.partition("=")
        if not url:
            raise ValueError(f"expected NAME=URL, got {pair!r}")
        feeds[name.strip()] = url.strip()
    return feeds
