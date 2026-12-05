"""Run a strategy on live bars against an Alpaca paper account.

The pipeline is the backtest's, with the broker in place of the simulator.
You need free paper-trading keys from https://alpaca.markets::

    export APCA_API_KEY_ID=... APCA_API_SECRET_KEY=...
    python examples/paper_trading.py            # dry run: logs orders, sends none
    python examples/paper_trading.py --send     # places orders in the paper account

It runs until Ctrl-C (or a few loops with --iterations N), then prints the
session's report. ``PaperTrader`` takes any strategy instance, such as the
breakout in ``custom_strategy.py``; this one fades three-bar losing streaks.
The same with a built-in strategy, from the command line::

    trading paper --config config/paper.yaml --dry-run
"""

from __future__ import annotations

import argparse
import sys
from collections import defaultdict, deque

from trading import BacktestConfig, Signal, Strategy
from trading.errors import ConfigError
from trading.events.types import Direction, MarketDataEvent
from trading.live.alpaca import AlpacaClient
from trading.live.trader import PaperTrader
from trading.signal.base import HOLD


class FadeLosingStreaks(Strategy):
    """Buy after *streak* lower closes in a row; exit on the first higher close."""

    name = "fade_streaks"

    def __init__(self, streak: int = 3) -> None:
        super().__init__()
        self._closes: defaultdict[str, deque[float]] = defaultdict(lambda: deque(maxlen=streak + 1))

    def on_bar(self, bar: MarketDataEvent) -> Signal:
        closes = self._closes[bar.symbol]
        closes.append(bar.close)
        if len(closes) < (closes.maxlen or 0):
            return HOLD
        steps = [b - a for a, b in zip(list(closes), list(closes)[1:], strict=False)]
        if all(step < 0 for step in steps):
            return Direction.BUY, 1.0
        if steps[-1] > 0:
            return Direction.EXIT, 1.0
        return HOLD


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--send", action="store_true", help="send orders (default: dry run)")
    parser.add_argument("--iterations", type=int, help="stop after this many loops")
    args = parser.parse_args(argv)

    config = BacktestConfig().with_overrides(
        {
            "simulation.symbols": ["SPY", "QQQ"],
            "paper.timeframe": "1Day",
            "paper.warmup_bars": 20,  # replayed through the strategy before trading
            "order_manager.sizing": "percent",
            "order_manager.percent_equity": 20.0,
            "risk.max_position": None,
            "paper.max_orders_per_day": 20,
            "persistence.db_path": "paper.db",
        }
    )
    try:
        broker = AlpacaClient.from_env(data_feed=config.paper.feed)
    except ConfigError as exc:
        print(exc, file=sys.stderr)
        return 2
    trader = PaperTrader(
        config,
        broker,
        strategy=FadeLosingStreaks(streak=3),
        dry_run=not args.send,
        max_iterations=args.iterations,
    )
    print(trader.run())
    return 0


if __name__ == "__main__":
    sys.exit(main())
