"""Provider request shapes and failure handling. No HTTP leaves the process."""

from __future__ import annotations

import types

import pytest
import requests

from ai_market.alerts.channels import (
    ConsoleChannel,
    ResendChannel,
    SendGridChannel,
    TwilioChannel,
    get_channel,
)
from ai_market.config import Settings


class FakePost:
    def __init__(self, status_code=200, payload=None, headers=None, error=None):
        self.status_code = status_code
        self.payload = payload if payload is not None else {}
        self.headers = headers or {}
        self.error = error
        self.calls = []

    def __call__(self, url, **kwargs):
        self.calls.append({"url": url, **kwargs})
        if self.error:
            raise self.error
        return types.SimpleNamespace(
            status_code=self.status_code,
            headers=self.headers,
            text="response body",
            json=lambda: self.payload,
        )


def test_console_channel_reports_console_status(capsys):
    result = ConsoleChannel().send(to="ev@example.com", subject="s", body="b")
    assert result.ok and result.status == "console"
    assert "ev@example.com" in capsys.readouterr().out


def test_resend_posts_the_expected_payload(monkeypatch):
    post = FakePost(payload={"id": "re_123"})
    monkeypatch.setattr(requests, "post", post)

    result = ResendChannel("key-1", "alerts@example.com").send(
        to="ev@example.com", subject="signal", body="text"
    )

    assert result.ok and result.status == "sent" and result.provider_ref == "re_123"
    call = post.calls[0]
    assert call["url"] == "https://api.resend.com/emails"
    assert call["headers"]["Authorization"] == "Bearer key-1"
    assert call["json"] == {
        "from": "alerts@example.com",
        "to": ["ev@example.com"],
        "subject": "signal",
        "text": "text",
    }


def test_resend_reports_provider_errors(monkeypatch):
    monkeypatch.setattr(requests, "post", FakePost(status_code=422))
    result = ResendChannel("key-1", "a@b.c").send(to="ev@example.com", subject="s", body="b")
    assert not result.ok and result.status == "failed" and "422" in result.error


def test_resend_without_a_key_fails_cleanly(monkeypatch):
    post = FakePost()
    monkeypatch.setattr(requests, "post", post)
    result = ResendChannel("", "a@b.c").send(to="ev@example.com", subject="s", body="b")
    assert not result.ok and "RESEND_API_KEY" in result.error
    assert post.calls == []


def test_sendgrid_posts_the_expected_payload(monkeypatch):
    post = FakePost(status_code=202, headers={"X-Message-Id": "sg-9"})
    monkeypatch.setattr(requests, "post", post)

    result = SendGridChannel("key-2", "alerts@example.com").send(
        to="ev@example.com", subject="signal", body="text"
    )

    assert result.ok and result.provider_ref == "sg-9"
    payload = post.calls[0]["json"]
    assert payload["personalizations"][0]["to"] == [{"email": "ev@example.com"}]
    assert payload["content"][0]["value"] == "text"


def test_twilio_posts_form_encoded_with_basic_auth(monkeypatch):
    post = FakePost(status_code=201, payload={"sid": "SM123"})
    monkeypatch.setattr(requests, "post", post)

    result = TwilioChannel("AC1", "token", "+15550000000").send(
        to="+15551112222", subject="ignored", body="short text"
    )

    assert result.ok and result.provider_ref == "SM123"
    call = post.calls[0]
    assert call["url"].endswith("/Accounts/AC1/Messages.json")
    assert call["auth"] == ("AC1", "token")
    assert call["data"] == {"From": "+15550000000", "To": "+15551112222", "Body": "short text"}


def test_twilio_without_credentials_fails_cleanly(monkeypatch):
    post = FakePost()
    monkeypatch.setattr(requests, "post", post)
    result = TwilioChannel("", "", "").send(to="+1", subject="s", body="b")
    assert not result.ok and post.calls == []


def test_network_errors_become_failed_results(monkeypatch):
    monkeypatch.setattr(requests, "post", FakePost(error=requests.RequestException("boom")))
    result = ResendChannel("key", "a@b.c").send(to="ev@example.com", subject="s", body="b")
    assert not result.ok and "boom" in result.error


def test_channel_selection_follows_settings():
    console = Settings(email_provider="", sms_provider="")
    assert isinstance(get_channel("email", console), ConsoleChannel)
    assert isinstance(get_channel("sms", console), ConsoleChannel)

    configured = Settings(
        resend_api_key="k", twilio_account_sid="AC", twilio_auth_token="t", twilio_from_number="+1"
    )
    assert isinstance(get_channel("email", configured), ResendChannel)
    assert isinstance(get_channel("sms", configured), TwilioChannel)

    sendgrid = Settings(sendgrid_api_key="k")
    assert isinstance(get_channel("email", sendgrid), SendGridChannel)

    with pytest.raises(ValueError):
        get_channel("carrier-pigeon", console)


def test_explicit_provider_overrides_key_presence():
    forced = Settings(email_provider="console", resend_api_key="k")
    assert isinstance(get_channel("email", forced), ConsoleChannel)
