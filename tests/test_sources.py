"""Feed ingestion normalizes entries and never raises on a bad feed."""

from __future__ import annotations

import pytest

from ai_market import sources

SAMPLE_FEED = """<?xml version="1.0"?>
<rss version="2.0"><channel>
  <title>Test Feed</title>
  <item>
    <title>US expands chip export controls</title>
    <link>https://example.com/a</link>
    <description>&lt;p&gt;New licence rules cover &lt;b&gt;accelerators&lt;/b&gt;.&lt;/p&gt;</description>
    <pubDate>Fri, 29 Aug 2026 10:00:00 GMT</pubDate>
  </item>
  <item>
    <title>Untitled link only</title>
    <link>https://example.com/b</link>
  </item>
</channel></rss>
"""


def test_strip_html_unescapes_and_collapses_whitespace():
    assert sources.strip_html("<p>Hello &amp;  <b>world</b></p>") == "Hello & world"


def test_content_hash_is_stable_and_content_sensitive():
    assert sources.content_hash("t", "s") == sources.content_hash("t", "s")
    assert sources.content_hash("t", "s") != sources.content_hash("t", "s2")


def test_fetch_feed_normalizes_entries(tmp_path, monkeypatch):
    feed_file = tmp_path / "feed.xml"
    feed_file.write_text(SAMPLE_FEED)

    items = sources.fetch_feed("test", str(feed_file))

    assert len(items) == 2
    first = items[0]
    assert first.source == "test"
    assert first.url == "https://example.com/a"
    assert first.summary == "New licence rules cover accelerators."
    assert first.published_at is not None
    assert first.content_hash


def test_fetch_feed_respects_the_limit(tmp_path):
    feed_file = tmp_path / "feed.xml"
    feed_file.write_text(SAMPLE_FEED)
    assert len(sources.fetch_feed("test", str(feed_file), limit=1)) == 1


def test_unreachable_feed_returns_empty_rather_than_raising(tmp_path):
    assert sources.fetch_feed("missing", str(tmp_path / "nope.xml")) == []


def test_malformed_feed_returns_empty(tmp_path):
    bad = tmp_path / "bad.xml"
    bad.write_text("not xml at all <<<")
    assert sources.fetch_feed("bad", str(bad)) == []


def test_parse_feed_args():
    assert sources.parse_feed_args(["a=https://x/1", "b=https://x/2"]) == {
        "a": "https://x/1",
        "b": "https://x/2",
    }
    with pytest.raises(ValueError):
        sources.parse_feed_args(["nourl"])


def test_default_feeds_are_well_formed():
    assert sources.DEFAULT_FEEDS
    assert all(url.startswith("https://") for url in sources.DEFAULT_FEEDS.values())
