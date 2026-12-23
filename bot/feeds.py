"""Zero-API-key multi-source US equities market data feed (Python 3.13 stdlib only).

Because predicted.gg serves no market quotes (Decision 4), this module fetches
5-minute OHLCV bars from Yahoo Finance v8 (query1 -> query2) for immediate
multi-day warmup (390+ bars on tick 1), with Nasdaq public spot quotes and
optional PRICE_FEED_URL / REFERENCE_PRICES fallbacks.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import json
import math
import os
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

from .config import ETF_SYMBOLS
from .indicators import Bar

USER_AGENTS = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.1 Safari/605.1.15",
    "Mozilla/5.0 (X11; Linux x86_64; rv:133.0) Gecko/20100101 Firefox/133.0",
)


@dataclass
class FeedResult:
    symbol: str
    provider: str
    bars: list[Bar]
    last_price: float


def _http_get_json(url: str, timeout: float = 12.0, ua_idx: int = 0) -> dict[str, Any]:
    req = Request(
        url,
        method="GET",
        headers={
            "User-Agent": USER_AGENTS[ua_idx % len(USER_AGENTS)],
            "Accept": "application/json,text/plain,*/*",
            "Accept-Language": "en-US,en;q=0.9",
        },
    )
    with urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
        return data if isinstance(data, dict) else {}


def fetch_yahoo_5m(symbol: str, range_str: str = "5d", timeout: float = 12.0, retries: int = 2) -> FeedResult:
    """Fetch 5-minute OHLCV bars from Yahoo Finance v8 chart API (query1 -> query2) with 429 backoff."""
    last_err: Exception | None = None
    encoded = quote(symbol, safe="")
    hosts = ("query1.finance.yahoo.com", "query2.finance.yahoo.com")
    for attempt in range(retries + 1):
        for h_idx, host in enumerate(hosts):
            url = f"https://{host}/v8/finance/chart/{encoded}?interval=5m&range={range_str}"
            try:
                payload = _http_get_json(url, timeout=timeout, ua_idx=attempt + h_idx)
                results = (payload.get("chart") or {}).get("result") or []
                if not results:
                    raise RuntimeError(f"Empty Yahoo result for {symbol}")
                res = results[0]
                timestamps = res.get("timestamp") or []
                quotes = ((res.get("indicators") or {}).get("quote") or [{}])[0]
                opens = quotes.get("open") or []
                highs = quotes.get("high") or []
                lows = quotes.get("low") or []
                closes = quotes.get("close") or []
                volumes = quotes.get("volume") or []

                bars: list[Bar] = []
                for idx, ts in enumerate(timestamps):
                    if idx >= len(closes):
                        break
                    c = closes[idx]
                    if c is None:
                        continue
                    c_f = float(c)
                    if not math.isfinite(c_f) or c_f <= 0.0:
                        continue
                    o_raw = opens[idx] if idx < len(opens) and opens[idx] is not None else c_f
                    h_raw = highs[idx] if idx < len(highs) and highs[idx] is not None else max(float(o_raw), c_f)
                    l_raw = lows[idx] if idx < len(lows) and lows[idx] is not None else min(float(o_raw), c_f)
                    v_raw = volumes[idx] if idx < len(volumes) and volumes[idx] is not None else 0.0
                    bars.append(
                        Bar(
                            ts=int(ts),
                            open=float(o_raw),
                            high=max(float(h_raw), float(o_raw), c_f),
                            low=min(float(l_raw), float(o_raw), c_f),
                            close=c_f,
                            volume=max(0.0, float(v_raw)),
                        )
                    )
                if not bars:
                    raise RuntimeError(f"Zero valid bars from Yahoo {host} for {symbol}")
                provider = "yahoo:query1" if "query1" in host else "yahoo:query2"
                return FeedResult(symbol=symbol, provider=provider, bars=bars, last_price=bars[-1].close)
            except HTTPError as exc:
                last_err = exc
                if exc.code == 429 and attempt < retries:
                    time.sleep(1.2 * (attempt + 1))
            except Exception as exc:
                last_err = exc
    raise RuntimeError(f"Yahoo 5m feed failed for {symbol}: {last_err}")


def fetch_nasdaq_spot(symbol: str, timeout: float = 10.0) -> float:
    """Fallback real-time spot price from Nasdaq public quote endpoint."""
    asset_classes = ("etf", "stocks") if symbol.upper() in ETF_SYMBOLS else ("stocks", "etf")
    encoded = quote(symbol.upper(), safe="")
    last_err: Exception | None = None
    for ac in asset_classes:
        url = f"https://api.nasdaq.com/api/quote/{encoded}/info?assetclass={ac}"
        try:
            doc = _http_get_json(url, timeout=timeout)
            primary = (doc.get("data") or {}).get("primaryData") or {}
            raw = str(primary.get("lastSalePrice") or "").replace("$", "").replace(",", "").strip()
            if not raw:
                continue
            price = float(raw)
            if math.isfinite(price) and price > 0.0:
                return price
        except Exception as exc:
            last_err = exc
    raise RuntimeError(f"Nasdaq spot quote failed for {symbol}: {last_err}")


def parse_reference_prices(raw: str | None = None) -> dict[str, float]:
    """Parse REFERENCE_PRICES env var (JSON object or 'SYM=PRICE,...')."""
    text = (os.environ.get("REFERENCE_PRICES", "") if raw is None else raw).strip()
    out: dict[str, float] = {}
    if not text:
        return out
    if text.startswith("{"):
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            for k, v in parsed.items():
                val = float(v)
                if math.isfinite(val) and val > 0.0:
                    out[str(k).strip().upper()] = val
        return out
    for item in text.split(","):
        if "=" not in item:
            continue
        k, v = item.split("=", 1)
        val = float(v.strip())
        if k.strip() and math.isfinite(val) and val > 0.0:
            out[k.strip().upper()] = val
    return out


class EquityDataFeed:
    """Multi-provider US equity bar feed with local rolling buffer fallback."""

    def __init__(
        self,
        price_feed_url: str = "",
        reference_prices: dict[str, float] | None = None,
        reference_price: float | None = None,
        timeout: float = 12.0,
        min_request_gap_sec: float = 0.25,
        cache_ttl_sec: float = 60.0,
    ) -> None:
        self.price_feed_url = price_feed_url.strip()
        self.reference_prices = {k.upper(): v for k, v in (reference_prices or {}).items()}
        self.reference_price = reference_price
        self.timeout = timeout
        self.min_request_gap_sec = max(0.0, min_request_gap_sec)
        self.cache_ttl_sec = max(0.0, cache_ttl_sec)
        self._rolling: dict[str, deque[Bar]] = {}
        self._cache: dict[str, tuple[float, FeedResult]] = {}
        self._last_net_ts: float = 0.0

    def _pace(self) -> None:
        if self.min_request_gap_sec <= 0.0:
            return
        elapsed = time.monotonic() - self._last_net_ts
        if elapsed < self.min_request_gap_sec:
            time.sleep(self.min_request_gap_sec - elapsed)
        self._last_net_ts = time.monotonic()

    def _append_spot_bar(self, symbol: str, price: float, provider: str) -> FeedResult:
        now_ts = int(time.time())
        buf = self._rolling.setdefault(symbol, deque(maxlen=400))
        buf.append(Bar(ts=now_ts, open=price, high=price, low=price, close=price, volume=1.0))
        return FeedResult(symbol=symbol, provider=provider, bars=list(buf), last_price=price)

    def fetch_bars(self, symbol: str, mark_price: float | None = None) -> FeedResult:
        sym = symbol.upper()
        cached = self._cache.get(sym)
        if cached is not None and (time.monotonic() - cached[0]) <= self.cache_ttl_sec:
            return cached[1]

        # 1. Explicit external PRICE_FEED_URL override (if configured)
        if self.price_feed_url:
            url = (
                self.price_feed_url.replace("{symbol}", quote(sym, safe=""))
                if "{symbol}" in self.price_feed_url
                else self.price_feed_url
            )
            try:
                doc = _http_get_json(url, timeout=self.timeout)
                raw_val = doc.get(sym) or doc.get("mid") or doc.get("last") or doc.get("price") or doc.get("bid")
                if raw_val is not None:
                    price = float(raw_val)
                    if math.isfinite(price) and price > 0.0:
                        res = self._append_spot_bar(sym, price, "custom_url")
                        self._cache[sym] = (time.monotonic(), res)
                        return res
            except (HTTPError, URLError, ValueError, RuntimeError):
                pass

        # 2. Primary: Yahoo Finance v8 5m OHLCV bars (query1 -> query2) with gentle pacing
        try:
            self._pace()
            res = fetch_yahoo_5m(sym, range_str="5d", timeout=self.timeout)
            self._rolling[sym] = deque(res.bars[-400:], maxlen=400)
            self._cache[sym] = (time.monotonic(), res)
            return res
        except Exception:
            pass

        # 3. Secondary: Nasdaq public spot quote appended onto rolling cache
        try:
            self._pace()
            spot = fetch_nasdaq_spot(sym, timeout=self.timeout)
            res = self._append_spot_bar(sym, spot, "nasdaq")
            self._cache[sym] = (time.monotonic(), res)
            return res
        except Exception:
            pass

        # 4. Reuse fresh-enough rolling cache if available, else caller reference / mark_price
        if sym in self._rolling and len(self._rolling[sym]) >= 24:
            bars = list(self._rolling[sym])
            return FeedResult(symbol=sym, provider="rolling_cache", bars=bars, last_price=bars[-1].close)
        if sym in self.reference_prices and self.reference_prices[sym] > 0.0:
            return self._append_spot_bar(sym, self.reference_prices[sym], "reference_map")
        if self.reference_price is not None and self.reference_price > 0.0:
            return self._append_spot_bar(sym, self.reference_price, "reference_single")
        if mark_price is not None and mark_price > 0.0:
            return self._append_spot_bar(sym, mark_price, "position_mark")

        raise RuntimeError(f"All market data providers failed for {sym}")
