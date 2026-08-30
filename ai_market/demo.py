"""Synthetic sample data for local development and demos.

Every row this writes is fictional and labelled as such: the source is
``demo``, links point at example.com, and the stored model is
``demo-fixture`` rather than a real model id, so demo rows can be told apart
from analyzed news at a glance and in SQL.

It exists because the interesting parts of this app - the layer split, the
alert-firing rules, the dashboard - need analyzed items to be visible at all,
and a first run against live feeds needs both network access and an API key.
"""

from __future__ import annotations

import sqlite3
from typing import List, Tuple

from . import db
from .alerts.copy import build_alert_copy
from .models import Entity, EntityKind, EventType, ImpactAnalysis, Item, Layer

DEMO_MODEL = "demo-fixture"
DEMO_SOURCE = "demo"


def _pair(
    slug: str,
    title: str,
    body: str,
    published: str,
    entities: List[Tuple[str, EntityKind, str]],
    event_type: EventType,
    layers: List[Layer],
    summary: str,
    score: int,
    confidence: float,
) -> Tuple[Item, ImpactAnalysis]:
    item = Item(
        source=DEMO_SOURCE,
        url=f"https://example.com/demo/{slug}",
        title=title,
        summary=body,
        published_at=published,
    )
    analysis = ImpactAnalysis(
        entities=[Entity(name=n, kind=k, role=r) for n, k, r in entities],
        event_type=event_type,
        layers=layers,
        summary=summary,
        impact_score=score,
        confidence=confidence,
    )
    return item, analysis


def sample_data() -> List[Tuple[Item, ImpactAnalysis]]:
    """One fictional item per layer, plus the event types that fire alerts."""
    return [
        _pair(
            "export-controls",
            "Commerce Department adds licence requirement for advanced accelerators",
            "A fictional rule extends export licensing to a further class of data center accelerators.",
            "2026-08-29T09:00:00Z",
            [
                ("Nvidia", EntityKind.COMPANY, "accelerators covered by the new licence class"),
                ("Bureau of Industry and Security", EntityKind.GOVERNMENT_BODY, "issued the rule"),
            ],
            EventType.REGULATORY_ACTION,
            [Layer.HARDWARE, Layer.INFRASTRUCTURE],
            "The Commerce Department published a rule extending export licence requirements to an additional class of data center accelerators.",
            82,
            0.9,
        ),
        _pair(
            "fab-outage",
            "Power interruption halts output at a leading-edge fab",
            "A fictional utility fault stopped production lines for part of a shift.",
            "2026-08-29T07:30:00Z",
            [
                ("TSMC", EntityKind.COMPANY, "operator of the affected fab"),
                ("CoWoS", EntityKind.TECHNOLOGY, "packaging capacity affected"),
            ],
            EventType.SUPPLY_DISRUPTION,
            [Layer.HARDWARE],
            "A power interruption stopped production for part of a shift at a leading-edge fabrication plant.",
            71,
            0.82,
        ),
        _pair(
            "cloud-capex",
            "Cloud provider reports data center capex above prior guidance",
            "A fictional quarterly report raises full-year capital expenditure plans for AI capacity.",
            "2026-08-28T21:00:00Z",
            [("Microsoft Azure", EntityKind.COMPANY, "raised its capex guidance")],
            EventType.EARNINGS_SURPRISE,
            [Layer.INFRASTRUCTURE, Layer.HARDWARE],
            "A cloud provider reported full-year capital expenditure above its previous guidance, attributing the increase to AI capacity.",
            68,
            0.78,
        ),
        _pair(
            "model-release",
            "Open-weight model family released under a permissive licence",
            "A fictional lab published weights and benchmark results for a new model family.",
            "2026-08-28T15:10:00Z",
            [("Mistral", EntityKind.COMPANY, "published the weights")],
            EventType.PRODUCT_LAUNCH,
            [Layer.MODELS],
            "A model developer released an open-weight model family together with benchmark results.",
            44,
            0.85,
        ),
        _pair(
            "agent-ide-funding",
            "AI coding tool raises a growth round",
            "A fictional funding round for an editor-integrated coding assistant.",
            "2026-08-28T12:00:00Z",
            [("Cursor", EntityKind.COMPANY, "raised the round")],
            EventType.PARTNERSHIP_FUNDING,
            [Layer.APPLICATIONS, Layer.MODELS],
            "An AI coding tool announced a growth funding round.",
            38,
            0.8,
        ),
        _pair(
            "memory-pricing",
            "Memory maker reports contract pricing above consensus",
            "A fictional quarterly update reports higher contract pricing for high-bandwidth memory.",
            "2026-08-27T18:45:00Z",
            [("Micron", EntityKind.COMPANY, "reported the results"), ("HBM", EntityKind.TECHNOLOGY, "product line reported on")],
            EventType.EARNINGS_SURPRISE,
            [Layer.HARDWARE],
            "A memory manufacturer reported high-bandwidth memory contract pricing above analyst consensus.",
            64,
            0.76,
        ),
    ]


def seed(conn: sqlite3.Connection) -> int:
    """Insert the sample items with their analyses. Idempotent - URLs dedupe."""
    inserted = 0
    for item, analysis in sample_data():
        item_id = db.upsert_item(conn, item)
        if item_id is None:
            continue
        db.save_analysis(conn, item_id, analysis, build_alert_copy(analysis, item), DEMO_MODEL)
        inserted += 1
    return inserted
