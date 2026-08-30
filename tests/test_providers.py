"""Market data clients: response parsing, and what they do when a venue misbehaves.

No network. Each provider is handed a stub session replaying real response
shapes, because the failure that matters is a parsing bug on a payload the
venue actually sends, not a mocked dict that agrees with our assumptions.
"""

from __future__ import annotations

import json

import pytest
import requests

from ai_market.market.providers import (
    BinanceProvider,
    FearGreedProvider,
    FredProvider,
    StooqProvider,
    YahooProvider,
    build_session,
)


class StubResponse:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload
        self.text = text if text else (json.dumps(payload) if payload is not None else "")
        self.headers = {}

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


class StubSession:
    """Records requests and replays one scripted response per call."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []
        self.headers = {}

    def get(self, url, params=None, headers=None, timeout=None):
        self.calls.append({"url": url, "params": params or {}, "timeout": timeout})
        r = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        if isinstance(r, Exception):
            raise r
        return r


# -- Binance ---------------------------------------------------------------

KLINE = [
    [1756512000000, "63000.00", "64500.00", "62800.00", "64180.00", "1285.4321",
     1756598399999, "0", 0, "0", "0", "0"],
    [1756598400000, "64180.00", "65100.00", "63900.00", "64900.00", "1401.2000",
     1756684799999, "0", 0, "0", "0", "0"],
]


def test_binance_parses_klines_into_candles():
    session = StubSession(StubResponse(payload=KLINE))
    bars = BinanceProvider(session=session, base="https://x").candles("btcusdt")

    assert len(bars) == 2
    assert bars[0].close == 64180.0 and bars[0].high == 64500.0
    assert bars[1].volume == pytest.approx(1401.2)
    assert bars[0].ts.startswith("2025-") or bars[0].ts.startswith("2026-")


def test_binance_uppercases_the_symbol_and_asks_for_daily_bars():
    session = StubSession(StubResponse(payload=KLINE))
    BinanceProvider(session=session, base="https://x").candles("btcusdt")

    assert session.calls[0]["params"]["symbol"] == "BTCUSDT"
    assert session.calls[0]["params"]["interval"] == "1d"


def test_binance_caps_the_limit_at_the_api_maximum():
    session = StubSession(StubResponse(payload=KLINE))
    BinanceProvider(session=session, base="https://x").candles("BTCUSDT", limit=5000)
    assert session.calls[0]["params"]["limit"] == 1000


def test_binance_skips_a_malformed_row_rather_than_failing_the_fetch():
    session = StubSession(StubResponse(payload=[KLINE[0], ["bad"], KLINE[1]]))
    assert len(BinanceProvider(session=session, base="https://x").candles("BTCUSDT")) == 2


def test_binance_parses_a_ticker():
    session = StubSession(StubResponse(payload={
        "symbol": "BTCUSDT", "lastPrice": "64180.00", "priceChangePercent": "1.84", "volume": "1285.4"
    }))
    quote = BinanceProvider(session=session, base="https://x").quote("BTCUSDT")
    assert quote.price == 64180.0 and quote.change_pct == 1.84 and quote.venue == "binance"


@pytest.mark.parametrize("response", [
    StubResponse(status_code=503),
    StubResponse(status_code=200, payload=None, text="<html>maintenance</html>"),
    requests.ConnectTimeout("timed out"),
])
def test_binance_degrades_to_empty_rather_than_raising(response):
    session = StubSession(response)
    provider = BinanceProvider(session=session, base="https://x")
    assert provider.candles("BTCUSDT") == []
    assert provider.quote("BTCUSDT") is None


# -- Yahoo -----------------------------------------------------------------


def yahoo_payload(closes):
    n = len(closes)
    return {"chart": {"result": [{
        "timestamp": [1756512000 + i * 86400 for i in range(n)],
        "indicators": {"quote": [{
            "open": [100.0] * n, "high": [101.0] * n, "low": [99.0] * n,
            "close": closes, "volume": [1000.0] * n,
        }]},
    }]}}


def test_yahoo_parses_a_chart_response():
    session = StubSession(StubResponse(payload=yahoo_payload([100.0, 101.0, 102.0])))
    bars = YahooProvider(session=session, base="https://x").candles("NVDA")
    assert [b.close for b in bars] == [100.0, 101.0, 102.0]


def test_yahoo_skips_null_bars_instead_of_interpolating_them():
    """Yahoo pads halts and holidays with nulls. Inventing a price there would
    feed a fabricated candle straight into the indicators."""
    session = StubSession(StubResponse(payload=yahoo_payload([100.0, None, 102.0])))
    bars = YahooProvider(session=session, base="https://x").candles("NVDA")
    assert [b.close for b in bars] == [100.0, 102.0]


def test_yahoo_returns_empty_on_an_unknown_symbol():
    session = StubSession(StubResponse(payload={"chart": {"result": None}}))
    assert YahooProvider(session=session, base="https://x").candles("NOPE") == []


def test_yahoo_honours_the_limit():
    session = StubSession(StubResponse(payload=yahoo_payload([float(i) for i in range(50)])))
    assert len(YahooProvider(session=session, base="https://x").candles("NVDA", limit=10)) == 10


# -- Stooq -----------------------------------------------------------------

STOOQ_CSV = (
    "Date,Open,High,Low,Close,Volume\n"
    "2026-08-27,860.00,872.00,858.00,870.00,41000000\n"
    "2026-08-28,870.00,884.00,868.00,880.00,39000000\n"
)


def test_stooq_parses_csv():
    session = StubSession(StubResponse(text=STOOQ_CSV))
    bars = StooqProvider(session=session, base="https://x").candles("nvda.us")
    assert [b.close for b in bars] == [870.0, 880.0]
    assert bars[0].ts == "2026-08-27"


def test_stooq_rejects_a_non_csv_body():
    """Stooq answers 200 with an error page for an unknown symbol."""
    session = StubSession(StubResponse(text="Exceeded the daily hits limit"))
    assert StooqProvider(session=session, base="https://x").candles("bogus") == []


def test_stooq_skips_rows_with_missing_fields():
    session = StubSession(StubResponse(text=STOOQ_CSV + "2026-08-29,,,,,\n"))
    assert len(StooqProvider(session=session, base="https://x").candles("nvda.us")) == 2


# -- FRED ------------------------------------------------------------------


def test_fred_takes_the_last_real_observation():
    """FRED writes '.' for a missing print; that is not a zero."""
    csv = "DATE,DGS10\n2026-08-26,4.201\n2026-08-27,.\n2026-08-28,4.128\n"
    session = StubSession(StubResponse(text=csv))
    reading = FredProvider(session=session, base="https://x").reading("treasury_10y")
    assert reading.value == 4.128 and reading.observed_at == "2026-08-28"


def test_fred_maps_friendly_names_to_series_ids():
    session = StubSession(StubResponse(text="DATE,UNRATE\n2026-08-01,4.1\n"))
    FredProvider(session=session, base="https://x").reading("unemployment")
    assert session.calls[0]["params"]["id"] == "UNRATE"


def test_fred_passes_an_unmapped_id_through():
    session = StubSession(StubResponse(text="DATE,CPIAUCSL\n2026-08-01,315.0\n"))
    FredProvider(session=session, base="https://x").reading("CPIAUCSL")
    assert session.calls[0]["params"]["id"] == "CPIAUCSL"


def test_fred_returns_none_when_every_observation_is_missing():
    session = StubSession(StubResponse(text="DATE,DGS10\n2026-08-26,.\n2026-08-27,.\n"))
    assert FredProvider(session=session, base="https://x").reading("treasury_10y") is None


# -- fear & greed ----------------------------------------------------------


def test_fear_greed_separates_the_label_from_the_timestamp():
    """The venue's wording ('Greed') is a label, not an observation time."""
    session = StubSession(StubResponse(payload={"data": [
        {"value": "63", "value_classification": "Greed", "timestamp": "1756512000"}
    ]}))
    reading = FearGreedProvider(session=session, base="https://x").reading()
    assert reading.value == 63.0
    assert reading.label == "Greed"
    assert reading.observed_at.count("-") == 2  # a date, not the word 'Greed'
    assert "[Greed]" in reading.describe()


def test_fear_greed_handles_an_empty_payload():
    session = StubSession(StubResponse(payload={"data": []}))
    assert FearGreedProvider(session=session, base="https://x").reading() is None


# -- session ---------------------------------------------------------------


def test_the_session_retries_throttling_and_5xx_at_the_transport_layer():
    session = build_session()
    try:
        retry = session.get_adapter("https://x").max_retries
        assert 429 in retry.status_forcelist and 503 in retry.status_forcelist
        assert retry.respect_retry_after_header is True
    finally:
        session.close()
