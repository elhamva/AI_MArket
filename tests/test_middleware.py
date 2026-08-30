"""Middleware that makes an open read API safe to expose."""

from __future__ import annotations

import types

import pytest

from ai_market.web.middleware import (
    MAX_TRACKED_CLIENTS,
    RateLimiter,
    client_key,
)


def fake_request(host="1.2.3.4", forwarded=None):
    headers = {"x-forwarded-for": forwarded} if forwarded else {}
    return types.SimpleNamespace(
        headers=headers,
        client=types.SimpleNamespace(host=host) if host else None,
    )


# -- the limiter -----------------------------------------------------------


def test_requests_under_the_limit_are_allowed():
    limiter = RateLimiter(per_minute=3)
    assert [limiter.check("a", now=100.0)[0] for _ in range(3)] == [True, True, True]


def test_the_request_over_the_limit_is_refused_with_a_retry_after():
    limiter = RateLimiter(per_minute=2)
    for _ in range(2):
        limiter.check("a", now=100.0)

    allowed, retry_after = limiter.check("a", now=100.0)

    assert allowed is False
    assert 0 < retry_after <= 61


def test_the_window_resets():
    limiter = RateLimiter(per_minute=1)
    limiter.check("a", now=100.0)
    assert limiter.check("a", now=130.0)[0] is False
    assert limiter.check("a", now=161.0)[0] is True


def test_clients_are_counted_separately():
    limiter = RateLimiter(per_minute=1)
    assert limiter.check("a", now=100.0)[0] is True
    assert limiter.check("b", now=100.0)[0] is True
    assert limiter.check("a", now=100.0)[0] is False


def test_a_zero_limit_disables_throttling():
    limiter = RateLimiter(per_minute=0)
    assert limiter.enabled is False
    assert all(limiter.check("a", now=100.0)[0] for _ in range(1000))


def test_finished_windows_are_pruned_rather_than_accumulating():
    """A spray of one-off clients must not grow the limiter without bound."""
    limiter = RateLimiter(per_minute=5)
    for index in range(MAX_TRACKED_CLIENTS + 10):
        limiter.check(f"client-{index}", now=100.0)
    # Everything is still inside its window, so the reset path is the one that
    # keeps memory bounded.
    assert len(limiter._hits) <= MAX_TRACKED_CLIENTS + 1

    limiter.check("later", now=200.0)
    assert len(limiter._hits) < MAX_TRACKED_CLIENTS


# -- identifying the client ------------------------------------------------


def test_the_socket_address_is_used_by_default():
    assert client_key(fake_request(host="9.9.9.9"), trust_proxy=False) == "9.9.9.9"


def test_a_spoofed_forwarded_header_is_ignored_when_not_behind_a_proxy():
    """Trusting X-Forwarded-For unconditionally makes the limit free to evade."""
    request = fake_request(host="9.9.9.9", forwarded="1.1.1.1")
    assert client_key(request, trust_proxy=False) == "9.9.9.9"


def test_the_forwarded_header_is_honoured_when_behind_a_trusted_proxy():
    request = fake_request(host="10.0.0.1", forwarded="1.1.1.1, 10.0.0.2")
    assert client_key(request, trust_proxy=True) == "1.1.1.1"


def test_a_missing_client_does_not_raise():
    assert client_key(fake_request(host=None), trust_proxy=False) == "unknown"
