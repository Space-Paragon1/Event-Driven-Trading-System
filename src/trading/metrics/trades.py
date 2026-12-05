"""Round-trip trade reconstruction from a stream of fills."""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from datetime import datetime

from trading.events.types import CashFlowEvent, FillEvent
from trading.portfolio.position import Position


@dataclass(frozen=True, slots=True)
class Trade:
    """A completed round trip: flat → open → flat (or through a flip).

    ``pnl`` is net of every commission and borrow fee paid while the trade
    was open. A fill that flips the position has its commission split pro
    rata between the trade it closes and the trade it opens.
    """

    symbol: str
    side: str  # "LONG" or "SHORT"
    entry_time: datetime
    exit_time: datetime
    pnl: float


@dataclass
class _OpenTrade:
    side: str
    entry_time: datetime
    pnl: float = 0.0
    closed: int | None = None  # its index in ``trades``, once it has closed


class TradeTracker:
    """Feeds fills through position accounting and records closed round trips.

    Borrow fees are paid when a bar closes, for the short held at the close
    before (see :class:`~trading.portfolio.tracker.PortfolioTracker`); by then
    a fill may have covered it. :meth:`on_close` notes which trade holds each
    position at a close, so the fee goes to that trade.
    """

    def __init__(self) -> None:
        self.trades: list[Trade] = []
        self._positions: dict[str, Position] = {}
        self._open: dict[str, _OpenTrade] = {}
        self._at_close: dict[str, _OpenTrade] = {}  # the open trades at the last close

    def on_fill(self, fill: FillEvent) -> None:
        pos = self._positions.setdefault(fill.symbol, Position())
        before = pos.quantity
        signed = fill.signed_quantity
        realized = pos.apply(signed, fill.fill_price)
        after = pos.quantity

        reducing = before != 0 and (before > 0) != (signed > 0)
        closed_qty = min(abs(signed), abs(before)) if reducing else 0
        closing_comm = fill.commission * closed_qty / abs(signed)
        opening_comm = fill.commission - closing_comm

        trade = self._open.get(fill.symbol)
        if trade is not None:
            trade.pnl += realized - closing_comm
            if after == 0 or (after > 0) != (before > 0):
                trade.closed = len(self.trades)
                self.trades.append(
                    Trade(fill.symbol, trade.side, trade.entry_time, fill.timestamp, trade.pnl)
                )
                del self._open[fill.symbol]
                trade = None

        if after != 0:
            if trade is None:
                trade = _OpenTrade(side="LONG" if after > 0 else "SHORT", entry_time=fill.timestamp)
                self._open[fill.symbol] = trade
            trade.pnl -= opening_comm

    def on_close(self) -> None:
        """A bar has closed: note the trades that hold positions until the next one."""
        self._at_close = dict(self._open)

    def on_cash_flow(self, flow: CashFlowEvent) -> None:
        """A borrow fee is a cost of the short trade that held the position."""
        trade = self._at_close.get(flow.symbol) if flow.symbol is not None else None
        if trade is None:
            return
        trade.pnl += flow.amount
        if trade.closed is not None:  # covered since: amend the round trip
            done = self.trades[trade.closed]
            self.trades[trade.closed] = dataclasses.replace(done, pnl=done.pnl + flow.amount)

    @property
    def open_trades(self) -> int:
        return len(self._open)
