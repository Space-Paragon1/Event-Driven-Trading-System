"""Walk-forward validation: tune on one window, test on the next, repeat."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from trading.config import BacktestConfig
from trading.errors import ConfigError
from trading.market_data.feed import MemoryFeed, timeline
from trading.metrics import stats
from trading.metrics.bootstrap import ConfidenceIntervals, bootstrap
from trading.metrics.calculator import PerformanceReport
from trading.research.grid import ParamGrid, Scalar
from trading.research.sweep import (
    Outcome,
    Progress,
    Task,
    check_grid,
    check_metric,
    load_feeds,
    run_tasks,
    score,
)


@dataclass(frozen=True)
class Fold:
    """One train/test split and what happened in it."""

    index: int
    train_start: datetime
    train_end: datetime  # last training timestamp (inclusive)
    test_start: datetime
    test_end: datetime  # last test timestamp (inclusive)
    best_params: dict[str, Scalar] | None
    train_report: PerformanceReport | None
    test_report: PerformanceReport | None
    candidates: int  # grid points that ran on the training window

    def to_dict(self, metric: str) -> dict[str, Any]:
        return {
            "fold": self.index,
            "train": [self.train_start.isoformat(), self.train_end.isoformat()],
            "test": [self.test_start.isoformat(), self.test_end.isoformat()],
            "best_params": self.best_params,
            "train_score": _value(self.train_report, metric),
            "test_score": _value(self.test_report, metric),
            "test_metrics": self.test_report.to_dict() if self.test_report else None,
        }


@dataclass(frozen=True)
class WalkForwardResult:
    """Every fold plus the stitched out-of-sample performance."""

    metric: str
    grid: dict[str, list[Any]]
    train_bars: int
    test_bars: int
    anchored: bool
    folds: tuple[Fold, ...]
    oos_equity: tuple[tuple[datetime, float], ...]
    oos_report: PerformanceReport
    efficiency: float  # out-of-sample CAGR / mean in-sample CAGR
    oos_confidence: ConfidenceIntervals | None = None  # with metrics.bootstrap

    def table(self) -> str:
        keys = list(self.grid)
        short = [k.partition(".")[2] or k for k in keys]
        is_label, oos_label = f"IS {self.metric}", f"OOS {self.metric}"
        w_is, w_oos = max(13, len(is_label)), max(14, len(oos_label))
        head = f"{'fold':>4}  {'test window':<23}  " + "  ".join(f"{s:>12}" for s in short)
        head += f"  {is_label:>{w_is}}  {oos_label:>{w_oos}}"
        lines = [head, "-" * len(head)]
        for f in self.folds:
            window = f"{f.test_start:%Y-%m-%d}..{f.test_end:%Y-%m-%d}"
            params = f.best_params or {}
            cells = "  ".join(f"{_fmt(params.get(k, '-')):>12}" for k in keys)
            lines.append(
                f"{f.index:>4}  {window:<23}  {cells}  "
                f"{_fmt_num(_value(f.train_report, self.metric)):>{w_is}}  "
                f"{_fmt_num(_value(f.test_report, self.metric)):>{w_oos}}"
            )
        return "\n".join(lines)

    def to_dict(self) -> dict[str, Any]:
        return {
            "metric": self.metric,
            "grid": self.grid,
            "train_bars": self.train_bars,
            "test_bars": self.test_bars,
            "anchored": self.anchored,
            "efficiency": None if math.isnan(self.efficiency) else round(self.efficiency, 4),
            "out_of_sample": self.oos_report.to_dict(),
            **(
                {"out_of_sample_confidence": self.oos_confidence.to_dict()}
                if self.oos_confidence
                else {}
            ),
            "folds": [f.to_dict(self.metric) for f in self.folds],
        }


def fold_windows(
    n: int, train_bars: int, test_bars: int, anchored: bool = False
) -> list[tuple[int, int, int]]:
    """``(train_lo, train_hi, test_hi)`` index triples over a timeline of *n* bars.

    Training covers ``[train_lo, train_hi)`` and testing ``[train_hi, test_hi)``.
    Successive test windows are adjacent and never overlap. A rolling
    training window keeps its length; an anchored one always starts at 0.
    """
    if train_bars < 1 or test_bars < 1:
        raise ConfigError("train and test windows must each be at least 1 bar")
    windows = []
    k = 0
    while (train_hi := train_bars + k * test_bars) + test_bars <= n:
        train_lo = 0 if anchored else k * test_bars
        windows.append((train_lo, train_hi, train_hi + test_bars))
        k += 1
    return windows


def run_walk_forward(
    config: BacktestConfig,
    grid: ParamGrid,
    *,
    train_bars: int,
    test_bars: int,
    anchored: bool = False,
    metric: str = "sharpe_ratio",
    jobs: int = 1,
    feeds: Sequence[MemoryFeed] | None = None,
    progress: Progress | None = None,
) -> WalkForwardResult:
    """Walk-forward optimisation.

    For each fold, every grid point is backtested on the training window and
    the best by *metric* is run once on the following test window. Test runs
    replay the training window first as warm-up, so indicators start warm
    but no trade happens before the test window. The test windows are then
    chained into one out-of-sample equity curve.

    Raises:
        ConfigError: if the data is too short for a single fold.
    """
    check_metric(metric)
    check_grid(grid, config)
    base = config.with_overrides({"persistence.enabled": False, "metrics.bootstrap": 0})
    data = list(feeds) if feeds is not None else load_feeds(config)
    times = timeline(data)
    windows = fold_windows(len(times), train_bars, test_bars, anchored)
    if not windows:
        raise ConfigError(
            f"need at least {train_bars + test_bars} bars for one fold "
            f"(train {train_bars} + test {test_bars}); the data has {len(times)}"
        )

    def end_of(i: int) -> datetime | None:
        return times[i] if i < len(times) else None

    params = list(grid)
    train_tasks = [
        Task(p, start=times[lo], end=times[hi], data_start=times[lo])
        for lo, hi, _ in windows
        for p in params
    ]
    total = len(train_tasks) + len(windows)
    train_out = run_tasks(base, data, train_tasks, jobs=jobs, progress=_offset(progress, 0, total))

    best: list[tuple[dict[str, Scalar], Outcome] | None] = []
    for k in range(len(windows)):
        chunk = list(zip(params, train_out[k * len(params) : (k + 1) * len(params)], strict=True))
        ok = [(p, o) for p, o in chunk if o.report is not None]
        best.append(max(ok, key=lambda po: score(po[1].report, metric)) if ok else None)

    test_tasks = [
        Task(b[0], start=times[hi], end=end_of(test_hi), data_start=times[lo], keep_series=True)
        for (lo, hi, test_hi), b in zip(windows, best, strict=True)
        if b is not None
    ]
    test_iter = iter(
        run_tasks(
            base,
            data,
            test_tasks,
            jobs=jobs,
            progress=_offset(progress, len(train_tasks), total),
        )
    )

    folds: list[Fold] = []
    tests: list[Outcome] = []
    for k, ((lo, hi, test_hi), b) in enumerate(zip(windows, best, strict=True)):
        test = next(test_iter) if b is not None else None
        if test is not None:
            tests.append(test)
        folds.append(
            Fold(
                index=k,
                train_start=times[lo],
                train_end=times[hi - 1],
                test_start=times[hi],
                test_end=times[test_hi - 1],
                best_params=b[0] if b else None,
                train_report=b[1].report if b else None,
                test_report=test.report if test else None,
                candidates=sum(
                    1 for o in train_out[k * len(params) : (k + 1) * len(params)] if o.report
                ),
            )
        )

    cash = config.portfolio.starting_cash
    oos_equity = _stitch(cash, [t.equity for t in tests])
    oos_report = _combine(cash, config, oos_equity, tests)
    in_sample = [f.train_report.cagr_pct for f in folds if f.train_report and f.test_report]
    is_cagr = math.fsum(in_sample) / len(in_sample) if in_sample else math.nan
    efficiency = oos_report.cagr_pct / is_cagr if is_cagr and is_cagr > 0 else math.nan
    m = config.metrics
    oos_confidence = (
        bootstrap(
            [cash, *(e for _, e in oos_equity)],
            config.periods_per_year,
            m.risk_free_rate,
            resamples=m.bootstrap,
            confidence=m.confidence,
            block=m.bootstrap_block,
        )
        if m.bootstrap
        else None
    )

    return WalkForwardResult(
        metric=metric,
        grid=grid.to_dict(),
        train_bars=train_bars,
        test_bars=test_bars,
        anchored=anchored,
        folds=tuple(folds),
        oos_equity=tuple(oos_equity),
        oos_report=oos_report,
        efficiency=efficiency,
        oos_confidence=oos_confidence,
    )


# --------------------------------------------------------------------------- helpers


def _stitch(
    start: float, curves: Sequence[Sequence[tuple[datetime, float]]]
) -> list[tuple[datetime, float]]:
    """Chain per-fold equity curves (each starting from *start*) by compounding returns."""
    out: list[tuple[datetime, float]] = []
    level = start
    for curve in curves:
        prev = start
        for t, equity in curve:
            level *= equity / prev if prev else 1.0
            prev = equity
            out.append((t, level))
    return out


def _combine(
    start: float,
    config: BacktestConfig,
    equity_curve: Sequence[tuple[datetime, float]],
    tests: Sequence[Outcome],
) -> PerformanceReport:
    """A :class:`PerformanceReport` for the stitched out-of-sample period."""
    reports = [t.report for t in tests if t.report is not None]
    equity = [start, *(e for _, e in equity_curve)]
    ppy = config.periods_per_year
    rf = config.metrics.risk_free_rate
    returns = stats.simple_returns(equity)
    # Each test window's benchmark restarts at 1.0, as its equity restarts at *start*.
    bench = [r for t in tests for r in stats.simple_returns(t.benchmark)]
    cagr = stats.cagr(equity, ppy)
    depth, bars = stats.max_drawdown(equity)
    pnls = [p for t in tests for p in t.pnls]
    n_bars = len(equity_curve)
    benchmark = math.prod(1 + r.benchmark_return_pct / 100 for r in reports) - 1
    exposed = math.fsum(r.exposure_pct * r.n_bars for r in reports)
    return PerformanceReport(
        starting_equity=round(start, 2),
        final_equity=round(equity[-1], 2),
        n_bars=n_bars,
        total_return_pct=round(stats.total_return(equity) * 100, 4),
        cagr_pct=round(cagr * 100, 4),
        annual_volatility_pct=round(stats.annualized_volatility(returns, ppy) * 100, 4),
        sharpe_ratio=round(stats.sharpe_ratio(returns, ppy, rf), 4),
        sortino_ratio=round(stats.sortino_ratio(returns, ppy, rf), 4),
        max_drawdown_pct=round(depth * 100, 4),
        max_drawdown_bars=bars,
        calmar_ratio=round(stats.calmar_ratio(cagr, depth), 4),
        benchmark_return_pct=round(benchmark * 100, 4),
        total_trades=len(pnls),
        win_rate_pct=round(sum(p > 0 for p in pnls) / len(pnls) * 100, 4) if pnls else 0.0,
        profit_factor=round(stats.profit_factor(pnls), 4),
        avg_trade_pnl=round(math.fsum(pnls) / len(pnls), 2) if pnls else 0.0,
        total_fills=sum(r.total_fills for r in reports),
        total_commission=round(math.fsum(r.total_commission for r in reports), 2),
        exposure_pct=round(exposed / n_bars, 4) if n_bars else 0.0,
        turnover=round(math.fsum(r.turnover for r in reports), 4),
        risk_vetoes=sum(r.risk_vetoes for r in reports),
        cancelled_orders=sum(r.cancelled_orders for r in reports),
        alpha_pct=round(stats.alpha(returns, bench, ppy, rf) * 100, 4),
        beta=round(stats.beta(returns, bench), 4),
        information_ratio=round(stats.information_ratio(returns, bench, ppy), 4),
        tracking_error_pct=round(stats.tracking_error(returns, bench, ppy) * 100, 4),
        skewness=round(stats.skewness(returns), 4),
        kurtosis=round(stats.kurtosis(returns), 4),
    )


def _offset(progress: Progress | None, done: int, total: int) -> Progress | None:
    if progress is None:
        return None
    return lambda n, _: progress(done + n, total)


def _value(report: PerformanceReport | None, metric: str) -> float | None:
    if report is None:
        return None
    value = float(getattr(report, metric))
    return None if math.isinf(value) or math.isnan(value) else value


def _fmt(value: object) -> str:
    return "null" if value is None else str(value)


def _fmt_num(value: float | None) -> str:
    return "-" if value is None else f"{value:.3f}"
