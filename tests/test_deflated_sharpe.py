"""The deflated Sharpe ratio: how convincing the best of many backtests is."""

from __future__ import annotations

import math
import statistics

import pytest

from trading.backtest.engine import BacktestEngine
from trading.cli import main
from trading.config import BacktestConfig
from trading.metrics import stats
from trading.metrics.calculator import PerformanceReport
from trading.research.grid import ParamGrid
from trading.research.sweep import DeflatedSharpe, run_sweep
from trading.research.walkforward import run_walk_forward


def test_the_published_example() -> None:
    # Bailey and López de Prado (2014): an annualised Sharpe ratio of 2.5 over 1,250 daily
    # returns with skew -3 and kurtosis 10, the best of 100 trials whose annualised Sharpe
    # ratios vary by 0.5, has a deflated Sharpe ratio of 0.9004.
    ppy = 250
    sd = math.sqrt(0.5 / ppy)
    inv = statistics.NormalDist().inv_cdf
    g = stats.EULER_GAMMA
    sr0 = sd * ((1 - g) * inv(1 - 1 / 100) + g * inv(1 - 1 / (100 * math.e)))
    trials = [sd * inv((k + 0.5) / 100) for k in range(100)]  # the same spread
    assert stats.expected_max_sharpe(trials) == pytest.approx(sr0, rel=0.02)
    psr = stats.probabilistic_sharpe_ratio(2.5 / math.sqrt(ppy), 1250, -3.0, 10.0, sr0)
    assert psr == pytest.approx(0.9004, abs=1e-4)


def test_more_trials_raise_the_bar() -> None:
    few = stats.expected_max_sharpe([0.01, -0.01, 0.02, -0.02])
    many = stats.expected_max_sharpe([0.01, -0.01, 0.02, -0.02] * 25)
    assert 0 < few < many
    assert stats.expected_max_sharpe([0.05]) == 0.0
    assert stats.expected_max_sharpe([0.05, 0.05]) == 0.0


def test_fat_tails_and_negative_skew_make_a_sharpe_ratio_less_convincing() -> None:
    normal = stats.probabilistic_sharpe_ratio(0.05, 500, 0.0, 3.0)
    assert stats.probabilistic_sharpe_ratio(0.05, 500, -2.0, 3.0) < normal
    assert stats.probabilistic_sharpe_ratio(0.05, 500, 0.0, 12.0) < normal
    assert stats.probabilistic_sharpe_ratio(0.05, 2000, 0.0, 3.0) > normal
    assert stats.probabilistic_sharpe_ratio(0.0, 500, 0.0, 3.0) == pytest.approx(0.5)
    assert math.isnan(stats.probabilistic_sharpe_ratio(0.05, 1, 0.0, 3.0))
    assert math.isnan(stats.probabilistic_sharpe_ratio(1.0, 500, 5.0, 3.0))


def test_skewness_and_kurtosis() -> None:
    assert stats.skewness([1.0, 2.0, 3.0]) == pytest.approx(0.0)
    assert stats.skewness([0.0, 0.0, 0.0, 10.0]) > 0
    assert stats.kurtosis([-1.0, 1.0] * 50) == pytest.approx(1.0)
    assert (stats.skewness([1.0]), stats.kurtosis([2.0, 2.0])) == (0.0, 3.0)


def test_a_sweep_deflates_its_best_sharpe_ratio() -> None:
    config = BacktestConfig().with_overrides(
        {"persistence.enabled": False, "simulation.n_bars": 400}
    )
    sweep = run_sweep(config, ParamGrid({"strategy.fast_period": [3, 5, 8, 12]}))
    deflated = sweep.deflated_sharpe
    assert deflated is not None
    assert deflated.trials == 4
    best = sweep.best
    assert best is not None
    assert best.report is not None
    assert deflated.sharpe_ratio == best.report.sharpe_ratio
    assert 0 <= deflated.probability <= 1
    assert sweep.to_dict()["deflated_sharpe"] == deflated.to_dict()
    assert "after 4 trials" in str(deflated)


def test_reports_carry_the_shape_of_their_returns() -> None:
    config = BacktestConfig().with_overrides({"persistence.enabled": False})
    data = run_sweep(config, ParamGrid({"strategy.fast_period": [5]})).runs[0].report
    assert data is not None
    assert data.kurtosis > 0
    old = data.to_dict()
    del old["skewness"], old["kurtosis"]
    assert (
        PerformanceReport.from_dict(old).skewness,
        PerformanceReport.from_dict(old).kurtosis,
    ) == (0.0, 3.0)


def test_an_undefined_probability_prints_as_not_available() -> None:
    d = DeflatedSharpe(probability=math.nan, trials=1, sharpe_ratio=0.5, expected_max=0.0)
    assert d.to_dict()["probability"] is None
    assert str(d).startswith("Deflated Sharpe ratio: n/a")
    assert "after 1 trial." in str(d)


# --------------------------------------------------------------------------- exact values


def test_moments_of_a_known_series() -> None:
    values = [0.0, 0.0, 0.0, 10.0]  # population moments: m2 18.75, m3 93.75, m4 820.3125
    assert stats.skewness(values) == pytest.approx(2 / math.sqrt(3))
    assert stats.kurtosis(values) == pytest.approx(7 / 3)
    assert (stats.skewness([]), stats.kurtosis([])) == (0.0, 3.0)


def test_the_probabilistic_sharpe_ratio_exactly() -> None:
    expected = statistics.NormalDist().cdf(0.05 * math.sqrt(499) / math.sqrt(1 + 0.5 * 0.05**2))
    assert stats.probabilistic_sharpe_ratio(0.05, 500, 0.0, 3.0) == pytest.approx(expected)
    assert math.isnan(stats.probabilistic_sharpe_ratio(1.0, 500, 1.0, 1.0))  # variance 0
    assert math.isnan(stats.probabilistic_sharpe_ratio(1.0, 500, 1.5, 1.0))  # variance -0.5


def test_deflating_measures_against_the_expected_best() -> None:
    trials = [0.01, -0.02, 0.03, 0.0, 0.015]
    bar = stats.expected_max_sharpe(trials)
    deflated = stats.deflated_sharpe_ratio(0.03, 500, 0.0, 3.0, trials)
    assert deflated == pytest.approx(stats.probabilistic_sharpe_ratio(0.03, 500, 0.0, 3.0, bar))
    assert deflated < stats.probabilistic_sharpe_ratio(0.03, 500, 0.0, 3.0)


def test_a_sweep_deflates_per_bar_sharpe_ratios() -> None:
    config = BacktestConfig().with_overrides(
        {"persistence.enabled": False, "simulation.n_bars": 300, "metrics.periods_per_year": 52}
    )
    sweep = run_sweep(config, ParamGrid({"strategy.fast_period": [3, 5, 8]}))
    assert sweep.periods_per_year == 52
    root = math.sqrt(52)
    reports = [r.report for r in sweep.runs if r.report is not None]
    trials = [r.sharpe_ratio / root for r in reports]
    best = sweep.best
    assert best is not None
    assert best.report is not None
    b = best.report
    deflated = sweep.deflated_sharpe
    assert deflated is not None
    assert deflated.probability == pytest.approx(
        stats.deflated_sharpe_ratio(b.sharpe_ratio / root, b.n_bars, b.skewness, b.kurtosis, trials)
    )
    assert deflated.expected_max == pytest.approx(stats.expected_max_sharpe(trials) * root)


def test_backtest_and_walk_forward_reports_measure_their_returns_shape() -> None:
    config = BacktestConfig().with_overrides(
        {"persistence.enabled": False, "simulation.n_bars": 400}
    )
    result = BacktestEngine(config).run()
    returns = stats.simple_returns(
        [config.portfolio.starting_cash, *(e for _, e in result.equity_curve)]
    )
    assert result.report.kurtosis == pytest.approx(stats.kurtosis(returns), abs=1e-4)
    assert result.report.skewness == pytest.approx(stats.skewness(returns), abs=1e-4)
    wf = run_walk_forward(config, ParamGrid({"strategy.fast_period": [5, 8]}), train_bars=150,
                          test_bars=80)  # fmt: skip
    oos = stats.simple_returns([config.portfolio.starting_cash, *(e for _, e in wf.oos_equity)])
    assert wf.oos_report.kurtosis == pytest.approx(stats.kurtosis(oos), abs=1e-4)
    assert wf.oos_report.skewness == pytest.approx(stats.skewness(oos), abs=1e-4)


def test_the_sweep_command_prints_it(capsys: pytest.CaptureFixture[str]) -> None:
    args = ["sweep", "--bars", "200", "--param", "strategy.fast_period=3,5", "--no-db", "-q"]
    assert main(args) == 0
    assert "Deflated Sharpe ratio:" in capsys.readouterr().out
