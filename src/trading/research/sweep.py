"""Parameter sweeps: run one backtest per grid point, in parallel, and rank them."""

from __future__ import annotations

import contextlib
import logging
import math
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from trading.backtest.engine import BacktestEngine, build_feeds
from trading.config import BacktestConfig
from trading.errors import ConfigError, DataError
from trading.market_data.feed import MemoryFeed
from trading.metrics import stats
from trading.metrics.calculator import PerformanceReport
from trading.research.grid import ParamGrid, Scalar

# Metrics where a smaller value is better; every other metric is maximised.
LOWER_IS_BETTER = frozenset(
    {
        "max_drawdown_pct",
        "max_drawdown_bars",
        "annual_volatility_pct",
        "tracking_error_pct",
        "total_commission",
        "turnover",
        "risk_vetoes",
        "cancelled_orders",
    }
)
METRICS = tuple(
    name
    for name in PerformanceReport.__dataclass_fields__
    if name not in {"starting_equity", "n_bars"}
)
# Sections a grid may not touch: data is loaded once for the whole sweep.
_FROZEN_SECTIONS = ("simulation", "persistence", "visualization")

Progress = Callable[[int, int], None]


def check_metric(metric: str) -> None:
    if metric not in METRICS:
        raise ConfigError(f"unknown metric {metric!r} (choose from: {', '.join(METRICS)})")


def check_grid(grid: ParamGrid, config: BacktestConfig) -> None:
    """Reject keys that do not exist in *config* or that a sweep may not vary."""
    sections = config.to_dict()
    for key in grid.params:
        section, _, name = key.partition(".")
        if section in _FROZEN_SECTIONS:
            raise ConfigError(
                f"cannot sweep {key!r}: data and output settings are fixed for a whole sweep"
            )
        if section not in sections or name not in sections[section]:
            raise ConfigError(f"unknown parameter {key!r}")


def score(report: PerformanceReport | None, metric: str) -> float:
    """Comparable score (higher is better); ``-inf`` for a missing report."""
    if report is None:
        return -math.inf
    value = float(getattr(report, metric))
    if math.isnan(value):
        return -math.inf
    return -value if metric in LOWER_IS_BETTER else value


@dataclass(frozen=True)
class SweepRun:
    """One grid point: its parameters and either a report or why it did not run."""

    params: dict[str, Scalar]
    report: PerformanceReport | None
    error: str | None = None

    def score(self, metric: str) -> float:
        return score(self.report, metric)

    def to_dict(self) -> dict[str, Any]:
        return {
            "params": self.params,
            "metrics": self.report.to_dict() if self.report else None,
            "error": self.error,
        }


@dataclass(frozen=True)
class SweepResult:
    """Every run of a sweep, ranked by ``metric``."""

    metric: str
    grid: dict[str, list[Any]]
    runs: tuple[SweepRun, ...]
    periods_per_year: float = 252.0  # to take the Sharpe ratios back to one bar

    @property
    def deflated_sharpe(self) -> DeflatedSharpe | None:
        """How likely the best run's true Sharpe ratio is above zero, given how many were tried.

        Every completed run counts as a trial. Similar parameter values make
        correlated trials, fewer in effect than counted, so the correction
        errs on the strict side.
        """
        best = self.best
        if best is None or best.report is None:
            return None
        root = math.sqrt(self.periods_per_year)
        trials = [r.report.sharpe_ratio / root for r in self.runs if r.report is not None]
        report = best.report
        sharpe = report.sharpe_ratio / root
        return DeflatedSharpe(
            probability=stats.deflated_sharpe_ratio(
                sharpe, report.n_bars, report.skewness, report.kurtosis, trials
            ),
            trials=len(trials),
            sharpe_ratio=report.sharpe_ratio,
            expected_max=stats.expected_max_sharpe(trials) * root,
        )

    def ranked(self) -> list[SweepRun]:
        """Runs that completed, best first (ties keep grid order)."""
        ok = [r for r in self.runs if r.report is not None]
        return sorted(ok, key=lambda r: r.score(self.metric), reverse=True)

    @property
    def best(self) -> SweepRun | None:
        ranked = self.ranked()
        return ranked[0] if ranked else None

    @property
    def skipped(self) -> list[SweepRun]:
        return [r for r in self.runs if r.report is None]

    def table(self, top: int = 10) -> str:
        return format_table(self.ranked()[:top], self.metric, list(self.grid))

    def to_dict(self) -> dict[str, Any]:
        best = self.best
        deflated = self.deflated_sharpe
        return {
            "metric": self.metric,
            "grid": self.grid,
            "best": best.to_dict() if best else None,
            "deflated_sharpe": deflated.to_dict() if deflated else None,
            "runs": [r.to_dict() for r in self.runs],
        }


@dataclass(frozen=True)
class DeflatedSharpe:
    """The deflated Sharpe ratio of a sweep's best run (Bailey and López de Prado, 2014)."""

    probability: float  # that the true Sharpe ratio is above zero; nan if undefined
    trials: int
    sharpe_ratio: float  # the best run's, annualised
    expected_max: float  # the best Sharpe ratio luck alone would reach in as many trials

    def to_dict(self) -> dict[str, float | int | None]:
        return {
            "probability": None if math.isnan(self.probability) else round(self.probability, 4),
            "trials": self.trials,
            "sharpe_ratio": self.sharpe_ratio,
            "expected_max": round(self.expected_max, 4),
        }

    def __str__(self) -> str:
        p = "n/a" if math.isnan(self.probability) else f"{self.probability:.2f}"
        trials = f"{self.trials} trial{'s' if self.trials != 1 else ''}"
        first = (
            f"Deflated Sharpe ratio: {p}, the probability that the best run's true Sharpe ratio "
            f"is above zero after {trials}."
        )
        second = (
            f"Its Sharpe ratio is {self.sharpe_ratio:.3f}; luck alone would be expected to "
            f"reach {self.expected_max:.3f}."
        )
        return f"{first}\n{second}"


# --------------------------------------------------------------------------- execution


@dataclass(frozen=True)
class Task:
    """One backtest to run against the sweep's preloaded data."""

    params: dict[str, Scalar]
    start: datetime | None = None  # first timestamp that counts
    end: datetime | None = None  # exclusive
    data_start: datetime | None = None  # earlier data warms up indicators
    keep_series: bool = False


@dataclass(frozen=True)
class Outcome:
    report: PerformanceReport | None
    error: str | None = None
    equity: tuple[tuple[datetime, float], ...] = ()
    pnls: tuple[float, ...] = field(default=())
    benchmark: tuple[float, ...] = ()  # the buy and hold at the start and at each equity point


_STATE: tuple[BacktestConfig, list[MemoryFeed]] | None = None


def _init_worker(config: BacktestConfig, feeds: list[MemoryFeed]) -> None:
    global _STATE  # noqa: PLW0603 - per-process state set once by the pool initializer
    _STATE = (config, feeds)
    _quiet_logging()


def _execute(task: Task) -> Outcome:
    assert _STATE is not None, "worker not initialised"
    base, feeds = _STATE
    try:
        cfg = base.with_overrides(task.params, skip_none=False)
    except ConfigError as exc:
        return Outcome(None, f"invalid: {exc}")
    window = [f.window(task.data_start, task.end) for f in feeds]
    try:
        result = BacktestEngine(cfg, feeds=window, warmup_until=task.start).run()
    except DataError as exc:
        return Outcome(None, f"no data: {exc}")
    if not task.keep_series:
        return Outcome(result.report)
    pnls = tuple(t.pnl for t in result.trades)
    return Outcome(result.report, None, result.equity_curve, pnls, result.benchmark_curve)


def run_tasks(
    config: BacktestConfig,
    feeds: Sequence[MemoryFeed],
    tasks: Sequence[Task],
    *,
    jobs: int = 1,
    progress: Progress | None = None,
) -> list[Outcome]:
    """Run *tasks* against *feeds*, in order, on up to *jobs* processes."""
    feeds = list(feeds)
    results: list[Outcome] = []
    if jobs <= 1 or len(tasks) <= 1:
        global _STATE  # noqa: PLW0603
        previous = _STATE
        with _quiet_logging_ctx():
            _STATE = (config, feeds)
            try:
                for task in tasks:
                    results.append(_execute(task))
                    if progress:
                        progress(len(results), len(tasks))
            finally:
                _STATE = previous
        return results

    chunk = max(1, len(tasks) // (jobs * 4))
    with ProcessPoolExecutor(
        max_workers=jobs, initializer=_init_worker, initargs=(config, feeds)
    ) as pool:
        for outcome in pool.map(_execute, tasks, chunksize=chunk):
            results.append(outcome)
            if progress:
                progress(len(results), len(tasks))
    return results


def load_feeds(config: BacktestConfig) -> list[MemoryFeed]:
    """Read every configured feed into memory once."""
    return [MemoryFeed.load(feed) for feed in build_feeds(config)]


def run_sweep(
    config: BacktestConfig,
    grid: ParamGrid,
    *,
    metric: str = "sharpe_ratio",
    jobs: int = 1,
    feeds: Sequence[MemoryFeed] | None = None,
    progress: Progress | None = None,
) -> SweepResult:
    """Backtest every point of *grid* on the same data and rank the results.

    Combinations the config rejects (e.g. ``fast_period >= slow_period``)
    are recorded as skipped rather than aborting the sweep.

    Args:
        config:   Base configuration; grid values override it.
        grid:     Parameters to vary. ``simulation.*`` keys are not allowed.
        metric:   :class:`PerformanceReport` field to rank by.
        jobs:     Worker processes (1 = run in this process).
        feeds:    Preloaded data (defaults to loading ``config``'s feeds once).
        progress: Called with ``(done, total)`` after each run.
    """
    check_metric(metric)
    check_grid(grid, config)
    base = config.with_overrides({"persistence.enabled": False, "metrics.bootstrap": 0})
    data = list(feeds) if feeds is not None else load_feeds(config)
    params = list(grid)
    outcomes = run_tasks(base, data, [Task(p) for p in params], jobs=jobs, progress=progress)
    runs = tuple(SweepRun(p, o.report, o.error) for p, o in zip(params, outcomes, strict=True))
    return SweepResult(
        metric=metric, grid=grid.to_dict(), runs=runs, periods_per_year=config.periods_per_year
    )


# --------------------------------------------------------------------------- formatting


def format_table(runs: Sequence[SweepRun], metric: str, keys: Sequence[str]) -> str:
    """Fixed-width table of runs: parameters, then key metrics."""
    columns = [
        ("return %", "total_return_pct", "{:+.2f}"),
        ("sharpe", "sharpe_ratio", "{:.3f}"),
        ("max dd %", "max_drawdown_pct", "{:.2f}"),
        ("trades", "total_trades", "{}"),
    ]
    if metric not in {c[1] for c in columns}:
        columns.insert(0, (metric, metric, "{:.4g}"))
    short = [k.partition(".")[2] or k for k in keys]
    widths = [max(len(s), 6) for s in short]
    header = "  ".join(f"{s:>{w}}" for s, w in zip(short, widths, strict=True))
    header += "  " + "  ".join(f"{label:>9}" for label, _, _ in columns)
    lines = [header, "-" * len(header)]
    for run in runs:
        assert run.report is not None
        cells = [f"{_fmt(run.params[k]):>{w}}" for k, w in zip(keys, widths, strict=True)]
        cells += [f"{_fmt_metric(run.report, attr, fmt):>9}" for _, attr, fmt in columns]
        lines.append("  ".join(cells))
    return "\n".join(lines)


def _fmt(value: Scalar) -> str:
    return "null" if value is None else str(value)


def _fmt_metric(report: PerformanceReport, attr: str, fmt: str) -> str:
    value = getattr(report, attr)
    if isinstance(value, float) and math.isinf(value):
        return "inf" if value > 0 else "-inf"
    return fmt.format(value)


def _quiet_logging() -> None:
    logging.getLogger("trading").setLevel(logging.WARNING)
    logging.getLogger("trading.events").setLevel(logging.ERROR)


@contextlib.contextmanager
def _quiet_logging_ctx() -> Iterator[None]:
    loggers = [logging.getLogger("trading"), logging.getLogger("trading.events")]
    levels = [lg.level for lg in loggers]
    _quiet_logging()
    try:
        yield
    finally:
        for lg, level in zip(loggers, levels, strict=True):
            lg.setLevel(level)
