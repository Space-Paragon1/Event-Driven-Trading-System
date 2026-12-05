"""Storing and listing sweep / walk-forward results and runs in SQLite."""

from __future__ import annotations

import json
import math
import uuid
from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from trading.persistence.schema import connect
from trading.research.sweep import SweepResult
from trading.research.walkforward import WalkForwardResult


def save_sweep(db_path: str, result: SweepResult, config: dict[str, Any]) -> str:
    """Store a grid sweep (one row per grid point). Returns the new ``sweep_id``."""
    best = result.best
    deflated = result.deflated_sharpe
    summary = {
        "best_params": best.params if best else None,
        "runs": len(result.runs),
        "deflated_sharpe": deflated.to_dict() if deflated else None,
    }
    rows = [(None, "grid", r.params, r.report, r.error) for r in result.runs]
    return _save(db_path, "grid", result.metric, config, result.grid, summary, rows)


def save_walk_forward(db_path: str, result: WalkForwardResult, config: dict[str, Any]) -> str:
    """Store a walk-forward run: each fold's winning training and test reports."""
    summary = {
        "efficiency": None if math.isnan(result.efficiency) else result.efficiency,
        "out_of_sample": result.oos_report.to_dict(),
        "train_bars": result.train_bars,
        "test_bars": result.test_bars,
        "anchored": result.anchored,
    }
    rows: list[tuple[int | None, str, Any, Any, str | None]] = []
    for f in result.folds:
        params = f.best_params or {}
        error = None if f.best_params is not None else "no valid parameters in training window"
        rows.append((f.index, "train", params, f.train_report, error))
        if f.test_report is not None:
            rows.append((f.index, "test", params, f.test_report, None))
    return _save(db_path, "walk_forward", result.metric, config, result.grid, summary, rows)


@dataclass(frozen=True)
class StoredRun:
    """A row of the ``runs`` or ``sweeps`` table, for listings."""

    id: str
    kind: str
    created: str
    label: str
    summary: str


def list_runs(db_path: str, limit: int = 20) -> list[StoredRun]:
    """Most recent backtests, paper sessions and sweeps, newest first."""
    with closing(connect(db_path)) as conn:
        runs = conn.execute(
            "SELECT run_id, kind, started_at, symbols, strategy, report_json FROM runs "
            "ORDER BY started_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        sweeps = conn.execute(
            "SELECT sweep_id, kind, created_at, metric, summary_json FROM sweeps "
            "ORDER BY created_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
    out = []
    for run_id, kind, started, symbols, strategy, report_json in runs:
        report = json.loads(report_json) if report_json else {}
        ret = report.get("total_return_pct")
        summary = "unfinished" if ret is None else f"return {ret:+.2f}%"
        out.append(StoredRun(run_id, kind, started, f"{symbols} {strategy}", summary))
    for sweep_id, kind, created, metric, summary_json in sweeps:
        summary = json.loads(summary_json) if summary_json else {}
        best = summary.get("best_params") or summary.get("out_of_sample", {})
        out.append(StoredRun(sweep_id, kind, created, f"by {metric}", _short(best)))
    out.sort(key=lambda r: r.created, reverse=True)
    return out[:limit]


def _save(
    db_path: str,
    kind: str,
    metric: str,
    config: dict[str, Any],
    grid: dict[str, Any],
    summary: dict[str, Any],
    rows: Sequence[tuple[int | None, str, Any, Any, str | None]],
) -> str:
    sweep_id = uuid.uuid4().hex[:12]
    with closing(connect(db_path)) as conn, conn:
        conn.execute(
            "INSERT INTO sweeps (sweep_id, created_at, kind, metric, config_json, grid_json, "
            "summary_json) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                sweep_id,
                datetime.now(UTC).isoformat(timespec="seconds"),
                kind,
                metric,
                json.dumps(config, sort_keys=True),
                json.dumps(grid),
                json.dumps(summary, sort_keys=True),
            ),
        )
        conn.executemany(
            "INSERT INTO sweep_results VALUES (?, ?, ?, ?, ?, ?)",
            [
                (
                    sweep_id,
                    fold,
                    phase,
                    json.dumps(params, sort_keys=True),
                    json.dumps(report.to_dict()) if report is not None else None,
                    error,
                )
                for fold, phase, params, report, error in rows
            ],
        )
    return sweep_id


def _short(data: dict[str, Any]) -> str:
    if "total_return_pct" in data:
        return f"OOS return {data['total_return_pct']:+.2f}%"
    return ", ".join(f"{k.partition('.')[2] or k}={v}" for k, v in data.items()) or "-"
