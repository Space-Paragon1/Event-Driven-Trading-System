"""A small Alpaca REST client for paper trading and market data (standard library only).

Only the **paper** trading endpoint is supported; there is deliberately no
way to point this client at a live-money account.

Credentials are read from the environment variables Alpaca's own tools use::

    export APCA_API_KEY_ID=...
    export APCA_API_SECRET_KEY=...

Create paper keys in the Alpaca dashboard (Paper Trading → API keys).
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from datetime import time as dt_time
from typing import Any

from trading import __version__
from trading.config import DATA_FEEDS, TIMEFRAMES
from trading.errors import BrokerError, ConfigError
from trading.events.types import MarketDataEvent
from trading.market_data.calendar import Session

log = logging.getLogger(__name__)

PAPER_URL = "https://paper-api.alpaca.markets"
DATA_URL = "https://data.alpaca.markets"
KEY_ENV = "APCA_API_KEY_ID"
SECRET_ENV = "APCA_API_SECRET_KEY"

# Statuses after which an order never changes again.
TERMINAL_STATUSES = frozenset({"filled", "canceled", "expired", "rejected", "replaced"})
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})  # worth another attempt
ORDERS_PAGE = 500  # the most orders Alpaca returns per request

# (method, url, headers, body) -> (status, body). Raises OSError if no response arrives.
Transport = Callable[[str, str, Mapping[str, str], bytes | None], tuple[int, bytes]]


def urllib_transport(
    method: str,
    url: str,
    headers: Mapping[str, str],
    body: bytes | None,
    *,
    timeout: float = 30.0,
) -> tuple[int, bytes]:
    """Default transport: one HTTPS request with :mod:`urllib`."""
    request = urllib.request.Request(url, data=body, method=method, headers=dict(headers))
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return int(response.status), response.read()
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, exc.read()
        finally:
            exc.close()  # an error response holds the connection open until closed


@dataclass(frozen=True)
class Credentials:
    key_id: str
    secret_key: str = field(repr=False)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Credentials:
        env = os.environ if env is None else env
        key, secret = env.get(KEY_ENV, "").strip(), env.get(SECRET_ENV, "").strip()
        if not key or not secret:
            raise ConfigError(
                f"Alpaca paper-trading keys not found: set {KEY_ENV} and {SECRET_ENV} "
                "(create paper keys in the Alpaca dashboard)"
            )
        return cls(key, secret)


@dataclass(frozen=True)
class Account:
    status: str
    currency: str
    cash: float
    equity: float
    buying_power: float
    trading_blocked: bool

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> Account:
        return cls(
            status=str(data.get("status", "")),
            currency=str(data.get("currency", "USD")),
            cash=_float(data.get("cash")),
            equity=_float(data.get("equity")),
            buying_power=_float(data.get("buying_power")),
            trading_blocked=bool(data.get("trading_blocked") or data.get("account_blocked")),
        )


@dataclass(frozen=True)
class BrokerPosition:
    symbol: str
    quantity: int  # signed: negative is short
    avg_entry_price: float

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> BrokerPosition:
        qty = _int(data.get("qty"))
        if str(data.get("side", "long")) == "short" and qty > 0:
            qty = -qty
        return cls(str(data["symbol"]), qty, _float(data.get("avg_entry_price")))


@dataclass(frozen=True)
class BrokerOrder:
    id: str
    client_order_id: str
    symbol: str
    side: str
    status: str
    quantity: int
    filled_quantity: int
    filled_avg_price: float | None
    filled_at: datetime | None
    order_type: str = ""  # market | limit | stop | ...
    legs: tuple[BrokerOrder, ...] = ()  # the other orders of a multi-leg order (OCO)
    submitted_at: datetime | None = None

    @property
    def terminal(self) -> bool:
        return self.status in TERMINAL_STATUSES

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> BrokerOrder:
        avg = data.get("filled_avg_price")
        return cls(
            id=str(data["id"]),
            client_order_id=str(data.get("client_order_id", "")),
            symbol=str(data.get("symbol", "")),
            side=str(data.get("side", "")),
            status=str(data.get("status", "")),
            quantity=_int(data.get("qty")),
            filled_quantity=_int(data.get("filled_qty")),
            filled_avg_price=float(avg) if avg not in (None, "") else None,
            filled_at=parse_time(data["filled_at"]) if data.get("filled_at") else None,
            order_type=str(data.get("type") or data.get("order_type") or ""),
            legs=tuple(cls.from_json(leg) for leg in data.get("legs") or ()),
            submitted_at=_time_or_none(data.get("submitted_at") or data.get("created_at")),
        )


class AlpacaClient:
    """Alpaca paper-trading and market-data REST API.

    Args:
        credentials: API key pair (see :meth:`Credentials.from_env`).
        transport:   HTTP function, replaceable in tests (default: :mod:`urllib`).
        data_feed:   ``"iex"`` (free) or ``"sip"`` (paid subscription).
        retries:     Retries for network errors, rate limits and 5xx responses.
        backoff:     First retry delay in seconds; doubles on each retry.
        sleep:       Sleep function used between retries.
        page_limit:  Bars requested per page of market data.
    """

    def __init__(
        self,
        credentials: Credentials,
        *,
        transport: Transport | None = None,
        data_feed: str = "iex",
        retries: int = 3,
        backoff: float = 1.0,
        sleep: Callable[[float], None] = time.sleep,
        page_limit: int = 10_000,
    ) -> None:
        if data_feed not in DATA_FEEDS:
            choices = ", ".join(DATA_FEEDS)
            raise ConfigError(f"data_feed must be one of {choices}, got {data_feed!r}")
        self._credentials = credentials
        self._transport = transport or urllib_transport
        self.data_feed = data_feed
        self.retries = retries
        self.backoff = backoff
        self._sleep = sleep
        self.page_limit = page_limit

    @classmethod
    def from_env(cls, **kwargs: Any) -> AlpacaClient:
        return cls(Credentials.from_env(), **kwargs)

    # ------------------------------------------------------------------ trading

    def get_account(self) -> Account:
        return Account.from_json(self._request("GET", PAPER_URL, "/v2/account"))

    def get_clock(self) -> dict[str, Any]:
        result: dict[str, Any] = self._request("GET", PAPER_URL, "/v2/clock")
        return result

    def get_calendar(self, start: date, end: date) -> list[Session]:
        """Regular trading sessions from *start* to *end*, both included.

        Days without a session (weekends, holidays) are absent; early-close
        days close early.
        """
        params = {"start": start.isoformat(), "end": end.isoformat()}
        return [
            Session.local(
                date.fromisoformat(str(day["date"])),
                _clock_time(day["open"]),
                _clock_time(day["close"]),
            )
            for day in self._request("GET", PAPER_URL, "/v2/calendar", params)
        ]

    def get_positions(self) -> list[BrokerPosition]:
        return [
            BrokerPosition.from_json(p) for p in self._request("GET", PAPER_URL, "/v2/positions")
        ]

    def list_open_orders(self, symbols: Sequence[str]) -> list[BrokerOrder]:
        """Open orders in *symbols*; the legs of a multi-leg order are nested under it."""
        params = {"status": "open", "limit": "500", "symbols": ",".join(symbols), "nested": "true"}
        data = self._request("GET", PAPER_URL, "/v2/orders", params)
        return [BrokerOrder.from_json(o) for o in data]

    def list_orders(self, symbols: Sequence[str], *, after: datetime) -> list[BrokerOrder]:
        """Every order in *symbols* submitted after *after*, open or not, oldest first.

        The legs of a multi-leg order are nested under it. Follows pagination.
        """
        seen: dict[str, BrokerOrder] = {}
        since = after
        while True:
            params = {
                "status": "all",
                "limit": str(ORDERS_PAGE),
                "symbols": ",".join(symbols),
                "nested": "true",
                "direction": "asc",
                "after": format_time(since),
            }
            page = [
                BrokerOrder.from_json(o)
                for o in self._request("GET", PAPER_URL, "/v2/orders", params)
            ]
            new = [o for o in page if o.id not in seen]
            seen.update((o.id, o) for o in new)
            last = max((o.submitted_at for o in page if o.submitted_at), default=None)
            if len(page) < ORDERS_PAGE or not new or last is None:
                return list(seen.values())
            # Orders submitted in the same instant as the last one may straddle
            # the page boundary, so the next page starts just before it.
            since = last - timedelta(microseconds=1)

    def submit_order(
        self,
        *,
        symbol: str,
        side: str,
        quantity: int,
        order_type: str,
        time_in_force: str,
        client_order_id: str,
        limit_price: float | None = None,
        stop_price: float | None = None,
    ) -> BrokerOrder:
        """Submit an order. Retries are safe: ``client_order_id`` makes it idempotent."""
        body: dict[str, Any] = {
            "symbol": symbol,
            "qty": str(quantity),
            "side": side,
            "type": order_type,
            "time_in_force": time_in_force,
            "client_order_id": client_order_id,
        }
        if limit_price is not None:
            body["limit_price"] = str(tick_round(limit_price))
        if stop_price is not None:
            body["stop_price"] = str(tick_round(stop_price))
        try:
            data = self._request("POST", PAPER_URL, "/v2/orders", body=body)
        except BrokerError as exc:
            # A retried POST whose first attempt got through is reported as a duplicate.
            if exc.status == 422 and "client_order_id" in str(exc):
                return self.get_order_by_client_id(client_order_id)
            raise
        return BrokerOrder.from_json(data)

    def submit_oco(
        self,
        *,
        symbol: str,
        side: str,
        quantity: int,
        take_profit: float,
        stop_price: float,
        client_order_id: str,
        time_in_force: str = "gtc",
    ) -> tuple[BrokerOrder, BrokerOrder]:
        """Submit a one-cancels-other exit for an open position: a take-profit and a stop.

        Returns the take-profit limit order (the group's parent) and the
        stop-loss leg. When either fills, the broker cancels the other.
        """
        body: dict[str, Any] = {
            "symbol": symbol,
            "qty": str(quantity),
            "side": side,
            "type": "limit",
            "time_in_force": time_in_force,
            "client_order_id": client_order_id,
            "order_class": "oco",
            "take_profit": {"limit_price": str(tick_round(take_profit))},
            "stop_loss": {"stop_price": str(tick_round(stop_price))},
        }
        try:
            parent = BrokerOrder.from_json(
                self._request("POST", PAPER_URL, "/v2/orders", body=body)
            )
        except BrokerError as exc:
            if exc.status == 422 and "client_order_id" in str(exc):
                parent = self.get_order_by_client_id(client_order_id)
            else:
                raise
        stop = _stop_leg(parent) or _stop_leg(self._nested(parent))
        if stop is None:
            self.cancel_order(parent.id)
            raise BrokerError(f"the broker did not report the stop leg of OCO order {parent.id}")
        return parent, stop

    def _nested(self, order: BrokerOrder) -> BrokerOrder:
        """*order* as listed with its legs (some responses omit them)."""
        params = {"status": "all", "limit": "100", "symbols": order.symbol, "nested": "true"}
        for data in self._request("GET", PAPER_URL, "/v2/orders", params):
            if str(data.get("id")) == order.id:
                return BrokerOrder.from_json(data)
        return order

    def get_order(self, order_id: str) -> BrokerOrder:
        return BrokerOrder.from_json(self._request("GET", PAPER_URL, _order_path(order_id)))

    def get_order_by_client_id(self, client_order_id: str) -> BrokerOrder:
        params = {"client_order_id": client_order_id}
        data = self._request("GET", PAPER_URL, "/v2/orders:by_client_order_id", params)
        return BrokerOrder.from_json(data)

    def cancel_order(self, order_id: str) -> bool:
        """Request cancellation. ``False`` if the order can no longer be cancelled."""
        try:
            self._request("DELETE", PAPER_URL, _order_path(order_id))
        except BrokerError as exc:
            if exc.status in (404, 422):
                return False
            raise
        return True

    # ------------------------------------------------------------------ market data

    def get_bars(
        self,
        symbols: Sequence[str],
        timeframe: str,
        start: datetime,
        end: datetime | None = None,
    ) -> dict[str, list[MarketDataEvent]]:
        """Historical bars per symbol, oldest first, following pagination."""
        if timeframe not in TIMEFRAMES:
            raise ConfigError(
                f"unknown timeframe {timeframe!r} (choose from {', '.join(TIMEFRAMES)})"
            )
        params = {
            "symbols": ",".join(symbols),
            "timeframe": timeframe,
            "start": format_time(start),
            "limit": str(self.page_limit),
            "feed": self.data_feed,
            "adjustment": "raw",
        }
        if end is not None:
            params["end"] = format_time(end)
        out: dict[str, list[MarketDataEvent]] = {s: [] for s in symbols}
        token: str | None = None
        while True:
            page = self._request(
                "GET",
                DATA_URL,
                "/v2/stocks/bars",
                {**params, "page_token": token} if token else params,
            )
            for symbol, bars in (page.get("bars") or {}).items():
                out.setdefault(symbol, []).extend(_bar(symbol, b) for b in bars)
            token = page.get("next_page_token")
            if not token:
                break
        for bars in out.values():
            bars.sort(key=lambda b: b.timestamp)
        return out

    # ------------------------------------------------------------------ plumbing

    def _request(
        self,
        method: str,
        base: str,
        path: str,
        params: Mapping[str, str] | None = None,
        body: Mapping[str, Any] | None = None,
    ) -> Any:
        url = base + path + ("?" + urllib.parse.urlencode(params) if params else "")
        headers = {
            "APCA-API-KEY-ID": self._credentials.key_id,
            "APCA-API-SECRET-KEY": self._credentials.secret_key,
            "Accept": "application/json",
            "User-Agent": f"event-driven-trading-system/{__version__}",
        }
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode()

        error = BrokerError(f"{method} {path}: no attempt made")
        for attempt in range(self.retries + 1):
            try:
                status, raw = self._transport(method, url, headers, data)
            except OSError as exc:  # URLError, timeouts, connection resets
                error = BrokerError(f"{method} {path}: {exc}")
            else:
                if status < 300:
                    return json.loads(raw) if raw.strip() else None
                error = BrokerError(f"{method} {path}: HTTP {status}: {_message(raw)}", status)
                if status not in RETRY_STATUSES:
                    raise error
            if attempt < self.retries:
                delay = self.backoff * 2**attempt
                log.warning("%s; retrying in %.1fs", error, delay)
                self._sleep(delay)
        raise error


# --------------------------------------------------------------------------- helpers


def _clock_time(value: Any) -> dt_time:
    """``"09:30"`` (or ``"0930"``) as a time of day."""
    text = str(value).replace(":", "")
    return dt_time(int(text[:2]), int(text[2:4]))


def _time_or_none(value: Any) -> datetime | None:
    return parse_time(str(value)) if value else None


def _stop_leg(order: BrokerOrder) -> BrokerOrder | None:
    return next((leg for leg in order.legs if leg.order_type in ("stop", "stop_limit")), None)


def _order_path(order_id: str) -> str:
    # Escape everything, "/" included, so an ID can never change the request path.
    return "/v2/orders/" + urllib.parse.quote(order_id, safe="")


def tick_round(price: float) -> float:
    """Round to a valid US equity price increment (cents, or 1/100 cent below $1)."""
    return round(price, 2) if price >= 1 else round(price, 4)


def format_time(t: datetime) -> str:
    if t.tzinfo is None:
        raise ValueError("timestamps sent to Alpaca must be timezone-aware")
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


_FRACTION = re.compile(r"\.(\d{6})\d+")


def parse_time(text: str) -> datetime:
    """Parse an RFC 3339 timestamp (Alpaca sends up to nanoseconds) as aware UTC."""
    text = _FRACTION.sub(r".\1", text.strip()).replace("Z", "+00:00")
    t = datetime.fromisoformat(text)
    return (t if t.tzinfo else t.replace(tzinfo=UTC)).astimezone(UTC)


def _bar(symbol: str, data: Mapping[str, Any]) -> MarketDataEvent:
    return MarketDataEvent(
        symbol=symbol,
        timestamp=parse_time(str(data["t"])),
        open=float(data["o"]),
        high=float(data["h"]),
        low=float(data["l"]),
        close=float(data["c"]),
        volume=int(data.get("v") or 0),
    )


def _message(raw: bytes) -> str:
    try:
        data = json.loads(raw)
    except ValueError:
        return raw.decode(errors="replace").strip()[:200] or "(empty response)"
    if isinstance(data, dict) and "message" in data:
        return str(data["message"])
    return str(data)[:200]


def _float(value: Any) -> float:
    return float(value) if value not in (None, "") else 0.0


def _int(value: Any) -> int:
    return int(float(value)) if value not in (None, "") else 0
