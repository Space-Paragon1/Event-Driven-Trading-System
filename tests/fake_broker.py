"""An in-memory stand-in for the Alpaca client, for execution and paper-trading tests."""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Any

from trading.errors import BrokerError
from trading.events.types import MarketDataEvent
from trading.live.alpaca import Account, BrokerOrder, BrokerPosition
from trading.market_data.calendar import Session
from trading.portfolio.position import Position

NOW = datetime(2024, 1, 2, 15, 0, tzinfo=UTC)
DAY0 = datetime(2024, 1, 1, 5, 0, tzinfo=UTC)  # midnight in New York


def daily_bars(
    closes: Sequence[float], *, symbol: str = "AAPL", start: datetime = DAY0
) -> list[MarketDataEvent]:
    """One bar per calendar day from *start*; each opens at the previous close."""
    out = []
    for i, close in enumerate(closes):
        prev = closes[i - 1] if i else close
        out.append(
            MarketDataEvent(
                symbol=symbol,
                timestamp=start + timedelta(days=i),
                open=prev,
                high=max(prev, close),
                low=min(prev, close),
                close=close,
                volume=10_000,
            )
        )
    return out


class FakeClock:
    """A clock that only moves when the code under test sleeps."""

    def __init__(self, now: datetime = NOW) -> None:
        self.now = now
        self.sleeps: list[float] = []

    def __call__(self) -> datetime:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += timedelta(seconds=seconds)


class FakeBroker:
    """Records requests and lets a test script the broker's side of every order.

    Orders start as ``new``. A test moves them on with :meth:`set`, or sets
    ``fill_price`` to fill every working order the next time it is fetched.
    Bars are served from ``bars`` up to the requested ``end``, so bars "in the
    future" of the clock stay hidden.

    Like Alpaca, it refuses a second open order in a symbol (the shares are
    held, or it would be a wash trade); the legs of one OCO order count as
    one. Filling or cancelling one leg of an OCO order cancels the other.

    Positions follow the orders' fills, plus any in ``positions``; open
    orders are the working ones, plus any in ``open_orders``. Listings nest
    an OCO order's stop leg under it, as Alpaca does.
    """

    def __init__(self, clock: Callable[[], datetime] = lambda: NOW) -> None:
        self.clock = clock
        self.orders: dict[str, BrokerOrder] = {}
        self.submitted: list[dict[str, Any]] = []
        self.cancelled: list[str] = []
        self.reject_next: BrokerError | None = None
        self.fail_get: BrokerError | None = None
        self.fail_cancel: BrokerError | None = None
        self.fill_price: float | None = None  # fill working orders when fetched
        self.fill_on_submit: float | None = None  # fill market orders as soon as they arrive
        self.cancel_status = "canceled"  # status a cancel request moves an order to
        self.groups: dict[str, tuple[str, ...]] = {}  # OCO order id -> ids of its group

        self.account = Account(
            status="ACTIVE",
            currency="USD",
            cash=100_000.0,
            equity=100_000.0,
            buying_power=200_000.0,
            trading_blocked=False,
        )
        self.market_clock: dict[str, Any] = {
            "is_open": False,
            "next_open": "2024-01-03T14:30:00Z",
            "next_close": "2024-01-03T21:00:00Z",
        }
        self.clock_error: BrokerError | None = None
        self.sessions: list[Session] | None = None  # None: the market never closes
        self.calendar_calls: list[tuple[date, date]] = []
        self.positions: list[BrokerPosition] = []  # held besides the orders' fills
        self.open_orders: list[BrokerOrder] = []  # open besides the working orders
        self.bars: dict[str, list[MarketDataEvent]] = {}
        self.bar_errors: dict[int, BrokerError] = {}  # call number -> error raised
        self.bar_calls: list[tuple[datetime, datetime | None]] = []
        self.order_listings: list[datetime] = []  # the ``after`` of each list_orders call

    # ------------------------------------------------------------------ execution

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
        self._admit(symbol)
        self.submitted.append(
            {
                "symbol": symbol,
                "side": side,
                "quantity": quantity,
                "order_type": order_type,
                "time_in_force": time_in_force,
                "client_order_id": client_order_id,
                "limit_price": limit_price,
                "stop_price": stop_price,
            }
        )
        order = self._new(f"b{len(self.submitted)}", client_order_id, symbol, side, quantity)
        if self.fill_on_submit is not None and order_type == "market":
            return self.set(order.id, status="filled", filled=quantity, avg=self.fill_on_submit)
        return order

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
        self._admit(symbol)
        self.submitted.append(
            {
                "symbol": symbol,
                "side": side,
                "quantity": quantity,
                "order_type": "oco",
                "time_in_force": time_in_force,
                "client_order_id": client_order_id,
                "limit_price": take_profit,
                "stop_price": stop_price,
            }
        )
        n = len(self.submitted)
        tp = self._new(f"b{n}", client_order_id, symbol, side, quantity, "limit")
        sl = self._new(f"b{n}-sl", f"{client_order_id}-sl", symbol, side, quantity, "stop")
        self.groups[tp.id] = self.groups[sl.id] = (tp.id, sl.id)
        return tp, sl

    def open_in(self, symbol: str) -> list[str]:
        """IDs of orders in *symbol* that the broker is still working."""
        return [o.id for o in self.orders.values() if o.symbol == symbol and not o.terminal]

    def _admit(self, symbol: str) -> None:
        if self.reject_next is not None:
            exc, self.reject_next = self.reject_next, None
            raise exc
        if self.open_in(symbol):
            raise BrokerError(f"insufficient qty available: an order for {symbol} is open", 403)

    def _new(
        self,
        order_id: str,
        client_order_id: str,
        symbol: str,
        side: str,
        quantity: int,
        order_type: str = "",
    ) -> BrokerOrder:
        order = BrokerOrder(
            id=order_id,
            client_order_id=client_order_id,
            symbol=symbol,
            side=side,
            status="new",
            quantity=quantity,
            filled_quantity=0,
            filled_avg_price=None,
            filled_at=None,
            order_type=order_type,
            submitted_at=self.clock(),
        )
        self.orders[order.id] = order
        return order

    def get_order(self, order_id: str) -> BrokerOrder:
        if self.fail_get is not None:
            raise self.fail_get
        order = self.orders[order_id]
        if self.fill_price is not None and not order.terminal:
            return self.set(order_id, status="filled", filled=order.quantity, avg=self.fill_price)
        return order

    def cancel_order(self, order_id: str) -> bool:
        if self.fail_cancel is not None:
            raise self.fail_cancel
        self.cancelled.append(order_id)
        if self.orders[order_id].terminal:
            return False
        for member in self.groups.get(order_id, (order_id,)):
            if not self.orders[member].terminal:
                self.set(member, status=self.cancel_status)
        return True

    def set(
        self,
        order_id: str,
        *,
        status: str | None = None,
        filled: int | None = None,
        avg: float | None = None,
        at: datetime | None = None,
    ) -> BrokerOrder:
        """Change an order as the broker would, and return the new version."""
        order = self.orders[order_id]
        changes: dict[str, Any] = {}
        if status is not None:
            changes["status"] = status
        if filled is not None:
            changes["filled_quantity"] = filled
            changes["filled_at"] = at or self.clock()
        if avg is not None:
            changes["filled_avg_price"] = avg
        order = dataclasses.replace(order, **changes)
        self.orders[order_id] = order
        if status == "filled":  # one-cancels-other
            for member in self.groups.get(order_id, ()):
                if member != order_id and not self.orders[member].terminal:
                    self.set(member, status="canceled")
        return order

    # ------------------------------------------------------------------ account and data

    def get_account(self) -> Account:
        return self.account

    def get_clock(self) -> dict[str, Any]:
        if self.clock_error is not None:
            raise self.clock_error
        return self.market_clock

    def get_calendar(self, start: date, end: date) -> list[Session]:
        self.calendar_calls.append((start, end))
        if self.sessions is not None:
            return [s for s in self.sessions if start <= s.open.date() <= end]
        days = range((end - start).days + 1)
        midnights = [
            datetime.combine(start + timedelta(days=d), datetime.min.time(), UTC) for d in days
        ]
        return [Session(m, m + timedelta(days=1)) for m in midnights]

    def get_positions(self) -> list[BrokerPosition]:
        held: dict[str, Position] = {}
        for order in self.orders.values():
            if order.filled_quantity and order.filled_avg_price:
                sign = 1 if order.side == "buy" else -1
                held.setdefault(order.symbol, Position()).apply(
                    sign * order.filled_quantity, order.filled_avg_price
                )
        for extra in self.positions:
            held.setdefault(extra.symbol, Position()).apply(extra.quantity, extra.avg_entry_price)
        return [BrokerPosition(s, p.quantity, p.avg_cost) for s, p in held.items() if p.quantity]

    def list_open_orders(self, symbols: Sequence[str]) -> list[BrokerOrder]:
        working = [o for o in self._listed() if not o.terminal]
        return [o for o in [*self.open_orders, *working] if o.symbol in symbols]

    def list_orders(self, symbols: Sequence[str], *, after: datetime) -> list[BrokerOrder]:
        self.order_listings.append(after)
        return [
            o
            for o in self._listed()
            if o.symbol in symbols and o.submitted_at is not None and o.submitted_at > after
        ]

    def _listed(self) -> list[BrokerOrder]:
        """Orders as Alpaca lists them with ``nested=true``: legs under their OCO order."""
        listed = []
        for order in self.orders.values():
            group = self.groups.get(order.id, (order.id,))
            if order.id == group[0]:
                legs = tuple(self.orders[member] for member in group[1:])
                listed.append(dataclasses.replace(order, legs=legs))
        return listed

    def get_bars(
        self,
        symbols: Sequence[str],
        timeframe: str,
        start: datetime,
        end: datetime | None = None,
    ) -> dict[str, list[MarketDataEvent]]:
        call = len(self.bar_calls)
        self.bar_calls.append((start, end))
        if call in self.bar_errors:
            raise self.bar_errors[call]
        return {
            s: [
                b
                for b in self.bars.get(s, [])
                if b.timestamp >= start and (end is None or b.timestamp <= end)
            ]
            for s in symbols
        }
