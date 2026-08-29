"""Ingestion: pull items from RSS/Atom feeds and normalize them.

Feeds are the cheapest useful signal source and need no API keys. Add your own
with ``--feed NAME=URL``; the rest of the pipeline does not care where an item
came from.
"""

from __future__ import annotations

import hashlib
import html
import logging
import re
from typing import Dict, Iterable, List, Optional

import feedparser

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


def fetch_feed(name: str, url: str, limit: int = 25, max_chars: int = 4000) -> List[Item]:
    """Fetch one feed. Network and parse failures yield an empty list, not an exception."""
    try:
        parsed = feedparser.parse(url)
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
    feeds: Optional[Dict[str, str]] = None, limit_per_feed: int = 25
) -> List[Item]:
    feeds = feeds if feeds is not None else DEFAULT_FEEDS
    items: List[Item] = []
    for name, url in feeds.items():
        items.extend(fetch_feed(name, url, limit=limit_per_feed))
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
