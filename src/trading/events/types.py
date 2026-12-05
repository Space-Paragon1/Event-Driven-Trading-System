"""Typed, immutable event definitions for the trading pipeline.

Every component communicates exclusively through these events. They are frozen,
slotted, keyword-only dataclasses: cheap to create, impossible to mutate once
published, and robust to field reordering.

Lifecycle of an order::

    SignalEvent ─► OrderEvent ─► ApprovedOrderEvent ─► FillEvent (one or more)
                        │                │
                        ▼                ├─► OrderCancelledEvent (expired / cancelled /
                  RiskVetoEvent          │    rejected, possibly after partial fills)
                                         ◄── CancelOrderEvent (a cancel request)
"""

from __future__ import annotations

import math
from dataclasses import dataclass, fields
from datetime import datetime
from enum import Enum


class Direction(Enum):
    """Trade direction, also used by signals.

    ``EXIT`` is a signal-only value meaning "go flat"; orders and fills are
    always ``BUY`` or ``SELL``.
    """

    BUY = "BUY"
    SELL = "SELL"
    HOLD = "HOLD"
    EXIT = "EXIT"

    @property
    def sign(self) -> int:
        """``+1`` for BUY, ``-1`` for SELL, ``0`` otherwise."""
        return _SIGNS[self]


_SIGNS = {Direction.BUY: 1, Direction.SELL: -1, Direction.HOLD: 0, Direction.EXIT: 0}


class OrderType(Enum):
    MARKET = "MARKET"  # fill at the next available price
    LIMIT = "LIMIT"  # fill at limit_price or better
    STOP = "STOP"  # becomes a market order once stop_price trades


class TimeInForce(Enum):
    DAY = "DAY"  # unfilled quantity is cancelled after the first bar it could trade on
    GTC = "GTC"  # good until cancelled


@dataclass(frozen=True, slots=True, kw_only=True)
class Event:
    """Base class for every event on the bus."""

    timestamp: datetime


@dataclass(frozen=True, slots=True, kw_only=True)
class MarketDataEvent(Event):
    """One OHLCV bar. ``timestamp`` is the bar's period start."""

    symbol: str
    open: float
    high: float
    low: float
    close: float
    volume: int


@dataclass(frozen=True, slots=True, kw_only=True)
class SignalEvent(Event):
    """A strategy's view of one symbol after seeing a bar."""

    symbol: str
    direction: Direction
    strength: float  # in [0, 1]


@dataclass(frozen=True, slots=True, kw_only=True)
class OrderEvent(Event):
    """An order request, before risk checks.

    Attributes:
        price:         Reference price (the last close) used for sizing and risk.
        limit_price:   Required for ``LIMIT`` orders.
        stop_price:    Required for ``STOP`` orders.
        reduce_only:   The order may only shrink an existing position; any part
                       that would open or increase exposure is cancelled.
        tag:           Free-form origin label (``"signal"``, ``"stop_loss"`` …).
    """

    symbol: str
    order_id: str
    order_type: OrderType
    direction: Direction
    quantity: int
    price: float
    limit_price: float | None = None
    stop_price: float | None = None
    time_in_force: TimeInForce = TimeInForce.GTC
    reduce_only: bool = False
    tag: str = "signal"

    def __post_init__(self) -> None:
        if self.direction not in (Direction.BUY, Direction.SELL):
            raise ValueError(f"order direction must be BUY or SELL, got {self.direction.name}")
        if self.quantity <= 0:
            raise ValueError(f"order quantity must be positive, got {self.quantity}")
        if self.order_type is OrderType.LIMIT and not _positive(self.limit_price):
            raise ValueError("LIMIT orders need a positive limit_price")
        if self.order_type is OrderType.STOP and not _positive(self.stop_price):
            raise ValueError("STOP orders need a positive stop_price")

    @property
    def signed_quantity(self) -> int:
        return self.quantity * self.direction.sign


@dataclass(frozen=True, slots=True, kw_only=True)
class ApprovedOrderEvent(OrderEvent):
    """An order that passed every risk check and may be sent to execution.

    It carries exactly the fields of the :class:`OrderEvent` it approves. The
    bus dispatches on exact type, so subscribers of ``OrderEvent`` never see it.
    """

    @classmethod
    def from_order(cls, order: OrderEvent) -> ApprovedOrderEvent:
        return cls(**{f.name: getattr(order, f.name) for f in fields(OrderEvent)})


@dataclass(frozen=True, slots=True, kw_only=True)
class RiskVetoEvent(Event):
    """An order the risk manager rejected."""

    symbol: str
    order_id: str
    reason: str


@dataclass(frozen=True, slots=True, kw_only=True)
class CancelOrderEvent(Event):
    """A request to cancel a working order. Confirmed by :class:`OrderCancelledEvent`."""

    symbol: str
    order_id: str
    reason: str = ""


@dataclass(frozen=True, slots=True, kw_only=True)
class OrderCancelledEvent(Event):
    """An order left the book without filling completely.

    Published by execution when an order is cancelled on request, expires
    (``DAY`` orders), loses its reduce-only basis, or is rejected by a broker.
    """

    symbol: str
    order_id: str
    unfilled_quantity: int
    reason: str


CARRIED = "carried"  # order_id of a fill that carries a position over from an earlier session


@dataclass(frozen=True, slots=True, kw_only=True)
class FillEvent(Event):
    """A (possibly partial) execution. ``timestamp`` is the bar the fill happened on.

    A resumed paper session opens with one fill per position it carries over,
    with ``order_id`` :data:`CARRIED` and the position's average cost as the
    price. It sets up every component as if the position had just been
    bought, but nothing traded: metrics leave it out of fills and turnover.
    """

    symbol: str
    fill_id: str
    order_id: str
    direction: Direction
    quantity: int
    fill_price: float
    commission: float

    @property
    def signed_quantity(self) -> int:
        return self.quantity * self.direction.sign

    @property
    def carried(self) -> bool:
        """A position carried over from an earlier session, not a trade."""
        return self.order_id == CARRIED


CASH_FLOW_KINDS = ("interest", "borrow_fee")


@dataclass(frozen=True, slots=True, kw_only=True)
class CashFlowEvent(Event):
    """Interest or a borrow fee, paid into or out of the account's cash.

    The portfolio publishes them when a bar closes, for the time since the
    previous bar: ``interest`` on the cash balance (earned on cash, charged
    on a negative balance) and a ``borrow_fee`` for each short position.
    """

    kind: str  # one of CASH_FLOW_KINDS
    amount: float  # into the account: positive; out of it: negative
    symbol: str | None = None  # the short position a borrow fee is for


@dataclass(frozen=True, slots=True, kw_only=True)
class TargetEvent(Event):
    """The order manager's target position for *symbol* was set or ended.

    ``target`` is the signed position the last actionable signal asked for,
    or ``None`` once something else (a protective exit) moved the position
    and the symbol waits for its next signal. Stored, so a resumed paper
    session can finish what the previous one was doing.
    """

    symbol: str
    target: int | None


@dataclass(frozen=True, slots=True, kw_only=True)
class PositionSnapshot:
    """One symbol's position inside a :class:`PortfolioUpdateEvent`."""

    symbol: str
    quantity: int  # signed shares (positive = long)
    avg_cost: float  # 0.0 when flat
    mark: float  # last close
    realized_pnl: float  # cumulative, before commissions
    unrealized_pnl: float

    @property
    def market_value(self) -> float:
        return self.quantity * self.mark


@dataclass(frozen=True, slots=True, kw_only=True)
class PortfolioUpdateEvent(Event):
    """Mark-to-market portfolio snapshot, published once per bar (time slice)."""

    cash: float
    equity: float  # cash + market value of every position
    realized_pnl: float  # cumulative across symbols, before commissions
    unrealized_pnl: float
    positions: tuple[PositionSnapshot, ...] = ()

    @property
    def gross_exposure(self) -> float:
        """Sum of absolute position values."""
        return math.fsum(abs(p.market_value) for p in self.positions)

    @property
    def net_exposure(self) -> float:
        """Long value minus short value."""
        return math.fsum(p.market_value for p in self.positions)

    def quantity(self, symbol: str) -> int:
        """Signed position in *symbol* (``0`` if absent)."""
        return next((p.quantity for p in self.positions if p.symbol == symbol), 0)

    @property
    def is_flat(self) -> bool:
        return all(p.quantity == 0 for p in self.positions)


@dataclass(frozen=True, slots=True, kw_only=True)
class EndOfBarEvent(Event):
    """Clock event published by the engine once a time slice's events have settled.

    Every bar sharing ``timestamp`` has been dispatched (one per symbol that
    traded), and so has everything those bars triggered. Components that need
    a consistent cross-symbol view act on this: the portfolio's mark-to-market
    snapshot and cross-sectional strategies.
    """


def _positive(value: float | None) -> bool:
    return value is not None and math.isfinite(value) and value > 0
