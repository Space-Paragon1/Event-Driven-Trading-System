"""Statistical-arbitrage pairs strategy."""

from __future__ import annotations

import math
import statistics
from collections import deque
from collections.abc import Mapping
from datetime import datetime

from trading.events.types import Direction, MarketDataEvent
from trading.signal.base import PortfolioStrategy, Signal


class PairsStrategy(PortfolioStrategy):
    """Trades the mean reversion of the spread between two related symbols.

    Over a rolling ``lookback`` window the strategy estimates the hedge
    ratio β by least squares of ``log(A)`` on ``log(B)``, forms the spread
    ``log(A) - β·log(B)`` and its z-score:

    - ``z > entry_z``:  A is rich relative to B, so short A and buy B.
    - ``z < -entry_z``: A is cheap, so buy A and short B.
    - ``|z| < exit_z`` while in a trade: exit both legs.

    Both legs are signalled on the same slice, so they trade on the same
    bar. Shorting must be enabled (``order_manager.allow_short``) and
    ``percent`` sizing keeps the legs dollar-neutral.

    Args:
        leg_a:    First symbol.
        leg_b:    Second symbol.
        lookback: Window for the hedge ratio and z-score.
        entry_z:  |z| that opens a trade.
        exit_z:   |z| below which an open trade is closed.
    """

    name = "pairs"

    def __init__(
        self,
        leg_a: str,
        leg_b: str,
        lookback: int = 60,
        entry_z: float = 2.0,
        exit_z: float = 0.5,
    ) -> None:
        if leg_a == leg_b:
            raise ValueError("a pair needs two different symbols")
        if lookback < 3:
            raise ValueError(f"lookback must be at least 3, got {lookback}")
        if not 0 <= exit_z < entry_z:
            raise ValueError(f"need 0 <= exit_z < entry_z, got exit_z={exit_z}, entry_z={entry_z}")
        super().__init__()
        self.leg_a, self.leg_b = leg_a, leg_b
        self.lookback = lookback
        self.entry_z = entry_z
        self.exit_z = exit_z
        self._log_a: deque[float] = deque(maxlen=lookback)
        self._log_b: deque[float] = deque(maxlen=lookback)
        self.state = 0  # +1 long spread (long A, short B), -1 short spread, 0 flat
        self.last_z: float | None = None

    def zscore(self) -> float | None:
        """Current spread z-score, or ``None`` during warm-up or for a flat window."""
        if len(self._log_a) < self.lookback:
            return None
        xs, ys = list(self._log_b), list(self._log_a)
        var_x = statistics.pvariance(xs)
        if var_x == 0:
            return None
        mx, my = statistics.fmean(xs), statistics.fmean(ys)
        beta = math.fsum((x - mx) * (y - my) for x, y in zip(xs, ys, strict=True)) / (
            var_x * len(xs)
        )
        spread = [y - beta * x for x, y in zip(xs, ys, strict=True)]
        std = statistics.stdev(spread)
        if std == 0:
            return None
        return (spread[-1] - statistics.fmean(spread)) / std

    def on_slice(
        self, timestamp: datetime, bars: Mapping[str, MarketDataEvent]
    ) -> Mapping[str, Signal]:
        a, b = bars.get(self.leg_a), bars.get(self.leg_b)
        if a is None or b is None or a.close <= 0 or b.close <= 0:
            return {}  # both legs must trade in the same slice
        self._log_a.append(math.log(a.close))
        self._log_b.append(math.log(b.close))

        z = self.last_z = self.zscore()
        if z is None:
            return {}
        strength = min(abs(z) / self.entry_z, 1.0)
        if self.state == 0 and z > self.entry_z:
            self.state = -1
            return {self.leg_a: (Direction.SELL, strength), self.leg_b: (Direction.BUY, strength)}
        if self.state == 0 and z < -self.entry_z:
            self.state = 1
            return {self.leg_a: (Direction.BUY, strength), self.leg_b: (Direction.SELL, strength)}
        if self.state != 0 and abs(z) < self.exit_z:
            self.state = 0
            return {self.leg_a: (Direction.EXIT, strength), self.leg_b: (Direction.EXIT, strength)}
        return {}
