from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Protocol


@dataclass
class DeliveryResult:
    ok: bool
    status: str  # 'sent' | 'console' | 'failed' | 'skipped'
    provider_ref: Optional[str] = None
    error: Optional[str] = None


class Channel(Protocol):
    name: str

    def send(self, *, to: str, subject: str, body: str) -> DeliveryResult: ...
