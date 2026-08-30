"""Environment-driven configuration. Nothing here reads the network.

Settings are read once at process start. ``validate()`` turns a configuration
into a list of problems so misconfiguration surfaces at boot (or from
``ai-market doctor``) rather than as a 3am delivery failure, and ``redacted()``
renders the same settings safely for logs, ``/healthz``, and support tickets.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional

DEFAULT_MODEL = "claude-opus-5"

#: Providers that only print to stdout. Fine for development, never for prod.
CONSOLE_PROVIDERS = frozenset({"console", ""})

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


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


def _env_float(name: str, default: float) -> float:
    raw = _env(name)
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = _env(name).lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Problem:
    """One configuration defect. ``error`` blocks production; ``warning`` does not."""

    level: str
    setting: str
    message: str

    def __str__(self) -> str:
        return f"[{self.level}] {self.setting}: {self.message}"


@dataclass
class Settings:
    # -- deployment ------------------------------------------------------
    env: str = field(default_factory=lambda: _env("AIM_ENV", "development").lower())
    log_level: str = field(default_factory=lambda: _env("AIM_LOG_LEVEL", "INFO").upper())
    log_format: str = field(default_factory=lambda: _env("AIM_LOG_FORMAT", "text").lower())

    db_path: str = field(default_factory=lambda: _env("AIM_DB_PATH", "data/ai_market.db"))

    # -- impact analyzer agent -------------------------------------------
    model: str = field(default_factory=lambda: _env("AIM_MODEL", DEFAULT_MODEL))
    effort: str = field(default_factory=lambda: _env("AIM_EFFORT", "low"))
    max_tokens: int = field(default_factory=lambda: _env_int("AIM_MAX_TOKENS", 4096))
    #: Total attempts per item, including the first. Transient API errors only.
    analyzer_attempts: int = field(default_factory=lambda: _env_int("AIM_ANALYZER_ATTEMPTS", 3))
    analyzer_backoff: float = field(
        default_factory=lambda: _env_float("AIM_ANALYZER_BACKOFF_SECONDS", 2.0)
    )

    # -- ingestion -------------------------------------------------------
    http_timeout: float = field(default_factory=lambda: _env_float("AIM_HTTP_TIMEOUT", 15.0))
    user_agent: str = field(
        default_factory=lambda: _env(
            "AIM_USER_AGENT", "ai-market-signal/0.1 (+https://github.com/elhamva/ai_market)"
        )
    )

    # -- delivery --------------------------------------------------------
    email_provider: str = field(default_factory=lambda: _env("AIM_EMAIL_PROVIDER", "").lower())
    sms_provider: str = field(default_factory=lambda: _env("AIM_SMS_PROVIDER", "").lower())
    email_from: str = field(default_factory=lambda: _env("AIM_EMAIL_FROM", "alerts@example.com"))
    resend_api_key: str = field(default_factory=lambda: _env("RESEND_API_KEY"))
    sendgrid_api_key: str = field(default_factory=lambda: _env("SENDGRID_API_KEY"))
    twilio_account_sid: str = field(default_factory=lambda: _env("TWILIO_ACCOUNT_SID"))
    twilio_auth_token: str = field(default_factory=lambda: _env("TWILIO_AUTH_TOKEN"))
    twilio_from_number: str = field(default_factory=lambda: _env("TWILIO_FROM_NUMBER"))

    # -- alert policy ----------------------------------------------------
    #: At most one alert per user per window.
    rate_limit_seconds: int = field(
        default_factory=lambda: _env_int("AIM_RATE_LIMIT_SECONDS", 3600)
    )
    #: Hard ceiling per user per rolling 24h. SMS bills per message, so this is
    #: the backstop that keeps a noisy news day from becoming a surprise invoice.
    daily_alert_cap: int = field(default_factory=lambda: _env_int("AIM_DAILY_ALERT_CAP", 12))

    # -- web service -----------------------------------------------------
    host: str = field(default_factory=lambda: _env("AIM_HOST", "127.0.0.1"))
    port: int = field(default_factory=lambda: _env_int("AIM_PORT", 8000))
    #: Bearer token required by every mutating endpoint. Empty = read-only API.
    api_token: str = field(default_factory=lambda: _env("AIM_API_TOKEN"))
    #: Seconds between scheduled pipeline runs inside `serve`. 0 disables it.
    run_interval_seconds: int = field(
        default_factory=lambda: _env_int("AIM_RUN_INTERVAL_SECONDS", 900)
    )
    cors_origins: str = field(default_factory=lambda: _env("AIM_CORS_ORIGINS"))
    #: Per-client request ceiling for the open read API. 0 disables it.
    #: Distinct from rate_limit_seconds, which governs alert delivery.
    api_rate_limit_per_minute: int = field(
        default_factory=lambda: _env_int("AIM_API_RATE_LIMIT_PER_MINUTE", 120)
    )
    #: Honour X-Forwarded-For. Only set this behind a proxy you control -
    #: otherwise clients can spoof the header and evade the rate limit.
    trust_proxy: bool = field(default_factory=lambda: _env_bool("AIM_TRUST_PROXY", False))

    # -- derived ---------------------------------------------------------

    @property
    def is_production(self) -> bool:
        return self.env in {"production", "prod"}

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

    def allowed_origins(self) -> List[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    # -- introspection ---------------------------------------------------

    def secrets(self) -> List[str]:
        """Every secret value, for redaction. Empty strings are skipped."""
        candidates = [
            self.resend_api_key,
            self.sendgrid_api_key,
            self.twilio_account_sid,
            self.twilio_auth_token,
            self.api_token,
            os.environ.get("ANTHROPIC_API_KEY", ""),
        ]
        return [s for s in candidates if s and len(s) >= 8]

    def redacted(self) -> Dict[str, object]:
        """Settings rendered for logs and ``/healthz`` - secrets become booleans."""
        return {
            "env": self.env,
            "log_level": self.log_level,
            "log_format": self.log_format,
            "db_path": self.db_path,
            "model": self.model,
            "effort": self.effort,
            "analyzer_attempts": self.analyzer_attempts,
            "email_provider": self.resolved_email_provider(),
            "sms_provider": self.resolved_sms_provider(),
            "email_from": self.email_from,
            "rate_limit_seconds": self.rate_limit_seconds,
            "daily_alert_cap": self.daily_alert_cap,
            "run_interval_seconds": self.run_interval_seconds,
            "api_rate_limit_per_minute": self.api_rate_limit_per_minute,
            "trust_proxy": self.trust_proxy,
            "api_token_set": bool(self.api_token),
            "anthropic_key_set": bool(os.environ.get("ANTHROPIC_API_KEY", "").strip()),
            "resend_key_set": bool(self.resend_api_key),
            "sendgrid_key_set": bool(self.sendgrid_api_key),
            "twilio_configured": bool(
                self.twilio_account_sid and self.twilio_auth_token and self.twilio_from_number
            ),
        }

    # -- validation ------------------------------------------------------

    def validate(self) -> List[Problem]:
        """Every configuration defect, worst-first. Empty list means good to go."""
        problems: List[Problem] = []
        prod = self.is_production

        def add(level: str, setting: str, message: str) -> None:
            problems.append(Problem(level, setting, message))

        if self.env not in {"development", "dev", "production", "prod", "test"}:
            add("warning", "AIM_ENV", f"unrecognized environment {self.env!r}")

        if not os.environ.get("ANTHROPIC_API_KEY", "").strip():
            add(
                "error" if prod else "warning",
                "ANTHROPIC_API_KEY",
                "not set - the impact analyzer cannot run without credentials",
            )

        if self.analyzer_attempts < 1:
            add("error", "AIM_ANALYZER_ATTEMPTS", "must be at least 1")
        if self.analyzer_backoff < 0:
            add("error", "AIM_ANALYZER_BACKOFF_SECONDS", "must not be negative")
        if self.max_tokens < 512:
            add("warning", "AIM_MAX_TOKENS", "below 512 risks truncating structured output")
        if self.http_timeout <= 0:
            add("error", "AIM_HTTP_TIMEOUT", "must be positive - a feed must not hang forever")

        email_provider = self.resolved_email_provider()
        if email_provider == "resend" and not self.resend_api_key:
            add("error", "RESEND_API_KEY", "email provider is 'resend' but no key is set")
        elif email_provider == "sendgrid" and not self.sendgrid_api_key:
            add("error", "SENDGRID_API_KEY", "email provider is 'sendgrid' but no key is set")
        elif email_provider not in {"console", "resend", "sendgrid"}:
            add("error", "AIM_EMAIL_PROVIDER", f"unknown provider {email_provider!r}")
        elif email_provider == "console" and prod:
            add("warning", "AIM_EMAIL_PROVIDER", "console in production - email alerts only print")

        if not _EMAIL_RE.match(self.email_from):
            add("error", "AIM_EMAIL_FROM", f"{self.email_from!r} is not a valid address")

        sms_provider = self.resolved_sms_provider()
        if sms_provider == "twilio":
            missing = [
                name
                for name, value in (
                    ("TWILIO_ACCOUNT_SID", self.twilio_account_sid),
                    ("TWILIO_AUTH_TOKEN", self.twilio_auth_token),
                    ("TWILIO_FROM_NUMBER", self.twilio_from_number),
                )
                if not value
            ]
            for name in missing:
                add("error", name, "SMS provider is 'twilio' but this value is missing")
        elif sms_provider not in {"console", "twilio"}:
            add("error", "AIM_SMS_PROVIDER", f"unknown provider {sms_provider!r}")
        elif sms_provider == "console" and prod:
            add("warning", "AIM_SMS_PROVIDER", "console in production - SMS alerts only print")

        if self.rate_limit_seconds < 0:
            add("error", "AIM_RATE_LIMIT_SECONDS", "must not be negative")
        if self.daily_alert_cap < 0:
            add("error", "AIM_DAILY_ALERT_CAP", "must not be negative")
        elif self.daily_alert_cap == 0 and prod:
            add("warning", "AIM_DAILY_ALERT_CAP", "0 disables the per-user daily cost ceiling")

        if not (0 < self.port < 65536):
            add("error", "AIM_PORT", f"{self.port} is outside 1-65535")
        if prod and not self.api_token:
            add(
                "error",
                "AIM_API_TOKEN",
                "not set - mutating API endpoints would be unauthenticated in production",
            )
        if prod and self.host == "127.0.0.1":
            add("warning", "AIM_HOST", "bound to loopback - unreachable from outside the container")
        if "*" in self.allowed_origins() and prod:
            add("warning", "AIM_CORS_ORIGINS", "'*' allows any site to call this API")
        if self.run_interval_seconds and self.run_interval_seconds < 60:
            add("warning", "AIM_RUN_INTERVAL_SECONDS", "under 60s hammers upstream feeds")
        if self.api_rate_limit_per_minute < 0:
            add("error", "AIM_API_RATE_LIMIT_PER_MINUTE", "must not be negative")
        elif self.api_rate_limit_per_minute == 0 and prod:
            add(
                "warning",
                "AIM_API_RATE_LIMIT_PER_MINUTE",
                "0 leaves the public read API unthrottled",
            )

        problems.sort(key=lambda p: 0 if p.level == "error" else 1)
        return problems

    def errors(self) -> List[Problem]:
        return [p for p in self.validate() if p.level == "error"]


_settings: Optional[Settings] = None


def get_settings(refresh: bool = False) -> Settings:
    global _settings
    if _settings is None or refresh:
        _settings = Settings()
    return _settings
