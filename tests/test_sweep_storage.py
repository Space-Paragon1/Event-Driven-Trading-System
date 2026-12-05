"""Tests for storing sweeps and walk-forward runs, and listing stored runs."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from trading.backtest.engine import BacktestEngine
from trading.config import BacktestConfig
from trading.market_data.feed import MemoryFeed
from trading.persistence.sweeps import list_runs, save_sweep, save_walk_forward
from trading.research import ParamGrid, run_sweep, run_walk_forward
from trading.research.sweep import load_feeds


@pytest.fixture
def config() -> BacktestConfig:
    return BacktestConfig().with_overrides(
        {"simulation.n_bars": 300, "simulation.seed": 3, "persistence.enabled": False}
    )


@pytest.fixture
def feeds(config: BacktestConfig) -> list[MemoryFeed]:
    return load_feeds(config)


def _rows(db: Path, sql: str) -> list[tuple[object, ...]]:
    with closing(sqlite3.connect(db)) as conn:
        return conn.execute(sql).fetchall()


def test_save_sweep(tmp_path: Path, config: BacktestConfig, feeds: list[MemoryFeed]) -> None:
    db = tmp_path / "r.db"
    grid = ParamGrid({"strategy.fast_period": [5, 20], "strategy.slow_period": [20]})
    result = run_sweep(config, grid, feeds=feeds)
    sweep_id = save_sweep(str(db), result, config.to_dict())

    ((kind, metric, grid_json, summary_json),) = _rows(
        db, "SELECT kind, metric, grid_json, summary_json FROM sweeps"
    )
    assert (kind, metric) == ("grid", "sharpe_ratio")
    assert json.loads(grid_json) == grid.to_dict()
    summary = json.loads(summary_json)
    deflated = summary.pop("deflated_sharpe")
    assert summary == {"best_params": {"strategy.fast_period": 5, "strategy.slow_period": 20},
                       "runs": 2}  # fmt: skip
    assert set(deflated) == {"probability", "trials", "sharpe_ratio", "expected_max"}

    rows = _rows(db, "SELECT sweep_id, fold, phase, params_json, report_json, error "
                     "FROM sweep_results ORDER BY rowid")  # fmt: skip
    assert [r[0] for r in rows] == [sweep_id, sweep_id]
    assert [r[2] for r in rows] == ["grid", "grid"]
    ok, bad = rows
    assert ok[1] is None
    assert ok[5] is None
    assert json.loads(str(ok[4]))["n_bars"] == 300
    assert bad[4] is None
    assert str(bad[5]).startswith("invalid:")


def test_save_walk_forward(tmp_path: Path, config: BacktestConfig, feeds: list[MemoryFeed]) -> None:
    db = tmp_path / "r.db"
    grid = ParamGrid({"strategy.fast_period": [5, 10], "strategy.slow_period": [30]})
    wf = run_walk_forward(config, grid, train_bars=150, test_bars=75, feeds=feeds)
    save_walk_forward(str(db), wf, config.to_dict())

    ((summary_json,),) = _rows(db, "SELECT summary_json FROM sweeps WHERE kind='walk_forward'")
    summary = json.loads(summary_json)
    assert summary["train_bars"] == 150
    assert summary["test_bars"] == 75
    assert summary["out_of_sample"]["n_bars"] == 150
    phases = _rows(db, "SELECT fold, phase FROM sweep_results ORDER BY rowid")
    assert phases == [(0, "train"), (0, "test"), (1, "train"), (1, "test")]


def test_walk_forward_without_valid_folds_is_stored(
    tmp_path: Path, config: BacktestConfig, feeds: list[MemoryFeed]
) -> None:
    db = tmp_path / "r.db"
    grid = ParamGrid({"strategy.fast_period": [30], "strategy.slow_period": [20]})
    wf = run_walk_forward(config, grid, train_bars=150, test_bars=150, feeds=feeds)
    save_walk_forward(str(db), wf, config.to_dict())
    ((summary_json,),) = _rows(db, "SELECT summary_json FROM sweeps")
    assert json.loads(summary_json)["efficiency"] is None
    ((params, report, error),) = _rows(
        db, "SELECT params_json, report_json, error FROM sweep_results"
    )
    assert (params, report) == ("{}", None)
    assert error == "no valid parameters in training window"


def test_list_runs_merges_backtests_and_sweeps(
    tmp_path: Path, config: BacktestConfig, feeds: list[MemoryFeed]
) -> None:
    db = tmp_path / "r.db"
    stored = config.with_overrides({"persistence.enabled": True, "persistence.db_path": str(db)})
    run = BacktestEngine(stored, feeds=feeds).run()
    sweep = run_sweep(config, ParamGrid({"strategy.fast_period": [5]}), feeds=feeds)
    sweep_id = save_sweep(str(db), sweep, config.to_dict())
    wf = run_walk_forward(
        config, ParamGrid({"strategy.fast_period": [5]}), train_bars=150, test_bars=150,
        feeds=feeds,
    )  # fmt: skip
    wf_id = save_walk_forward(str(db), wf, config.to_dict())

    runs = list_runs(str(db))
    by_id = {r.id: r for r in runs}
    assert set(by_id) == {run.run_id, sweep_id, wf_id}
    assert by_id[run.run_id].kind == "backtest"
    assert by_id[run.run_id].label == "AAPL ma_crossover"
    assert by_id[run.run_id].summary == f"return {run.report.total_return_pct:+.2f}%"
    assert by_id[sweep_id].summary == "fast_period=5"
    assert by_id[wf_id].summary.startswith("OOS return ")
    assert [r.created for r in runs] == sorted((r.created for r in runs), reverse=True)
    assert len(list_runs(str(db), limit=2)) == 2


def test_list_runs_shows_unfinished_runs(tmp_path: Path) -> None:
    from trading.persistence.sqlite_writer import SQLiteWriter

    db = tmp_path / "r.db"
    with SQLiteWriter(str(db), "abc") as writer:
        writer.start_run(symbols=("SPY",), strategy="rsi", config={})
    (row,) = list_runs(str(db))
    assert (row.id, row.summary) == ("abc", "unfinished")
