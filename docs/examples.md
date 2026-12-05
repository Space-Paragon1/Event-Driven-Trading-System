# Examples

Runnable scripts in [`examples/`](https://github.com/Space-Paragon1/Event-Driven-Trading-System/tree/main/examples).
Each runs on synthetic data in about a second, except the paper trader, which needs Alpaca
paper keys. The tests run all four, so they stay in step with the code.

## A strategy of your own

A Donchian breakout, backtested on three correlated symbols against buy and hold.

```python title="examples/custom_strategy.py"
--8<-- "examples/custom_strategy.py"
```

## A parameter sweep

Every combination on the same bars, in parallel, and the deflated Sharpe ratio of the
winner: the chance that its true Sharpe ratio is above zero, given how many combinations
were tried.

```python title="examples/sweep.py"
--8<-- "examples/sweep.py"
```

## Walk-forward validation

Tune on one window, trade the next with the chosen parameters, repeat. The chained test
windows are the honest estimate, with a bootstrap interval for their Sharpe ratio.

```python title="examples/walk_forward.py"
--8<-- "examples/walk_forward.py"
```

## Paper trading

A custom strategy on live bars against an Alpaca paper account: a dry run that logs the
orders it would send, unless given `--send`.

```python title="examples/paper_trading.py"
--8<-- "examples/paper_trading.py"
```
