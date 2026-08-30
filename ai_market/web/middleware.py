"""Middleware for an instance that faces the public internet.

The read API is deliberately unauthenticated - the dashboard is the point -
which means the internet can call it as fast as it likes. These three pieces
are what make that safe to expose:

* :class:`RateLimitMiddleware` bounds request rate per client;
* :class:`SecurityHeadersMiddleware` sets the headers a browser needs to not
  treat this origin as a sniffing or framing opportunity;
* :class:`RequestLogMiddleware` gives an access log that can be shipped and
  searched, since uvicorn's own is disabled in favour of structured output.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Callable, Dict, Optional, Tuple

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

logger = logging.getLogger(__name__)

#: Probes must never be rate limited or they stop being probes: an
#: orchestrator polling /readyz every few seconds would throttle itself out of
#: service exactly when it most needs an answer.
EXEMPT_PATHS = frozenset({"/healthz", "/readyz", "/favicon.svg"})

#: Cap on tracked clients, so a spray of spoofed sources cannot grow the
#: limiter's memory without bound.
MAX_TRACKED_CLIENTS = 10_000


class RateLimiter:
    """Fixed-window counter per client key. Thread-safe, in-memory, per-process.

    Fixed windows can let through up to 2x the limit across a window boundary.
    That is a fine trade here: this exists to stop a runaway script or a lazy
    scraper, not to meter a paid API. A multi-instance deployment needs a
    shared store instead - the README says so.
    """

    def __init__(self, per_minute: int, window_seconds: float = 60.0) -> None:
        self.per_minute = per_minute
        self.window_seconds = window_seconds
        self._hits: Dict[str, Tuple[float, int]] = {}
        self._lock = threading.Lock()

    @property
    def enabled(self) -> bool:
        return self.per_minute > 0

    def check(self, key: str, now: Optional[float] = None) -> Tuple[bool, int]:
        """(allowed, retry_after_seconds) for one request from ``key``."""
        if not self.enabled:
            return True, 0
        now = now if now is not None else time.monotonic()

        with self._lock:
            window_start, count = self._hits.get(key, (now, 0))
            if now - window_start >= self.window_seconds:
                window_start, count = now, 0

            if count >= self.per_minute:
                retry_after = max(1, int(self.window_seconds - (now - window_start)) + 1)
                return False, retry_after

            self._hits[key] = (window_start, count + 1)
            if len(self._hits) > MAX_TRACKED_CLIENTS:
                self._prune(now)
            return True, 0

    def _prune(self, now: float) -> None:
        """Drop finished windows. Called with the lock held."""
        expired = [k for k, (start, _) in self._hits.items() if now - start >= self.window_seconds]
        for key in expired:
            del self._hits[key]
        if len(self._hits) > MAX_TRACKED_CLIENTS:
            # Everything is live and we are still over: this is an attack, not
            # traffic. Drop the table rather than grow it; the worst case is
            # that a burst of clients each get one extra window.
            logger.warning("rate limiter tracking %d clients; resetting", len(self._hits))
            self._hits.clear()


def client_key(request: Request, trust_proxy: bool) -> str:
    """The client's address, honouring X-Forwarded-For only when told to.

    Trusting the header unconditionally would make the rate limit trivially
    evadable - anyone can send whatever X-Forwarded-For they like - so it is
    used only when a trusted proxy is known to be in front (AIM_TRUST_PROXY).
    """
    if trust_proxy:
        forwarded = request.headers.get("x-forwarded-for", "")
        if forwarded:
            # Left-most entry is the original client; the rest are proxies.
            return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


class RateLimitMiddleware(BaseHTTPMiddleware):
    def __init__(self, app, limiter: RateLimiter, trust_proxy: bool = False) -> None:
        super().__init__(app)
        self.limiter = limiter
        self.trust_proxy = trust_proxy

    async def dispatch(self, request: Request, call_next: Callable) -> Response:
        if not self.limiter.enabled or request.url.path in EXEMPT_PATHS:
            return await call_next(request)

        key = client_key(request, self.trust_proxy)
        allowed, retry_after = self.limiter.check(key)
        if not allowed:
            logger.warning("rate limited %s on %s", key, request.url.path)
            return JSONResponse(
                {"detail": "rate limit exceeded"},
                status_code=429,
                headers={"Retry-After": str(retry_after)},
            )
        return await call_next(request)


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Headers this app can set for itself, whatever proxy sits in front."""

    async def dispatch(self, request: Request, call_next: Callable) -> Response:
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        return response


class RequestLogMiddleware(BaseHTTPMiddleware):
    """One structured line per request. Query strings are dropped, not logged:
    they can carry a watchlist keyword, and an access log is the last place
    that should end up."""

    async def dispatch(self, request: Request, call_next: Callable) -> Response:
        started = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception:
            elapsed_ms = (time.perf_counter() - started) * 1000
            logger.exception(
                "%s %s -> unhandled exception in %.1fms",
                request.method,
                request.url.path,
                elapsed_ms,
            )
            raise
        elapsed_ms = (time.perf_counter() - started) * 1000
        logger.info(
            "%s %s -> %d in %.1fms",
            request.method,
            request.url.path,
            response.status_code,
            elapsed_ms,
        )
        return response
