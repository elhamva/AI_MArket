"""End-to-end: feed file -> impact analysis -> alert, with stubs at both edges."""

from __future__ import annotations

import pytest

from ai_market import db, pipeline
from ai_market.alerts.dispatcher import AlertDispatcher
from ai_market.models import EventType, Layer
from tests.conftest import RecordingChannel, make_analysis, make_watchlist

FEED = """<?xml version="1.0"?>
<rss version="2.0"><channel><title>Test</title>
  <item>
    <title>US expands Nvidia chip export controls</title>
    <link>https://example.com/regulatory</link>
    <description>New licence rules cover advanced accelerators.</description>
  </item>
  <item>
    <title>Startup launches an AI note taking app</title>
    <link>https://example.com/launch</link>
    <description>A new product went live today.</description>
  </item>
</channel></rss>
"""


class StubAnalyzer:
    """Returns a canned analysis per URL, standing in for the Claude call."""

    model = "stub-model"

    def __init__(self, by_url):
        self.by_url = by_url
        self.seen = []

    def analyze(self, item):
        self.seen.append(item.url)
        return self.by_url[item.url]


def _feed(tmp_path):
    path = tmp_path / "feed.xml"
    path.write_text(FEED)
    return {"test": str(path)}


def _analyzer():
    return StubAnalyzer(
        {
            "https://example.com/regulatory": make_analysis(),
            "https://example.com/launch": make_analysis(
                event_type=EventType.PRODUCT_LAUNCH,
                entities=[],
                layers=[Layer.APPLICATIONS],
                summary="A startup released a note taking app.",
                impact_score=15,
            ),
        }
    )


def test_full_run_alerts_only_on_the_market_relevant_item(conn, settings, tmp_path):
    db.add_watchlist(conn, make_watchlist())
    email = RecordingChannel()
    dispatcher = AlertDispatcher(settings=settings, channels={"email": email, "sms": RecordingChannel()})

    report = pipeline.run(
        conn,
        feeds=_feed(tmp_path),
        analyzer=_analyzer(),
        dispatcher=dispatcher,
        settings=settings,
    )

    assert report.ingested == 2
    assert report.analyzed == 2
    assert report.analysis_errors == 0
    assert report.sent == 1
    assert len(email.sent) == 1
    assert "Nvidia - regulatory action - hardware." in email.sent[0]["body"]


def test_rerunning_ingests_nothing_and_sends_nothing_new(conn, settings, tmp_path):
    db.add_watchlist(conn, make_watchlist())
    email = RecordingChannel()
    dispatcher = AlertDispatcher(settings=settings, channels={"email": email, "sms": RecordingChannel()})
    feeds = _feed(tmp_path)

    pipeline.run(conn, feeds=feeds, analyzer=_analyzer(), dispatcher=dispatcher, settings=settings)
    second = pipeline.run(conn, feeds=feeds, analyzer=_analyzer(), dispatcher=dispatcher, settings=settings)

    assert second.ingested == 0
    assert second.analyzed == 0
    assert second.sent == 0
    assert len(email.sent) == 1


def test_analysis_is_stored_for_later_pattern_analysis(conn, settings, tmp_path):
    pipeline.run(conn, feeds=_feed(tmp_path), analyzer=_analyzer(), settings=settings)

    history = db.entity_history(conn, "Nvidia")
    assert len(history) == 1
    assert history[0]["event_type"] == "regulatory_action"
    assert history[0]["primary_layer"] == "hardware"

    stats = db.stats(conn)
    assert stats["items"] == 2 and stats["analyzed"] == 2


def test_analyzer_failures_are_counted_not_fatal(conn, settings, tmp_path):
    from ai_market.agents.impact_analyzer import AnalyzerError

    class FailingAnalyzer:
        model = "stub"

        def analyze(self, item):
            raise AnalyzerError("upstream unavailable")

    report = pipeline.run(conn, feeds=_feed(tmp_path), analyzer=FailingAnalyzer(), settings=settings)

    assert report.ingested == 2
    assert report.analyzed == 0
    assert report.analysis_errors == 2
    assert db.stats(conn)["analyzed"] == 0


def test_items_stay_pending_until_analysis_succeeds(conn, settings, tmp_path):
    from ai_market.agents.impact_analyzer import AnalyzerError

    class FlakyAnalyzer:
        model = "stub"

        def __init__(self):
            self.calls = 0

        def analyze(self, item):
            self.calls += 1
            if self.calls == 1:
                raise AnalyzerError("transient")
            return make_analysis()

    flaky = FlakyAnalyzer()
    pipeline.ingest(conn, _feed(tmp_path))
    pipeline.analyze(conn, analyzer=flaky, settings=settings)
    analyzed, errors = pipeline.analyze(conn, analyzer=flaky, settings=settings)

    assert (analyzed, errors) == (1, 0)
    assert db.stats(conn)["analyzed"] == 2


def test_no_watchlists_means_no_alerts(conn, settings, tmp_path):
    report = pipeline.run(conn, feeds=_feed(tmp_path), analyzer=_analyzer(), settings=settings)
    assert report.dispatched == []
    assert report.sent == 0


def test_config_errors_abort_the_run_instead_of_looping(conn, settings, tmp_path):
    """A misconfigured analyzer fails once, rather than logging per item."""
    from ai_market.agents.impact_analyzer import AnalyzerConfigError

    class MisconfiguredAnalyzer:
        model = "stub"

        def __init__(self):
            self.calls = 0

        def analyze(self, item):
            self.calls += 1
            raise AnalyzerConfigError("no credentials")

    analyzer = MisconfiguredAnalyzer()
    pipeline.ingest(conn, _feed(tmp_path))
    with pytest.raises(AnalyzerConfigError):
        pipeline.analyze(conn, analyzer=analyzer, settings=settings)

    assert analyzer.calls == 1


# -- the poisoned-item guard ----------------------------------------------


def test_an_item_that_always_fails_is_eventually_abandoned(conn, settings, tmp_path):
    """One unanalyzable item must not consume the analysis budget of every run."""
    from ai_market.agents.impact_analyzer import AnalyzerError

    class AlwaysFails:
        model = "stub"

        def __init__(self):
            self.calls = 0

        def analyze(self, item):
            self.calls += 1
            raise AnalyzerError("upstream said no")

    analyzer = AlwaysFails()
    pipeline.ingest(conn, _feed(tmp_path))

    for _ in range(db.MAX_ANALYSIS_ATTEMPTS + 2):
        pipeline.analyze(conn, analyzer=analyzer, settings=settings)

    # Two items, each tried exactly MAX_ANALYSIS_ATTEMPTS times, then dropped.
    assert analyzer.calls == 2 * db.MAX_ANALYSIS_ATTEMPTS
    assert db.stats(conn)["abandoned"] == 2
    assert db.stats(conn)["pending"] == 0


def test_a_failure_records_the_reason_for_debugging(conn, settings, tmp_path):
    from ai_market.agents.impact_analyzer import AnalyzerError

    class Failing:
        model = "stub"

        def analyze(self, item):
            raise AnalyzerError("upstream said no")

    pipeline.ingest(conn, _feed(tmp_path))
    pipeline.analyze(conn, analyzer=Failing(), settings=settings)

    row = db.unanalyzed_items(conn)[0]
    assert row["analysis_attempts"] == 1
    assert "upstream said no" in row["analysis_error"]


def test_the_report_summarizes_every_outcome(conn, settings, tmp_path):
    db.add_watchlist(conn, make_watchlist())
    report = pipeline.run(conn, feeds=_feed(tmp_path), analyzer=_analyzer(), settings=settings)

    assert report.as_dict()["ingested"] == 2
    assert "capped=" in report.summary()
    assert set(report.as_dict()) == {
        "ingested", "analyzed", "analysis_errors", "sent", "rate_limited", "capped", "failed", "evaluated",
    }
