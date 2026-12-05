"""Bootstrap confidence intervals for the Sharpe ratio and total return."""

from __future__ import annotations

import math
import random
from itertools import pairwise
from typing import Any
from unittest.mock import patch

import pytest

from trading.backtest.engine import BacktestEngine
from trading.cli import build_parser, config_from_args
from trading.config import BacktestConfig
from trading.errors import ConfigError
from trading.metrics import stats
from trading.metrics.bootstrap import (
    ConfidenceIntervals,
    Interval,
    bootstrap,
    default_block,
    quantile,
    resample,
)
from trading.research.grid import ParamGrid
from trading.research.sweep import run_sweep
from trading.research.walkforward import run_walk_forward


def _equity(n: int, mean: float = 0.0005, sd: float = 0.01, seed: int = 1) -> list[float]:
    rng = random.Random(seed)
    curve = [100_000.0]
    for _ in range(n):
        curve.append(curve[-1] * (1 + rng.gauss(mean, sd)))
    return curve


def _config(**overrides: Any) -> BacktestConfig:
    return BacktestConfig().with_overrides({"persistence.enabled": False, **overrides})


# --------------------------------------------------------------------------- resampling


def test_a_resample_draws_as_many_returns_from_the_series() -> None:
    returns = [float(i) for i in range(50)]
    sample = resample(returns, 5, random.Random(0))
    assert len(sample) == 50
    assert set(sample) <= set(returns)
    assert resample([], 5, random.Random(0)) == []


def test_one_endless_block_is_the_series_rotated() -> None:
    returns = [float(i) for i in range(20)]
    sample = resample(returns, 10**12, random.Random(3))
    start = returns.index(sample[0])
    assert sample == returns[start:] + returns[:start]  # wraps from the last bar to the first


def test_blocks_average_the_requested_length() -> None:
    returns = [float(i) for i in range(10_000)]
    sample = resample(returns, 8, random.Random(0))
    breaks = sum(1 for a, b in pairwise(sample) if b != (a + 1) % 10_000)
    assert len(sample) / (breaks + 1) == pytest.approx(8, rel=0.1)
    single = resample(returns, 1, random.Random(0))
    runs = sum(1 for a, b in pairwise(single) if b != (a + 1) % 10_000)
    assert runs > 9_900  # blocks of one: nearly every draw starts afresh


def test_quantiles_interpolate_between_order_statistics() -> None:
    values = [4.0, 1.0, 3.0, 2.0]
    assert quantile(values, 0.0) == 1.0
    assert quantile(values, 1.0) == 4.0
    assert quantile(values, 0.5) == 2.5
    assert quantile([0.0, 10.0], 0.25) == 2.5
    assert quantile([7.0], 0.9) == 7.0


def test_the_default_block_grows_with_the_cube_root_of_the_length() -> None:
    assert [default_block(n) for n in (0, 1, 7, 8, 504, 2520)] == [1, 1, 2, 2, 8, 14]


# --------------------------------------------------------------------------- intervals


def test_the_intervals_contain_the_estimates() -> None:
    equity = _equity(500)
    returns = stats.simple_returns(equity)
    ci = bootstrap(equity, 252, resamples=500)
    assert stats.sharpe_ratio(returns, 252) in ci.sharpe_ratio
    assert stats.total_return(equity) * 100 in ci.total_return_pct
    assert ci.sharpe_ratio.low < ci.sharpe_ratio.high
    assert (ci.confidence, ci.resamples, ci.block) == (0.95, 500, 8)


def test_the_same_seed_gives_the_same_intervals() -> None:
    equity = _equity(300)
    assert bootstrap(equity, 252, resamples=200) == bootstrap(equity, 252, resamples=200)
    assert bootstrap(equity, 252, resamples=200, seed=1) != bootstrap(equity, 252, resamples=200)


def test_more_data_narrows_the_sharpe_interval() -> None:
    def width(n: int) -> float:
        ci = bootstrap(_equity(n), 252, resamples=400).sharpe_ratio
        return ci.high - ci.low

    assert width(2_000) < width(200) / 2  # roughly 1 / sqrt(n)


def test_a_higher_confidence_widens_the_interval() -> None:
    equity = _equity(300)
    narrow = bootstrap(equity, 252, resamples=400, confidence=0.5).sharpe_ratio
    wide = bootstrap(equity, 252, resamples=400, confidence=0.99).sharpe_ratio
    assert wide.low < narrow.low < narrow.high < wide.high


def test_the_risk_free_rate_lowers_the_sharpe_interval() -> None:
    equity = _equity(300)
    plain = bootstrap(equity, 252, resamples=300).sharpe_ratio
    excess = bootstrap(equity, 252, 0.10, resamples=300).sharpe_ratio
    assert excess.low < plain.low
    assert excess.high < plain.high


def test_constant_returns_give_a_point() -> None:
    equity = [100.0 * 1.001**i for i in range(101)]
    ci = bootstrap(equity, 252, resamples=50, block=3)
    total = (1.001**100 - 1) * 100
    assert ci.total_return_pct.low == pytest.approx(total)
    assert ci.total_return_pct.high == pytest.approx(total)
    assert ci.block == 3


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [({"resamples": 0}, "resamples must be at least 1"),
     ({"confidence": 1.0}, r"confidence must be in \(0, 1\)"),
     ({"confidence": 0.0}, r"confidence must be in \(0, 1\)"),
     ({"block": 0}, "block must be at least 1 bar")],
)  # fmt: skip
def test_invalid_settings_are_refused(kwargs: dict[str, Any], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        bootstrap(_equity(10), 252, **kwargs)


def test_intervals_print_and_serialise() -> None:
    ci = ConfidenceIntervals(0.9, 100, 4, Interval(-0.5, 1.25), Interval(-3.0, 12.5))
    assert ci.to_dict() == {
        "confidence": 0.9,
        "resamples": 100,
        "block": 4,
        "sharpe_ratio": [-0.5, 1.25],
        "total_return_pct": [-3.0, 12.5],
    }
    text = str(ci)
    assert text.startswith("90 % confidence (stationary bootstrap, 100 resamples, mean block 4")
    assert "-0.500  to     1.250" in text
    assert "-3.00 %  to   +12.50 %" in text


# --------------------------------------------------------------------------- in runs


def test_a_backtest_reports_intervals_when_asked() -> None:
    assert BacktestEngine(_config()).run().confidence is None
    result = BacktestEngine(_config(**{"metrics.bootstrap": 300})).run()
    assert result.confidence is not None
    assert result.confidence.resamples == 300
    assert result.report.sharpe_ratio in result.confidence.sharpe_ratio
    assert "95 % confidence" in str(result)
    assert result.to_dict()["confidence"] == result.confidence.to_dict()
    assert "confidence" not in BacktestEngine(_config()).run().to_dict()


def test_the_config_sets_confidence_and_block() -> None:
    cfg = _config(**{"metrics.bootstrap": 100, "metrics.confidence": 0.8,
                     "metrics.bootstrap_block": 5})  # fmt: skip
    ci = BacktestEngine(cfg).run().confidence
    assert ci is not None
    assert (ci.confidence, ci.block) == (0.8, 5)


@pytest.mark.parametrize(
    ("key", "value", "message"),
    [("bootstrap", -1, "must be >= 0"), ("confidence", 1, r"must be in \(0, 1\)"),
     ("bootstrap_block", 0, "must be at least 1")],
)  # fmt: skip
def test_invalid_config_is_refused(key: str, value: float, message: str) -> None:
    with pytest.raises(ConfigError, match=rf"metrics\.{key}: {message}"):
        BacktestConfig.from_dict({"metrics": {key: value}})


def test_the_cli_asks_for_intervals() -> None:
    args = build_parser().parse_args(["--bootstrap", "500"])
    assert config_from_args(args).metrics.bootstrap == 500
    assert config_from_args(build_parser().parse_args([])).metrics.bootstrap == 0
    wf = build_parser("walk-forward").parse_args(
        ["--param", "strategy.fast_period=5", "--train", "50", "--test", "20", "--bootstrap", "9"]
    )
    assert config_from_args(wf).metrics.bootstrap == 9
    sweep = build_parser("sweep").parse_args(["--param", "strategy.fast_period=5"])
    assert not hasattr(sweep, "bootstrap")
    assert config_from_args(sweep).metrics.bootstrap == 0


def test_sweeps_do_not_bootstrap_each_run() -> None:
    cfg = _config(**{"metrics.bootstrap": 100})
    with patch("trading.backtest.engine.bootstrap", side_effect=AssertionError) as called:
        run_sweep(cfg, ParamGrid({"strategy.fast_period": [5, 8]}))
    called.assert_not_called()


def test_walk_forward_bootstraps_the_chained_test_windows_once() -> None:
    cfg = _config(**{"metrics.bootstrap": 200, "simulation.n_bars": 400})
    grid = ParamGrid({"strategy.fast_period": [5, 8]})
    with patch("trading.backtest.engine.bootstrap", side_effect=AssertionError):
        wf = run_walk_forward(cfg, grid, train_bars=150, test_bars=80)
    assert wf.oos_confidence is not None
    assert wf.oos_confidence.resamples == 200
    assert wf.oos_report.sharpe_ratio in wf.oos_confidence.sharpe_ratio
    assert wf.to_dict()["out_of_sample_confidence"] == wf.oos_confidence.to_dict()
    plain = run_walk_forward(_config(**{"simulation.n_bars": 400}), grid, train_bars=150,
                             test_bars=80)  # fmt: skip
    assert plain.oos_confidence is None
    assert "out_of_sample_confidence" not in plain.to_dict()


def test_walk_forward_measures_the_chained_windows_against_their_benchmark() -> None:
    cfg = _config(**{"simulation.n_bars": 500, "strategy.type": "buy_and_hold",
                     "order_manager.quantity": 600, "risk.max_position": 1_000})  # fmt: skip
    wf = run_walk_forward(cfg, ParamGrid({"order_manager.quantity": [600]}), train_bars=100,
                          test_bars=100)  # fmt: skip
    oos = wf.oos_report
    assert 0.6 < oos.beta < 1.0  # about 90 % invested in the one symbol from each window's start
    assert oos.tracking_error_pct > 0
    assert not math.isclose(oos.alpha_pct, 0.0, abs_tol=1e-9)
