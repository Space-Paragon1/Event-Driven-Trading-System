"""Portfolio tracker — cash, positions and P&L, marked to market every bar."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime

from trading.bus.event_bus import EventBus
from trading.events.types import (
    CashFlowEvent,
    EndOfBarEvent,
    FillEvent,
    MarketDataEvent,
    PortfolioUpdateEvent,
    PositionSnapshot,
)
from trading.portfolio.position import Position

DAY_COUNT = 360  # days in a rate's year: Alpaca charges margin interest and borrow fees /360


@dataclass(frozen=True)
class Financing:
    """Annual rates, in percent, accrued on the calendar time between bars.

    Args:
        interest_rate_pct: Paid on cash.
        margin_rate_pct:   Charged on borrowed cash (a negative balance).
        borrow_rate_pct:   Charged on the market value of short positions.
    """

    interest_rate_pct: float = 0.0
    margin_rate_pct: float = 0.0
    borrow_rate_pct: float = 0.0

    def __post_init__(self) -> None:
        for name in ("interest_rate_pct", "margin_rate_pct", "borrow_rate_pct"):
            if getattr(self, name) < 0:
                raise ValueError(f"{name} must be >= 0, got {getattr(self, name)}")

    @property
    def enabled(self) -> bool:
        return any((self.interest_rate_pct, self.margin_rate_pct, self.borrow_rate_pct))


class PortfolioTracker:
    """Source of truth for cash, positions and equity across every symbol.

    Subscribes to:

    - :class:`MarketDataEvent`: records the latest close as the symbol's mark.
    - :class:`FillEvent`: updates cash and the position (long or short).
    - :class:`EndOfBarEvent`: pays financing for the time since the previous
      bar (a :class:`CashFlowEvent` for each payment), then publishes a
      :class:`PortfolioUpdateEvent` marked at the latest closes. Exactly one
      per time slice, after every fill that occurred during it.

    Financing accrues on the balances held at the previous bar's close: the
    cash, and the value of each short position at that close. A Friday
    close is held until Monday, so it accrues three days.

    Args:
        starting_cash: Initial cash balance.
        financing:     Interest and borrow rates (default: none).
    """

    def __init__(
        self, starting_cash: float = 100_000.0, *, financing: Financing | None = None
    ) -> None:
        self.cash = starting_cash
        self.financing = financing or Financing()
        self._bus: EventBus | None = None
        self._positions: dict[str, Position] = {}
        self._marks: dict[str, float] = {}
        self._held: tuple[datetime, float, dict[str, float]] | None = None  # at the last close

    def register(self, bus: EventBus) -> None:
        self._bus = bus
        bus.subscribe(MarketDataEvent, self._on_market_data)
        bus.subscribe(FillEvent, self._on_fill)
        bus.subscribe(EndOfBarEvent, self._on_end_of_bar)

    # ------------------------------------------------------------------

    def position(self, symbol: str) -> Position:
        return self._positions.setdefault(symbol, Position())

    def mark(self, symbol: str) -> float:
        """Latest close for *symbol* (the average cost if it has never traded)."""
        return self._marks.get(symbol, self.position(symbol).avg_cost)

    @property
    def equity(self) -> float:
        """Cash plus the market value of every open position."""
        return self.cash + math.fsum(
            pos.quantity * self.mark(sym) for sym, pos in self._positions.items()
        )

    def snapshot(self, event: EndOfBarEvent) -> PortfolioUpdateEvent:
        symbols = sorted(self._marks.keys() | self._positions.keys())
        positions = []
        for sym in symbols:
            pos = self.position(sym)
            mark = self.mark(sym)
            positions.append(
                PositionSnapshot(
                    symbol=sym,
                    quantity=pos.quantity,
                    avg_cost=round(pos.avg_cost, 6),
                    mark=mark,
                    realized_pnl=round(pos.realized_pnl, 6),
                    unrealized_pnl=round(pos.unrealized_pnl(mark), 6),
                )
            )
        return PortfolioUpdateEvent(
            timestamp=event.timestamp,
            cash=round(self.cash, 6),
            equity=round(self.equity, 6),
            realized_pnl=round(math.fsum(p.realized_pnl for p in positions), 6),
            unrealized_pnl=round(math.fsum(p.unrealized_pnl for p in positions), 6),
            positions=tuple(positions),
        )

    # ------------------------------------------------------------------

    def _on_market_data(self, event: MarketDataEvent) -> None:
        self._marks[event.symbol] = event.close

    def _on_fill(self, event: FillEvent) -> None:
        self.position(event.symbol).apply(event.signed_quantity, event.fill_price)
        self.cash -= event.signed_quantity * event.fill_price + event.commission

    def _on_end_of_bar(self, event: EndOfBarEvent) -> None:
        if self._bus is None:
            raise RuntimeError("PortfolioTracker.register() must be called before use")
        if self.financing.enabled:
            self._finance(event.timestamp)
        self._bus.publish(self.snapshot(event))

    def _finance(self, now: datetime) -> None:
        """Pay financing on what was held since the last close, then note what is held now."""
        if self._held is not None:
            since, cash, shorts = self._held
            years = (now - since).total_seconds() / (DAY_COUNT * 86_400)
            f = self.financing
            rate = f.interest_rate_pct if cash > 0 else f.margin_rate_pct
            self._pay(now, "interest", cash * rate / 100 * years)
            for symbol, value in sorted(shorts.items()):
                self._pay(now, "borrow_fee", -value * f.borrow_rate_pct / 100 * years, symbol)
        short = {s: p.quantity for s, p in self._positions.items() if p.quantity < 0}
        self._held = (now, self.cash, {s: -q * self.mark(s) for s, q in short.items()})

    def _pay(self, now: datetime, kind: str, amount: float, symbol: str | None = None) -> None:
        if amount:
            self.cash += amount
            assert self._bus is not None
            self._bus.publish(CashFlowEvent(timestamp=now, kind=kind, amount=amount, symbol=symbol))
