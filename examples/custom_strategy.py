"""Write your own strategy and backtest it against buy and hold.

A Donchian breakout: buy when the close makes a new N-bar high, exit when it
makes a new M-bar low. Run it with::

    python examples/custom_strategy.py
"""

from __future__ import annotations

from collections import defaultdict, deque

from trading import (
    HOLD,
    BacktestConfig,
    BacktestEngine,
    Direction,
    MarketDataEvent,
    Signal,
    Strategy,
)


# --8<-- [start:strategy]
class Breakout(Strategy):
    """Long on a close above the highest high of the last *entry* bars; flat below the
    lowest low of the last *exit* bars."""

    name = "breakout"

    def __init__(self, entry: int = 55, exit: int = 20) -> None:
        super().__init__()
        self.entry, self.exit = entry, exit
        # One history per symbol, so a single instance can trade several symbols.
        self._bars: defaultdict[str, deque[MarketDataEvent]] = defaultdict(
            lambda: deque(maxlen=max(entry, exit))
        )

    def on_bar(self, bar: MarketDataEvent) -> Signal:
        history = self._bars[bar.symbol]  # earlier bars only: this one is added at the end
        try:
            if len(history) < (history.maxlen or 0):
                return HOLD  # warming up
            if bar.close > max(b.high for b in list(history)[-self.entry :]):
                return Direction.BUY, 1.0
            if bar.close < min(b.low for b in list(history)[-self.exit :]):
                return Direction.EXIT, 1.0
            return HOLD
        finally:
            history.append(bar)


# --8<-- [end:strategy]


def main() -> None:
    config = BacktestConfig().with_overrides(
        {
            "simulation.symbols": ["AAA", "BBB", "CCC"],
            "simulation.n_bars": 756,  # three years of synthetic daily bars
            "simulation.correlation": 0.4,
            "order_manager.sizing": "percent",
            "order_manager.percent_equity": 30.0,
            "risk.max_position": None,
            "persistence.enabled": False,  # keep the example out of trading.db
        }
    )
    breakout = BacktestEngine(config, strategy=Breakout(entry=55, exit=20)).run()
    held = BacktestEngine(config.with_overrides({"strategy.type": "buy_and_hold"})).run()

    print(breakout.report)
    print(f"{'':<14}{'return %':>10}{'Sharpe':>9}{'max dd %':>10}")
    for name, result in (("breakout", breakout), ("buy and hold", held)):
        r = result.report
        print(f"{name:<14}{r.total_return_pct:>+10.2f}{r.sharpe_ratio:>9.2f}"
              f"{r.max_drawdown_pct:>10.2f}")  # fmt: skip


if __name__ == "__main__":
    main()
