"""Walk-forward validation: tune on one window, score on the next, repeat.

The out-of-sample result chains only the test windows, each traded with
parameters chosen before it began, so it is the honest estimate of what the
tuning process would have delivered. Run it with::

    python examples/walk_forward.py
"""

from __future__ import annotations

from trading import BacktestConfig
from trading.research import ParamGrid, run_walk_forward


def main() -> None:
    config = BacktestConfig().with_overrides(
        {
            "strategy.type": "rsi",
            "simulation.n_bars": 1260,  # five years of synthetic daily bars
            "metrics.bootstrap": 1000,  # a confidence interval for the out-of-sample Sharpe
            "persistence.enabled": False,
        }
    )
    grid = ParamGrid({"strategy.period": [7, 14], "strategy.oversold": [20, 30]})
    result = run_walk_forward(config, grid, train_bars=504, test_bars=126, jobs=2)

    print(result.table())
    print(result.oos_report)
    if result.oos_confidence is not None:
        print(result.oos_confidence)
    print(f"walk-forward efficiency (OOS CAGR / mean IS CAGR): {result.efficiency:.2f}")


if __name__ == "__main__":
    main()
