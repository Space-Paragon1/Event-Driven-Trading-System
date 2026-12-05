# API reference

Everything on this page is public API, covered by the [stability policy](stability.md).
The most used names import from the package itself:

```python
# Running backtests
from trading import BacktestConfig, BacktestEngine, BacktestResult

# Writing strategies
from trading import HOLD, Direction, MarketDataEvent, PortfolioStrategy, Signal, Strategy
```

## Backtesting

::: trading.backtest.engine.BacktestEngine

::: trading.backtest.engine.BacktestResult

::: trading.config.BacktestConfig
    options:
      members: [from_yaml, from_dict, with_overrides, to_dict]

Each section of the config is a dataclass of its own; the
[configuration reference](configuration.md) lists every field.

## Strategies

::: trading.signal.base.Strategy

::: trading.signal.base.PortfolioStrategy

::: trading.signal.base.Signal

::: trading.signal.base.HOLD

::: trading.signal.registry.STRATEGIES

::: trading.signal.indicators
    options:
      show_root_heading: true

## Events

::: trading.events.types
    options:
      show_root_heading: true

## Market data

::: trading.market_data.feed.Feed

::: trading.market_data.feed.SyntheticFeed

::: trading.market_data.feed.MemoryFeed

::: trading.market_data.csv_loader.CSVFeed

::: trading.market_data.yfinance_loader.YFinanceFeed

::: trading.market_data.cache.BarCache

## Research

::: trading.research.grid.ParamGrid

::: trading.research.sweep.run_sweep

::: trading.research.sweep.SweepResult

::: trading.research.sweep.SweepRun

::: trading.research.sweep.DeflatedSharpe

::: trading.research.walkforward.run_walk_forward

::: trading.research.walkforward.WalkForwardResult

::: trading.research.walkforward.Fold

::: trading.research.study.StudySpec

::: trading.research.study.run_study

::: trading.research.study.write_report

## Metrics

::: trading.metrics.calculator.PerformanceReport

::: trading.metrics.bootstrap
    options:
      show_root_heading: true

::: trading.metrics.stats
    options:
      show_root_heading: true

## Paper trading

::: trading.live.trader.PaperTrader

::: trading.live.trader.PaperResult

::: trading.live.alpaca.AlpacaClient
    options:
      members: [from_env]

## The event bus

::: trading.bus.event_bus.EventBus

## Errors

::: trading.errors
    options:
      show_root_heading: true
