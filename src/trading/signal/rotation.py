"""Cross-sectional momentum rotation."""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping
from datetime import datetime

from trading.events.types import Direction, MarketDataEvent
from trading.signal.base import PortfolioStrategy, Signal


class MomentumRotationStrategy(PortfolioStrategy):
    """Holds the *top_k* symbols with the strongest trailing return.

    Every ``rebalance_every`` slices, symbols are ranked by their return over
    the last ``lookback`` bars. The leaders get ``BUY`` and every other
    symbol gets ``EXIT``. A leader with a negative trailing return is also
    exited (an absolute-momentum filter), so in a falling market the
    strategy moves to cash rather than buying the least-bad loser.

    Between rebalances every symbol gets ``HOLD``. Pair it with ``percent``
    sizing (e.g. ``100 / top_k`` % each) for an equal-weight portfolio.

    Args:
        lookback:        Bars of trailing return to rank on.
        top_k:           Number of symbols to hold.
        rebalance_every: Slices between rebalances.
    """

    name = "momentum_rotation"

    def __init__(self, lookback: int = 60, top_k: int = 1, rebalance_every: int = 21) -> None:
        if lookback < 1:
            raise ValueError(f"lookback must be at least 1, got {lookback}")
        if top_k < 1:
            raise ValueError(f"top_k must be at least 1, got {top_k}")
        if rebalance_every < 1:
            raise ValueError(f"rebalance_every must be at least 1, got {rebalance_every}")
        super().__init__()
        self.lookback = lookback
        self.top_k = top_k
        self.rebalance_every = rebalance_every
        self._closes: dict[str, deque[float]] = {}
        self._slices_since_rebalance: int | None = None

    def momentum(self, symbol: str) -> float | None:
        """Trailing ``lookback``-bar return, or ``None`` during warm-up."""
        closes = self._closes.get(symbol)
        if closes is None or len(closes) <= self.lookback or closes[0] <= 0:
            return None
        return closes[-1] / closes[0] - 1.0

    def on_slice(
        self, timestamp: datetime, bars: Mapping[str, MarketDataEvent]
    ) -> Mapping[str, Signal]:
        for symbol, bar in bars.items():
            self._closes.setdefault(symbol, deque(maxlen=self.lookback + 1)).append(bar.close)

        scores = {s: m for s in bars if (m := self.momentum(s)) is not None}
        if not scores:
            return {}
        if self._slices_since_rebalance is not None:
            self._slices_since_rebalance += 1
            if self._slices_since_rebalance < self.rebalance_every:
                return {}
        self._slices_since_rebalance = 0

        ranked = sorted(scores, key=lambda s: (-scores[s], s))
        leaders = {s for s in ranked[: self.top_k] if scores[s] > 0}
        top = max(abs(v) for v in scores.values()) or 1.0
        return {
            s: (Direction.BUY if s in leaders else Direction.EXIT, abs(scores[s]) / top)
            for s in scores
        }
