# Event-Driven Trading System

A causal, event-driven backtesting and paper-trading engine in Python. Market data,
signals, orders, risk checks, fills and portfolio snapshots are typed, immutable events on
a publish/subscribe bus. The pipeline that runs a backtest also trades an Alpaca paper
account; only the execution component changes.

The goal is results you can trust: **no look-ahead**, **correct long/short accounting**,
**mark-to-market metrics on every bar**, and **deterministic, reproducible runs**, each
enforced by tests.

![Backtest chart: price with fills, equity against buy and hold, and drawdown](images/backtest.png)

## Install

Python 3.11 or newer. The core needs only PyYAML; the extras add Yahoo Finance data
(`data`) and charts (`viz`).

```bash
pip install "event-driven-trading-system[all] @ git+https://github.com/Space-Paragon1/Event-Driven-Trading-System"
trading                                   # a backtest on synthetic data
```

Tagged releases are published to PyPI as `event-driven-trading-system`.

## In five lines

```python
from trading import BacktestConfig, BacktestEngine

config = BacktestConfig().with_overrides({"strategy.type": "rsi", "simulation.n_bars": 1000})
result = BacktestEngine(config).run()
print(result.report)
```

## Where to go next

| | |
|---|---|
| [Tutorial](tutorial.md) | From the first backtest to a strategy of your own, validated and paper trading |
| [User guide](guide.md) | Every feature: data, orders, risk, research, paper trading, Docker |
| [Architecture](architecture.md) | The event bus, the clock, and how causality is enforced |
| [Configuration](configuration.md) | Every setting, its default and what it does |
| [Examples](examples.md) | Runnable scripts for strategies, sweeps, walk-forward and paper trading |
| [Research](research/README.md) | A walk-forward study of every built-in strategy, after costs |
| [API reference](api.md) | The public Python API |
| [Stability](stability.md) | What is public, versioning, and the deprecation policy |
