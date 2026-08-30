"""Logs must be shippable and must never carry a key."""

from __future__ import annotations

import io
import json
import logging

import pytest

from ai_market.logging_setup import REDACTED, JsonFormatter, RedactingFilter, configure_logging, redact


@pytest.fixture
def stream():
    buffer = io.StringIO()
    yield buffer
    logging.getLogger().handlers.clear()


#: Assembled at runtime rather than written as literals. A well-formed Twilio
#: SID or Anthropic key sitting in the source trips GitHub's push-protection
#: scanner - which is the same instinct this module exists to serve, so the
#: fixtures dodge it rather than the repository opting out of it.
_HEX32 = "0123456789abcdef" * 2
LEAKS = [
    "sk-" + "ant-api03-abcdefghijklmnop",
    "SG." + "abcdefghijklm.nopqrstuvwxyz",
    "re_" + "abcdefghijklmnop",
    "AC" + _HEX32,
    "Authorization: Bearer " + "abcdefghijklmnop",
    "api_key=" + "abcdefghijklmnop",
]


@pytest.mark.parametrize("leak", LEAKS, ids=lambda leak: leak.split()[0][:12])
def test_secret_shaped_strings_are_redacted(leak):
    cleaned = redact(leak)

    assert REDACTED in cleaned
    # The distinctive tail of the secret must be gone, not merely shortened.
    assert leak[-12:] not in cleaned


def test_configured_secrets_are_redacted_even_when_shapeless():
    assert redact("token=hunter2hunter2", ["hunter2hunter2"]) == f"token={REDACTED}"


def test_ordinary_text_is_left_alone():
    message = "analyzed 12 items from techcrunch-ai in 4.2s"
    assert redact(message) == message


def test_the_filter_scrubs_the_formatted_message(stream):
    configure_logging("INFO", "text", secrets=["supersecretvalue"], stream=stream)
    logging.getLogger("test").info("sending with %s", "supersecretvalue")

    assert "supersecretvalue" not in stream.getvalue()
    assert REDACTED in stream.getvalue()


def test_the_filter_scrubs_exception_text(stream):
    configure_logging("INFO", "text", secrets=["supersecretvalue"], stream=stream)
    try:
        raise RuntimeError("provider rejected key supersecretvalue")
    except RuntimeError:
        logging.getLogger("test").exception("send failed")

    assert "supersecretvalue" not in stream.getvalue()


def test_a_broken_format_string_does_not_take_the_process_down():
    record = logging.LogRecord("t", logging.INFO, __file__, 1, "%d items", ("not-a-number",), None)
    assert RedactingFilter([]).filter(record) is True


def test_json_output_is_one_object_per_line(stream):
    configure_logging("INFO", "json", stream=stream)
    logging.getLogger("pipeline").warning("feed %s is empty", "the-verge")

    payload = json.loads(stream.getvalue().strip())
    assert payload["level"] == "WARNING"
    assert payload["logger"] == "pipeline"
    assert payload["message"] == "feed the-verge is empty"
    assert payload["ts"]


def test_json_formatter_includes_the_traceback():
    try:
        raise ValueError("boom")
    except ValueError:
        import sys

        record = logging.LogRecord("t", logging.ERROR, __file__, 1, "failed", (), sys.exc_info())
    payload = json.loads(JsonFormatter().format(record))
    assert "ValueError: boom" in payload["exception"]


def test_configuring_twice_does_not_duplicate_handlers(stream):
    configure_logging("INFO", "text", stream=stream)
    configure_logging("INFO", "text", stream=stream)
    logging.getLogger("test").info("once")

    assert stream.getvalue().count("once") == 1
