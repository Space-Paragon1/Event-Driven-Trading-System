"""Risk manager — pre-trade checks between order generation and execution."""

from __future__ import annotations

import math
from datetime import date

from trading.bus.event_bus import EventBus
from trading.events.types import (
    ApprovedOrderEvent,
    CancelOrderEvent,
    FillEvent,
    OrderCancelledEvent,
    OrderEvent,
    PortfolioUpdateEvent,
    RiskVetoEvent,
)
from trading.market_data.calendar import trading_day
from trading.market_data.state import MarketState
from trading.portfolio.position import PositionBook


class RiskManager:
    """Approves or vetoes every :class:`OrderEvent`.

    Only :class:`ApprovedOrderEvent` reaches execution, so this is the single
    choke point for pre-trade risk. Reduce-only orders (protective stops and
    take-profits) are always approved: they can only shrink exposure.

    The checks below apply only to orders that *increase* absolute exposure
    in their symbol, so a strategy can always reduce or close a position.
    Each limit can be disabled with ``None``. In order:

    1. **Position limit.** ``|projected position| <= max_position`` shares,
       where the projection includes approved orders that have not filled.
    2. **Position value.** ``|position| × price <= max_position_pct`` % of equity.
    3. **Gross leverage.** Gross exposure across every symbol, after the
       order, must stay within ``max_gross_leverage × equity``.
    4. **Drawdown circuit breaker.** Once equity has fallen more than
       ``max_drawdown_pct`` below its running peak, new exposure is refused.
       It re-arms only if equity climbs back within the limit, which an open
       position can do but a flat book cannot. In practice it acts as a kill
       switch for the rest of the run.
    5. **Daily loss.** Once equity has fallen more than ``max_daily_loss_pct``
       below its value at the end of the previous trading day (New York
       date, see :func:`trading_day`), new exposure is refused until the
       first snapshot of the next trading day. On the first day the
       reference is ``starting_equity``.

    Equity always comes from the latest portfolio snapshot, so no check ever
    uses the price of the bar the order will trade on.

    Args:
        max_position:       Maximum absolute shares per symbol.
        max_drawdown_pct:   Maximum drawdown from peak equity, in percent.
        starting_equity:    Initial (and peak) equity.
        max_position_pct:   Maximum position value per symbol, % of equity.
        max_gross_leverage: Maximum gross exposure as a multiple of equity.
        max_daily_loss_pct: Maximum loss within a trading day, in percent.
        market:             Shared :class:`MarketState` for marks. If omitted the
                            manager owns one.
    """

    def __init__(
        self,
        max_position: int | None = 500,
        max_drawdown_pct: float | None = 10.0,
        starting_equity: float = 100_000.0,
        *,
        max_position_pct: float | None = None,
        max_gross_leverage: float | None = None,
        max_daily_loss_pct: float | None = None,
        market: MarketState | None = None,
    ) -> None:
        if max_position is not None and max_position <= 0:
            raise ValueError(f"max_position must be positive, got {max_position}")
        if max_drawdown_pct is not None and not 0.0 < max_drawdown_pct <= 100.0:
            raise ValueError(f"max_drawdown_pct must be in (0, 100], got {max_drawdown_pct}")
        if max_position_pct is not None and max_position_pct <= 0:
            raise ValueError(f"max_position_pct must be positive, got {max_position_pct}")
        if max_gross_leverage is not None and max_gross_leverage <= 0:
            raise ValueError(f"max_gross_leverage must be positive, got {max_gross_leverage}")
        if max_daily_loss_pct is not None and not 0.0 < max_daily_loss_pct <= 100.0:
            raise ValueError(f"max_daily_loss_pct must be in (0, 100], got {max_daily_loss_pct}")
        self.max_position = max_position
        self.max_drawdown_pct = max_drawdown_pct
        self.max_position_pct = max_position_pct
        self.max_gross_leverage = max_gross_leverage
        self.max_daily_loss_pct = max_daily_loss_pct
        self._owns_market = market is None
        self.market = market if market is not None else MarketState()
        self._bus: EventBus | None = None
        self._book = PositionBook()
        self._peak_equity = starting_equity
        self._equity = starting_equity
        self._day: date | None = None  # trading day of the latest snapshot
        self._day_start_equity = starting_equity

    def register(self, bus: EventBus) -> None:
        self._bus = bus
        if self._owns_market:
            self.market.register(bus)
        bus.subscribe(OrderEvent, self._on_order)
        bus.subscribe(FillEvent, self._book.on_fill)
        bus.subscribe(CancelOrderEvent, self._on_order_gone)
        bus.subscribe(OrderCancelledEvent, self._on_order_gone)
        bus.subscribe(PortfolioUpdateEvent, self._on_portfolio_update)

    @property
    def drawdown_pct(self) -> float:
        """Current drawdown from peak equity, in percent."""
        if self._peak_equity <= 0:
            return 0.0
        return max(0.0, (self._peak_equity - self._equity) / self._peak_equity * 100.0)

    @property
    def daily_loss_pct(self) -> float:
        """Loss since the end of the previous trading day, in percent."""
        start = self._day_start_equity
        return max(0.0, (start - self._equity) / start * 100.0) if start > 0 else 0.0

    def gross_exposure(self, overrides: dict[str, int] | None = None) -> float:
        """Projected gross exposure, optionally with some positions replaced."""
        overrides = overrides or {}
        symbols = set(self.market.symbols) | set(overrides)
        return math.fsum(
            abs(overrides.get(sym, self._book.projected(sym))) * self._mark(sym) for sym in symbols
        )

    # ------------------------------------------------------------------

    def _mark(self, symbol: str, fallback: float = 0.0) -> float:
        return self.market.last_close(symbol) or fallback

    def _on_portfolio_update(self, event: PortfolioUpdateEvent) -> None:
        day = trading_day(event.timestamp)
        if day != self._day:
            if self._day is not None:
                self._day_start_equity = self._equity  # the previous day's close
            self._day = day
        self._equity = event.equity
        self._peak_equity = max(self._peak_equity, event.equity)

    def _on_order_gone(self, event: CancelOrderEvent | OrderCancelledEvent) -> None:
        self._book.cancel(event.order_id)

    def check(self, order: OrderEvent) -> str | None:
        """Return why *order* breaches a limit, or ``None`` if it may proceed."""
        if order.reduce_only:
            return None
        current = self._book.projected(order.symbol)
        new = current + order.signed_quantity
        if abs(new) <= abs(current):
            return None

        price = self._mark(order.symbol, order.price)
        equity = self._equity
        if self.max_position is not None and abs(new) > self.max_position:
            return f"position limit: |{new}| > {self.max_position}"
        if self.max_position_pct is not None:
            pct = abs(new) * price / equity * 100.0 if equity > 0 else math.inf
            if pct > self.max_position_pct:
                return f"position value: {pct:.1f}% of equity > {self.max_position_pct:g}%"
        if self.max_gross_leverage is not None:
            gross = self.gross_exposure({order.symbol: new})
            leverage = gross / equity if equity > 0 else math.inf
            if leverage > self.max_gross_leverage:
                return f"gross leverage: {leverage:.2f}x > {self.max_gross_leverage:g}x"
        if self.max_drawdown_pct is not None and self.drawdown_pct > self.max_drawdown_pct:
            return f"drawdown breaker: {self.drawdown_pct:.2f}% > {self.max_drawdown_pct:g}%"
        if self.max_daily_loss_pct is not None and self.daily_loss_pct > self.max_daily_loss_pct:
            return f"daily loss: {self.daily_loss_pct:.2f}% > {self.max_daily_loss_pct:g}%"
        return None

    def _on_order(self, event: OrderEvent) -> None:
        if self._bus is None:
            raise RuntimeError("RiskManager.register() must be called before use")

        reason = self.check(event)
        if reason is not None:
            self._bus.publish(
                RiskVetoEvent(
                    symbol=event.symbol,
                    timestamp=event.timestamp,
                    order_id=event.order_id,
                    reason=reason,
                )
            )
            return

        if not event.reduce_only:
            self._book.add_working(event.order_id, event.symbol, event.signed_quantity)
        self._bus.publish(ApprovedOrderEvent.from_order(event))
