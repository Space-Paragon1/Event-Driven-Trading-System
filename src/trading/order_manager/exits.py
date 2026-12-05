"""Protective exits — stop-loss and take-profit orders that follow every position."""

from __future__ import annotations

import logging

from trading.bus.event_bus import EventBus
from trading.events.types import (
    CancelOrderEvent,
    Direction,
    FillEvent,
    OrderCancelledEvent,
    OrderEvent,
    OrderType,
    RiskVetoEvent,
    TimeInForce,
)
from trading.market_data.state import MarketState
from trading.portfolio.position import Position

log = logging.getLogger(__name__)


class ExitManager:
    """Keeps a stop-loss and/or take-profit order working for every open position.

    After each fill the manager cancels the symbol's existing protective
    orders and, if a position remains, places new ones sized to the whole
    position and priced from its average cost:

    - **Stop-loss**: a ``STOP`` order ``stop_loss_pct`` % beyond the entry, or
      ``stop_loss_atr`` ATRs beyond it (using the ATR at the time of the fill).
    - **Take-profit**: a ``LIMIT`` order ``take_profit_pct`` % in the
      position's favour.

    Both are ``GTC`` and *reduce-only*. When one fills, the position shrinks
    and execution cancels the other (one-cancels-other). A strategy exit
    closes the position the same way.

    Protective orders are placed after the fill that opens a position, so
    they can first trigger on the following bar.

    Args:
        stop_loss_pct:   Stop distance in percent of the entry price.
        take_profit_pct: Take-profit distance in percent of the entry price.
        stop_loss_atr:   Stop distance in ATRs (alternative to ``stop_loss_pct``).
        atr_period:      ATR look-back for ``stop_loss_atr``.
        market:          Shared :class:`MarketState`. If omitted the manager owns one.
    """

    def __init__(
        self,
        stop_loss_pct: float | None = None,
        take_profit_pct: float | None = None,
        stop_loss_atr: float | None = None,
        atr_period: int = 14,
        market: MarketState | None = None,
    ) -> None:
        if stop_loss_pct is not None and not 0 < stop_loss_pct < 100:
            raise ValueError(f"stop_loss_pct must be in (0, 100), got {stop_loss_pct}")
        if take_profit_pct is not None and not 0 < take_profit_pct < 100:
            raise ValueError(f"take_profit_pct must be in (0, 100), got {take_profit_pct}")
        if stop_loss_atr is not None and stop_loss_atr <= 0:
            raise ValueError(f"stop_loss_atr must be positive, got {stop_loss_atr}")
        if stop_loss_pct is not None and stop_loss_atr is not None:
            raise ValueError("set stop_loss_pct or stop_loss_atr, not both")
        self.stop_loss_pct = stop_loss_pct
        self.take_profit_pct = take_profit_pct
        self.stop_loss_atr = stop_loss_atr
        self.atr_period = atr_period
        self._owns_market = market is None
        self.market = market if market is not None else MarketState([atr_period])
        self._bus: EventBus | None = None
        self._positions: dict[str, Position] = {}
        self._protective: dict[str, list[str]] = {}
        self._kept_stops: dict[str, float] = {}
        self._next_id = 1

    @property
    def enabled(self) -> bool:
        levels = (self.stop_loss_pct, self.take_profit_pct, self.stop_loss_atr)
        return any(v is not None for v in levels)

    def register(self, bus: EventBus) -> None:
        self._bus = bus
        if self._owns_market:
            self.market.register(bus)
        bus.subscribe(FillEvent, self._on_fill)
        bus.subscribe(OrderCancelledEvent, self._on_order_gone)
        bus.subscribe(RiskVetoEvent, self._on_order_gone)

    def protective_orders(self, symbol: str) -> list[str]:
        return list(self._protective.get(symbol, ()))

    def keep_stop(self, symbol: str, stop_price: float) -> None:
        """Place the next stop-loss for *symbol* at *stop_price* instead of computing it.

        A resumed session uses it for ATR stops, whose level depends on the
        ATR when the position was opened and cannot be recomputed later.
        """
        self._kept_stops[symbol] = stop_price

    # ------------------------------------------------------------------

    def _on_order_gone(self, event: OrderCancelledEvent | RiskVetoEvent) -> None:
        ids = self._protective.get(event.symbol)
        if ids and event.order_id in ids:
            ids.remove(event.order_id)

    def _on_fill(self, fill: FillEvent) -> None:
        bus = self._require_bus()
        pos = self._positions.setdefault(fill.symbol, Position())
        pos.apply(fill.signed_quantity, fill.fill_price)

        for order_id in self._protective.pop(fill.symbol, []):
            bus.publish(
                CancelOrderEvent(
                    symbol=fill.symbol,
                    timestamp=fill.timestamp,
                    order_id=order_id,
                    reason="position changed",
                )
            )
        if pos.quantity == 0:
            return

        side = 1 if pos.quantity > 0 else -1
        exit_dir = Direction.SELL if side > 0 else Direction.BUY
        qty = abs(pos.quantity)
        ref = self.market.last_close(fill.symbol) or fill.fill_price
        entry = pos.avg_cost
        placed: list[str] = []

        kept = self._kept_stops.pop(fill.symbol, None)
        stop = kept if kept is not None else self._stop_price(fill.symbol, entry, side)
        if stop is not None:
            placed.append(self._place(fill, exit_dir, qty, ref, OrderType.STOP, stop, "stop_loss"))
        if self.take_profit_pct is not None:
            target = round(entry * (1 + side * self.take_profit_pct / 100.0), 4)
            placed.append(
                self._place(fill, exit_dir, qty, ref, OrderType.LIMIT, target, "take_profit")
            )
        if placed:
            self._protective[fill.symbol] = placed

    def _stop_price(self, symbol: str, entry: float, side: int) -> float | None:
        if self.stop_loss_pct is not None:
            return round(entry * (1 - side * self.stop_loss_pct / 100.0), 4)
        if self.stop_loss_atr is not None:
            atr = self.market.atr(symbol, self.atr_period)
            if atr is None:
                log.debug("%s: ATR not warmed up yet; no stop-loss placed", symbol)
                return None
            stop = entry - side * self.stop_loss_atr * atr
            return round(stop, 4) if stop > 0 else None
        return None

    def _place(
        self,
        fill: FillEvent,
        direction: Direction,
        qty: int,
        ref: float,
        order_type: OrderType,
        price: float,
        tag: str,
    ) -> str:
        order_id = f"X{self._next_id:06d}"
        self._next_id += 1
        self._require_bus().publish(
            OrderEvent(
                symbol=fill.symbol,
                timestamp=fill.timestamp,
                order_id=order_id,
                order_type=order_type,
                direction=direction,
                quantity=qty,
                price=ref,
                limit_price=price if order_type is OrderType.LIMIT else None,
                stop_price=price if order_type is OrderType.STOP else None,
                time_in_force=TimeInForce.GTC,
                reduce_only=True,
                tag=tag,
            )
        )
        return order_id

    def _require_bus(self) -> EventBus:
        if self._bus is None:
            raise RuntimeError("ExitManager.register() must be called before use")
        return self._bus
