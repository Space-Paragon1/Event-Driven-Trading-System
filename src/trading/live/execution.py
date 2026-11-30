"""Execution through a broker: the live counterpart of the execution simulator."""

from __future__ import annotations

import enum
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol

from trading.bus.event_bus import EventBus
from trading.errors import BrokerError
from trading.events.types import (
    ApprovedOrderEvent,
    CancelOrderEvent,
    FillEvent,
    MarketDataEvent,
    OrderCancelledEvent,
    OrderEvent,
    OrderType,
    RiskVetoEvent,
)
from trading.execution.simulator import trigger_phase
from trading.live.alpaca import BrokerOrder

log = logging.getLogger(__name__)


class Broker(Protocol):
    """The broker operations execution needs (implemented by :class:`AlpacaClient`)."""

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
    ) -> BrokerOrder: ...

    def get_order(self, order_id: str) -> BrokerOrder: ...

    def cancel_order(self, order_id: str) -> bool: ...


class _State(enum.Enum):
    LOCAL = "local"  # protective order watched here, not at the broker
    HELD = "held"  # waiting for the symbol's in-flight order to finish
    SUBMITTED = "submitted"
    CANCELLING = "cancelling"
    DONE = "done"  # finished and forgotten; never changes again


_IN_FLIGHT = (_State.SUBMITTED, _State.CANCELLING)


@dataclass
class _Order:
    order: ApprovedOrderEvent
    state: _State
    base_position: int  # position the order was sized against
    broker_id: str | None = None
    filled: int = 0
    avg_price: float = 0.0
    cancel_reason: str = ""
    cancel_sent: bool = False  # the broker accepted the cancel request

    @property
    def symbol(self) -> str:
        return self.order.symbol


class BrokerExecution:
    """Sends approved orders to a broker and turns its updates into events.

    It subscribes to the same events as :class:`ExecutionSimulator` and
    publishes the same :class:`FillEvent` and :class:`OrderCancelledEvent`,
    so the rest of the pipeline is unchanged. Broker state is pulled with
    :meth:`poll`; the paper trader calls it on every loop.

    **One order in flight per symbol.** A new order for a symbol waits until
    the broker has finished with the previous one (filled, cancelled,
    expired or rejected), then is resized for any fills that arrived since
    the order manager sized it, so a cancel-and-replace never overshoots the
    target position. The resized order never exceeds what risk approved;
    the order manager orders any shortfall separately.
    This also respects broker rules that reject an order while an
    opposite-side order on the same symbol is open.

    **Protective orders are managed here.** Reduce-only stop-loss and
    take-profit orders are not sent to the broker (a broker locks shares
    behind open sell orders, so a stop and a take-profit could not both
    rest). They are checked against each completed bar, and once crossed are
    sent as market orders, capped at the position left to close. This is
    coarser than a resting broker stop: protection only acts on completed
    bars and only while the trader runs.

    Commission is taken as zero (Alpaca is commission-free).

    Args:
        broker: Broker client.
        prefix: Prefix for ``client_order_id`` values, unique per session.
        clock:  Current time (UTC), used for event timestamps.
    """

    def __init__(
        self,
        broker: Broker,
        *,
        prefix: str,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.broker = broker
        self.prefix = prefix
        self._clock = clock or (lambda: datetime.now(UTC))
        self._bus: EventBus | None = None
        self._orders: dict[str, _Order] = {}
        self._bases: dict[str, int] = {}
        self._positions: dict[str, int] = {}  # every fill received from the broker
        self._delivered: dict[str, int] = {}  # fills the pipeline has seen on the bus
        self._next_fill = 1

    def register(self, bus: EventBus) -> None:
        self._bus = bus
        bus.subscribe(OrderEvent, self._on_order)
        bus.subscribe(RiskVetoEvent, self._on_veto)
        bus.subscribe(ApprovedOrderEvent, self._on_approved)
        bus.subscribe(CancelOrderEvent, self._on_cancel)
        bus.subscribe(MarketDataEvent, self._on_bar)
        bus.subscribe(FillEvent, self._on_fill)

    @property
    def working_orders(self) -> int:
        return len(self._orders)

    def position(self, symbol: str) -> int:
        """Shares held in *symbol* according to the fills received."""
        return self._positions.get(symbol, 0)

    # ------------------------------------------------------------------ public

    def poll(self) -> None:
        """Fetch the state of in-flight orders and publish fills and cancellations.

        A cancel request that failed earlier is sent again first, so a network
        error never leaves an order (and its symbol) stuck.
        """
        for rec in [r for r in self._orders.values() if r.state in _IN_FLIGHT]:
            if rec.state is _State.CANCELLING and not rec.cancel_sent:
                self._send_cancel(rec)
            self._refresh(rec)
        for symbol in {r.symbol for r in self._orders.values() if r.state is _State.HELD}:
            self._dispatch(symbol)

    def cancel_all(self, reason: str) -> None:
        """Cancel every order (used when the trader stops)."""
        for rec in list(self._orders.values()):
            if rec.state is _State.SUBMITTED:
                self._request_cancel(rec, reason)
            elif rec.state is not _State.CANCELLING:
                self._finish(rec, reason)
        for rec in [r for r in self._orders.values() if r.state in _IN_FLIGHT]:
            self._refresh(rec)

    # ------------------------------------------------------------------ handlers

    def _on_order(self, event: OrderEvent) -> None:
        # The order manager sized this order against the fills it had seen so
        # far, which excludes fills received but still queued on the bus.
        self._bases[event.order_id] = self._delivered.get(event.symbol, 0)

    def _on_veto(self, event: RiskVetoEvent) -> None:
        self._bases.pop(event.order_id, None)

    def _on_fill(self, event: FillEvent) -> None:
        self._delivered[event.symbol] = self._delivered.get(event.symbol, 0) + event.signed_quantity

    def _on_approved(self, event: ApprovedOrderEvent) -> None:
        base = self._bases.pop(event.order_id, self._delivered.get(event.symbol, 0))
        local = event.reduce_only and event.order_type is not OrderType.MARKET
        self._orders[event.order_id] = _Order(event, _State.LOCAL if local else _State.HELD, base)
        if not local:
            self._dispatch(event.symbol)

    def _on_cancel(self, event: CancelOrderEvent) -> None:
        rec = self._orders.get(event.order_id)
        if rec is None:
            return
        reason = event.reason or "cancelled on request"
        if rec.state is _State.SUBMITTED:
            self._request_cancel(rec, reason)
        elif rec.state is not _State.CANCELLING:
            self._finish(rec, reason)

    def _on_bar(self, bar: MarketDataEvent) -> None:
        crossed = sorted(
            (
                (phase, rec)
                for rec in self._orders.values()
                if rec.symbol == bar.symbol
                and rec.state is _State.LOCAL
                and (phase := trigger_phase(rec.order, bar)) >= 0
            ),
            key=lambda t: t[0],  # stops before take-profits, as in the simulator
        )
        for _, rec in crossed:
            kind = "stop" if rec.order.order_type is OrderType.STOP else "limit"
            log.info(
                "%s: protective %s %s crossed; exiting at market",
                bar.symbol,
                kind,
                rec.order.order_id,
            )
            rec.state = _State.HELD
        if crossed:
            self._dispatch(bar.symbol)

    # ------------------------------------------------------------------ order flow

    def _dispatch(self, symbol: str) -> None:
        """Submit the symbol's next held order once nothing else is in flight."""
        while True:
            held = [
                r for r in self._orders.values() if r.symbol == symbol and r.state is _State.HELD
            ]
            if not held:
                return
            held.sort(key=lambda r: not r.order.reduce_only)  # exits first
            rec = held[0]
            in_flight = [
                r for r in self._orders.values() if r.symbol == symbol and r.state in _IN_FLIGHT
            ]
            if in_flight:
                for other in in_flight:
                    blocks_exit = other.state is _State.SUBMITTED and not other.order.reduce_only
                    if rec.order.reduce_only and blocks_exit:
                        self._request_cancel(other, "cancelled to make way for a protective exit")
                    self._refresh(other)
                if any(r.state in _IN_FLIGHT for r in in_flight):
                    return  # wait for the broker; poll() retries
                continue

            quantity, reason = self._quantity(rec)
            if quantity == 0:
                self._finish(rec, reason)
                continue
            self._submit(rec, quantity)
            if rec.state in _IN_FLIGHT:
                return

    def _quantity(self, rec: _Order) -> tuple[int, str]:
        order = rec.order
        sign = order.direction.sign
        position = self.position(order.symbol)
        if order.reduce_only:
            reducible = abs(position) if position * sign < 0 else 0
            return min(order.quantity - rec.filled, reducible), (
                "reduce-only: no position left to reduce"
            )
        # Fills since the order was sized move the target closer or further.
        wanted = sign * order.quantity - (position - rec.base_position)
        if wanted * sign <= 0:
            return 0, "position already reached the order's target"
        return min(abs(wanted), order.quantity), ""

    def _submit(self, rec: _Order, quantity: int) -> None:
        order = rec.order
        exit_at_market = order.reduce_only  # crossed protective levels exit at market
        order_type = "market" if exit_at_market else order.order_type.value.lower()
        try:
            placed = self.broker.submit_order(
                symbol=order.symbol,
                side="buy" if order.direction.sign > 0 else "sell",
                quantity=quantity,
                order_type=order_type,
                time_in_force=order.time_in_force.value.lower(),
                client_order_id=f"{self.prefix}-{order.order_id}",
                limit_price=None if exit_at_market else order.limit_price,
                stop_price=None if exit_at_market else order.stop_price,
            )
        except BrokerError as exc:
            log.warning("%s: order %s rejected: %s", order.symbol, order.order_id, exc)
            self._finish(rec, f"rejected by broker: {exc}")
            return
        log.info(
            "%s: sent %s %s %d (%s) as broker order %s",
            order.symbol,
            order.order_id,
            order.direction.value,
            quantity,
            order_type,
            placed.id,
        )
        rec.broker_id = placed.id
        rec.state = _State.SUBMITTED
        if quantity < order.quantity - rec.filled:
            rec.cancel_reason = "reduced: the position changed while the order waited"
        self._apply(rec, placed)

    def _request_cancel(self, rec: _Order, reason: str) -> None:
        rec.state = _State.CANCELLING
        rec.cancel_reason = reason
        self._send_cancel(rec)

    def _send_cancel(self, rec: _Order) -> None:
        assert rec.broker_id is not None
        try:
            self.broker.cancel_order(rec.broker_id)
        except BrokerError as exc:
            log.warning(
                "%s: cancelling %s failed (retrying on the next poll): %s",
                rec.symbol,
                rec.order.order_id,
                exc,
            )
            return
        rec.cancel_sent = True

    def _refresh(self, rec: _Order) -> None:
        assert rec.broker_id is not None
        try:
            update = self.broker.get_order(rec.broker_id)
        except BrokerError as exc:
            log.warning("%s: status of %s unavailable: %s", rec.symbol, rec.order.order_id, exc)
            return
        self._apply(rec, update)

    def _apply(self, rec: _Order, update: BrokerOrder) -> None:
        delta = update.filled_quantity - rec.filled
        if delta > 0 and update.filled_avg_price:
            # Alpaca reports cumulative quantity and average price; recover this fill's price.
            total = update.filled_avg_price * update.filled_quantity
            price = (total - rec.avg_price * rec.filled) / delta
            rec.filled, rec.avg_price = update.filled_quantity, update.filled_avg_price
            self._fill(rec, delta, round(price, 4), update.filled_at)
        if update.terminal:
            reason = rec.cancel_reason if update.status in ("canceled", "filled") else ""
            self._finish(rec, reason or f"{update.status} by broker")

    def _fill(self, rec: _Order, quantity: int, price: float, when: datetime | None) -> None:
        order = rec.order
        self._positions[order.symbol] = (
            self.position(order.symbol) + quantity * order.direction.sign
        )
        fill_id = f"B{self._next_fill:06d}"
        self._next_fill += 1
        self._require_bus().publish(
            FillEvent(
                symbol=order.symbol,
                timestamp=when or self._clock(),
                fill_id=fill_id,
                order_id=order.order_id,
                direction=order.direction,
                quantity=quantity,
                fill_price=price,
                commission=0.0,
            )
        )

    def _finish(self, rec: _Order, reason: str) -> None:
        rec.state = _State.DONE
        del self._orders[rec.order.order_id]
        unfilled = rec.order.quantity - rec.filled
        if unfilled > 0:
            self._require_bus().publish(
                OrderCancelledEvent(
                    symbol=rec.symbol,
                    timestamp=self._clock(),
                    order_id=rec.order.order_id,
                    unfilled_quantity=unfilled,
                    reason=reason,
                )
            )

    def _require_bus(self) -> EventBus:
        if self._bus is None:
            raise RuntimeError("BrokerExecution.register() must be called before use")
        return self._bus
