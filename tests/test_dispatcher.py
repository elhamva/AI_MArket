"""Delivery policy: idempotency, rate limiting, channel routing, failure handling."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from ai_market import db
from ai_market.alerts.dispatcher import AlertDispatcher
from ai_market.models import Channel, EventType
from tests.conftest import RecordingChannel, make_analysis, make_item, make_watchlist


def _store(conn, item, analysis=None, copy="Nvidia - regulatory action - hardware. Something happened."):
    item_id = db.upsert_item(conn, item)
    if analysis is not None:
        db.save_analysis(conn, item_id, analysis, copy, "claude-opus-5")
    return item_id


def _dispatcher(settings, email=None, sms=None):
    email = email or RecordingChannel()
    sms = sms or RecordingChannel()
    return AlertDispatcher(settings=settings, channels={"email": email, "sms": sms}), email, sms


def test_matching_item_is_delivered(conn, settings, analysis, item, watchlist):
    _store(conn, item, analysis)
    db.add_watchlist(conn, watchlist)
    dispatcher, email, _ = _dispatcher(settings)

    results = dispatcher.dispatch_pending(conn)

    assert [r.status for r in results] == ["sent"]
    assert len(email.sent) == 1
    assert email.sent[0]["to"] == "ev@example.com"
    assert "not investment advice" in email.sent[0]["body"]
    assert db.stats(conn)["alerts_sent"] == 1


def test_dispatch_is_idempotent_across_runs(conn, settings, analysis, item, watchlist):
    _store(conn, item, analysis)
    db.add_watchlist(conn, watchlist)
    dispatcher, email, _ = _dispatcher(settings)

    dispatcher.dispatch_pending(conn)
    second = dispatcher.dispatch_pending(conn)

    assert second == []
    assert len(email.sent) == 1


def test_rate_limit_allows_one_alert_per_user_per_window(conn, settings, watchlist):
    analysis = make_analysis()
    _store(conn, make_item(url="https://example.com/1"), analysis)
    _store(conn, make_item(url="https://example.com/2"), analysis)
    db.add_watchlist(conn, watchlist)
    dispatcher, email, _ = _dispatcher(settings)

    results = dispatcher.dispatch_pending(conn)

    assert [r.status for r in results] == ["sent", "rate_limited"]
    assert len(email.sent) == 1


def test_rate_limit_lifts_after_the_window(conn, settings, watchlist):
    """Once the window passes, the next *new* item gets through.

    The item suppressed during the window stays suppressed - see
    test_suppressed_alert_is_recorded_and_not_resent.
    """
    analysis = make_analysis()
    _store(conn, make_item(url="https://example.com/1"), analysis)
    db.add_watchlist(conn, watchlist)
    dispatcher, email, _ = _dispatcher(settings)

    dispatcher.dispatch_pending(conn)
    assert len(email.sent) == 1

    _store(conn, make_item(url="https://example.com/2"), analysis)
    later = datetime.now(timezone.utc) + timedelta(hours=2)
    dispatcher.dispatch_pending(conn, now=later)

    assert len(email.sent) == 2


def test_rate_limit_is_per_user(conn, settings):
    analysis = make_analysis()
    _store(conn, make_item(url="https://example.com/1"), analysis)
    db.add_watchlist(conn, make_watchlist(user_id="ev", email="ev@example.com"))
    db.add_watchlist(conn, make_watchlist(user_id="sam", email="sam@example.com"))
    dispatcher, email, _ = _dispatcher(settings)

    results = dispatcher.dispatch_pending(conn)

    assert [r.status for r in results] == ["sent", "sent"]
    assert {m["to"] for m in email.sent} == {"ev@example.com", "sam@example.com"}


def test_suppressed_alert_is_recorded_and_not_resent(conn, settings, watchlist):
    analysis = make_analysis()
    _store(conn, make_item(url="https://example.com/1"), analysis)
    _store(conn, make_item(url="https://example.com/2"), analysis)
    db.add_watchlist(conn, watchlist)
    dispatcher, email, _ = _dispatcher(settings)

    dispatcher.dispatch_pending(conn)
    later = datetime.now(timezone.utc) + timedelta(hours=2)
    dispatcher.dispatch_pending(conn, now=later)

    statuses = [row["status"] for row in db.recent_alerts(conn)]
    assert sorted(statuses) == ["rate_limited", "sent"]
    assert len(email.sent) == 1


def test_non_alertable_event_is_skipped_not_sent(conn, settings, item, watchlist):
    _store(conn, item, make_analysis(event_type=EventType.PRODUCT_LAUNCH))
    db.add_watchlist(conn, watchlist)
    dispatcher, email, _ = _dispatcher(settings)

    results = dispatcher.dispatch_pending(conn)

    assert [r.status for r in results] == ["skipped"]
    assert email.sent == []


def test_both_channels_deliver_on_one_alert_row(conn, settings, analysis, item):
    _store(conn, item, analysis)
    db.add_watchlist(
        conn,
        make_watchlist(channel=Channel.BOTH, email="ev@example.com", phone="+15550001111"),
    )
    dispatcher, email, sms = _dispatcher(settings)

    results = dispatcher.dispatch_pending(conn)

    assert [r.status for r in results] == ["sent"]
    assert len(email.sent) == 1 and len(sms.sent) == 1
    assert len(sms.sent[0]["body"]) <= 320
    assert len(db.recent_alerts(conn)) == 1


def test_sms_only_watchlist_does_not_email(conn, settings, analysis, item):
    _store(conn, item, analysis)
    db.add_watchlist(conn, make_watchlist(channel=Channel.SMS, email=None, phone="+15550001111"))
    dispatcher, email, sms = _dispatcher(settings)

    dispatcher.dispatch_pending(conn)

    assert email.sent == [] and len(sms.sent) == 1


def test_provider_failure_is_recorded_and_not_counted_as_sent(conn, settings, analysis, item, watchlist):
    _store(conn, item, analysis)
    db.add_watchlist(conn, watchlist)
    dispatcher, _, _ = _dispatcher(settings, email=RecordingChannel(ok=False))

    results = dispatcher.dispatch_pending(conn)

    assert [r.status for r in results] == ["failed"]
    stats = db.stats(conn)
    assert stats["alerts_failed"] == 1 and stats["alerts_sent"] == 0


def test_failed_delivery_does_not_consume_the_rate_limit(conn, settings, watchlist):
    analysis = make_analysis()
    _store(conn, make_item(url="https://example.com/1"), analysis)
    _store(conn, make_item(url="https://example.com/2"), analysis)
    db.add_watchlist(conn, watchlist)
    failing = RecordingChannel(ok=False)
    dispatcher, _, _ = _dispatcher(settings, email=failing)

    results = dispatcher.dispatch_pending(conn)

    assert [r.status for r in results] == ["failed", "failed"]


def test_watchlist_without_an_address_fails_loudly(conn, settings, analysis, item):
    _store(conn, item, analysis)
    db.add_watchlist(conn, make_watchlist(channel=Channel.EMAIL, email=None))
    dispatcher, email, _ = _dispatcher(settings)

    results = dispatcher.dispatch_pending(conn)

    assert [r.status for r in results] == ["failed"]
    assert email.sent == []
    assert "no address" in db.recent_alerts(conn)[0]["error"]


def test_inactive_watchlist_receives_nothing(conn, settings, analysis, item):
    _store(conn, item, analysis)
    watchlist_id = db.add_watchlist(conn, make_watchlist())
    db.deactivate_watchlist(conn, watchlist_id)
    dispatcher, email, _ = _dispatcher(settings)

    assert dispatcher.dispatch_pending(conn) == []
    assert email.sent == []


def test_unanalyzed_items_are_left_alone(conn, settings, item, watchlist):
    _store(conn, item)  # no analysis
    db.add_watchlist(conn, watchlist)
    dispatcher, email, _ = _dispatcher(settings)

    assert dispatcher.dispatch_pending(conn) == []
    assert email.sent == []


# -- the daily cost ceiling ------------------------------------------------
#
# SMS bills per message. The hourly rate limit alone still allows 24 alerts a
# day per user; the cap is what bounds the invoice on a loud news day.


def _cap_settings(tmp_path, cap):
    from ai_market.config import Settings

    return Settings(
        db_path=str(tmp_path / "cap.db"),
        rate_limit_seconds=0,  # isolate the cap from the hourly limit
        daily_alert_cap=cap,
        email_provider="console",
        sms_provider="console",
    )


def _dispatch_n(conn, settings, channel, n):
    from ai_market.alerts.dispatcher import AlertDispatcher
    from tests.conftest import make_analysis, make_item

    dispatcher = AlertDispatcher(settings=settings, channels={"email": channel, "sms": channel})
    results = []
    for index in range(n):
        item = make_item(url=f"https://example.com/capped-{index}")
        item.id = db.upsert_item(conn, item)
        results.extend(dispatcher.dispatch_item(conn, item, make_analysis()))
    return results


def test_alerts_stop_once_a_user_hits_the_daily_cap(conn, tmp_path):
    from tests.conftest import RecordingChannel, make_watchlist

    db.add_watchlist(conn, make_watchlist())
    channel = RecordingChannel()

    results = _dispatch_n(conn, _cap_settings(tmp_path, cap=3), channel, 5)

    assert [r.status for r in results] == ["sent", "sent", "sent", "capped", "capped"]
    assert len(channel.sent) == 3  # the cap is applied before the provider is touched


def test_a_capped_alert_is_recorded_with_its_reason(conn, tmp_path):
    from tests.conftest import RecordingChannel, make_watchlist

    db.add_watchlist(conn, make_watchlist())

    results = _dispatch_n(conn, _cap_settings(tmp_path, cap=1), RecordingChannel(), 2)

    assert results[1].status == "capped"
    assert "1/24h" in results[1].reason
    assert db.stats(conn)["alerts_capped"] == 1


def test_a_zero_cap_disables_the_ceiling(conn, tmp_path):
    from tests.conftest import RecordingChannel, make_watchlist

    db.add_watchlist(conn, make_watchlist())
    channel = RecordingChannel()

    results = _dispatch_n(conn, _cap_settings(tmp_path, cap=0), channel, 4)

    assert all(r.status == "sent" for r in results)
    assert len(channel.sent) == 4


def test_the_cap_counts_only_the_last_24_hours(conn):
    """Yesterday's alerts must not hold today's back."""
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    watchlist_id = db.add_watchlist(conn, make_watchlist())
    for index in range(3):
        item_id = db.upsert_item(conn, make_item(url=f"https://example.com/old-{index}"))
        db.record_alert(
            conn,
            item_id=item_id,
            watchlist_id=watchlist_id,
            user_id="ev",
            channel="email",
            subject="s",
            body="b",
            status="sent",
            sent=True,
        )
        conn.execute(
            "UPDATE alerts SET sent_at = ? WHERE item_id = ?",
            ((now - timedelta(hours=30)).isoformat(timespec="seconds"), item_id),
        )
    conn.commit()

    assert db.within_daily_cap(conn, "ev", cap=3, now=now) is True
    assert db.alerts_sent_since(conn, "ev", now - timedelta(hours=24)) == 0


def test_the_rate_limit_is_checked_before_the_cap(conn, tmp_path):
    """Both suppress; the more specific reason is the one worth reporting."""
    from ai_market.config import Settings
    from tests.conftest import RecordingChannel, make_watchlist

    db.add_watchlist(conn, make_watchlist())
    settings = Settings(
        db_path=str(tmp_path / "both.db"),
        rate_limit_seconds=3600,
        daily_alert_cap=1,
        email_provider="console",
        sms_provider="console",
    )

    results = _dispatch_n(conn, settings, RecordingChannel(), 2)

    assert results[0].status == "sent"
    assert results[1].status == "rate_limited"
