"""Configuration validation: what must be true before this app takes traffic."""

from __future__ import annotations

import pytest

from ai_market.config import Settings


def _levels(settings: Settings, setting: str) -> list[str]:
    return [p.level for p in settings.validate() if p.setting == setting]


def prod(**overrides) -> Settings:
    base = dict(
        env="production",
        api_token="a-real-token",
        email_provider="console",
        sms_provider="console",
        host="0.0.0.0",
    )
    base.update(overrides)
    return Settings(**base)


@pytest.fixture(autouse=True)
def _no_ambient_key(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)


def test_development_defaults_have_no_errors():
    assert Settings(env="development").errors() == []


def test_production_without_credentials_is_an_error():
    assert "error" in _levels(prod(), "ANTHROPIC_API_KEY")


def test_development_without_credentials_is_only_a_warning():
    assert _levels(Settings(env="development"), "ANTHROPIC_API_KEY") == ["warning"]


def test_production_requires_an_api_token(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    assert "error" in _levels(prod(api_token=""), "AIM_API_TOKEN")
    assert prod(api_token="tok").errors() == []


def test_console_providers_in_production_warn_but_do_not_block(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    settings = prod()
    assert _levels(settings, "AIM_EMAIL_PROVIDER") == ["warning"]
    assert _levels(settings, "AIM_SMS_PROVIDER") == ["warning"]
    assert settings.errors() == []


def test_a_provider_without_its_key_is_an_error():
    settings = Settings(email_provider="sendgrid", sendgrid_api_key="")
    assert "error" in _levels(settings, "SENDGRID_API_KEY")


def test_partial_twilio_configuration_is_an_error():
    settings = Settings(sms_provider="twilio", twilio_account_sid="AC1", twilio_auth_token="t")
    assert "error" in _levels(settings, "TWILIO_FROM_NUMBER")


def test_unknown_provider_is_rejected():
    assert "error" in _levels(Settings(email_provider="mailgun"), "AIM_EMAIL_PROVIDER")


def test_sender_address_must_look_like_an_address():
    assert "error" in _levels(Settings(email_from="not-an-address"), "AIM_EMAIL_FROM")


def test_out_of_range_numbers_are_errors():
    assert "error" in _levels(Settings(port=0), "AIM_PORT")
    assert "error" in _levels(Settings(http_timeout=0), "AIM_HTTP_TIMEOUT")
    assert "error" in _levels(Settings(analyzer_attempts=0), "AIM_ANALYZER_ATTEMPTS")
    assert "error" in _levels(Settings(rate_limit_seconds=-1), "AIM_RATE_LIMIT_SECONDS")


def test_a_polling_interval_under_a_minute_warns():
    assert _levels(Settings(run_interval_seconds=10), "AIM_RUN_INTERVAL_SECONDS") == ["warning"]


def test_errors_sort_before_warnings():
    settings = Settings(env="production", port=0, api_token="")
    levels = [p.level for p in settings.validate()]
    assert levels == sorted(levels, key=lambda level: 0 if level == "error" else 1)


# -- provider resolution ---------------------------------------------------


def test_providers_fall_back_to_console_when_nothing_is_configured():
    settings = Settings()
    assert settings.resolved_email_provider() == "console"
    assert settings.resolved_sms_provider() == "console"


def test_a_present_key_selects_its_provider():
    assert Settings(resend_api_key="re_abc12345").resolved_email_provider() == "resend"
    assert Settings(sendgrid_api_key="SG.abc12345").resolved_email_provider() == "sendgrid"
    assert (
        Settings(twilio_account_sid="AC123", twilio_auth_token="tok").resolved_sms_provider()
        == "twilio"
    )


def test_an_explicit_provider_beats_a_present_key():
    settings = Settings(email_provider="console", resend_api_key="re_abc12345")
    assert settings.resolved_email_provider() == "console"


# -- redaction -------------------------------------------------------------


def test_redacted_reports_presence_not_values(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-secret-value")
    settings = Settings(resend_api_key="re_supersecret", api_token="tok-supersecret")

    rendered = str(settings.redacted())

    assert "supersecret" not in rendered and "sk-ant-secret-value" not in rendered
    assert settings.redacted()["resend_key_set"] is True
    assert settings.redacted()["anthropic_key_set"] is True


def test_secrets_lists_values_for_the_log_filter(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-secret-value")
    settings = Settings(api_token="tok-supersecret", resend_api_key="short")

    secrets = settings.secrets()

    assert "tok-supersecret" in secrets and "sk-ant-secret-value" in secrets
    # Values too short to be a real key would match too much text.
    assert "short" not in secrets


def test_cors_origins_are_split_and_trimmed():
    assert Settings(cors_origins="https://a.com, https://b.com").allowed_origins() == [
        "https://a.com",
        "https://b.com",
    ]
    assert Settings(cors_origins="").allowed_origins() == []
