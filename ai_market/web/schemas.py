"""Request and response bodies for the HTTP API.

The API deliberately re-validates watchlist input rather than trusting the CLI's
checks: a watchlist with an email channel and no address is a silent
non-delivery later, so it is rejected at the edge.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field, model_validator

from ..models import Channel, EventType, Layer


class WatchlistIn(BaseModel):
    user_id: str = Field(min_length=1, max_length=128)
    keywords: List[str] = Field(default_factory=list, max_length=64)
    layers: List[Layer] = Field(default_factory=list)
    threshold: int = Field(default=50, ge=0, le=100)
    channel: Channel = Channel.EMAIL
    email: Optional[str] = None
    phone: Optional[str] = None

    @model_validator(mode="after")
    def _address_matches_channel(self) -> "WatchlistIn":
        if self.channel in (Channel.EMAIL, Channel.BOTH) and not self.email:
            raise ValueError("email is required for the email channel")
        if self.channel in (Channel.SMS, Channel.BOTH) and not self.phone:
            raise ValueError("phone is required for the sms channel")
        self.keywords = [k.strip() for k in self.keywords if k.strip()]
        return self


class WatchlistOut(BaseModel):
    id: int
    user_id: str
    keywords: List[str]
    layers: List[Layer]
    threshold: int
    channel: Channel
    email: Optional[str] = None
    phone: Optional[str] = None
    active: bool


class SignalOut(BaseModel):
    """An analyzed item, as the dashboard and API consumers see it."""

    id: int
    source: str
    url: str
    title: str
    published_at: Optional[str] = None
    analyzed_at: Optional[str] = None
    event_type: Optional[EventType] = None
    primary_layer: Optional[Layer] = None
    layers: List[Layer] = Field(default_factory=list)
    entities: List[str] = Field(default_factory=list)
    impact_score: Optional[int] = None
    confidence: Optional[float] = None
    alert_copy: Optional[str] = None
    model: Optional[str] = None


class AlertOut(BaseModel):
    id: int
    item_id: int
    user_id: str
    channel: str
    status: str
    title: str
    url: str
    created_at: str
    sent_at: Optional[str] = None
    error: Optional[str] = None


class RunOut(BaseModel):
    triggered: bool
    detail: str
    scheduler: Dict[str, Any]


class HealthOut(BaseModel):
    status: str
    version: str
    env: str
    checks: Dict[str, Any]
