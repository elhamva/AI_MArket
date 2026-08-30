"""Pipeline orchestration: ingest -> analyze -> dispatch.

Each stage is independently runnable and idempotent, so a failed run can be
re-run without duplicating work or re-sending alerts.
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from . import db, sources
from .agents.impact_analyzer import AnalyzerConfigError, AnalyzerError, ImpactAnalyzer
from .agents.impact_analyzer import Analyzer as AnalyzerProtocol
from .alerts.copy import ComplianceError, build_alert_copy
from .alerts.dispatcher import AlertDispatcher, DispatchResult
from .config import Settings, get_settings
from .models import Item

logger = logging.getLogger(__name__)


@dataclass
class RunReport:
    ingested: int = 0
    analyzed: int = 0
    analysis_errors: int = 0
    dispatched: List[DispatchResult] = field(default_factory=list)

    @property
    def sent(self) -> int:
        return sum(1 for r in self.dispatched if r.delivered)

    @property
    def rate_limited(self) -> int:
        return sum(1 for r in self.dispatched if r.status == "rate_limited")

    @property
    def capped(self) -> int:
        return sum(1 for r in self.dispatched if r.status == "capped")

    @property
    def failed(self) -> int:
        return sum(1 for r in self.dispatched if r.status == "failed")

    def summary(self) -> str:
        return (
            f"ingested={self.ingested} analyzed={self.analyzed} "
            f"analysis_errors={self.analysis_errors} sent={self.sent} "
            f"rate_limited={self.rate_limited} capped={self.capped} failed={self.failed}"
        )

    def as_dict(self) -> Dict[str, int]:
        """The run's numbers, for /healthz and the metrics endpoint."""
        return {
            "ingested": self.ingested,
            "analyzed": self.analyzed,
            "analysis_errors": self.analysis_errors,
            "sent": self.sent,
            "rate_limited": self.rate_limited,
            "capped": self.capped,
            "failed": self.failed,
            "evaluated": len(self.dispatched),
        }


def ingest(
    conn: sqlite3.Connection,
    feeds: Optional[Dict[str, str]] = None,
    limit_per_feed: int = 25,
) -> int:
    """Fetch feeds and store new items. Returns the count of genuinely new items."""
    new = 0
    for item in sources.fetch_all(feeds, limit_per_feed=limit_per_feed, conn=conn):
        if db.upsert_item(conn, item) is not None:
            new += 1
    logger.info("ingested %d new items", new)
    return new


def analyze(
    conn: sqlite3.Connection,
    analyzer: Optional[AnalyzerProtocol] = None,
    limit: int = 50,
    settings: Optional[Settings] = None,
) -> tuple[int, int]:
    """Run the impact analyzer over unanalyzed items. Returns (analyzed, errors)."""
    settings = settings or get_settings()
    analyzer = analyzer or ImpactAnalyzer(settings=settings)
    model = getattr(analyzer, "model", settings.model)

    analyzed = errors = 0
    for row in db.unanalyzed_items(conn, limit=limit):
        item: Item = db.row_to_item(row)
        try:
            analysis = analyzer.analyze(item)
        except AnalyzerConfigError:
            # Misconfiguration affects every item - stop rather than log it N times.
            raise
        except AnalyzerError as exc:
            # Count the attempt so an item that can never be analyzed - a dead
            # link, a body the model always refuses - eventually stops being
            # picked up instead of consuming budget on every future run.
            attempts = db.record_analysis_failure(conn, int(row["id"]), str(exc))
            if attempts >= db.MAX_ANALYSIS_ATTEMPTS:
                logger.error(
                    "giving up on %s after %d failed attempts: %s", item.url, attempts, exc
                )
            else:
                logger.warning("analysis failed for %s (attempt %d): %s", item.url, attempts, exc)
            errors += 1
            continue
        # Generated once here so the stored copy is exactly what gets sent.
        try:
            copy = build_alert_copy(analysis, item)
        except ComplianceError as exc:
            # Store the analysis anyway; the dispatcher re-checks and will hold
            # the alert rather than send copy that reads as advice.
            logger.error("compliance guard rejected copy for %s: %s", item.url, exc)
            copy = ""
        db.save_analysis(conn, int(row["id"]), analysis, copy, model)
        analyzed += 1
    logger.info("analyzed %d items (%d errors)", analyzed, errors)
    return analyzed, errors


def dispatch(
    conn: sqlite3.Connection,
    dispatcher: Optional[AlertDispatcher] = None,
    limit: int = 100,
    settings: Optional[Settings] = None,
) -> List[DispatchResult]:
    dispatcher = dispatcher or AlertDispatcher(settings=settings or get_settings())
    return dispatcher.dispatch_pending(conn, limit=limit)


def run(
    conn: sqlite3.Connection,
    feeds: Optional[Dict[str, str]] = None,
    analyzer: Optional[AnalyzerProtocol] = None,
    dispatcher: Optional[AlertDispatcher] = None,
    settings: Optional[Settings] = None,
    limit: int = 50,
) -> RunReport:
    settings = settings or get_settings()
    report = RunReport()
    report.ingested = ingest(conn, feeds)
    report.analyzed, report.analysis_errors = analyze(
        conn, analyzer=analyzer, limit=limit, settings=settings
    )
    report.dispatched = dispatch(conn, dispatcher=dispatcher, settings=settings)
    logger.info("run complete: %s", report.summary())
    return report
