from __future__ import annotations

import pytest

from ai_market import db
from ai_market.config import Settings
from ai_market.models import (
    Channel,
    Entity,
    EntityKind,
    EventType,
    ImpactAnalysis,
    Item,
    Layer,
    Watchlist,
)


@pytest.fixture
def conn():
    connection = db.connect(":memory:")
    db.init_db(connection)
    yield connection
    connection.close()


@pytest.fixture
def settings(tmp_path):
    return Settings(
        db_path=str(tmp_path / "test.db"),
        model="claude-opus-5",
        email_provider="console",
        sms_provider="console",
        rate_limit_seconds=3600,
    )


def make_analysis(**overrides) -> ImpactAnalysis:
    base = dict(
        entities=[Entity(name="Nvidia", kind=EntityKind.COMPANY, role="subject of the controls")],
        event_type=EventType.REGULATORY_ACTION,
        layers=[Layer.HARDWARE, Layer.INFRASTRUCTURE],
        summary="The U.S. Commerce Department added export licence requirements for Nvidia's data center accelerators.",
        impact_score=80,
        confidence=0.92,
    )
    base.update(overrides)
    return ImpactAnalysis(**base)


def make_item(**overrides) -> Item:
    base = dict(
        source="reuters",
        url="https://example.com/a",
        title="US expands chip export controls",
        summary="New licence requirements cover advanced accelerators.",
        published_at="2026-08-29T10:00:00Z",
        content_hash="abc",
    )
    base.update(overrides)
    return Item(**base)


def make_watchlist(**overrides) -> Watchlist:
    base = dict(
        user_id="ev",
        keywords=["Nvidia", "chip export ban"],
        layers=[Layer.HARDWARE],
        threshold=50,
        channel=Channel.EMAIL,
        email="ev@example.com",
    )
    base.update(overrides)
    return Watchlist(**base)


@pytest.fixture
def analysis():
    return make_analysis()


@pytest.fixture
def item():
    return make_item()


@pytest.fixture
def watchlist():
    return make_watchlist()


class RecordingChannel:
    """Test double for a delivery channel."""

    name = "recording"

    def __init__(self, ok: bool = True, status: str = "sent"):
        self.ok = ok
        self.status = status
        self.sent = []

    def send(self, *, to, subject, body):
        from ai_market.alerts.channels.base import DeliveryResult

        self.sent.append({"to": to, "subject": subject, "body": body})
        if self.ok:
            return DeliveryResult(True, self.status, provider_ref="ref-1")
        return DeliveryResult(False, "failed", error="provider rejected the message")
