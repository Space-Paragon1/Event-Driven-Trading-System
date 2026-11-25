"""Shared market state: the latest close and ATR per symbol."""

from __future__ import annotations

from collections.abc import Iterable

from trading.bus.event_bus import EventBus
from trading.events.types import MarketDataEvent
from trading.signal.indicators import ATR


class MarketState:
    """Tracks the latest close and Average True Range of every symbol.

    Several components need the same view of the market (order sizing, risk
    limits, ATR-based stops). Sharing one instance keeps them consistent and
    lets the engine warm it up together with the strategy.

    Args:
        atr_periods: ATR look-backs to maintain. :meth:`atr` only answers for these.
    """

    def __init__(self, atr_periods: Iterable[int] = ()) -> None:
        self.atr_periods = tuple(sorted(set(atr_periods)))
        for period in self.atr_periods:
            if period < 1:
                raise ValueError(f"ATR period must be at least 1, got {period}")
        self._close: dict[str, float] = {}
        self._atr: dict[tuple[str, int], ATR] = {}

    def register(self, bus: EventBus) -> None:
        bus.subscribe(MarketDataEvent, self.update)

    def update(self, bar: MarketDataEvent) -> None:
        self._close[bar.symbol] = bar.close
        for period in self.atr_periods:
            key = (bar.symbol, period)
            atr = self._atr.get(key)
            if atr is None:
                atr = self._atr[key] = ATR(period)
            atr.update(bar.high, bar.low, bar.close)

    def last_close(self, symbol: str) -> float | None:
        return self._close.get(symbol)

    def atr(self, symbol: str, period: int) -> float | None:
        """Latest ATR, or ``None`` during warm-up."""
        if period not in self.atr_periods:
            raise KeyError(f"ATR({period}) is not tracked (tracked: {self.atr_periods})")
        atr = self._atr.get((symbol, period))
        return None if atr is None else atr.value

    @property
    def symbols(self) -> list[str]:
        return list(self._close)
