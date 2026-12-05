"""Order manager — converts signals into orders that move each position to a target."""

from __future__ import annotations

import logging
import math
from collections.abc import Mapping
from datetime import datetime

from trading.bus.event_bus import EventBus
from trading.events.types import (
    CancelOrderEvent,
    Direction,
    FillEvent,
    OrderCancelledEvent,
    OrderEvent,
    OrderType,
    PortfolioUpdateEvent,
    RiskVetoEvent,
    SignalEvent,
    TargetEvent,
    TimeInForce,
)
from trading.market_data.state import MarketState
from trading.portfolio.position import PositionBook

log = logging.getLogger(__name__)

SIZING_MODES = ("fixed", "percent", "atr")


class OrderManager:
    """Target-position order sizing.

    Each actionable signal sets a target position and the manager orders the
    difference between that target and the current position:

    ============  ==========================  =============================
    Signal        ``allow_short=False``       ``allow_short=True``
    ============  ==========================  =============================
    BUY           target ``+size``            target ``+size``
    SELL          target ``0`` (exit)         target ``-size``
    EXIT          target ``0``                target ``0``
    HOLD          no order                    no order
    ============  ==========================  =============================

    If the *projected* position (filled plus working orders) already equals
    the target, nothing happens, so repeated signals never stack exposure.
    Otherwise any of this manager's working orders for the symbol are
    cancelled and one order is sent for ``target - filled``.

    **Late fills.** A broker can fill part of an order after the manager has
    cancelled it, which moves the position away from the target the
    replacement was sized for. Once the symbol has no working orders left,
    the manager orders the difference back to the target, once per episode
    (so a vetoed correction is not retried). A fill from another component,
    such as a protective exit, ends the target instead: the position is not
    re-entered until the next signal. Every change of target is published as
    a :class:`TargetEvent`, so a resumed paper session can restore them
    (:meth:`resume`).

    **Sizing** (``size`` above):

    - ``fixed``:   ``quantity`` shares.
    - ``percent``: ``percent_equity`` % of current equity, at the last close.
    - ``atr``:     risk ``risk_pct`` % of equity on a move of
      ``atr_multiple × ATR(atr_period)``. Volatile symbols get smaller
      positions. No order is sent until the ATR has warmed up.

    Equity is the latest :class:`PortfolioUpdateEvent` (the previous bar's
    close), so sizing never uses information from the bar being traded.

    **Order type.** Orders that increase exposure use ``order_type``. A
    ``LIMIT`` order is priced ``limit_offset_bps`` better than the last close
    and expires per ``time_in_force``. Orders that reduce or flip a position
    are always ``MARKET`` so exits are never missed.

    Args:
        quantity:          Shares per position for ``fixed`` sizing.
        allow_short:       Whether SELL signals may open short positions.
        sizing:            One of :data:`SIZING_MODES`.
        percent_equity:    Position size for ``percent`` sizing.
        risk_pct:          Equity risked per position for ``atr`` sizing.
        atr_period:        ATR look-back for ``atr`` sizing.
        atr_multiple:      Risk distance in ATRs for ``atr`` sizing.
        order_type:        ``MARKET`` or ``LIMIT`` for exposure-increasing orders.
        limit_offset_bps:  How far below (buys) / above (sells) the last close to place limits.
        time_in_force:     Time in force for limit orders.
        starting_equity:   Equity until the first portfolio snapshot arrives.
        market:            Shared :class:`MarketState`. If omitted the manager owns one.
    """

    def __init__(
        self,
        quantity: int = 100,
        allow_short: bool = False,
        *,
        sizing: str = "fixed",
        percent_equity: float = 10.0,
        risk_pct: float = 1.0,
        atr_period: int = 14,
        atr_multiple: float = 2.0,
        order_type: OrderType = OrderType.MARKET,
        limit_offset_bps: float = 0.0,
        time_in_force: TimeInForce = TimeInForce.DAY,
        starting_equity: float = 100_000.0,
        market: MarketState | None = None,
    ) -> None:
        if quantity <= 0:
            raise ValueError(f"quantity must be positive, got {quantity}")
        if sizing not in SIZING_MODES:
            raise ValueError(f"sizing must be one of {SIZING_MODES}, got {sizing!r}")
        if order_type is OrderType.STOP:
            raise ValueError("order_type must be MARKET or LIMIT")
        if limit_offset_bps < 0:
            raise ValueError(f"limit_offset_bps must be non-negative, got {limit_offset_bps}")
        self.quantity = quantity
        self.allow_short = allow_short
        self.sizing = sizing
        self.percent_equity = percent_equity
        self.risk_pct = risk_pct
        self.atr_period = atr_period
        self.atr_multiple = atr_multiple
        self.order_type = order_type
        self.limit_offset_bps = limit_offset_bps
        self.time_in_force = time_in_force
        self.equity = starting_equity
        self._owns_market = market is None
        self.market = market if market is not None else MarketState([atr_period])
        self._bus: EventBus | None = None
        self._book = PositionBook()
        self._next_id = 1
        self._targets: dict[str, int] = {}  # symbol -> target of the last actionable signal
        self._replaced: dict[str, int] = {}  # cancelled order_id -> signed quantity it had left
        self._drifted: set[str] = set()  # symbols with late fills not yet corrected

    def register(self, bus: EventBus) -> None:
        self._bus = bus
        if self._owns_market:
            self.market.register(bus)
        bus.subscribe(SignalEvent, self._on_signal)
        bus.subscribe(FillEvent, self._on_fill)
        bus.subscribe(RiskVetoEvent, self._on_order_gone)
        bus.subscribe(OrderCancelledEvent, self._on_order_gone)
        bus.subscribe(PortfolioUpdateEvent, self._on_portfolio_update)

    # ------------------------------------------------------------------

    def position_size(self, symbol: str) -> int | None:
        """Absolute target size for a new position, or ``None`` if it cannot be sized yet."""
        if self.sizing == "fixed":
            return self.quantity
        price = self.market.last_close(symbol)
        if price is None or price <= 0 or self.equity <= 0:
            return None
        if self.sizing == "percent":
            shares = math.floor(self.equity * self.percent_equity / 100.0 / price)
        else:
            atr = self.market.atr(symbol, self.atr_period)
            if not atr:
                return None
            shares = math.floor(self.equity * self.risk_pct / 100.0 / (self.atr_multiple * atr))
        return shares or None

    def target_for(self, direction: Direction, symbol: str = "") -> int | None:
        """Target position implied by *direction*, or ``None`` to leave it unchanged."""
        if direction is Direction.EXIT:
            return 0
        if direction is Direction.SELL and not self.allow_short:
            return 0
        if direction not in (Direction.BUY, Direction.SELL):
            return None
        size = self.position_size(symbol)
        if size is None:
            return None
        return size if direction is Direction.BUY else -size

    # ------------------------------------------------------------------

    def _on_portfolio_update(self, event: PortfolioUpdateEvent) -> None:
        self.equity = event.equity

    def _on_order_gone(self, event: RiskVetoEvent | OrderCancelledEvent) -> None:
        self._book.cancel(event.order_id)
        self._replaced.pop(event.order_id, None)  # its final state is known: no more fills
        self._correct_drift(event.symbol, event.timestamp)

    def _on_fill(self, fill: FillEvent) -> None:
        own = self._book.is_working(fill.order_id)
        self._book.on_fill(fill)
        if fill.order_id in self._replaced:
            left = self._replaced[fill.order_id] - fill.signed_quantity
            if left == 0 or (left > 0) != (self._replaced[fill.order_id] > 0):
                del self._replaced[fill.order_id]
            else:
                self._replaced[fill.order_id] = left
            self._drifted.add(fill.symbol)
        elif not own:
            # A protective exit or another component moved the position: the
            # last signal's target no longer applies.
            self._set_target(fill.symbol, None, fill.timestamp)
            self._drifted.discard(fill.symbol)
        self._correct_drift(fill.symbol, fill.timestamp)

    def _on_signal(self, event: SignalEvent) -> None:
        target = self.target_for(event.direction, event.symbol)
        if target is None:
            return
        self._set_target(event.symbol, target, event.timestamp)
        self._move_to(event.symbol, target, event.timestamp)

    def resume(self, targets: Mapping[str, int], timestamp: datetime) -> None:
        """Restore the targets of an earlier session and order any shortfall.

        Call it after the carried positions have been filled. A position
        already at its target sends nothing; one an interrupted order left
        short of it (or one that never got going) is ordered the difference.
        """
        for symbol in sorted(targets):
            self._set_target(symbol, targets[symbol], timestamp)
            self._move_to(symbol, targets[symbol], timestamp)

    def _set_target(self, symbol: str, target: int | None, timestamp: datetime) -> None:
        if self._targets.get(symbol) == target:
            return
        if target is None:
            del self._targets[symbol]
        else:
            self._targets[symbol] = target
        self._require_bus().publish(TargetEvent(symbol=symbol, timestamp=timestamp, target=target))

    def _correct_drift(self, symbol: str, timestamp: datetime) -> None:
        """Return a position moved by late fills to its target, once nothing else is working."""
        if symbol not in self._drifted or self._book.working_ids(symbol):
            return
        self._drifted.discard(symbol)
        target = self._targets.get(symbol)
        filled = self._book.filled(symbol)
        if target is not None and target != filled:
            log.info(
                "%s: late fills left the position at %+d; ordering back to the target %+d",
                symbol,
                filled,
                target,
            )
            self._move_to(symbol, target, timestamp)

    def _move_to(self, symbol: str, target: int, timestamp: datetime) -> None:
        bus = self._require_bus()
        if target == self._book.projected(symbol):
            return

        for order_id in self._book.working_ids(symbol):
            bus.publish(
                CancelOrderEvent(
                    symbol=symbol,
                    timestamp=timestamp,
                    order_id=order_id,
                    reason="replaced by a new signal",
                )
            )
            self._replaced[order_id] = self._book.cancel(order_id)

        filled = self._book.filled(symbol)
        delta = target - filled
        if delta == 0:
            return

        ref = self.market.last_close(symbol) or 0.0
        direction = Direction.BUY if delta > 0 else Direction.SELL
        order_type, limit_price, tif = OrderType.MARKET, None, TimeInForce.GTC
        if abs(target) > abs(filled) and self.order_type is OrderType.LIMIT and ref > 0:
            offset = self.limit_offset_bps / 10_000.0
            factor = 1.0 - offset if direction is Direction.BUY else 1.0 + offset
            order_type, tif = OrderType.LIMIT, self.time_in_force
            limit_price = round(ref * factor, 4)

        order_id = f"O{self._next_id:06d}"
        self._next_id += 1
        self._book.add_working(order_id, symbol, delta)
        bus.publish(
            OrderEvent(
                symbol=symbol,
                timestamp=timestamp,
                order_id=order_id,
                order_type=order_type,
                direction=direction,
                quantity=abs(delta),
                price=ref,
                limit_price=limit_price,
                time_in_force=tif,
            )
        )

    def _require_bus(self) -> EventBus:
        if self._bus is None:
            raise RuntimeError("OrderManager.register() must be called before use")
        return self._bus
