"""Base classes for strategies.

Two styles are supported:

- :class:`Strategy` sees one bar at a time and decides for that symbol. Run
  on several symbols, each symbol is traded independently.
- :class:`PortfolioStrategy` sees every bar of a time slice at once and
  decides for all symbols together (rotation, pairs, ranking).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping
from datetime import datetime

from trading.bus.event_bus import EventBus
from trading.events.types import Direction, EndOfBarEvent, MarketDataEvent, SignalEvent

Signal = tuple[Direction, float]
"""A strategy decision: direction plus a strength in ``[0, 1]``."""

HOLD: Signal = (Direction.HOLD, 0.0)


class Strategy(ABC):
    """Turns bars into signals. Subclasses implement only :meth:`on_bar`.

    The base class subscribes to :class:`MarketDataEvent` and publishes exactly
    one :class:`SignalEvent` per bar, with strength clamped to ``[0, 1]``.
    Strategies see each bar *after* it closes; any order they trigger executes
    on a later bar.

    A minimal strategy::

        class AlwaysLong(Strategy):
            name = "always_long"

            def on_bar(self, bar: MarketDataEvent) -> Signal:
                return Direction.BUY, 1.0

    Keep per-symbol state in dicts keyed by ``bar.symbol`` so the same
    instance can trade several symbols.
    """

    name: str = "strategy"

    def __init__(self) -> None:
        self._bus: EventBus | None = None

    def register(self, bus: EventBus) -> None:
        self._bus = bus
        bus.subscribe(MarketDataEvent, self._on_market_data)

    @abstractmethod
    def on_bar(self, bar: MarketDataEvent) -> Signal:
        """Return the signal for *bar*, using only this and earlier bars."""

    def _on_market_data(self, bar: MarketDataEvent) -> None:
        if self._bus is None:
            raise RuntimeError(f"{type(self).__name__}.register() must be called before use")
        _publish(self._bus, bar.symbol, bar.timestamp, self.on_bar(bar))


class PortfolioStrategy(ABC):
    """Cross-sectional strategy: decides for every symbol once per time slice.

    The base class collects the bars of each slice and, on the engine's
    :class:`EndOfBarEvent`, calls :meth:`on_slice` with all of them. It then
    publishes one :class:`SignalEvent` for every symbol in the slice, using
    ``HOLD`` for symbols the strategy did not mention.

    A minimal strategy::

        class LongTheLeader(PortfolioStrategy):
            name = "leader"

            def on_slice(self, timestamp, bars):
                best = max(bars, key=lambda s: bars[s].close)
                return {s: (Direction.BUY if s == best else Direction.EXIT, 1.0)
                        for s in bars}
    """

    name: str = "portfolio_strategy"

    def __init__(self) -> None:
        self._bus: EventBus | None = None
        self._slice: dict[str, MarketDataEvent] = {}

    def register(self, bus: EventBus) -> None:
        self._bus = bus
        bus.subscribe(MarketDataEvent, self._on_market_data)
        bus.subscribe(EndOfBarEvent, self._on_end_of_bar)

    @abstractmethod
    def on_slice(
        self, timestamp: datetime, bars: Mapping[str, MarketDataEvent]
    ) -> Mapping[str, Signal]:
        """Return signals for any of the symbols in *bars* (the bars of this slice)."""

    def _on_market_data(self, bar: MarketDataEvent) -> None:
        self._slice[bar.symbol] = bar

    def _on_end_of_bar(self, event: EndOfBarEvent) -> None:
        if self._bus is None:
            raise RuntimeError(f"{type(self).__name__}.register() must be called before use")
        bars, self._slice = self._slice, {}
        if not bars:
            return
        decisions = self.on_slice(event.timestamp, bars)
        unknown = set(decisions) - set(bars)
        if unknown:
            raise ValueError(
                f"{type(self).__name__} returned signals for symbols without a bar in this "
                f"slice: {', '.join(sorted(unknown))}"
            )
        for symbol in sorted(bars):
            _publish(self._bus, symbol, event.timestamp, decisions.get(symbol, HOLD))


AnyStrategy = Strategy | PortfolioStrategy


def _publish(bus: EventBus, symbol: str, timestamp: datetime, signal: Signal) -> None:
    direction, strength = signal
    bus.publish(
        SignalEvent(
            symbol=symbol,
            timestamp=timestamp,
            direction=direction,
            strength=round(min(max(strength, 0.0), 1.0), 6),
        )
    )
