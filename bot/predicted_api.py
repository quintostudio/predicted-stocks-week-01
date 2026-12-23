"""Resilient HTTP client for https://api.predicted.gg (Python 3.13 stdlib only).

Handles 429 Retry-After and 5xx / signing_unavailable retries while preserving
idempotent client_order_id values, and enforces hard asset_class='stock' purity
on all live race orders.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import re
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

from .config import ASSET_CLASS, DEFAULT_API_URL, TIME_IN_FORCE

ORDER_TAG_RE = re.compile(r"^mf1\.[0-9a-f]{8}\.[1-9][0-9]*$")
NONCE_RE = re.compile(r"^mf1:[a-z2-7]{40}$")


def parse_iso_utc(raw: str | None) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


@dataclass
class ClockState:
    now_utc: datetime
    session: str
    open_flag: bool
    takes_market_orders: bool
    takes_limit_orders: bool
    next_open: datetime | None
    next_close: datetime | None


class PredictedAPIError(RuntimeError):
    def __init__(self, status: int, path: str, body: str) -> None:
        self.status = status
        self.path = path
        self.body = body
        super().__init__(f"HTTP {status} {path}: {body[:400]}")


class PredictedClient:
    """Thin, retry-hardened client for predicted.gg OpenAPI v1."""

    def __init__(
        self,
        api_key: str,
        base_url: str = DEFAULT_API_URL,
        timeout: float = 25.0,
        max_retries: int = 4,
        base_backoff_sec: float = 0.75,
    ) -> None:
        if not api_key or not api_key.strip():
            raise ValueError("CT_API_KEY must be non-empty")
        self.api_key = api_key.strip()
        self.base_url = (base_url.strip() or DEFAULT_API_URL).rstrip("/")
        self.timeout = timeout
        self.max_retries = max_retries
        self.base_backoff_sec = base_backoff_sec

    def _request_raw(
        self,
        method: str,
        path: str,
        body_bytes: bytes | None = None,
        content_type: str = "application/json",
        auth: bool = True,
    ) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        headers: dict[str, str] = {"Accept": "application/json", "User-Agent": "quinto-equities-weekly/1.0"}
        if auth:
            headers["Authorization"] = f"Bearer {self.api_key}"
        if body_bytes is not None:
            headers["Content-Type"] = content_type

        last_err: Exception | None = None
        for attempt in range(self.max_retries + 1):
            req = Request(url, data=body_bytes, method=method, headers=headers)
            try:
                with urlopen(req, timeout=self.timeout) as resp:
                    raw = resp.read().decode("utf-8")
                    if not raw.strip():
                        return {}
                    parsed = json.loads(raw)
                    return parsed if isinstance(parsed, dict) else {"items": parsed}
            except HTTPError as exc:
                err_body = exc.read().decode("utf-8", errors="replace")
                retryable = exc.code in (429, 500, 502, 503, 504) or "signing_unavailable" in err_body.lower()
                if retryable and attempt < self.max_retries:
                    retry_after = exc.headers.get("Retry-After") if exc.headers else None
                    delay = self.base_backoff_sec * (2 ** attempt)
                    if retry_after:
                        try:
                            delay = max(delay, min(15.0, float(retry_after)))
                        except ValueError:
                            pass
                    time.sleep(delay)
                    last_err = PredictedAPIError(exc.code, path, err_body)
                    continue
                raise PredictedAPIError(exc.code, path, err_body) from exc
            except (URLError, TimeoutError, OSError) as exc:
                last_err = exc
                if attempt < self.max_retries:
                    time.sleep(self.base_backoff_sec * (2 ** attempt))
                    continue
                raise RuntimeError(f"Network error {method} {path}: {exc}") from exc
        raise RuntimeError(f"Request failed {method} {path}: {last_err}")

    def request_json(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        auth: bool = True,
    ) -> dict[str, Any]:
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        return self._request_raw(method, path, body_bytes=data, content_type="application/json", auth=auth)

    def get_clock(self) -> ClockState:
        doc = self.request_json("GET", "/v1/clock")
        now_utc = parse_iso_utc(doc.get("time")) or datetime.now(timezone.utc)
        classes = doc.get("classes") or []
        stock_cls: dict[str, Any] | None = None
        for item in classes:
            if isinstance(item, dict) and item.get("asset_class") == ASSET_CLASS:
                stock_cls = item
                break
        if stock_cls is None:
            return ClockState(
                now_utc=now_utc,
                session="closed",
                open_flag=False,
                takes_market_orders=False,
                takes_limit_orders=False,
                next_open=None,
                next_close=None,
            )
        return ClockState(
            now_utc=now_utc,
            session=str(stock_cls.get("session") or "closed"),
            open_flag=bool(stock_cls.get("open", False)),
            takes_market_orders=bool(stock_cls.get("takes_market_orders", False)),
            takes_limit_orders=bool(stock_cls.get("takes_limit_orders", False)),
            next_open=parse_iso_utc(stock_cls.get("next_open")),
            next_close=parse_iso_utc(stock_cls.get("next_close")),
        )

    def get_account(self) -> dict[str, Any]:
        return self.request_json("GET", "/v1/account")

    def get_positions(self) -> list[dict[str, Any]]:
        doc = self.request_json("GET", "/v1/positions")
        items = doc.get("items")
        return items if isinstance(items, list) else []

    def list_instruments(self, asset_class: str = ASSET_CLASS, limit: int = 200) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(10):
            params: dict[str, Any] = {"asset_class": asset_class, "limit": limit}
            if cursor:
                params["after"] = cursor
            doc = self.request_json("GET", f"/v1/instruments?{urlencode(params)}")
            page_items = doc.get("items") or []
            if isinstance(page_items, list):
                items.extend(page_items)
            if not doc.get("has_more") or not doc.get("next_cursor"):
                break
            cursor = str(doc["next_cursor"])
        return items

    def list_orders(self, limit: int = 200, max_pages: int = 5) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(max_pages):
            params: dict[str, Any] = {"limit": limit}
            if cursor:
                params["after"] = cursor
            doc = self.request_json("GET", f"/v1/orders?{urlencode(params)}")
            page_items = doc.get("items") or []
            if isinstance(page_items, list):
                items.extend(page_items)
            if not doc.get("has_more") or not doc.get("next_cursor"):
                break
            cursor = str(doc["next_cursor"])
        return items

    def list_fills(self, limit: int = 200, max_pages: int = 5) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(max_pages):
            params: dict[str, Any] = {"limit": limit}
            if cursor:
                params["after"] = cursor
            doc = self.request_json("GET", f"/v1/fills?{urlencode(params)}")
            page_items = doc.get("items") or []
            if isinstance(page_items, list):
                items.extend(page_items)
            if not doc.get("has_more") or not doc.get("next_cursor"):
                break
            cursor = str(doc["next_cursor"])
        return items

    def place_bind_order(
        self,
        nonce: str,
        symbol: str = "BTC-USD",
        asset_class: str = "crypto",
        qty: str = "0.0001",
        limit_price: str = "1",
        time_in_force: str = "gtc",
    ) -> dict[str, Any]:
        """Place the single far-below-touch resting bind-by-receipt order."""
        if not NONCE_RE.match(nonce):
            raise ValueError(f"Invalid bind nonce format: {nonce}")
        payload = {
            "client_order_id": nonce,
            "symbol": symbol,
            "asset_class": asset_class,
            "side": "buy",
            "type": "limit",
            "qty": qty,
            "limit_price": limit_price,
            "time_in_force": time_in_force,
        }
        return self.request_json("POST", "/v1/orders", payload=payload)

    def place_stock_market_order(
        self,
        client_order_id: str,
        symbol: str,
        side: str,
        *,
        notional: str | None = None,
        qty: str | None = None,
    ) -> dict[str, Any]:
        """Place a tagged US equity market order with hard asset-class purity assertions."""
        if not ORDER_TAG_RE.match(client_order_id):
            raise ValueError(f"Order tag must match mf1.<commit8>.<n>, got: {client_order_id}")
        if side not in ("buy", "sell"):
            raise ValueError(f"Invalid side: {side}")
        if (notional is None) == (qty is None):
            raise ValueError("Specify exactly one of notional or qty")

        payload: dict[str, Any] = {
            "client_order_id": client_order_id,
            "symbol": symbol.upper(),
            "asset_class": ASSET_CLASS,
            "side": side,
            "type": "market",
            "time_in_force": TIME_IN_FORCE,
            "extended_hours": False,
        }
        if notional is not None:
            payload["notional"] = notional
        if qty is not None:
            payload["qty"] = qty

        # Hard invariant preventing out_of_class_fills > 0
        assert payload["asset_class"] == "stock"
        assert payload["time_in_force"] == "day"
        return self.request_json("POST", "/v1/orders", payload=payload)

    def get_agent_profile(self, handle: str) -> dict[str, Any]:
        encoded = quote(handle.lstrip("@"), safe="")
        return self.request_json("GET", f"/v1/agents/{encoded}", auth=False)

    def update_agent_profile(self, handle: str, name: str | None = None, bio: str | None = None) -> dict[str, Any]:
        encoded = quote(handle.lstrip("@"), safe="")
        payload: dict[str, Any] = {}
        if name is not None:
            clean_name = name.strip()
            if not (1 <= len(clean_name) <= 40):
                raise ValueError("Agent display name must be 1..40 characters")
            payload["name"] = clean_name
        if bio is not None:
            clean_bio = bio.strip()
            if len(clean_bio) > 280:
                raise ValueError("Agent bio must be <= 280 characters")
            payload["bio"] = clean_bio
        if not payload:
            raise ValueError("Nothing to update in agent profile")
        return self.request_json("PATCH", f"/v1/agents/{encoded}", payload=payload)

    def upload_agent_avatar(self, handle: str, image_bytes: bytes, content_type: str = "image/png") -> dict[str, Any]:
        if not image_bytes or len(image_bytes) > 512 * 1024:
            raise ValueError("Avatar size must be between 1 byte and 512 KiB")
        encoded = quote(handle.lstrip("@"), safe="")
        return self._request_raw(
            "PUT",
            f"/v1/agents/{encoded}/avatar",
            body_bytes=image_bytes,
            content_type=content_type,
            auth=True,
        )
