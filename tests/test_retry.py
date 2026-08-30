"""Backoff retries the failures that pass and nothing else."""

from __future__ import annotations

import pytest

from ai_market.retry import MAX_BACKOFF_SECONDS, backoff_delay, retry_call


class Transient(Exception):
    pass


class Permanent(Transient):
    """A subclass that must never be retried, even though its base class is."""


def collector():
    slept: list[float] = []
    return slept, slept.append


def test_delay_doubles_and_is_capped():
    assert [backoff_delay(n, 2.0, jitter=False) for n in range(1, 5)] == [2.0, 4.0, 8.0, 16.0]
    assert backoff_delay(20, 2.0, jitter=False) == MAX_BACKOFF_SECONDS


def test_jitter_stays_within_a_quarter_of_the_delay():
    delays = [backoff_delay(1, 4.0) for _ in range(50)]
    assert all(4.0 <= d <= 5.0 for d in delays)
    assert len(set(delays)) > 1  # actually varying, not a constant


def test_a_successful_call_is_not_retried():
    calls = []
    result = retry_call(lambda: calls.append(1) or "ok", attempts=3, sleep=lambda _: None)
    assert result == "ok" and len(calls) == 1


def test_it_retries_until_it_succeeds():
    calls = []
    slept, sleep = collector()

    def flaky():
        calls.append(1)
        if len(calls) < 3:
            raise Transient("not yet")
        return "ok"

    assert retry_call(
        flaky, attempts=5, base_delay=1.0, retry_on=(Transient,), sleep=sleep, jitter=False
    ) == "ok"
    assert len(calls) == 3
    assert slept == [1.0, 2.0]


def test_the_last_exception_is_raised_once_attempts_run_out():
    slept, sleep = collector()

    def always_fails():
        raise Transient("still broken")

    with pytest.raises(Transient, match="still broken"):
        retry_call(always_fails, attempts=3, retry_on=(Transient,), sleep=sleep, jitter=False)
    # Two sleeps for three attempts - it never sleeps after the last one.
    assert len(slept) == 2


def test_unlisted_exceptions_propagate_immediately():
    calls = []

    def raises_value_error():
        calls.append(1)
        raise ValueError("not retryable")

    with pytest.raises(ValueError):
        retry_call(raises_value_error, attempts=4, retry_on=(Transient,), sleep=lambda _: None)
    assert len(calls) == 1


def test_give_up_on_wins_over_retry_on():
    calls = []

    def raises_permanent():
        calls.append(1)
        raise Permanent("config is wrong")

    with pytest.raises(Permanent):
        retry_call(
            raises_permanent,
            attempts=4,
            retry_on=(Transient,),
            give_up_on=(Permanent,),
            sleep=lambda _: None,
        )
    assert len(calls) == 1


def test_zero_attempts_is_rejected():
    with pytest.raises(ValueError):
        retry_call(lambda: None, attempts=0)
