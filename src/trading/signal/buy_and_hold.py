"""Buy-and-hold baseline."""

from __future__ import annotations

from trading.events.types import Direction, MarketDataEvent
from trading.signal.base import HOLD, Signal, Strategy


class BuyAndHoldStrategy(Strategy):
    """Buys every symbol on its first bar and never sells.

    The simplest benchmark that pays the same costs as a real strategy. Use
    it with ``percent`` sizing to get an equal-weight portfolio.
    """

    name = "buy_and_hold"

    def __init__(self) -> None:
        super().__init__()
        self._seen: set[str] = set()

    def on_bar(self, bar: MarketDataEvent) -> Signal:
        if bar.symbol in self._seen:
            return HOLD
        self._seen.add(bar.symbol)
        return Direction.BUY, 1.0
