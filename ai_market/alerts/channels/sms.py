"""SMS delivery via Twilio. Per-message cost - this is the variable cost at scale,
which is why the dispatcher rate-limits before it ever reaches a channel."""

from __future__ import annotations

import requests

from .base import DeliveryResult

TIMEOUT = 15


class TwilioChannel:
    name = "twilio"

    def __init__(self, account_sid: str, auth_token: str, from_number: str) -> None:
        self.account_sid = account_sid
        self.auth_token = auth_token
        self.from_number = from_number

    @property
    def endpoint(self) -> str:
        return f"https://api.twilio.com/2010-04-01/Accounts/{self.account_sid}/Messages.json"

    def send(self, *, to: str, subject: str, body: str) -> DeliveryResult:
        if not (self.account_sid and self.auth_token and self.from_number):
            return DeliveryResult(False, "failed", error="Twilio credentials are not fully set")
        try:
            response = requests.post(
                self.endpoint,
                auth=(self.account_sid, self.auth_token),
                data={"From": self.from_number, "To": to, "Body": body},
                timeout=TIMEOUT,
            )
        except requests.RequestException as exc:
            return DeliveryResult(False, "failed", error=f"twilio request failed: {exc}")

        if response.status_code >= 400:
            return DeliveryResult(
                False, "failed", error=f"twilio {response.status_code}: {response.text[:300]}"
            )
        ref = None
        try:
            ref = response.json().get("sid")
        except ValueError:
            pass
        return DeliveryResult(True, "sent", provider_ref=ref)
