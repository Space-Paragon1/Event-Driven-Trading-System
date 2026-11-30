"""Tests for parameter grids, sweeps and walk-forward validation."""

from __future__ import annotations

import math
from datetime import datetime, timedelta

import pytest

from trading.config import BacktestConfig
from trading.errors import ConfigError
from trading.market_data.feed import MemoryFeed, timeline
from trading.metrics.calculator import PerformanceReport
from trading.research import ParamGrid, parse_param, run_sweep, run_walk_forward
from trading.research import sweep as sweep_mod
from trading.research.grid import parse_values
from trading.research.sweep import (
    METRICS,
    SweepRun,
    Task,
    format_table,
    load_feeds,
    run_tasks,
    score,
)
from trading.research.walkforward import _stitch, fold_windows


def _report(**values: float) -> PerformanceReport:
    base = dict.fromkeys(PerformanceReport.__dataclass_fields__, 0)
    return PerformanceReport(**{**base, **values})  # type: ignore[arg-type]


@pytest.fixture
def config() -> BacktestConfig:
    return BacktestConfig().with_overrides(
        {"simulation.n_bars": 400, "simulation.seed": 11, "persistence.enabled": False}
    )


@pytest.fixture
def feeds(config: BacktestConfig) -> list[MemoryFeed]:
    return load_feeds(config)


# --------------------------------------------------------------------------- grid


@pytest.mark.parametrize(
    ("spec", "expected"),
    [
        ("5:20:5", [5, 10, 15, 20]),
        ("5:8", [5, 6, 7, 8]),
        ("3:3", [3]),
        ("5:19:5", [5, 10, 15]),
        ("0.5:1.5:0.5", [0.5, 1.0, 1.5]),
        ("0.1:0.3:0.1", [0.1, 0.2, 0.3]),
        ("a,b", ["a", "b"]),
        ("1, 2.5, x", [1, 2.5, "x"]),
        ("true,false,null,None", [True, False, None, None]),
        ("7", [7]),
        ("1:2,3", ["1:2", 3]),  # a comma means a list, even with colons
    ],
)
def test_parse_values(spec: str, expected: list[object]) -> None:
    assert parse_values(spec) == expected


@pytest.mark.parametrize(
    ("spec", "message"),
    [
        ("", "empty"),
        ("1:2:3:4", "start:stop"),
        ("1:a", "numbers"),
        ("true:3", "numbers"),
        ("1:5:0", "positive"),
        ("1:5:-1", "positive"),
        ("5:1", "below start"),
        ("0:100000", "max 10000"),
    ],
)
def test_parse_values_errors(spec: str, message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        parse_values(spec)


def test_parse_param() -> None:
    assert parse_param("strategy.fast_period=5:10:5") == ("strategy.fast_period", [5, 10])
    for bad in ("strategy.fast_period", "fast_period=5", "=5"):
        with pytest.raises(ConfigError, match=r"section\.key"):
            parse_param(bad)


def test_param_grid_product_in_order() -> None:
    grid = ParamGrid.from_args(["strategy.fast_period=5,10", "strategy.slow_period=20:40:20"])
    assert len(grid) == 4
    assert list(grid) == [
        {"strategy.fast_period": 5, "strategy.slow_period": 20},
        {"strategy.fast_period": 5, "strategy.slow_period": 40},
        {"strategy.fast_period": 10, "strategy.slow_period": 20},
        {"strategy.fast_period": 10, "strategy.slow_period": 40},
    ]
    assert grid.to_dict() == {"strategy.fast_period": [5, 10], "strategy.slow_period": [20, 40]}


def test_param_grid_errors() -> None:
    with pytest.raises(ConfigError, match="at least one"):
        ParamGrid({})
    with pytest.raises(ConfigError, match="no values"):
        ParamGrid({"strategy.fast_period": []})
    with pytest.raises(ConfigError, match="more than once"):
        ParamGrid.from_args(["strategy.fast_period=5", "strategy.fast_period=6"])


# --------------------------------------------------------------------------- sweep


def test_sweep_runs_every_point_and_ranks(config: BacktestConfig, feeds: list[MemoryFeed]) -> None:
    grid = ParamGrid({"strategy.fast_period": [5, 10, 20], "strategy.slow_period": [20, 40]})
    seen: list[tuple[int, int]] = []
    result = run_sweep(config, grid, feeds=feeds, progress=lambda d, t: seen.append((d, t)))

    assert len(result.runs) == 6
    assert seen[-1] == (6, 6)
    assert [r.params for r in result.runs] == list(grid)  # grid order is kept
    # 10/20 is valid; 20/20 is not and is skipped rather than aborting the sweep.
    skipped = result.skipped
    assert [r.params for r in skipped] == [{"strategy.fast_period": 20, "strategy.slow_period": 20}]
    assert skipped[0].error is not None
    assert skipped[0].error.startswith("invalid:")

    ranked = result.ranked()
    sharpes = [r.report.sharpe_ratio for r in ranked if r.report]
    assert sharpes == sorted(sharpes, reverse=True)
    assert result.best is ranked[0]

    data = result.to_dict()
    assert data["metric"] == "sharpe_ratio"
    assert data["best"]["params"] == ranked[0].params
    assert len(data["runs"]) == 6
    assert "fast_period" in result.table()
    assert "sharpe" in result.table()


def test_sweep_matches_a_standalone_backtest(
    config: BacktestConfig, feeds: list[MemoryFeed]
) -> None:
    from trading.backtest.engine import BacktestEngine

    grid = ParamGrid({"strategy.fast_period": [10], "strategy.slow_period": [30]})
    report = run_sweep(config, grid, feeds=feeds).runs[0].report
    direct = BacktestEngine(
        config.with_overrides({"strategy.fast_period": 10, "strategy.slow_period": 30}),
        feeds=feeds,
    ).run()
    assert report == direct.report


def test_parallel_sweep_matches_serial(config: BacktestConfig, feeds: list[MemoryFeed]) -> None:
    grid = ParamGrid({"strategy.fast_period": [5, 10, 15], "strategy.slow_period": [30, 60]})
    serial = run_sweep(config, grid, feeds=feeds, jobs=1)
    parallel = run_sweep(config, grid, feeds=feeds, jobs=2)
    assert parallel.runs == serial.runs


def test_sweep_lower_is_better_metric(config: BacktestConfig, feeds: list[MemoryFeed]) -> None:
    grid = ParamGrid({"strategy.fast_period": [3, 5, 10], "strategy.slow_period": [30]})
    result = run_sweep(config, grid, metric="max_drawdown_pct", feeds=feeds)
    depths = [r.report.max_drawdown_pct for r in result.ranked() if r.report]
    assert depths == sorted(depths)
    assert "max_drawdown_pct" not in result.table().splitlines()[0]  # already a column


def test_sweep_can_disable_limits(config: BacktestConfig, feeds: list[MemoryFeed]) -> None:
    grid = ParamGrid({"risk.max_position": [None, 50], "risk.max_drawdown_pct": [None]})
    result = run_sweep(config, grid, feeds=feeds)
    assert not result.skipped
    unlimited, capped = (r.report for r in result.runs)
    assert unlimited is not None
    assert capped is not None
    assert capped.risk_vetoes > 0
    assert unlimited.risk_vetoes == 0


def test_sweep_rejects_bad_metric_and_keys(config: BacktestConfig) -> None:
    grid = ParamGrid({"strategy.fast_period": [5]})
    with pytest.raises(ConfigError, match="unknown metric"):
        run_sweep(config, grid, metric="alpha", feeds=[])
    with pytest.raises(ConfigError, match="fixed for a whole sweep"):
        run_sweep(config, ParamGrid({"simulation.seed": [1, 2]}), feeds=[])
    with pytest.raises(ConfigError, match=r"unknown parameter 'strategy\.fast_perod'"):
        run_sweep(config, ParamGrid({"strategy.fast_perod": [5]}), feeds=[])
    with pytest.raises(ConfigError, match=r"unknown parameter 'nope\.x'"):
        run_sweep(config, ParamGrid({"nope.x": [5]}), feeds=[])


def test_sweep_loads_data_itself(config: BacktestConfig) -> None:
    result = run_sweep(config, ParamGrid({"strategy.fast_period": [5]}))
    assert result.runs[0].report is not None
    assert result.runs[0].report.n_bars == 400


def test_run_tasks_reports_empty_windows(config: BacktestConfig, feeds: list[MemoryFeed]) -> None:
    late = feeds[0].bars[-1].timestamp + timedelta(days=30)
    outcomes = run_tasks(config, feeds, [Task({}, start=late, data_start=late)])
    assert outcomes[0].report is None
    assert outcomes[0].error is not None
    assert outcomes[0].error.startswith("no data:")
    assert sweep_mod._STATE is None  # the in-process state is restored


def test_run_tasks_windows_and_warmup(config: BacktestConfig, feeds: list[MemoryFeed]) -> None:
    times = timeline(feeds)
    task = Task({}, start=times[100], end=times[200], data_start=times[50], keep_series=True)
    (out,) = run_tasks(config, feeds, [task])
    assert out.report is not None
    assert out.report.n_bars == 100
    assert out.equity[0][0] == times[100]
    assert out.equity[-1][0] == times[199]
    assert len(out.pnls) == out.report.total_trades


def test_score() -> None:
    assert score(None, "sharpe_ratio") == -math.inf
    report = _report(sharpe_ratio=math.nan, max_drawdown_pct=4.0)
    assert score(report, "sharpe_ratio") == -math.inf
    assert score(report, "max_drawdown_pct") == -4.0
    assert set(METRICS) >= {"sharpe_ratio", "total_return_pct", "profit_factor"}
    assert "n_bars" not in METRICS


def test_format_table_handles_infinite_values() -> None:
    report = _report(profit_factor=math.inf, total_trades=2)
    run = SweepRun({"strategy.fast_period": None}, report)
    table = format_table([run], "profit_factor", ["strategy.fast_period"])
    header, _, row = table.splitlines()
    assert header.split()[:2] == ["fast_period", "profit_factor"]
    assert row.split()[:2] == ["null", "inf"]


# --------------------------------------------------------------------------- walk-forward


def test_fold_windows_rolling_and_anchored() -> None:
    assert fold_windows(10, 4, 2) == [(0, 4, 6), (2, 6, 8), (4, 8, 10)]
    assert fold_windows(11, 4, 2) == [(0, 4, 6), (2, 6, 8), (4, 8, 10)]  # leftover dropped
    assert fold_windows(10, 4, 2, anchored=True) == [(0, 4, 6), (0, 6, 8), (0, 8, 10)]
    assert fold_windows(5, 4, 2) == []
    with pytest.raises(ConfigError, match="at least 1 bar"):
        fold_windows(10, 0, 2)


def test_walk_forward(config: BacktestConfig, feeds: list[MemoryFeed]) -> None:
    grid = ParamGrid({"strategy.fast_period": [5, 10], "strategy.slow_period": [20, 40]})
    seen: list[tuple[int, int]] = []
    wf = run_walk_forward(
        config,
        grid,
        train_bars=160,
        test_bars=80,
        feeds=feeds,
        progress=lambda d, t: seen.append((d, t)),
    )
    times = timeline(feeds)

    assert len(wf.folds) == 3  # 160 + 3 * 80 = 400
    assert seen[-1] == (3 * 4 + 3, 3 * 4 + 3)
    for k, fold in enumerate(wf.folds):
        assert fold.train_start == times[k * 80]
        assert fold.train_end == times[k * 80 + 159]
        assert fold.test_start == times[160 + k * 80]
        assert fold.test_end == times[160 + k * 80 + 79]
        assert fold.best_params in list(grid)
        assert fold.candidates == 4
        assert fold.test_report is not None
        assert fold.test_report.n_bars == 80

    # The out-of-sample curve covers exactly the test windows.
    assert len(wf.oos_equity) == 240
    assert wf.oos_equity[0][0] == times[160]
    assert wf.oos_equity[-1][0] == times[-1]
    assert wf.oos_report.n_bars == 240
    assert wf.oos_report.final_equity == pytest.approx(wf.oos_equity[-1][1], abs=0.01)
    total = math.prod(1 + f.test_report.total_return_pct / 100 for f in wf.folds if f.test_report)
    assert wf.oos_report.total_return_pct == pytest.approx((total - 1) * 100, abs=1e-3)
    assert wf.oos_report.total_fills == sum(
        f.test_report.total_fills for f in wf.folds if f.test_report
    )

    data = wf.to_dict()
    assert data["train_bars"] == 160
    assert not data["anchored"]
    assert len(data["folds"]) == 3
    assert data["folds"][0]["test_metrics"]["n_bars"] == 80
    table = wf.table().splitlines()
    assert "test window" in table[0]
    assert table[0].endswith(f"IS {wf.metric}  OOS {wf.metric}")  # metric names in full
    assert {len(line) for line in table} == {len(table[0])}  # columns line up


def test_walk_forward_anchored_parallel(config: BacktestConfig, feeds: list[MemoryFeed]) -> None:
    grid = ParamGrid({"strategy.fast_period": [5, 10], "strategy.slow_period": [40]})
    kwargs = {"train_bars": 200, "test_bars": 100, "anchored": True, "feeds": feeds}
    serial = run_walk_forward(config, grid, **kwargs)  # type: ignore[arg-type]
    parallel = run_walk_forward(config, grid, jobs=2, **kwargs)  # type: ignore[arg-type]
    assert [f.train_start for f in serial.folds] == [serial.folds[0].train_start] * 2
    assert serial.folds == parallel.folds
    assert serial.oos_equity == parallel.oos_equity


def test_walk_forward_with_no_valid_parameters(
    config: BacktestConfig, feeds: list[MemoryFeed]
) -> None:
    grid = ParamGrid({"strategy.fast_period": [30], "strategy.slow_period": [20]})
    wf = run_walk_forward(config, grid, train_bars=200, test_bars=100, feeds=feeds)
    assert all(f.best_params is None and f.test_report is None for f in wf.folds)
    assert wf.oos_equity == ()
    assert wf.oos_report.total_return_pct == 0
    assert math.isnan(wf.efficiency)
    assert wf.to_dict()["efficiency"] is None
    assert "-" in wf.table().splitlines()[-1]


def test_walk_forward_needs_enough_data(config: BacktestConfig, feeds: list[MemoryFeed]) -> None:
    grid = ParamGrid({"strategy.fast_period": [5]})
    with pytest.raises(ConfigError, match="need at least 500 bars"):
        run_walk_forward(config, grid, train_bars=400, test_bars=100, feeds=feeds)


def test_stitch_compounds_fold_returns() -> None:
    t = [datetime(2024, 1, d) for d in range(1, 5)]
    curves = [[(t[0], 110.0), (t[1], 121.0)], [(t[2], 90.0), (t[3], 99.0)]]
    out = _stitch(100.0, curves)
    assert [round(v, 6) for _, v in out] == [110.0, 121.0, 108.9, 119.79]
    assert [ts for ts, _ in out] == t
