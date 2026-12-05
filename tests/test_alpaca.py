"""Tests for the Alpaca REST client, against a scripted HTTP transport."""

from __future__ import annotations

import io
import json
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta, timezone
from email.message import Message
from typing import Any

import pytest

from trading import __version__
from trading.errors import BrokerError, ConfigError
from trading.live.alpaca import (
    DATA_URL,
    PAPER_URL,
    Account,
    AlpacaClient,
    BrokerOrder,
    BrokerPosition,
    Credentials,
    format_time,
    parse_time,
    tick_round,
    urllib_transport,
)
from trading.market_data.calendar import Session

Response = tuple[int, Any] | OSError

ORDER = {
    "id": "b-1",
    "client_order_id": "s1-O000001",
    "symbol": "AAPL",
    "side": "buy",
    "status": "new",
    "qty": "100",
    "filled_qty": "0",
    "filled_avg_price": None,
    "filled_at": None,
}


class Transport:
    """Returns scripted responses in order and records every request."""

    def __init__(self, *responses: Response) -> None:
        self.responses = list(responses)
        self.calls: list[tuple[str, str, dict[str, str], bytes | None]] = []

    def __call__(
        self, method: str, url: str, headers: Mapping[str, str], body: bytes | None
    ) -> tuple[int, bytes]:
        self.calls.append((method, url, dict(headers), body))
        response = self.responses.pop(0)
        if isinstance(response, OSError):
            raise response
        status, payload = response
        raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        return status, raw

    def query(self, call: int = -1) -> dict[str, str]:
        url = self.calls[call][1]
        return dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))

    def path(self, call: int = -1) -> str:
        return urllib.parse.urlsplit(self.calls[call][1]).path


def _client(*responses: Response, **kwargs: Any) -> tuple[AlpacaClient, Transport, list[float]]:
    transport = Transport(*responses)
    sleeps: list[float] = []
    client = AlpacaClient(
        Credentials("key-id", "secret"), transport=transport, sleep=sleeps.append, **kwargs
    )
    return client, transport, sleeps


# --------------------------------------------------------------------------- credentials


def test_credentials_come_from_the_environment() -> None:
    creds = Credentials.from_env({"APCA_API_KEY_ID": " id ", "APCA_API_SECRET_KEY": " s "})
    assert (creds.key_id, creds.secret_key) == ("id", "s")
    assert repr(creds) == "Credentials(key_id='id')"  # the secret is never printed


@pytest.mark.parametrize(
    "env",
    [{}, {"APCA_API_KEY_ID": "id"}, {"APCA_API_KEY_ID": "id", "APCA_API_SECRET_KEY": "  "}],
)
def test_missing_credentials_are_a_config_error(env: dict[str, str]) -> None:
    with pytest.raises(ConfigError, match="APCA_API_KEY_ID and APCA_API_SECRET_KEY"):
        Credentials.from_env(env)


def test_client_from_env_reads_os_environ(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APCA_API_KEY_ID", "id")
    monkeypatch.setenv("APCA_API_SECRET_KEY", "secret")
    client = AlpacaClient.from_env(data_feed="sip")
    assert client.data_feed == "sip"


def test_unknown_data_feed_is_rejected() -> None:
    with pytest.raises(ConfigError, match="data_feed"):
        AlpacaClient(Credentials("a", "b"), data_feed="otc")


# --------------------------------------------------------------------------- account


def test_requests_go_to_the_paper_endpoint_with_auth_headers() -> None:
    client, transport, _ = _client(
        (200, {"status": "ACTIVE", "cash": "1000.5", "equity": "2000", "buying_power": "4000"})
    )
    account = client.get_account()
    assert account == Account("ACTIVE", "USD", 1000.5, 2000.0, 4000.0, trading_blocked=False)
    method, url, headers, body = transport.calls[0]
    assert (method, url, body) == ("GET", f"{PAPER_URL}/v2/account", None)
    assert headers["APCA-API-KEY-ID"] == "key-id"
    assert headers["APCA-API-SECRET-KEY"] == "secret"
    assert headers["User-Agent"] == f"event-driven-trading-system/{__version__}"


@pytest.mark.parametrize("flag", ["trading_blocked", "account_blocked"])
def test_blocked_accounts_are_flagged(flag: str) -> None:
    assert Account.from_json({flag: True}).trading_blocked


def test_clock_is_returned_as_sent() -> None:
    client, _, _ = _client((200, {"is_open": True, "next_close": "2024-01-02T21:00:00Z"}))
    assert client.get_clock()["is_open"] is True


def test_positions_are_signed() -> None:
    client, _, _ = _client(
        (
            200,
            [
                {"symbol": "AAPL", "qty": "10", "side": "long", "avg_entry_price": "150.5"},
                {"symbol": "MSFT", "qty": "5", "side": "short", "avg_entry_price": "400"},
                {"symbol": "NVDA", "qty": "-7", "side": "short", "avg_entry_price": "90"},
            ],
        )
    )
    assert client.get_positions() == [
        BrokerPosition("AAPL", 10, 150.5),
        BrokerPosition("MSFT", -5, 400.0),
        BrokerPosition("NVDA", -7, 90.0),
    ]


def test_open_orders_are_filtered_by_symbol() -> None:
    client, transport, _ = _client((200, [ORDER]))
    (order,) = client.list_open_orders(["AAPL", "MSFT"])
    assert order.id == "b-1"
    assert transport.query() == {
        "status": "open",
        "limit": "500",
        "symbols": "AAPL,MSFT",
        "nested": "true",
    }


def _submitted(order_id: str, at: str) -> dict[str, Any]:
    return {**ORDER, "id": order_id, "submitted_at": at}


def test_all_orders_since_a_time_are_listed_oldest_first() -> None:
    client, transport, _ = _client((200, [_submitted("b-1", "2024-01-02T15:00:00.123456789Z")]))
    (order,) = client.list_orders(["AAPL"], after=datetime(2024, 1, 2, 14, 0, tzinfo=UTC))
    assert order.submitted_at == datetime(2024, 1, 2, 15, 0, 0, 123456, tzinfo=UTC)
    assert transport.query() == {
        "status": "all",
        "limit": "500",
        "symbols": "AAPL",
        "nested": "true",
        "direction": "asc",
        "after": "2024-01-02T14:00:00Z",
    }


def test_order_listing_follows_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("trading.live.alpaca.ORDERS_PAGE", 2)
    first = [_submitted("b-1", "2024-01-02T15:00:00Z"), _submitted("b-2", "2024-01-02T15:00:05Z")]
    # The next page starts within the last order's second, so it is listed again.
    second = [_submitted("b-2", "2024-01-02T15:00:05Z"), _submitted("b-3", "2024-01-02T15:01:00Z")]
    third = [_submitted("b-3", "2024-01-02T15:01:00Z")]
    client, transport, _ = _client((200, first), (200, second), (200, third))
    orders = client.list_orders(["AAPL"], after=datetime(2024, 1, 2, tzinfo=UTC))
    assert [o.id for o in orders] == ["b-1", "b-2", "b-3"]
    assert [transport.query(i)["after"] for i in range(3)] == [
        "2024-01-02T00:00:00Z",
        "2024-01-02T15:00:04Z",
        "2024-01-02T15:00:59Z",
    ]


def test_order_listing_stops_when_a_full_page_has_nothing_new(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("trading.live.alpaca.ORDERS_PAGE", 1)
    page = [_submitted("b-1", "2024-01-02T15:00:00Z")]
    client, transport, _ = _client((200, page), (200, page))
    assert [o.id for o in client.list_orders(["AAPL"], after=datetime(2024, 1, 2, tzinfo=UTC))] == [
        "b-1"
    ]
    assert len(transport.calls) == 2


def test_calendar_sessions_come_back_in_utc() -> None:
    days = [
        {"date": "2024-01-02", "open": "09:30", "close": "16:00", "session_open": "0400"},
        {"date": "2024-07-03", "open": "09:30", "close": "13:00"},  # early close, summer time
    ]
    client, transport, _ = _client((200, days))
    sessions = client.get_calendar(date(2024, 1, 2), date(2024, 7, 3))
    assert transport.path() == "/v2/calendar"
    assert transport.query() == {"start": "2024-01-02", "end": "2024-07-03"}
    assert sessions == [
        Session(datetime(2024, 1, 2, 14, 30, tzinfo=UTC), datetime(2024, 1, 2, 21, tzinfo=UTC)),
        Session(datetime(2024, 7, 3, 13, 30, tzinfo=UTC), datetime(2024, 7, 3, 17, tzinfo=UTC)),
    ]


# --------------------------------------------------------------------------- orders


def test_submit_order_sends_a_json_body_with_rounded_prices() -> None:
    client, transport, _ = _client((200, ORDER), (200, ORDER))
    client.submit_order(
        symbol="AAPL",
        side="buy",
        quantity=100,
        order_type="limit",
        time_in_force="day",
        client_order_id="s1-O000001",
        limit_price=123.456,
    )
    method, url, headers, body = transport.calls[0]
    assert (method, url) == ("POST", f"{PAPER_URL}/v2/orders")
    assert headers["Content-Type"] == "application/json"
    assert json.loads(body or b"") == {
        "symbol": "AAPL",
        "qty": "100",
        "side": "buy",
        "type": "limit",
        "time_in_force": "day",
        "client_order_id": "s1-O000001",
        "limit_price": "123.46",
    }
    client.submit_order(
        symbol="PENNY",
        side="sell",
        quantity=1,
        order_type="stop",
        time_in_force="gtc",
        client_order_id="x",
        stop_price=0.123456,
    )
    assert json.loads(transport.calls[1][3] or b"")["stop_price"] == "0.1235"


def test_retried_submit_that_already_landed_returns_the_existing_order() -> None:
    # The first POST times out after reaching Alpaca; the retry is refused as a
    # duplicate client_order_id, so the client looks the original order up.
    existing = {**ORDER, "status": "accepted"}
    client, transport, sleeps = _client(
        OSError("timed out"),
        (422, {"code": 40010001, "message": "client_order_id must be unique"}),
        (200, existing),
    )
    order = client.submit_order(
        symbol="AAPL",
        side="buy",
        quantity=100,
        order_type="market",
        time_in_force="gtc",
        client_order_id="s1-O000001",
    )
    assert order.status == "accepted"
    assert sleeps == [1.0]
    assert transport.path() == "/v2/orders:by_client_order_id"
    assert transport.query() == {"client_order_id": "s1-O000001"}


OCO = {
    **ORDER,
    "id": "tp-1",
    "side": "sell",
    "type": "limit",
    "order_class": "oco",
    "legs": [{**ORDER, "id": "sl-1", "side": "sell", "type": "stop"}],
}


def _submit_oco(client: AlpacaClient) -> tuple[BrokerOrder, BrokerOrder]:
    return client.submit_oco(
        symbol="AAPL",
        side="sell",
        quantity=100,
        take_profit=110.004,
        stop_price=95.126,
        client_order_id="s1-X000002",
    )


def test_submit_oco_sends_one_exit_with_both_legs() -> None:
    client, transport, _ = _client((200, OCO))
    take_profit, stop = _submit_oco(client)
    assert (take_profit.id, take_profit.order_type) == ("tp-1", "limit")
    assert (stop.id, stop.order_type) == ("sl-1", "stop")
    assert json.loads(transport.calls[0][3] or b"") == {
        "symbol": "AAPL",
        "qty": "100",
        "side": "sell",
        "type": "limit",
        "time_in_force": "gtc",
        "client_order_id": "s1-X000002",
        "order_class": "oco",
        "take_profit": {"limit_price": "110.0"},
        "stop_loss": {"stop_price": "95.13"},
    }


def test_oco_legs_missing_from_the_response_are_looked_up() -> None:
    bare = {k: v for k, v in OCO.items() if k != "legs"}
    other = {**ORDER, "id": "unrelated"}
    client, transport, _ = _client((200, bare), (200, [other, OCO]))
    _, stop = _submit_oco(client)
    assert stop.id == "sl-1"
    assert transport.path() == "/v2/orders"
    assert transport.query()["nested"] == "true"


def test_retried_oco_that_already_landed_returns_the_existing_order() -> None:
    client, transport, _ = _client((422, {"message": "client_order_id must be unique"}), (200, OCO))
    take_profit, stop = _submit_oco(client)
    assert (take_profit.id, stop.id) == ("tp-1", "sl-1")
    assert transport.path() == "/v2/orders:by_client_order_id"


def test_oco_without_a_stop_leg_is_cancelled_and_raises() -> None:
    bare = {k: v for k, v in OCO.items() if k != "legs"}
    client, transport, _ = _client((200, bare), (200, []), (204, b""))
    with pytest.raises(BrokerError, match="stop leg"):
        _submit_oco(client)
    assert (transport.calls[-1][0], transport.path()) == ("DELETE", "/v2/orders/tp-1")


def test_other_oco_errors_are_raised() -> None:
    client, _, _ = _client((403, {"message": "insufficient qty available"}))
    with pytest.raises(BrokerError, match="insufficient qty"):
        _submit_oco(client)


def test_other_validation_errors_are_raised() -> None:
    client, _, _ = _client((422, {"message": "qty must be > 0"}))
    with pytest.raises(BrokerError, match="qty must be > 0") as info:
        client.submit_order(
            symbol="AAPL",
            side="buy",
            quantity=0,
            order_type="market",
            time_in_force="day",
            client_order_id="x",
        )
    assert info.value.status == 422


def test_get_order_quotes_the_id() -> None:
    client, transport, _ = _client(
        (
            200,
            {
                **ORDER,
                "status": "filled",
                "filled_qty": "100",
                "filled_avg_price": "150.25",
                "filled_at": "2024-01-02T14:30:01.123456789Z",
            },
        )
    )
    order = client.get_order("a/b")
    assert transport.calls[0][1].endswith("/v2/orders/a%2Fb")
    assert (order.terminal, order.filled_quantity, order.filled_avg_price) == (True, 100, 150.25)
    assert order.filled_at == datetime(2024, 1, 2, 14, 30, 1, 123456, tzinfo=UTC)


@pytest.mark.parametrize(
    ("status", "expected"), [(204, True), (404, False), (422, False)]
)  # fmt: skip
def test_cancel_order(status: int, expected: bool) -> None:
    client, transport, _ = _client((status, b"" if status == 204 else {"message": "no"}))
    assert client.cancel_order("b-1") is expected
    assert transport.calls[0][0] == "DELETE"


def test_cancel_order_raises_other_errors() -> None:
    client, _, _ = _client((403, {"message": "forbidden"}))
    with pytest.raises(BrokerError, match="HTTP 403"):
        client.cancel_order("b-1")


def test_order_parsing_tolerates_missing_fields() -> None:
    order = BrokerOrder.from_json({"id": 7, "filled_avg_price": "", "qty": "3.0"})
    assert (order.id, order.quantity, order.filled_quantity) == ("7", 3, 0)
    assert (order.filled_avg_price, order.filled_at, order.terminal) == (None, None, False)


# --------------------------------------------------------------------------- retries


def test_server_errors_are_retried_with_exponential_backoff() -> None:
    client, transport, sleeps = _client(*[(503, {"message": "busy"})] * 4)
    with pytest.raises(BrokerError, match="HTTP 503: busy") as info:
        client.get_account()
    assert info.value.status == 503
    assert sleeps == [1.0, 2.0, 4.0]
    assert len(transport.calls) == 4


def test_rate_limits_are_retried_until_they_clear() -> None:
    client, _, sleeps = _client((429, {"message": "slow down"}), (200, {"status": "ACTIVE"}))
    assert client.get_account().status == "ACTIVE"
    assert sleeps == [1.0]


def test_network_errors_become_broker_errors_without_a_status() -> None:
    client, _, sleeps = _client(*[OSError("connection reset")] * 2, retries=1, backoff=0.5)
    with pytest.raises(BrokerError, match="connection reset") as info:
        client.get_clock()
    assert info.value.status is None
    assert sleeps == [0.5]


def test_client_errors_are_not_retried() -> None:
    client, transport, sleeps = _client((401, {"message": "unauthorized"}))
    with pytest.raises(BrokerError, match="unauthorized"):
        client.get_account()
    assert (len(transport.calls), sleeps) == (1, [])


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        (b'{"message": "nope"}', "nope"),
        (b'["a", "b"]', "['a', 'b']"),
        (b"<html>bad gateway</html>", "<html>bad gateway</html>"),
        (b"", "(empty response)"),
    ],
)
def test_error_messages_are_extracted(raw: bytes, message: str) -> None:
    client, _, _ = _client((400, raw))
    with pytest.raises(BrokerError) as info:
        client.get_account()
    assert str(info.value).endswith(f"HTTP 400: {message}")


# --------------------------------------------------------------------------- market data


def _bar(t: str, close: float) -> dict[str, Any]:
    return {"t": t, "o": close, "h": close, "l": close, "c": close, "v": 1200}


def test_get_bars_follows_pagination_and_sorts_each_symbol() -> None:
    start = datetime(2024, 1, 2, tzinfo=UTC)
    end = datetime(2024, 1, 5, 12, tzinfo=timezone(timedelta(hours=-5)))
    client, transport, _ = _client(
        (
            200,
            {
                "bars": {
                    "AAPL": [_bar("2024-01-03T05:00:00Z", 2), _bar("2024-01-02T05:00:00Z", 1)]
                },
                "next_page_token": "page-2",
            },
        ),
        (
            200,
            {
                "bars": {"AAPL": [_bar("2024-01-04T05:00:00Z", 3)], "MSFT": []},
                "next_page_token": None,
            },
        ),
    )
    bars = client.get_bars(["AAPL", "MSFT", "NVDA"], "1Day", start=start, end=end)
    assert [b.close for b in bars["AAPL"]] == [1, 2, 3]
    assert (bars["MSFT"], bars["NVDA"]) == ([], [])
    assert bars["AAPL"][0].timestamp == datetime(2024, 1, 2, 5, tzinfo=UTC)
    assert bars["AAPL"][0].volume == 1200

    assert transport.calls[0][1].startswith(f"{DATA_URL}/v2/stocks/bars?")
    first = transport.query(0)
    assert first == {
        "symbols": "AAPL,MSFT,NVDA",
        "timeframe": "1Day",
        "start": "2024-01-02T00:00:00Z",
        "end": "2024-01-05T17:00:00Z",
        "limit": "10000",
        "feed": "iex",
        "adjustment": "raw",
    }
    assert transport.query(1) == {**first, "page_token": "page-2"}


def test_get_bars_without_an_end_omits_it() -> None:
    client, transport, _ = _client((200, {"bars": None}))
    assert client.get_bars(["AAPL"], "1Min", start=datetime(2024, 1, 2, tzinfo=UTC)) == {"AAPL": []}
    assert "end" not in transport.query()


def test_get_bars_rejects_unknown_timeframes() -> None:
    client, _, _ = _client()
    with pytest.raises(ConfigError, match="unknown timeframe '1Week'"):
        client.get_bars(["AAPL"], "1Week", start=datetime(2024, 1, 2, tzinfo=UTC))


# --------------------------------------------------------------------------- helpers


@pytest.mark.parametrize(
    ("price", "expected"), [(123.456, 123.46), (1.0, 1.0), (0.123456, 0.1235)]
)  # fmt: skip
def test_tick_round(price: float, expected: float) -> None:
    assert tick_round(price) == expected


def test_format_time_needs_an_aware_timestamp() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        format_time(datetime(2024, 1, 2))
    eastern = timezone(timedelta(hours=-5))
    assert format_time(datetime(2024, 1, 2, 9, 30, tzinfo=eastern)) == "2024-01-02T14:30:00Z"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("2024-01-02T14:30:00Z", datetime(2024, 1, 2, 14, 30, tzinfo=UTC)),
        ("2024-01-02T14:30:00.5Z", datetime(2024, 1, 2, 14, 30, 0, 500000, tzinfo=UTC)),
        ("2024-01-02T09:30:00-05:00", datetime(2024, 1, 2, 14, 30, tzinfo=UTC)),
        ("2024-01-02T14:30:00", datetime(2024, 1, 2, 14, 30, tzinfo=UTC)),
    ],
)
def test_parse_time(text: str, expected: datetime) -> None:
    assert parse_time(text) == expected


class _Response:
    status = 200

    def __enter__(self) -> _Response:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def read(self) -> bytes:
        return b'{"ok": true}'


def test_urllib_transport_returns_status_and_body(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[urllib.request.Request] = []

    def urlopen(request: urllib.request.Request, timeout: float) -> _Response:
        seen.append(request)
        return _Response()

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    status, body = urllib_transport("POST", "https://x.test/a", {"X-A": "1"}, b"{}")
    assert (status, body) == (200, b'{"ok": true}')
    assert (seen[0].get_method(), seen[0].data, seen[0].get_header("X-a")) == ("POST", b"{}", "1")


def test_urllib_transport_returns_and_closes_http_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    body = io.BytesIO(b'{"message": "gone"}')
    raised: list[urllib.error.HTTPError] = []  # keeps the error alive: no implicit cleanup

    def urlopen(request: urllib.request.Request, timeout: float) -> _Response:
        raised.append(urllib.error.HTTPError(request.full_url, 404, "Not Found", Message(), body))
        raise raised[0]

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    assert urllib_transport("GET", "https://x.test/a", {}, None) == (404, b'{"message": "gone"}')
    # Closed explicitly, not by the garbage collector (which Python 3.14 warns about).
    assert body.closed
