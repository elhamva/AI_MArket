"""Exponential backoff for calls that fail for reasons that pass.

Every upstream this pipeline touches - the Anthropic API, feed hosts, SendGrid,
Twilio - rate limits or drops connections occasionally. Retrying those is the
difference between a run that loses an hour of news and one that does not.
Retrying a 401, on the other hand, just burns quota, so the caller states
exactly which exceptions are worth a second attempt.
"""

from __future__ import annotations

import logging
import random
import time
from typing import Callable, Optional, Tuple, Type, TypeVar

logger = logging.getLogger(__name__)

T = TypeVar("T")

#: Cap on a single sleep, so a large attempt count cannot wedge a run for hours.
MAX_BACKOFF_SECONDS = 60.0


def backoff_delay(attempt: int, base: float, jitter: bool = True) -> float:
    """Delay before ``attempt`` (1-based): base * 2^(attempt-1), capped, jittered.

    Jitter matters when several workers are throttled at once - without it they
    retry in lockstep and rebuild the same spike that throttled them.
    """
    delay = min(base * (2 ** max(attempt - 1, 0)), MAX_BACKOFF_SECONDS)
    if jitter and delay > 0:
        delay += random.uniform(0, delay * 0.25)
    return delay


def retry_call(
    func: Callable[[], T],
    *,
    attempts: int = 3,
    base_delay: float = 2.0,
    retry_on: Tuple[Type[BaseException], ...] = (Exception,),
    give_up_on: Tuple[Type[BaseException], ...] = (),
    description: str = "call",
    sleep: Callable[[float], None] = time.sleep,
    jitter: bool = True,
) -> T:
    """Call ``func``, retrying listed exceptions up to ``attempts`` times total.

    ``give_up_on`` wins over ``retry_on``, so a subclass that is never worth
    retrying (a config error under a broad API-error base class) fails fast.
    The last exception is re-raised once the attempts are spent.
    """
    if attempts < 1:
        raise ValueError("attempts must be at least 1")

    last: BaseException
    for attempt in range(1, attempts + 1):
        try:
            return func()
        except give_up_on:
            raise
        except retry_on as exc:
            last = exc
            if attempt == attempts:
                break
            delay = backoff_delay(attempt, base_delay, jitter)
            logger.warning(
                "%s failed (attempt %d/%d), retrying in %.1fs: %s",
                description,
                attempt,
                attempts,
                delay,
                exc,
            )
            sleep(delay)
    raise last
