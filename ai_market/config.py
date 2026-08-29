"""Environment-driven configuration. Nothing here reads the network."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Optional

DEFAULT_MODEL = "claude-opus-5"


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _env_int(name: str, default: int) -> int:
    raw = _env(name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


@dataclass
class Settings:
    db_path: str = field(default_factory=lambda: _env("AIM_DB_PATH", "data/ai_market.db"))

    # Impact analyzer agent
    model: str = field(default_factory=lambda: _env("AIM_MODEL", DEFAULT_MODEL))
    effort: str = field(default_factory=lambda: _env("AIM_EFFORT", "low"))
    max_tokens: int = field(default_factory=lambda: _env_int("AIM_MAX_TOKENS", 4096))

    # Delivery
    email_provider: str = field(default_factory=lambda: _env("AIM_EMAIL_PROVIDER", "").lower())
    sms_provider: str = field(default_factory=lambda: _env("AIM_SMS_PROVIDER", "").lower())
    email_from: str = field(default_factory=lambda: _env("AIM_EMAIL_FROM", "alerts@example.com"))
    resend_api_key: str = field(default_factory=lambda: _env("RESEND_API_KEY"))
    sendgrid_api_key: str = field(default_factory=lambda: _env("SENDGRID_API_KEY"))
    twilio_account_sid: str = field(default_factory=lambda: _env("TWILIO_ACCOUNT_SID"))
    twilio_auth_token: str = field(default_factory=lambda: _env("TWILIO_AUTH_TOKEN"))
    twilio_from_number: str = field(default_factory=lambda: _env("TWILIO_FROM_NUMBER"))

    # Alert policy: at most one alert per user per window.
    rate_limit_seconds: int = field(
        default_factory=lambda: _env_int("AIM_RATE_LIMIT_SECONDS", 3600)
    )

    def resolved_email_provider(self) -> str:
        """Pick an email provider, falling back to console when unconfigured."""
        if self.email_provider:
            return self.email_provider
        if self.resend_api_key:
            return "resend"
        if self.sendgrid_api_key:
            return "sendgrid"
        return "console"

    def resolved_sms_provider(self) -> str:
        if self.sms_provider:
            return self.sms_provider
        if self.twilio_account_sid and self.twilio_auth_token:
            return "twilio"
        return "console"


_settings: Optional[Settings] = None


def get_settings(refresh: bool = False) -> Settings:
    global _settings
    if _settings is None or refresh:
        _settings = Settings()
    return _settings
