"""The impact analyzer's contract with the Claude API - no network involved.

These tests pin the request shape (model, structured output, refusal fallback)
and the error mapping, so a bad edit to the agent fails here rather than in
production.
"""

from __future__ import annotations

import types

import anthropic
import httpx2
import pytest

from ai_market.agents.impact_analyzer import AnalysisRefused, AnalyzerError, ImpactAnalyzer
from ai_market.config import Settings
from ai_market.models import EventType, ImpactAnalysis, Layer
from tests.conftest import make_analysis, make_item


class FakeParse:
    """Stands in for client.beta.messages.parse."""

    def __init__(self, response=None, error=None):
        self.response = response
        self.error = error
        self.calls = []

    def __call__(self, **kwargs):
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return self.response


def fake_response(parsed=None, stop_reason="end_turn", explanation=None):
    return types.SimpleNamespace(
        parsed_output=parsed,
        stop_reason=stop_reason,
        stop_details=types.SimpleNamespace(explanation=explanation) if explanation else None,
    )


def build(parse: FakeParse, settings: Settings | None = None) -> ImpactAnalyzer:
    client = types.SimpleNamespace(beta=types.SimpleNamespace(messages=types.SimpleNamespace(parse=parse)))
    return ImpactAnalyzer(client=client, settings=settings or Settings(model="claude-opus-5", effort="low"))


def test_returns_the_parsed_analysis(item):
    expected = make_analysis()
    analyzer = build(FakeParse(response=fake_response(parsed=expected)))

    assert analyzer.analyze(item) == expected


def test_request_shape(item):
    parse = FakeParse(response=fake_response(parsed=make_analysis()))
    build(parse).analyze(item)

    kwargs = parse.calls[0]
    assert kwargs["model"] == "claude-opus-5"
    assert kwargs["output_format"] is ImpactAnalysis
    assert kwargs["output_config"] == {"effort": "low"}
    assert kwargs["thinking"] == {"type": "adaptive"}
    # A safety refusal should route to a fallback model, not drop the item.
    assert kwargs["fallbacks"] == "default"
    assert "server-side-fallback-2026-07-01" in kwargs["betas"]


def test_prompt_carries_the_item_and_the_layer_taxonomy(item):
    parse = FakeParse(response=fake_response(parsed=make_analysis()))
    build(parse).analyze(item)

    kwargs = parse.calls[0]
    prompt = kwargs["messages"][0]["content"]
    assert item.title in prompt and item.summary in prompt and item.source in prompt
    for layer in Layer:
        assert layer.value in kwargs["system"]
    for event_type in EventType:
        assert event_type.value in kwargs["system"]


def test_item_without_body_still_produces_a_prompt():
    parse = FakeParse(response=fake_response(parsed=make_analysis()))
    build(parse).analyze(make_item(summary=""))
    assert "no body text available" in parse.calls[0]["messages"][0]["content"]


def test_refusal_raises_analysis_refused(item):
    analyzer = build(FakeParse(response=fake_response(stop_reason="refusal", explanation="declined")))
    with pytest.raises(AnalysisRefused):
        analyzer.analyze(item)


def test_missing_structured_output_raises(item):
    analyzer = build(FakeParse(response=fake_response(parsed=None)))
    with pytest.raises(AnalyzerError):
        analyzer.analyze(item)


def test_connection_error_is_wrapped(item):
    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    analyzer = build(FakeParse(error=anthropic.APIConnectionError(request=request)))
    with pytest.raises(AnalyzerError, match="connection error"):
        analyzer.analyze(item)


def test_rate_limit_error_is_wrapped(item):
    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    response = httpx2.Response(429, request=request)
    analyzer = build(FakeParse(error=anthropic.RateLimitError("slow down", response=response, body=None)))
    with pytest.raises(AnalyzerError, match="rate limited"):
        analyzer.analyze(item)


def test_client_is_not_constructed_at_import_time():
    # Constructing the analyzer must not require credentials.
    analyzer = ImpactAnalyzer(settings=Settings(model="claude-opus-5"))
    assert analyzer._client is None
    assert analyzer.model == "claude-opus-5"


def test_missing_credentials_raise_a_config_error(item, monkeypatch):
    from ai_market.agents.impact_analyzer import AnalyzerConfigError

    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    analyzer = ImpactAnalyzer(settings=Settings(model="claude-opus-5"))
    with pytest.raises(AnalyzerConfigError, match="no Anthropic credentials"):
        analyzer.analyze(item)


def test_authentication_error_is_a_config_error(item):
    from ai_market.agents.impact_analyzer import AnalyzerConfigError

    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    response = httpx2.Response(401, request=request)
    analyzer = build(
        FakeParse(error=anthropic.AuthenticationError("bad key", response=response, body=None))
    )
    with pytest.raises(AnalyzerConfigError):
        analyzer.analyze(item)
