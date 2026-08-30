"""The alert dispatcher.

Walks analyzed items that no alert references yet, checks them against every
active watchlist, and delivers the ones that match through the user's chosen
channel. Delivery policy lives here:

* one alert row per (item, watchlist) - the UNIQUE constraint makes re-runs
  idempotent, so a crashed run can simply be re-run;
* at most one alert per user per rate-limit window (1 hour by default).
  A suppressed alert is recorded with status ``rate_limited`` rather than
  retried later, so a user never receives an hour-old item as breaking news;
* a hard ceiling per user per rolling 24 hours, recorded as ``capped``. SMS
  bills per message, so this is what stops an unusually loud news day from
  turning into an unbudgeted invoice.

Both limits are checked before a channel is touched, so a suppressed alert
costs nothing.
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Dict, List, Optional

from .. import db
from ..config import Settings, get_settings
from ..models import Channel, ImpactAnalysis, Item, Watchlist
from .channels import DeliveryResult, build_channels
from .channels.base import Channel as DeliveryChannel
from .copy import ComplianceError, build_alert_copy, build_email_body, build_sms_body, build_subject
from .matcher import match_watchlist

logger = logging.getLogger(__name__)


@dataclass
class DispatchResult:
    item_id: int
    watchlist_id: int
    user_id: str
    status: str  # sent | console | failed | rate_limited | capped | skipped
    reason: str = ""

    @property
    def delivered(self) -> bool:
        return self.status in db.SENT_STATUSES


def _analysis_from_row(row: sqlite3.Row) -> Optional[ImpactAnalysis]:
    raw = row["analysis_json"]
    if not raw:
        return None
    try:
        return ImpactAnalysis.model_validate_json(raw)
    except ValueError as exc:
        logger.warning("item %s has unreadable analysis_json: %s", row["id"], exc)
        return None


class AlertDispatcher:
    def __init__(
        self,
        settings: Optional[Settings] = None,
        channels: Optional[Dict[str, DeliveryChannel]] = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.channels = channels or build_channels(self.settings)

    # -- delivery -------------------------------------------------------

    def _recipients(self, watchlist: Watchlist) -> List[tuple[str, str]]:
        """[(channel_kind, address)] for the watchlist's configured channel."""
        wanted: List[tuple[str, str]] = []
        if watchlist.channel in (Channel.EMAIL, Channel.BOTH) and watchlist.email:
            wanted.append(("email", watchlist.email))
        if watchlist.channel in (Channel.SMS, Channel.BOTH) and watchlist.phone:
            wanted.append(("sms", watchlist.phone))
        return wanted

    def _deliver(
        self, watchlist: Watchlist, item: Item, analysis: ImpactAnalysis, copy: str
    ) -> tuple[DeliveryResult, str, str]:
        """Send on every configured channel. Returns (result, subject, body)."""
        recipients = self._recipients(watchlist)
        subject = build_subject(analysis)
        email_body = build_email_body(analysis, item, copy)
        sms_body = build_sms_body(copy, item)

        if not recipients:
            return (
                DeliveryResult(False, "failed", error="watchlist has no address for its channel"),
                subject,
                email_body,
            )

        results: List[DeliveryResult] = []
        for kind, address in recipients:
            body = sms_body if kind == "sms" else email_body
            channel = self.channels[kind]
            result = channel.send(to=address, subject=subject, body=body)
            if not result.ok:
                logger.warning(
                    "delivery failed for user=%s channel=%s: %s",
                    watchlist.user_id,
                    kind,
                    result.error,
                )
            results.append(result)

        delivered = [r for r in results if r.ok]
        if delivered:
            # 'console' only when every successful send was a console send.
            status = "console" if all(r.status == "console" for r in delivered) else "sent"
            errors = "; ".join(r.error for r in results if r.error) or None
            return (
                DeliveryResult(True, status, provider_ref=delivered[0].provider_ref, error=errors),
                subject,
                email_body,
            )
        errors = "; ".join(r.error or "unknown error" for r in results)
        return DeliveryResult(False, "failed", error=errors), subject, email_body

    # -- delivery policy ------------------------------------------------

    def _suppression(
        self, conn: sqlite3.Connection, watchlist: Watchlist, now: datetime
    ) -> Optional[tuple[str, str]]:
        """(status, reason) when this user must not be alerted now, else None."""
        if not db.within_rate_limit(conn, watchlist.user_id, self.settings.rate_limit_seconds, now):
            return (
                "rate_limited",
                f"user already alerted within {self.settings.rate_limit_seconds}s",
            )
        if not db.within_daily_cap(conn, watchlist.user_id, self.settings.daily_alert_cap, now):
            return (
                "capped",
                f"user hit the {self.settings.daily_alert_cap}/24h alert ceiling",
            )
        return None

    # -- main loop ------------------------------------------------------

    def dispatch_item(
        self,
        conn: sqlite3.Connection,
        item: Item,
        analysis: ImpactAnalysis,
        watchlists: Optional[List[Watchlist]] = None,
        now: Optional[datetime] = None,
    ) -> List[DispatchResult]:
        assert item.id is not None, "item must be persisted before dispatch"
        watchlists = watchlists if watchlists is not None else db.active_watchlists(conn)
        now = now or datetime.now(timezone.utc)
        results: List[DispatchResult] = []

        for watchlist in watchlists:
            assert watchlist.id is not None
            if db.already_alerted(conn, item.id, watchlist.id):
                continue

            decision = match_watchlist(watchlist, analysis, item)
            if not decision:
                results.append(
                    DispatchResult(item.id, watchlist.id, watchlist.user_id, "skipped", decision.reason)
                )
                continue

            try:
                copy = build_alert_copy(analysis, item)
            except ComplianceError as exc:
                # Never send copy that reads as advice; record why it was held.
                logger.error("compliance guard blocked alert for item %s: %s", item.id, exc)
                db.record_alert(
                    conn,
                    item_id=item.id,
                    watchlist_id=watchlist.id,
                    user_id=watchlist.user_id,
                    channel=watchlist.channel.value,
                    subject="",
                    body="",
                    status="failed",
                    error=str(exc),
                )
                results.append(
                    DispatchResult(
                        item.id, watchlist.id, watchlist.user_id, "failed", "blocked by compliance guard"
                    )
                )
                continue

            suppressed = self._suppression(conn, watchlist, now)
            if suppressed is not None:
                status, reason = suppressed
                db.record_alert(
                    conn,
                    item_id=item.id,
                    watchlist_id=watchlist.id,
                    user_id=watchlist.user_id,
                    channel=watchlist.channel.value,
                    subject="",
                    body=copy,
                    status=status,
                )
                results.append(
                    DispatchResult(item.id, watchlist.id, watchlist.user_id, status, reason)
                )
                continue

            result, subject, body = self._deliver(watchlist, item, analysis, copy)
            db.record_alert(
                conn,
                item_id=item.id,
                watchlist_id=watchlist.id,
                user_id=watchlist.user_id,
                channel=watchlist.channel.value,
                subject=subject,
                body=body,
                status=result.status,
                provider_ref=result.provider_ref,
                error=result.error,
                sent=result.ok,
            )
            results.append(
                DispatchResult(
                    item.id, watchlist.id, watchlist.user_id, result.status, decision.reason
                )
            )

        return results

    def dispatch_pending(
        self, conn: sqlite3.Connection, limit: int = 100, now: Optional[datetime] = None
    ) -> List[DispatchResult]:
        watchlists = db.active_watchlists(conn)
        if not watchlists:
            logger.info("no active watchlists; nothing to dispatch")
            return []

        results: List[DispatchResult] = []
        for row in db.analyzed_items_without_alerts(conn, limit=limit):
            analysis = _analysis_from_row(row)
            if analysis is None:
                continue
            results.extend(
                self.dispatch_item(conn, db.row_to_item(row), analysis, watchlists=watchlists, now=now)
            )
        return results
