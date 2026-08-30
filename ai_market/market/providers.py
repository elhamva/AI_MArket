"""Live market data clients.

Real endpoints, real response shapes. Nothing here is reachable from a sandbox
whose egress policy denies them, but the code does not know or care about that:
give it a network and it fetches live data.

Every provider returns normalized types (:class:`Candle`, :class:`Quote`) so the
indicator engine and the analyst agent never learn which venue a number came
from. Failures return ``None`` or an empty list and are logged - one dead
venue must not take down a run, exactly as with the news feeds.
"""

from __future__ import annotations

import csv
import io
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Protocol

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from .indicators import Candle

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 15.0


@dataclass(frozen=True)
class Quote:
    """A last price and its session change, whatever the venue calls them."""

    symbol: str
    price: float
    change_pct: Optional[float] = None
    volume: Optional[float] = None
    venue: str = ""


@dataclass(frozen=True)
class MacroReading:
    """One macro series observation - rates, unemployment, sentiment."""

    series: str
    value: float
    observed_at: str
    source: str
    #: A venue's own wording for the value, where it publishes one (fear &
    #: greed calls 63 "Greed"). Kept separate from observed_at, which is a time.
    label: str = ""

    def describe(self) -> str:
        detail = f" [{self.label}]" if self.label else ""
        return f"{self.value}{detail} (as of {self.observed_at}, {self.source})"


def build_session(user_agent: str = "ai-market-signal/0.1", timeout: float = DEFAULT_TIMEOUT) -> requests.Session:
    """Pooled session that retries throttling and 5xx at the transport layer."""
    session = requests.Session()
    retry = Retry(
        total=2,
        backoff_factor=1.0,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset({"GET"}),
        raise_on_status=False,
        respect_retry_after_header=True,
    )
    adapter = HTTPAdapter(max_retries=retry, pool_maxsize=8)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.headers.update({"User-Agent": user_agent, "Accept": "application/json, text/csv;q=0.9, */*;q=0.5"})
    return session


class CandleProvider(Protocol):
    """The seam the snapshot builder depends on, so tests supply fixtures."""

    name: str

    def candles(self, symbol: str, limit: int = 250) -> List[Candle]: ...


class ProviderError(RuntimeError):
    """The provider could not be read. Callers degrade rather than abort."""


def _get_json(session: requests.Session, url: str, params: Optional[Dict[str, Any]] = None,
              timeout: float = DEFAULT_TIMEOUT, label: str = "provider") -> Optional[Any]:
    try:
        response = session.get(url, params=params, timeout=timeout)
    except requests.RequestException as exc:
        logger.warning("%s unreachable: %s", label, exc)
        return None
    if response.status_code >= 400:
        logger.warning("%s returned %s", label, response.status_code)
        return None
    try:
        return response.json()
    except ValueError as exc:
        logger.warning("%s returned unparseable JSON: %s", label, exc)
        return None


# --------------------------------------------------------------------------
# crypto - Binance, the venue the strategy document names
# --------------------------------------------------------------------------


class BinanceProvider:
    """Spot klines and 24h tickers. No API key needed for public market data."""

    name = "binance"

    def __init__(self, session: Optional[requests.Session] = None, base: str = "https://api.binance.com") -> None:
        self.session = session or build_session()
        self.base = base.rstrip("/")

    def candles(self, symbol: str, limit: int = 250, interval: str = "1d") -> List[Candle]:
        """Daily bars by default - the strategy asks for daily divergences."""
        payload = _get_json(
            self.session,
            f"{self.base}/api/v3/klines",
            {"symbol": symbol.upper(), "interval": interval, "limit": min(limit, 1000)},
            label=f"binance klines {symbol}",
        )
        if not isinstance(payload, list):
            return []
        out: List[Candle] = []
        for row in payload:
            try:
                # [open_time, open, high, low, close, volume, close_time, ...]
                out.append(
                    Candle(
                        ts=datetime.fromtimestamp(row[0] / 1000, tz=timezone.utc).isoformat(timespec="seconds"),
                        open=float(row[1]),
                        high=float(row[2]),
                        low=float(row[3]),
                        close=float(row[4]),
                        volume=float(row[5]),
                    )
                )
            except (IndexError, TypeError, ValueError) as exc:
                logger.warning("binance kline row skipped for %s: %s", symbol, exc)
        return out

    def quote(self, symbol: str) -> Optional[Quote]:
        payload = _get_json(
            self.session,
            f"{self.base}/api/v3/ticker/24hr",
            {"symbol": symbol.upper()},
            label=f"binance ticker {symbol}",
        )
        if not isinstance(payload, dict) or "lastPrice" not in payload:
            return None
        try:
            return Quote(
                symbol=symbol.upper(),
                price=float(payload["lastPrice"]),
                change_pct=float(payload.get("priceChangePercent", 0.0)),
                volume=float(payload.get("volume", 0.0)),
                venue=self.name,
            )
        except (TypeError, ValueError) as exc:
            logger.warning("binance ticker unparseable for %s: %s", symbol, exc)
            return None


# --------------------------------------------------------------------------
# equities - Yahoo chart API, with Stooq as a keyless fallback
# --------------------------------------------------------------------------


class YahooProvider:
    """Yahoo's chart endpoint. Public, keyless, and rate limited in practice."""

    name = "yahoo"

    def __init__(self, session: Optional[requests.Session] = None,
                 base: str = "https://query1.finance.yahoo.com") -> None:
        self.session = session or build_session()
        self.base = base.rstrip("/")

    def candles(self, symbol: str, limit: int = 250, interval: str = "1d") -> List[Candle]:
        payload = _get_json(
            self.session,
            f"{self.base}/v8/finance/chart/{symbol}",
            {"range": "2y", "interval": interval},
            label=f"yahoo chart {symbol}",
        )
        result = (((payload or {}).get("chart") or {}).get("result") or [None])[0]
        if not result:
            return []
        stamps = result.get("timestamp") or []
        quote = ((result.get("indicators") or {}).get("quote") or [{}])[0]
        opens, highs = quote.get("open") or [], quote.get("high") or []
        lows, closes_ = quote.get("low") or [], quote.get("close") or []
        volumes = quote.get("volume") or []

        out: List[Candle] = []
        for i, ts in enumerate(stamps):
            values = (
                _at(opens, i), _at(highs, i), _at(lows, i), _at(closes_, i), _at(volumes, i)
            )
            # Yahoo pads holidays and halts with nulls; a bar with a missing
            # close cannot be used and must not be interpolated into existence.
            if any(v is None for v in values[:4]):
                continue
            out.append(
                Candle(
                    ts=datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec="seconds"),
                    open=float(values[0]), high=float(values[1]), low=float(values[2]),
                    close=float(values[3]), volume=float(values[4] or 0.0),
                )
            )
        return out[-limit:]


def _at(seq: List[Any], index: int) -> Any:
    return seq[index] if index < len(seq) else None


class StooqProvider:
    """CSV daily bars. No key, no JSON, and a useful second opinion."""

    name = "stooq"

    def __init__(self, session: Optional[requests.Session] = None, base: str = "https://stooq.com") -> None:
        self.session = session or build_session()
        self.base = base.rstrip("/")

    def candles(self, symbol: str, limit: int = 250) -> List[Candle]:
        try:
            response = self.session.get(
                f"{self.base}/q/d/l/", params={"s": symbol.lower(), "i": "d"}, timeout=DEFAULT_TIMEOUT
            )
        except requests.RequestException as exc:
            logger.warning("stooq unreachable for %s: %s", symbol, exc)
            return []
        if response.status_code >= 400 or not response.text.startswith("Date"):
            logger.warning("stooq returned no series for %s", symbol)
            return []

        out: List[Candle] = []
        for row in csv.DictReader(io.StringIO(response.text)):
            try:
                out.append(
                    Candle(
                        ts=row["Date"], open=float(row["Open"]), high=float(row["High"]),
                        low=float(row["Low"]), close=float(row["Close"]),
                        volume=float(row.get("Volume") or 0.0),
                    )
                )
            except (KeyError, TypeError, ValueError):
                continue
        return out[-limit:]


# --------------------------------------------------------------------------
# macro - the fundamental half of the strategy
# --------------------------------------------------------------------------


class FredProvider:
    """US macro series via the keyless CSV endpoint.

    DGS10 is the 10-year Treasury, UNRATE the unemployment rate - the two
    series the strategy document weights most heavily on the fundamental side.
    """

    name = "fred"
    SERIES = {"treasury_10y": "DGS10", "unemployment": "UNRATE", "fed_funds": "DFF"}

    def __init__(self, session: Optional[requests.Session] = None,
                 base: str = "https://fred.stlouisfed.org") -> None:
        self.session = session or build_session()
        self.base = base.rstrip("/")

    def reading(self, key: str) -> Optional[MacroReading]:
        series_id = self.SERIES.get(key, key)
        try:
            response = self.session.get(
                f"{self.base}/graph/fredgraph.csv", params={"id": series_id}, timeout=DEFAULT_TIMEOUT
            )
        except requests.RequestException as exc:
            logger.warning("fred unreachable for %s: %s", series_id, exc)
            return None
        if response.status_code >= 400:
            logger.warning("fred returned %s for %s", response.status_code, series_id)
            return None

        latest: Optional[MacroReading] = None
        for row in csv.DictReader(io.StringIO(response.text)):
            values = list(row.values())
            if len(values) < 2:
                continue
            # FRED writes "." for a missing observation; the last real value wins.
            try:
                value = float(values[1])
            except (TypeError, ValueError):
                continue
            latest = MacroReading(series=key, value=value, observed_at=values[0], source=self.name)
        return latest


class FearGreedProvider:
    """The crypto fear & greed index the strategy document asks to be watched."""

    name = "fear_greed"

    def __init__(self, session: Optional[requests.Session] = None,
                 base: str = "https://api.alternative.me") -> None:
        self.session = session or build_session()
        self.base = base.rstrip("/")

    def reading(self) -> Optional[MacroReading]:
        payload = _get_json(self.session, f"{self.base}/fng/", {"limit": 1}, label="fear & greed")
        entries = (payload or {}).get("data") or []
        if not entries:
            return None
        try:
            entry = entries[0]
            stamp = entry.get("timestamp", "")
            if str(stamp).isdigit():
                stamp = datetime.fromtimestamp(int(stamp), tz=timezone.utc).date().isoformat()
            return MacroReading(
                series="fear_greed",
                value=float(entry["value"]),
                observed_at=str(stamp),
                source=self.name,
                label=entry.get("value_classification", ""),
            )
        except (KeyError, TypeError, ValueError) as exc:
            logger.warning("fear & greed unparseable: %s", exc)
            return None
