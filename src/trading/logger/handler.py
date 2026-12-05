"""Event logger — structured log lines for every event type.

Trading activity (BUY/SELL signals, orders, approvals, vetoes, fills) logs at
INFO. Per-bar noise (market data, HOLD signals, portfolio snapshots) logs at
DEBUG, so a multi-year run stays readable by default and fully traceable with
``-v``.

Each line also carries the event as structured fields: ``event`` (such as
``fill`` or ``risk_veto``) and the event's own fields, which
:class:`~trading.logger.structured.JsonFormatter` writes out.
"""

from __future__ import annotations

import dataclasses
import logging
import re
from typing import Any

from trading.bus.event_bus import EventBus
from trading.events.types import (
    ApprovedOrderEvent,
    CashFlowEvent,
    Direction,
    Event,
    FillEvent,
    MarketDataEvent,
    OrderCancelledEvent,
    OrderEvent,
    OrderType,
    PortfolioUpdateEvent,
    RiskVetoEvent,
    SignalEvent,
)

logger = logging.getLogger("trading.events")


def _ts(event: Event) -> str:
    return event.timestamp.isoformat(sep=" ", timespec="minutes")


class EventLogger:
    """Subscribes to every event type and logs it via the ``trading.events`` logger."""

    def register(self, bus: EventBus) -> None:
        bus.subscribe(MarketDataEvent, self._on_market_data)
        bus.subscribe(SignalEvent, self._on_signal)
        bus.subscribe(OrderEvent, self._on_order)
        bus.subscribe(ApprovedOrderEvent, self._on_approved_order)
        bus.subscribe(RiskVetoEvent, self._on_risk_veto)
        bus.subscribe(OrderCancelledEvent, self._on_cancelled)
        bus.subscribe(FillEvent, self._on_fill)
        bus.subscribe(CashFlowEvent, self._on_cash_flow)
        bus.subscribe(PortfolioUpdateEvent, self._on_portfolio_update)

    # ------------------------------------------------------------------

    def _on_market_data(self, e: MarketDataEvent) -> None:
        _log(
            logging.DEBUG, e, "[MarketData] %s %s  O=%.2f H=%.2f L=%.2f C=%.2f V=%d",
            e.symbol, _ts(e), e.open, e.high, e.low, e.close, e.volume,
        )  # fmt: skip

    def _on_signal(self, e: SignalEvent) -> None:
        level = logging.DEBUG if e.direction is Direction.HOLD else logging.INFO
        _log(
            level, e, "[Signal]     %s %s  %s strength=%.4f",
            e.symbol, _ts(e), e.direction.name, e.strength,
        )  # fmt: skip

    def _on_order(self, e: OrderEvent) -> None:
        _log(
            logging.INFO, e, "[Order]      %s %s  %s %s %d %s  (%s)",
            e.symbol, _ts(e), e.order_id, e.direction.name, e.quantity, _describe(e), e.tag,
        )  # fmt: skip

    def _on_approved_order(self, e: ApprovedOrderEvent) -> None:
        _log(logging.INFO, e, "[Approved]   %s %s  %s", e.symbol, _ts(e), e.order_id)

    def _on_risk_veto(self, e: RiskVetoEvent) -> None:
        _log(
            logging.WARNING, e, "[RiskVeto]   %s %s  %s  %s",
            e.symbol, _ts(e), e.order_id, e.reason,
        )  # fmt: skip

    def _on_cancelled(self, e: OrderCancelledEvent) -> None:
        _log(
            logging.INFO, e, "[Cancelled]  %s %s  %s unfilled=%d  %s",
            e.symbol, _ts(e), e.order_id, e.unfilled_quantity, e.reason,
        )  # fmt: skip

    def _on_fill(self, e: FillEvent) -> None:
        _log(
            logging.INFO, e, "[Fill]       %s %s  %s %s %d @ %.4f  comm=%.2f",
            e.symbol, _ts(e), e.order_id, e.direction.name, e.quantity, e.fill_price, e.commission,
        )  # fmt: skip

    def _on_cash_flow(self, e: CashFlowEvent) -> None:
        _log(
            logging.DEBUG, e, "[CashFlow]   %s %s  %s %.2f",
            e.symbol or "-", _ts(e), e.kind, e.amount,
        )  # fmt: skip

    def _on_portfolio_update(self, e: PortfolioUpdateEvent) -> None:
        held = " ".join(f"{p.symbol}={p.quantity}" for p in e.positions if p.quantity) or "flat"
        _log(
            logging.DEBUG, e, "[Portfolio]  %s  %s  rpnl=%.2f upnl=%.2f cash=%.2f equity=%.2f",
            _ts(e), held, e.realized_pnl, e.unrealized_pnl, e.cash, e.equity,
        )  # fmt: skip


def _log(level: int, event: Event, msg: str, *args: Any) -> None:
    if logger.isEnabledFor(level):  # building the fields costs more than the line
        logger.log(level, msg, *args, extra=event_fields(event))


def event_fields(event: Event) -> dict[str, Any]:
    """*event* as structured log fields: ``event`` (its kind) and its own fields."""
    fields: dict[str, Any] = {"event": _kind(type(event))}
    fields.update((f.name, getattr(event, f.name)) for f in dataclasses.fields(event))
    return fields


def _kind(cls: type[Event]) -> str:
    """``FillEvent`` -> ``fill``, ``RiskVetoEvent`` -> ``risk_veto``."""
    return re.sub(r"(?<!^)(?=[A-Z])", "_", cls.__name__.removesuffix("Event")).lower()


def _describe(order: OrderEvent) -> str:
    if order.order_type is OrderType.LIMIT:
        return f"LIMIT {order.limit_price:.2f} {order.time_in_force.name}"
    if order.order_type is OrderType.STOP:
        return f"STOP {order.stop_price:.2f} {order.time_in_force.name}"
    return f"MARKET @ ref {order.price:.2f}"
