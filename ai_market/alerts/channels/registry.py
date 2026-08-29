from __future__ import annotations

from typing import Dict, Optional

from ...config import Settings, get_settings
from .base import Channel
from .console import ConsoleChannel
from .email import ResendChannel, SendGridChannel
from .sms import TwilioChannel


def get_channel(kind: str, settings: Optional[Settings] = None) -> Channel:
    """Build the configured channel for 'email' or 'sms'."""
    settings = settings or get_settings()
    if kind == "email":
        provider = settings.resolved_email_provider()
        if provider == "resend":
            return ResendChannel(settings.resend_api_key, settings.email_from)
        if provider == "sendgrid":
            return SendGridChannel(settings.sendgrid_api_key, settings.email_from)
        return ConsoleChannel()
    if kind == "sms":
        provider = settings.resolved_sms_provider()
        if provider == "twilio":
            return TwilioChannel(
                settings.twilio_account_sid,
                settings.twilio_auth_token,
                settings.twilio_from_number,
            )
        return ConsoleChannel()
    raise ValueError(f"unknown channel kind: {kind}")


def build_channels(settings: Optional[Settings] = None) -> Dict[str, Channel]:
    settings = settings or get_settings()
    return {"email": get_channel("email", settings), "sms": get_channel("sms", settings)}
