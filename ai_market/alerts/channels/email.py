"""Email delivery via Resend or SendGrid - both plain REST, no extra SDKs."""

from __future__ import annotations

import logging

import requests

from .base import DeliveryResult

logger = logging.getLogger(__name__)

TIMEOUT = 15


class ResendChannel:
    name = "resend"
    endpoint = "https://api.resend.com/emails"

    def __init__(self, api_key: str, sender: str) -> None:
        self.api_key = api_key
        self.sender = sender

    def send(self, *, to: str, subject: str, body: str) -> DeliveryResult:
        if not self.api_key:
            return DeliveryResult(False, "failed", error="RESEND_API_KEY is not set")
        try:
            response = requests.post(
                self.endpoint,
                headers={
                    "Authorization": f"Bearer {self.api_key}",
                    "Content-Type": "application/json",
                },
                json={"from": self.sender, "to": [to], "subject": subject, "text": body},
                timeout=TIMEOUT,
            )
        except requests.RequestException as exc:
            return DeliveryResult(False, "failed", error=f"resend request failed: {exc}")

        if response.status_code >= 400:
            return DeliveryResult(
                False, "failed", error=f"resend {response.status_code}: {response.text[:300]}"
            )
        ref = None
        try:
            ref = response.json().get("id")
        except ValueError:
            pass
        return DeliveryResult(True, "sent", provider_ref=ref)


class SendGridChannel:
    name = "sendgrid"
    endpoint = "https://api.sendgrid.com/v3/mail/send"

    def __init__(self, api_key: str, sender: str) -> None:
        self.api_key = api_key
        self.sender = sender

    def send(self, *, to: str, subject: str, body: str) -> DeliveryResult:
        if not self.api_key:
            return DeliveryResult(False, "failed", error="SENDGRID_API_KEY is not set")
        payload = {
            "personalizations": [{"to": [{"email": to}]}],
            "from": {"email": self.sender},
            "subject": subject,
            "content": [{"type": "text/plain", "value": body}],
        }
        try:
            response = requests.post(
                self.endpoint,
                headers={
                    "Authorization": f"Bearer {self.api_key}",
                    "Content-Type": "application/json",
                },
                json=payload,
                timeout=TIMEOUT,
            )
        except requests.RequestException as exc:
            return DeliveryResult(False, "failed", error=f"sendgrid request failed: {exc}")

        if response.status_code >= 400:
            return DeliveryResult(
                False, "failed", error=f"sendgrid {response.status_code}: {response.text[:300]}"
            )
        return DeliveryResult(
            True, "sent", provider_ref=response.headers.get("X-Message-Id")
        )
