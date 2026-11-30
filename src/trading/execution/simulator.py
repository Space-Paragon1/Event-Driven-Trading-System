"""Execution simulator — fills approved orders against later bars, with costs."""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime

from trading.bus.event_bus import EventBus
from trading.events.types import (
    ApprovedOrderEvent,
    CancelOrderEvent,
    Direction,
    FillEvent,
    MarketDataEvent,
    OrderCancelledEvent,
    OrderType,
    TimeInForce,
)

# Processing phases within one bar. Lower runs first.
_AT_OPEN_MARKET = 0
_AT_OPEN_GAP = 1  # stop or limit already through its price at the open
_INTRABAR_STOP = 2
_INTRABAR_LIMIT = 3


@dataclass
class _Working:
    order: ApprovedOrderEvent
    remaining: int


class ExecutionSimulator:
    """Fills approved orders using the OHLCV bars that follow them.

    A strategy reacts to bar *t* after it closes, so an order sent then can
    first trade on bar *t+1*. Filling at bar *t*'s close (a common shortcut)
    uses information that was not available when the order was sent, which
    is look-ahead bias.

    **Fill rules** for each later bar of the order's symbol:

    ==============  =====================================================
    Order           Fills
    ==============  =====================================================
    ``MARKET``      at the open
    ``LIMIT``       at the open if it is already at or through the limit,
                    else at the limit if the bar's range reaches it
    ``STOP``        at the open if it gapped through the stop, else at the
                    stop if the bar's range reaches it
    ==============  =====================================================

    Within a bar, orders are processed in that order: market orders, then
    gaps at the open, then intrabar stops, then intrabar limits. When a bar's
    range touches both a protective stop and a take-profit, the stop is
    assumed to have traded first, the conservative reading of an OHLC bar.

    **Costs.** Market and stop fills pay ``slippage_bps`` against the trader
    (never past the bar's high or low); limit fills never trade worse than
    the limit. Commission is ``max(commission_min, commission_per_share * qty)``
    per fill.

    **Volume.** With ``max_volume_pct`` set, at most that share of each bar's
    volume fills per symbol. The rest stays working (``GTC``) or is
    cancelled (``DAY``).

    **Time in force.** ``DAY`` orders are cancelled after the first bar they
    could trade on; ``GTC`` orders stay until filled or cancelled.

    **Reduce-only** orders are capped at the position they reduce and are
    cancelled once nothing is left to reduce, which is how a stop-loss and
    take-profit pair behaves as one-cancels-other.

    Orders still working when the data ends are never filled; see
    :attr:`working_orders`.

    Args:
        slippage_bps:          Adverse slippage in basis points (1 bp = 0.01 %).
        commission_per_share:  Commission per share, in currency units.
        commission_min:        Minimum commission per fill.
        max_volume_pct:        Cap on fills as a percentage of bar volume (``None`` = no cap).
    """

    def __init__(
        self,
        slippage_bps: float = 1.0,
        commission_per_share: float = 0.01,
        commission_min: float = 0.0,
        max_volume_pct: float | None = None,
    ) -> None:
        if slippage_bps < 0:
            raise ValueError(f"slippage_bps must be non-negative, got {slippage_bps}")
        if commission_per_share < 0:
            raise ValueError(
                f"commission_per_share must be non-negative, got {commission_per_share}"
            )
        if commission_min < 0:
            raise ValueError(f"commission_min must be non-negative, got {commission_min}")
        if max_volume_pct is not None and not 0 < max_volume_pct <= 100:
            raise ValueError(f"max_volume_pct must be in (0, 100], got {max_volume_pct}")
        self.slippage_bps = slippage_bps
        self.commission_per_share = commission_per_share
        self.commission_min = commission_min
        self.max_volume_pct = max_volume_pct
        self._bus: EventBus | None = None
        self._working: defaultdict[str, list[_Working]] = defaultdict(list)
        self._positions: defaultdict[str, int] = defaultdict(int)
        self._next_id = 1

    def register(self, bus: EventBus) -> None:
        self._bus = bus
        bus.subscribe(ApprovedOrderEvent, self._on_approved)
        bus.subscribe(CancelOrderEvent, self._on_cancel)
        bus.subscribe(MarketDataEvent, self._on_bar)

    @property
    def working_orders(self) -> int:
        """Approved orders not yet completely filled or cancelled."""
        return sum(len(orders) for orders in self._working.values())

    def fill_price(self, direction: Direction, open_price: float) -> float:
        """Execution price for a market order against *open_price*."""
        return round(open_price * self._slip(direction), 4)

    def commission(self, quantity: int) -> float:
        return round(max(self.commission_min, quantity * self.commission_per_share), 4)

    # ------------------------------------------------------------------ handlers

    def _on_approved(self, event: ApprovedOrderEvent) -> None:
        self._working[event.symbol].append(_Working(event, event.quantity))

    def _on_cancel(self, event: CancelOrderEvent) -> None:
        for w in self._working.get(event.symbol, ()):
            if w.order.order_id == event.order_id:
                self._remove(w, event.timestamp, event.reason or "cancelled on request")
                return

    def _on_bar(self, bar: MarketDataEvent) -> None:
        orders = self._working.get(bar.symbol)
        if not orders:
            return

        capacity = (
            math.inf
            if self.max_volume_pct is None
            else math.floor(bar.volume * self.max_volume_pct / 100.0)
        )
        triggered = sorted(
            (
                (phase, i, w)
                for i, w in enumerate(orders)
                if (phase := trigger_phase(w.order, bar)) >= 0
            ),
            key=lambda t: (t[0], t[1]),
        )
        for phase, _, w in triggered:
            if w.remaining == 0:
                continue
            qty = w.remaining
            if w.order.reduce_only:
                qty = min(qty, self._reducible(w.order))
                if qty == 0:
                    self._remove(w, bar.timestamp, "reduce-only: no position left to reduce")
                    continue
            qty = int(min(qty, capacity))
            if qty <= 0:
                continue  # volume exhausted for this bar
            capacity -= qty
            self._fill(w, qty, self._price(w.order, bar, phase), bar)

        for w in list(self._working.get(bar.symbol, ())):
            if w.order.time_in_force is TimeInForce.DAY:
                self._remove(w, bar.timestamp, "expired: DAY order did not fill")
            elif w.order.reduce_only and self._reducible(w.order) == 0:
                self._remove(w, bar.timestamp, "reduce-only: no position left to reduce")

    # ------------------------------------------------------------------ internals

    def _fill(self, w: _Working, qty: int, price: float, bar: MarketDataEvent) -> None:
        bus = self._require_bus()
        fill_id = f"F{self._next_id:06d}"
        self._next_id += 1
        w.remaining -= qty
        self._positions[bar.symbol] += qty * w.order.direction.sign
        if w.remaining == 0:
            self._working[bar.symbol].remove(w)
        bus.publish(
            FillEvent(
                symbol=bar.symbol,
                timestamp=bar.timestamp,
                fill_id=fill_id,
                order_id=w.order.order_id,
                direction=w.order.direction,
                quantity=qty,
                fill_price=price,
                commission=self.commission(qty),
            )
        )

    def _remove(self, w: _Working, timestamp: datetime, reason: str) -> None:
        bus = self._require_bus()
        self._working[w.order.symbol].remove(w)
        bus.publish(
            OrderCancelledEvent(
                symbol=w.order.symbol,
                timestamp=timestamp,
                order_id=w.order.order_id,
                unfilled_quantity=w.remaining,
                reason=reason,
            )
        )

    def _reducible(self, order: ApprovedOrderEvent) -> int:
        """Shares *order* may trade without opening or increasing exposure."""
        pos = self._positions[order.symbol]
        return abs(pos) if pos * order.direction.sign < 0 else 0

    def _slip(self, direction: Direction) -> float:
        slip = self.slippage_bps / 10_000.0
        return 1.0 + slip if direction is Direction.BUY else 1.0 - slip

    def _price(self, order: ApprovedOrderEvent, bar: MarketDataEvent, phase: int) -> float:
        buy = order.direction is Direction.BUY
        if order.order_type is OrderType.LIMIT:
            assert order.limit_price is not None
            if phase == _INTRABAR_LIMIT:
                return round(order.limit_price, 4)
            at_open = bar.open * self._slip(order.direction)
            bound = min(at_open, order.limit_price) if buy else max(at_open, order.limit_price)
            return round(bound, 4)
        base = bar.open
        if order.order_type is OrderType.STOP and phase == _INTRABAR_STOP:
            assert order.stop_price is not None
            base = order.stop_price
        price = base * self._slip(order.direction)
        price = min(price, bar.high) if buy else max(price, bar.low)
        return round(price, 4)

    def _require_bus(self) -> EventBus:
        if self._bus is None:
            raise RuntimeError("ExecutionSimulator.register() must be called before use")
        return self._bus


def trigger_phase(order: ApprovedOrderEvent, bar: MarketDataEvent) -> int:
    """When during *bar* the order becomes executable, or ``-1`` if it does not."""
    buy = order.direction is Direction.BUY
    if order.order_type is OrderType.MARKET:
        return _AT_OPEN_MARKET
    if order.order_type is OrderType.LIMIT:
        limit = order.limit_price
        assert limit is not None
        if (bar.open <= limit) if buy else (bar.open >= limit):
            return _AT_OPEN_GAP
        if (bar.low <= limit) if buy else (bar.high >= limit):
            return _INTRABAR_LIMIT
        return -1
    stop = order.stop_price
    assert stop is not None
    if (bar.open >= stop) if buy else (bar.open <= stop):
        return _AT_OPEN_GAP
    if (bar.high >= stop) if buy else (bar.low <= stop):
        return _INTRABAR_STOP
    return -1
