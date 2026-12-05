"""Execution through a broker: the live counterpart of the execution simulator."""

from __future__ import annotations

import enum
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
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
from trading.market_data.calendar import trading_day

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
    ) -> tuple[BrokerOrder, BrokerOrder]: ...

    def get_order(self, order_id: str) -> BrokerOrder: ...

    def cancel_order(self, order_id: str) -> bool: ...


class _State(enum.Enum):
    LOCAL = "local"  # protective order watched here on completed bars
    RESTING = "resting"  # protective order working at the broker
    HELD = "held"  # waiting for the symbol's other orders to leave the broker
    SUBMITTED = "submitted"
    CANCELLING = "cancelling"
    DONE = "done"  # finished and forgotten; never changes again


_IN_FLIGHT = (_State.SUBMITTED, _State.CANCELLING)
_AT_BROKER = (_State.SUBMITTED, _State.CANCELLING, _State.RESTING)
_ACTIVE = (_State.HELD, _State.SUBMITTED, _State.CANCELLING)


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
    unrest: bool = False  # cancelling a resting order to watch it here again
    rest_failed: bool = False  # the broker would not rest it; watched here from now on

    @property
    def symbol(self) -> str:
        return self.order.symbol

    @property
    def remaining(self) -> int:
        return self.order.quantity - self.filled


class BrokerExecution:
    """Sends approved orders to a broker and turns its updates into events.

    It subscribes to the same events as :class:`ExecutionSimulator` and
    publishes the same :class:`FillEvent` and :class:`OrderCancelledEvent`,
    so the rest of the pipeline is unchanged. Broker state is pulled with
    :meth:`poll` and protective orders are pushed with :meth:`sync`; the
    paper trader calls both on every loop.

    **One order in flight per symbol.** A new order for a symbol waits until
    the broker has finished with the previous one (filled, cancelled,
    expired or rejected), then is resized for any fills that arrived since
    the order manager sized it, so a cancel-and-replace never overshoots the
    target position. The resized order never exceeds what risk approved;
    the order manager orders any shortfall separately. This also respects
    broker rules that reject an order while an opposite-side order on the
    same symbol is open.

    **Protective orders rest at the broker.** A reduce-only stop-loss and
    take-profit for the same position are sent as one one-cancels-other
    (OCO) order, and a single one as a plain stop or limit order, sized to
    the position left to close. They act within a bar and while the trader
    is down, and when one fills the broker cancels the other.

    A broker holds the shares behind a resting exit, so while any other
    order for the symbol is working, its protective orders are taken off the
    broker and checked here against each completed bar instead; once
    crossed they exit at market. The same happens if the broker refuses to
    rest them. :meth:`sync` puts them back once the symbol is quiet.

    **Daily order limit.** Every order sent to the broker counts towards
    ``max_orders_per_day`` for the trading day (New York date); an OCO pair
    counts once. Once the limit is reached, new entry orders are cancelled
    instead of sent and :attr:`limit_reached` says why, so the trader can
    halt. Protective exits are still sent, so positions stay protected.

    Commission is taken as zero (Alpaca is commission-free).

    Args:
        broker:             Broker client.
        prefix:             Prefix for ``client_order_id`` values, unique per session.
        clock:              Current time (UTC), used for event timestamps.
        max_orders_per_day: Orders the broker may receive per trading day (``None``: no limit).
        sent_today:         Orders already sent today, before this session started.
    """

    def __init__(
        self,
        broker: Broker,
        *,
        prefix: str,
        clock: Callable[[], datetime] | None = None,
        max_orders_per_day: int | None = None,
        sent_today: int = 0,
    ) -> None:
        self.broker = broker
        self.prefix = prefix
        self._clock = clock or (lambda: datetime.now(UTC))
        self.max_orders_per_day = max_orders_per_day
        self.limit_reached: str | None = None  # why entries are refused, once they are
        self._day: date = trading_day(self._clock())
        self._sent_today = sent_today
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

    @property
    def sent_today(self) -> int:
        """Orders sent to the broker so far in the current trading day."""
        self._roll_day()
        return self._sent_today

    def resting_orders(self, symbol: str | None = None) -> list[str]:
        """IDs of protective orders resting at the broker (for *symbol*, or all)."""
        return [
            r.order.order_id
            for r in self._orders.values()
            if r.state is _State.RESTING and symbol in (None, r.symbol)
        ]

    # ------------------------------------------------------------------ public

    def poll(self) -> None:
        """Fetch the state of orders at the broker and publish fills and cancellations.

        A cancel request that failed earlier is sent again first, so a network
        error never leaves an order (and its symbol) stuck.
        """
        for rec in [r for r in self._orders.values() if r.state in _AT_BROKER]:
            if rec.state is _State.CANCELLING and not rec.cancel_sent:
                self._send_cancel(rec)
            self._refresh(rec)
        for symbol in {r.symbol for r in self._orders.values() if r.state is _State.HELD}:
            self._dispatch(symbol)

    def sync(self) -> None:
        """Rest protective orders at the broker for every symbol with nothing else working."""
        for symbol in sorted({r.symbol for r in self._orders.values() if r.state is _State.LOCAL}):
            self._sync(symbol)

    def cancel_all(self, reason: str) -> None:
        """Cancel every order, protective ones included."""
        for rec in list(self._orders.values()):
            self._cancel(rec, reason)
        for rec in [r for r in self._orders.values() if r.state in _IN_FLIGHT]:
            self._refresh(rec)

    def shutdown(self, reason: str) -> None:
        """Stop trading: cancel working orders but leave protective orders at the broker.

        Positions outlive the session, so their stop-losses and take-profits
        stay resting to protect them while the trader is down.
        """
        for rec in list(self._orders.values()):
            if not rec.order.reduce_only:
                self._cancel(rec, reason)
            elif rec.state is _State.HELD:
                rec.state = _State.LOCAL  # a crossed exit: rest it instead (it triggers at once)
        for rec in [r for r in self._orders.values() if r.state in _IN_FLIGHT]:
            self._refresh(rec)
        self.sync()
        resting = self.resting_orders()
        if resting:
            log.info(
                "Left %d protective order(s) resting at the broker: %s",
                len(resting),
                ", ".join(resting),
            )
        unprotected = sorted({r.symbol for r in self._orders.values() if r.state is _State.LOCAL})
        if unprotected:
            log.warning(
                "Protective orders for %s could not be placed at the broker; "
                "those positions are unprotected until the trader runs again",
                ", ".join(unprotected),
            )

    # ------------------------------------------------------------------ handlers

    def _on_order(self, event: OrderEvent) -> None:
        # The order manager sized this order against the fills it had seen so
        # far, which excludes fills received but still queued on the bus.
        self._bases[event.order_id] = self._delivered.get(event.symbol, 0)

    def _on_veto(self, event: RiskVetoEvent) -> None:
        self._bases.pop(event.order_id, None)

    def _on_fill(self, event: FillEvent) -> None:
        self._delivered[event.symbol] = self._delivered.get(event.symbol, 0) + event.signed_quantity
        if event.carried:  # held at the broker since an earlier session
            self._positions[event.symbol] = self.position(event.symbol) + event.signed_quantity

    def _on_approved(self, event: ApprovedOrderEvent) -> None:
        base = self._bases.pop(event.order_id, self._delivered.get(event.symbol, 0))
        protective = event.reduce_only and event.order_type is not OrderType.MARKET
        state = _State.LOCAL if protective else _State.HELD
        self._orders[event.order_id] = _Order(event, state, base)
        if not protective:
            self._dispatch(event.symbol)

    def _on_cancel(self, event: CancelOrderEvent) -> None:
        rec = self._orders.get(event.order_id)
        if rec is not None:
            self._cancel(rec, event.reason or "cancelled on request")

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
        """Submit the symbol's next held order once nothing else is at the broker."""
        while True:
            held = [
                r for r in self._orders.values() if r.symbol == symbol and r.state is _State.HELD
            ]
            if not held:
                return
            held.sort(key=lambda r: not r.order.reduce_only)  # exits first
            rec = held[0]
            busy = [
                r for r in self._orders.values() if r.symbol == symbol and r.state in _AT_BROKER
            ]
            if busy:
                for other in busy:
                    if other.state is _State.RESTING:
                        self._unrest(other)  # its shares are held: watch it here meanwhile
                    elif (
                        rec.order.reduce_only
                        and other.state is _State.SUBMITTED
                        and not other.order.reduce_only
                    ):
                        self._request_cancel(other, "cancelled to make way for a protective exit")
                    self._refresh(other)
                if any(r.state in _AT_BROKER for r in busy):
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
        if order.reduce_only:
            return min(rec.remaining, self._reducible(rec)), (
                "reduce-only: no position left to reduce"
            )
        # Fills since the order was sized move the target closer or further.
        wanted = sign * order.quantity - (self.position(order.symbol) - rec.base_position)
        if wanted * sign <= 0:
            return 0, "position already reached the order's target"
        return min(abs(wanted), order.quantity), ""

    def _reducible(self, rec: _Order) -> int:
        position = self.position(rec.symbol)
        return abs(position) if position * rec.order.direction.sign < 0 else 0

    def _roll_day(self) -> None:
        today = trading_day(self._clock())
        if today != self._day:
            self._day, self._sent_today = today, 0

    def _count_order(self) -> None:
        """Count an order about to be sent (whether or not the broker takes it)."""
        self._roll_day()
        self._sent_today += 1

    def _submit(self, rec: _Order, quantity: int) -> None:
        order = rec.order
        limit = self.max_orders_per_day
        if not order.reduce_only and limit is not None and self.sent_today >= limit:
            reason = f"daily order limit reached: {self._sent_today} orders sent today"
            log.error("%s: order %s not sent: %s", order.symbol, order.order_id, reason)
            self.limit_reached = self.limit_reached or reason
            self._finish(rec, reason)
            return
        exit_at_market = order.reduce_only  # crossed protective levels exit at market
        order_type = "market" if exit_at_market else order.order_type.value.lower()
        self._count_order()
        try:
            placed = self.broker.submit_order(
                symbol=order.symbol,
                side=_side(rec),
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
        self._apply(rec, placed)

    # ------------------------------------------------------------------ protective orders

    def _sync(self, symbol: str) -> None:
        recs = [r for r in self._orders.values() if r.symbol == symbol]
        if any(r.state in _ACTIVE for r in recs):
            return  # another order, or a cancel, is working: the shares are spoken for
        local = [r for r in recs if r.state is _State.LOCAL and not r.rest_failed]
        if not local:
            return
        resting = [r for r in recs if r.state is _State.RESTING]
        if resting:
            for rec in resting:  # rest them all together once these are off the broker
                self._unrest(rec)
            return
        stops = [r for r in local if r.order.order_type is OrderType.STOP]
        limits = [r for r in local if r.order.order_type is OrderType.LIMIT]
        if len(local) == 1 or (len(stops), len(limits)) == (1, 1):
            self._rest(stops[0] if stops else None, limits[0] if limits else None)
        else:  # pragma: no cover - the exit manager keeps at most one of each
            log.debug("%s: %d protective orders; watching them here", symbol, len(local))

    def _rest(self, stop: _Order | None, limit: _Order | None) -> None:
        group = [r for r in (stop, limit) if r is not None]
        first = group[0]
        quantity = min([r.remaining for r in group] + [self._reducible(first)])
        if quantity <= 0:
            for rec in group:
                self._finish(rec, "reduce-only: no position left to reduce")
            return
        symbol, side, ids = first.symbol, _side(first), "/".join(r.order.order_id for r in group)
        self._count_order()  # never refused: they protect a position
        try:
            if stop is not None and limit is not None:
                assert stop.order.stop_price is not None
                assert limit.order.limit_price is not None
                tp, sl = self.broker.submit_oco(
                    symbol=symbol,
                    side=side,
                    quantity=quantity,
                    take_profit=limit.order.limit_price,
                    stop_price=stop.order.stop_price,
                    client_order_id=f"{self.prefix}-{limit.order.order_id}",
                )
                placed = [(stop, sl), (limit, tp)]
            else:
                order = first.order
                placed = [
                    (
                        first,
                        self.broker.submit_order(
                            symbol=symbol,
                            side=side,
                            quantity=quantity,
                            order_type=order.order_type.value.lower(),
                            time_in_force="gtc",
                            client_order_id=f"{self.prefix}-{order.order_id}",
                            limit_price=order.limit_price,
                            stop_price=order.stop_price,
                        ),
                    )
                ]
        except BrokerError as exc:
            log.warning(
                "%s: the broker would not rest protective order(s) %s (%s); "
                "checking them on completed bars instead",
                symbol,
                ids,
                exc,
            )
            for rec in group:
                rec.rest_failed = True
            return
        log.info(
            "%s: protective order(s) %s resting at the broker as %s, %d share(s)",
            symbol,
            ids,
            "/".join(b.id for _, b in placed),
            quantity,
        )
        for rec, update in placed:  # both legs rest before either reports a fill
            rec.state, rec.broker_id, rec.cancel_sent = _State.RESTING, update.id, False
        for rec, update in placed:
            self._apply(rec, update)

    def _unrest(self, rec: _Order) -> None:
        self._request_cancel(rec, "")
        rec.unrest = True

    # ------------------------------------------------------------------ cancellation

    def _cancel(self, rec: _Order, reason: str) -> None:
        if rec.state in (_State.SUBMITTED, _State.RESTING):
            self._request_cancel(rec, reason)
        elif rec.state is _State.CANCELLING:
            if rec.unrest:  # finish it once the cancel is confirmed, instead of watching it
                rec.unrest, rec.cancel_reason = False, reason
        else:
            self._finish(rec, reason)

    def _request_cancel(self, rec: _Order, reason: str) -> None:
        rec.state = _State.CANCELLING
        rec.cancel_reason = reason
        rec.unrest = False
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

    # ------------------------------------------------------------------ broker updates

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
        if not update.terminal:
            return
        status = update.status
        dropped = status in ("expired", "rejected")
        protective = rec.state is _State.RESTING or rec.unrest
        if protective and status != "filled" and rec.remaining > 0 and (rec.unrest or dropped):
            if dropped:
                log.warning(
                    "%s: resting protective order %s was %s by the broker; "
                    "checking it on completed bars instead",
                    rec.symbol,
                    rec.order.order_id,
                    status,
                )
            self._back_to_local(rec, failed=status == "rejected")
            return
        if status == "filled":
            reason = "reduced: the position changed while the order waited"
        elif status == "canceled" and rec.cancel_reason:
            reason = rec.cancel_reason
        else:
            reason = f"{status} by broker"
        self._finish(rec, reason)

    def _back_to_local(self, rec: _Order, *, failed: bool) -> None:
        rec.state, rec.broker_id = _State.LOCAL, None
        rec.cancel_sent = rec.unrest = False
        rec.cancel_reason = ""
        rec.rest_failed = rec.rest_failed or failed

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
        unfilled = rec.remaining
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


def _side(rec: _Order) -> str:
    return "buy" if rec.order.direction.sign > 0 else "sell"
