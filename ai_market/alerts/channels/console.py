from __future__ import annotations

import sys
from typing import TextIO

from .base import DeliveryResult


class ConsoleChannel:
    """Default channel: prints the alert instead of sending it.

    Keeps the pipeline fully runnable - and testable - without provider keys.
    """

    name = "console"

    def __init__(self, stream: TextIO | None = None) -> None:
        self.stream = stream or sys.stdout

    def send(self, *, to: str, subject: str, body: str) -> DeliveryResult:
        print(f"\n--- ALERT -> {to} ---\n{subject}\n{body}\n", file=self.stream)
        return DeliveryResult(ok=True, status="console")
