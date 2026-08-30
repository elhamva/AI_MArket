"""Logging for a service that handles API keys and user contact details.

Two things matter in production and neither is the default:

* logs must be machine-readable, so ``AIM_LOG_FORMAT=json`` emits one JSON
  object per line for whatever ships them;
* logs must never carry a secret. Anything a provider key was interpolated
  into - a URL, an exception repr, a request dump - passes through
  :class:`RedactingFilter` on its way out.
"""

from __future__ import annotations

import io
import json
import logging
import re
import sys
import traceback
from typing import Iterable, List, Optional

#: Secret-shaped strings that leak even when no configured value matches:
#: a key pasted into a URL, a bearer header echoed by a library.
_PATTERNS: List[re.Pattern[str]] = [
    re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{8,}"),
    re.compile(r"\bSG\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}"),
    re.compile(r"\bre_[A-Za-z0-9_\-]{8,}"),
    re.compile(r"\bAC[0-9a-fA-F]{32}\b"),
    re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._\-+/=]{8,}"),
    re.compile(r"(?i)\b(api[_-]?key|auth[_-]?token|password)\s*[=:]\s*\S+"),
]

REDACTED = "[redacted]"

#: Third-party loggers that are chatty at INFO and say nothing we need.
_NOISY = ("httpx", "httpcore", "urllib3", "anthropic._base_client", "uvicorn.access")


def redact(text: str, extra_secrets: Iterable[str] = ()) -> str:
    """Replace known secrets and secret-shaped substrings with a marker."""
    for secret in extra_secrets:
        if secret and len(secret) >= 8:
            text = text.replace(secret, REDACTED)
    for pattern in _PATTERNS:
        text = pattern.sub(REDACTED, text)
    return text


def _render_exception(exc_info) -> str:
    """Same output as ``logging.Formatter.formatException``, without a formatter."""
    buffer = io.StringIO()
    traceback.print_exception(exc_info[0], exc_info[1], exc_info[2], None, buffer)
    return buffer.getvalue().rstrip("\n")


class RedactingFilter(logging.Filter):
    """Scrubs secrets from the rendered message and from exception text.

    Applied as a filter rather than inside a formatter so it protects every
    handler, including ones a host platform attaches on its own.

    Tracebacks need care: a filter runs *before* any formatter, so
    ``record.exc_text`` is still empty at this point and a secret inside an
    exception message would sail straight through. So the traceback is rendered
    here, scrubbed, and cached on the record - formatters reuse a populated
    ``exc_text`` rather than re-deriving it from ``exc_info``.
    """

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        super().__init__()
        self.secrets = [s for s in secrets if s and len(s) >= 8]

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # a broken format string must not take the process down
            return True
        cleaned = redact(message, self.secrets)
        if cleaned != message:
            record.msg = cleaned
            record.args = ()
        if record.exc_info and not record.exc_text:
            try:
                record.exc_text = _render_exception(record.exc_info)
            except Exception:
                record.exc_text = "[traceback unavailable]"
        if record.exc_text:
            record.exc_text = redact(record.exc_text, self.secrets)
        return True


class JsonFormatter(logging.Formatter):
    """One JSON object per line: timestamp, level, logger, message, exception."""

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if record.exc_text or record.exc_info:
            # Prefer the cached text: RedactingFilter has already scrubbed it.
            payload["exception"] = record.exc_text or self.formatException(record.exc_info)
        for key, value in getattr(record, "extra_fields", {}).items():
            payload[key] = value
        return json.dumps(payload, default=str)


def configure_logging(
    level: str = "INFO",
    fmt: str = "text",
    secrets: Iterable[str] = (),
    stream: Optional[object] = None,
) -> None:
    """Install a single stdout handler. Safe to call more than once."""
    handler = logging.StreamHandler(stream or sys.stdout)
    handler.addFilter(RedactingFilter(secrets))
    if fmt == "json":
        handler.setFormatter(JsonFormatter())
    else:
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s"))

    root = logging.getLogger()
    for existing in list(root.handlers):
        root.removeHandler(existing)
    root.addHandler(handler)
    root.setLevel(getattr(logging, level.upper(), logging.INFO))

    for name in _NOISY:
        logging.getLogger(name).setLevel(logging.WARNING)
