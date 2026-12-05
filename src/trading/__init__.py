"""Event-driven backtesting engine.

Quick start::

    from trading import BacktestConfig, BacktestEngine

    result = BacktestEngine(BacktestConfig()).run()
    print(result.report)

The names exported here, and the modules listed in the API reference, are the
public API; see the stability policy in the documentation.
"""

from __future__ import annotations

__version__ = "1.0.0"

from trading.backtest.engine import BacktestEngine, BacktestResult
from trading.config import BacktestConfig
from trading.events.types import Direction, MarketDataEvent
from trading.signal.base import HOLD, PortfolioStrategy, Signal, Strategy

__all__ = [
    "HOLD",
    "BacktestConfig",
    "BacktestEngine",
    "BacktestResult",
    "Direction",
    "MarketDataEvent",
    "PortfolioStrategy",
    "Signal",
    "Strategy",
    "__version__",
]
