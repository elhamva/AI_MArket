"""Domain types shared by the pipeline agents, storage, and alert layer."""

from __future__ import annotations

from enum import Enum
from typing import List, Optional

from pydantic import BaseModel, Field


class Layer(str, Enum):
    """The four layers of the AI stack that items are mapped onto."""

    HARDWARE = "hardware"
    INFRASTRUCTURE = "infrastructure"
    MODELS = "models"
    APPLICATIONS = "applications"


class EventType(str, Enum):
    SUPPLY_DISRUPTION = "supply_disruption"
    REGULATORY_ACTION = "regulatory_action"
    EARNINGS_SURPRISE = "earnings_surprise"
    PRODUCT_LAUNCH = "product_launch"
    PARTNERSHIP_FUNDING = "partnership_funding"
    COMPETITIVE_THREAT = "competitive_threat"
    OTHER = "other"


#: Event types considered market-relevant enough to fire an alert. Everything
#: else is analyzed and stored for historical pattern analysis, but stays quiet.
ALERTABLE_EVENT_TYPES = frozenset(
    {
        EventType.REGULATORY_ACTION,
        EventType.SUPPLY_DISRUPTION,
        EventType.EARNINGS_SURPRISE,
    }
)


class EntityKind(str, Enum):
    COMPANY = "company"
    TECHNOLOGY = "technology"
    GOVERNMENT_BODY = "government_body"
    PRODUCT = "product"
    OTHER = "other"


class Entity(BaseModel):
    """A company or technology the article is actually about."""

    name: str = Field(description="Canonical name, e.g. 'Nvidia', not 'NVDA' or 'nvidia corp'.")
    kind: EntityKind = Field(description="What sort of entity this is.")
    role: str = Field(
        description="One short phrase on how this entity is involved, e.g. 'export licence revoked'."
    )


class ImpactAnalysis(BaseModel):
    """Structured output of the impact analyzer agent for a single item."""

    entities: List[Entity] = Field(
        default_factory=list,
        description="Entities the item is materially about. Omit entities merely name-dropped.",
    )
    event_type: EventType = Field(description="The single best-fitting event category.")
    layers: List[Layer] = Field(
        default_factory=list,
        description="Every AI-stack layer the event touches, most affected first.",
    )
    summary: str = Field(
        description=(
            "One factual sentence on what happened. No speculation about price "
            "direction, no advice, no adjectives of enthusiasm."
        )
    )
    impact_score: int = Field(
        ge=0,
        le=100,
        description=(
            "How consequential this event is for the named layers, 0-100. "
            "0 = routine mention, 100 = sector-defining. Judge the event, not the "
            "market reaction."
        ),
    )
    confidence: float = Field(
        ge=0.0,
        le=1.0,
        description="Confidence that event_type and entities are correct.",
    )

    @property
    def primary_layer(self) -> Optional[Layer]:
        return self.layers[0] if self.layers else None

    @property
    def entity_names(self) -> List[str]:
        return [e.name for e in self.entities]


class Item(BaseModel):
    """A normalized piece of ingested content, before or after analysis."""

    id: Optional[int] = None
    source: str
    url: str
    title: str
    summary: str = ""
    published_at: Optional[str] = None
    content_hash: str = ""


class Channel(str, Enum):
    EMAIL = "email"
    SMS = "sms"
    BOTH = "both"


class Watchlist(BaseModel):
    id: Optional[int] = None
    user_id: str
    keywords: List[str] = Field(default_factory=list)
    layers: List[Layer] = Field(default_factory=list)
    threshold: int = Field(default=50, ge=0, le=100)
    channel: Channel = Channel.EMAIL
    email: Optional[str] = None
    phone: Optional[str] = None
    active: bool = True
