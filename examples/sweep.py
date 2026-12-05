"""Sweep a strategy's parameters, then ask how much the winner can be trusted.

Every combination is backtested on the same bars, in parallel. The deflated
Sharpe ratio corrects the best Sharpe ratio for the number of combinations
tried: with enough tries, one looks good by chance. Run it with::

    python examples/sweep.py

The same sweep from the command line::

    trading sweep --symbols AAA --bars 1000 \\
        --param strategy.fast_period=5:30:5 --param strategy.slow_period=40,60,100
"""

from __future__ import annotations

from trading import BacktestConfig
from trading.research import ParamGrid, run_sweep


def main() -> None:
    config = BacktestConfig().with_overrides(
        {"simulation.n_bars": 1000, "persistence.enabled": False}
    )
    grid = ParamGrid(
        {
            "strategy.fast_period": [5, 10, 15, 20, 25, 30],
            "strategy.slow_period": [40, 60, 100],
        }
    )
    result = run_sweep(config, grid, metric="sharpe_ratio", jobs=2)

    print(result.table(top=5))
    best, deflated = result.best, result.deflated_sharpe
    if best is None or deflated is None:
        print("no combination completed")
        return
    print(f"\nbest of {deflated.trials}: {best.params}")
    print(
        f"in-sample Sharpe ratio {deflated.sharpe_ratio:.2f}; "
        f"the best of {deflated.trials} random tries would average {deflated.expected_max:.2f}"
    )
    print(f"probability the true Sharpe ratio is above zero: {deflated.probability:.2f}")


if __name__ == "__main__":
    main()  # the guard matters: worker processes import this module
