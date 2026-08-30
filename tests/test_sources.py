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


# -- HTTP ingestion --------------------------------------------------------
#
# feedparser is never handed a URL: it has no timeout, so a feed host that
# accepts the connection and stalls would hang the run forever. These tests pin
# that the fetch goes through requests, with a timeout and conditional headers.


class FakeResponse:
    def __init__(self, status_code=200, content=b"", headers=None):
        self.status_code = status_code
        self.content = content
        self.headers = headers or {}


class FakeSession:
    """Records the requests a fetch makes and replays scripted responses."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests = []

    def get(self, url, headers=None, timeout=None):
        self.requests.append({"url": url, "headers": headers or {}, "timeout": timeout})
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    def close(self):
        pass


def _settings(**overrides):
    from ai_market.config import Settings

    return Settings(**{"http_timeout": 7.5, **overrides})


def test_an_http_feed_is_fetched_with_a_timeout():
    session = FakeSession(FakeResponse(content=SAMPLE_FEED.encode()))

    items = sources.fetch_feed("test", "https://example.com/rss", settings=_settings(), session=session)

    assert len(items) == 2
    assert session.requests[0]["timeout"] == 7.5
    assert session.requests[0]["url"] == "https://example.com/rss"


def test_stored_validators_become_conditional_headers(conn):
    from ai_market import db

    db.save_feed_state(conn, "test", "https://example.com/rss", etag='W/"v1"', last_modified="Fri, 29 Aug 2026 10:00:00 GMT")
    session = FakeSession(FakeResponse(content=SAMPLE_FEED.encode()))

    sources.fetch_feed("test", "https://example.com/rss", conn=conn, settings=_settings(), session=session)

    headers = session.requests[0]["headers"]
    assert headers["If-None-Match"] == 'W/"v1"'
    assert headers["If-Modified-Since"] == "Fri, 29 Aug 2026 10:00:00 GMT"


def test_a_304_yields_no_items_and_does_not_parse(conn):
    from ai_market import db

    session = FakeSession(FakeResponse(status_code=304))

    assert sources.fetch_feed("test", "https://example.com/rss", conn=conn, settings=_settings(), session=session) == []
    assert db.get_feed_state(conn, "test")["last_status"] == "not_modified"


def test_new_validators_are_stored_for_next_time(conn):
    from ai_market import db

    session = FakeSession(
        FakeResponse(content=SAMPLE_FEED.encode(), headers={"ETag": 'W/"v2"', "Last-Modified": "Sat, 30 Aug 2026 10:00:00 GMT"})
    )

    sources.fetch_feed("test", "https://example.com/rss", conn=conn, settings=_settings(), session=session)

    state = db.get_feed_state(conn, "test")
    assert state["etag"] == 'W/"v2"'
    assert state["last_status"] == "ok"


def test_an_http_error_is_recorded_and_yields_no_items(conn):
    from ai_market import db

    session = FakeSession(FakeResponse(status_code=503))

    assert sources.fetch_feed("test", "https://example.com/rss", conn=conn, settings=_settings(), session=session) == []
    assert db.get_feed_state(conn, "test")["last_status"] == "http_503"
    assert db.get_feed_state(conn, "test")["consecutive_failures"] == 1


def test_a_network_failure_is_recorded_and_yields_no_items(conn):
    import requests

    from ai_market import db

    session = FakeSession(requests.ConnectTimeout("timed out"))

    assert sources.fetch_feed("test", "https://example.com/rss", conn=conn, settings=_settings(), session=session) == []
    assert "error" in db.get_feed_state(conn, "test")["last_status"]


def test_one_dead_feed_does_not_stop_the_others(conn, monkeypatch):
    import requests

    responses = {
        "https://example.com/dead": requests.ConnectTimeout("timed out"),
        "https://example.com/live": FakeResponse(content=SAMPLE_FEED.encode()),
    }

    class RoutingSession(FakeSession):
        def get(self, url, headers=None, timeout=None):
            self.requests.append({"url": url, "headers": headers or {}, "timeout": timeout})
            response = responses[url]
            if isinstance(response, Exception):
                raise response
            return response

    monkeypatch.setattr(sources, "build_session", lambda settings=None: RoutingSession())

    items = sources.fetch_all(
        {"dead": "https://example.com/dead", "live": "https://example.com/live"},
        conn=conn,
        settings=_settings(),
    )

    assert len(items) == 2
    assert {item.source for item in items} == {"live"}


def test_the_session_sends_a_user_agent():
    session = sources.build_session(_settings(user_agent="ai-market-test/1.0"))
    try:
        assert session.headers["User-Agent"] == "ai-market-test/1.0"
    finally:
        session.close()
