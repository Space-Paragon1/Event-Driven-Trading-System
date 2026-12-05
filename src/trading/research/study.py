"""A reproducible study: every strategy walked forward on the same data, written up as a report.

A study is a YAML file: a base config, the walk-forward windows, and the
strategies to test, each with its own overrides and parameter grid::

    title: Walk-forward study of the built-in strategies
    base:                       # a backtest config, shared by every strategy
      simulation: {symbols: [SPY, TLT], data_source: yfinance, start: "2010-01-01",
                   end: "2025-01-01", cache_dir: data/cache}
    walk_forward: {train_bars: 756, test_bars: 252, metric: sharpe_ratio}
    strategies:
      buy_and_hold: {}          # no grid: one fixed configuration
      ma_crossover:
        grid: {strategy.fast_period: [10, 20], strategy.slow_period: [100, 200]}
      pairs:
        overrides: {simulation.symbols: [EWA, EWC], order_manager.allow_short: true}
        grid: {strategy.entry_z: [1.5, 2.0]}

Each strategy is walked forward (the result that counts) and also swept
over the whole period, to show what fitting all of the data would have
claimed and how much of it the deflated Sharpe ratio believes.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

import yaml

from trading.config import BacktestConfig
from trading.errors import ConfigError
from trading.market_data.cache import BarCache
from trading.metrics.calculator import PerformanceReport
from trading.research.grid import ParamGrid
from trading.research.sweep import SweepResult, load_feeds, run_sweep
from trading.research.walkforward import WalkForwardResult, run_walk_forward

_KEYS = {"title", "base", "walk_forward", "strategies"}
_WF_KEYS = {"train_bars", "test_bars", "metric", "anchored"}
_ARM_KEYS = {"type", "overrides", "grid"}


@dataclass(frozen=True)
class Arm:
    """One strategy of a study: its full config and the grid it is tuned over."""

    name: str
    config: BacktestConfig
    grid: ParamGrid


@dataclass(frozen=True)
class StudySpec:
    title: str
    arms: tuple[Arm, ...]
    train_bars: int
    test_bars: int
    metric: str = "sharpe_ratio"
    anchored: bool = False
    source: str | None = None  # the file it came from

    @classmethod
    def from_yaml(cls, path: str | Path) -> StudySpec:
        try:
            data = yaml.safe_load(Path(path).read_text())
        except OSError as exc:
            raise ConfigError(f"cannot read study {path}: {exc.strerror}") from exc
        except yaml.YAMLError as exc:
            raise ConfigError(f"{path}: invalid YAML: {exc}") from exc
        return cls.from_dict(data, source=str(path))

    @classmethod
    def from_dict(cls, data: Any, source: str | None = None) -> StudySpec:
        if not isinstance(data, Mapping):
            raise ConfigError("a study must be a mapping")
        _known(data, _KEYS, "study")
        base = BacktestConfig.from_dict(_mapping(data.get("base"), "base"))
        wf = _mapping(data.get("walk_forward"), "walk_forward")
        _known(wf, _WF_KEYS, "walk_forward")
        for key in ("train_bars", "test_bars"):
            if not isinstance(wf.get(key), int) or wf[key] < 1:
                raise ConfigError(f"walk_forward.{key}: a positive number of bars is required")
        strategies = _mapping(data.get("strategies"), "strategies")
        if not strategies:
            raise ConfigError("strategies: list at least one strategy")
        arms = tuple(_arm(str(name), spec, base) for name, spec in strategies.items())
        return cls(
            title=str(data.get("title") or "Walk-forward study"),
            arms=arms,
            train_bars=wf["train_bars"],
            test_bars=wf["test_bars"],
            metric=str(wf.get("metric", "sharpe_ratio")),
            anchored=bool(wf.get("anchored", False)),
            source=source,
        )


def _arm(name: str, spec: Any, base: BacktestConfig) -> Arm:
    spec = _mapping(spec, f"strategies.{name}")
    _known(spec, _ARM_KEYS, f"strategies.{name}")
    kind = str(spec.get("type", name))
    overrides = {"strategy.type": kind, **_mapping(spec.get("overrides"), f"{name}.overrides")}
    config = base.with_overrides(overrides, skip_none=False)
    grid_spec = _mapping(spec.get("grid"), f"{name}.grid") or {"strategy.type": [kind]}
    values = {}
    for key, value in grid_spec.items():
        values[str(key)] = list(value) if isinstance(value, list) else [value]
    return Arm(name, config, ParamGrid(values))


def _mapping(value: Any, where: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ConfigError(f"{where}: expected a mapping")
    return dict(value)


def _known(data: Mapping[str, Any], keys: set[str], where: str) -> None:
    unknown = sorted(set(data) - keys)
    if unknown:
        raise ConfigError(f"{where}: unknown key(s) {', '.join(unknown)}")


# --------------------------------------------------------------------------- running


@dataclass(frozen=True)
class ArmResult:
    arm: Arm
    walk_forward: WalkForwardResult
    sweep: SweepResult  # every combination over the whole period

    @property
    def oos(self) -> PerformanceReport:
        return self.walk_forward.oos_report


@dataclass(frozen=True)
class DataFile:
    symbol: str
    name: str
    sha256: str


@dataclass(frozen=True)
class Study:
    spec: StudySpec
    results: tuple[ArmResult, ...]
    data: tuple[DataFile, ...]
    built: date

    def table(self) -> str:
        """Plain-text summary of the out-of-sample results."""
        head = f"{'strategy':<20}{'CAGR %':>9}{'Sharpe':>9}{'95 % CI':>18}{'max dd %':>10}"
        lines = [head, "-" * len(head)]
        for r in self.results:
            o = r.oos
            lines.append(
                f"{r.arm.name:<20}{o.cagr_pct:>+9.2f}{o.sharpe_ratio:>9.3f}"
                f"{_ci(r):>18}{o.max_drawdown_pct:>10.2f}"
            )
        return "\n".join(lines)


Progress = Callable[[str], None]


def run_study(spec: StudySpec, *, jobs: int = 1, progress: Progress | None = None) -> Study:
    """Walk every strategy of *spec* forward, and sweep it over the whole period."""
    results = []
    for arm in spec.arms:
        if progress is not None:
            progress(arm.name)
        feeds = load_feeds(arm.config)
        wf = run_walk_forward(arm.config, arm.grid, train_bars=spec.train_bars,
                              test_bars=spec.test_bars, anchored=spec.anchored,
                              metric=spec.metric, jobs=jobs, feeds=feeds)  # fmt: skip
        sweep = run_sweep(arm.config, arm.grid, metric=spec.metric, jobs=jobs, feeds=feeds)
        results.append(ArmResult(arm, wf, sweep))
    return Study(spec, tuple(results), _data_files(spec), date.today())


def _data_files(spec: StudySpec) -> tuple[DataFile, ...]:
    """The cached downloads the study read, with their checksums."""
    seen: dict[str, DataFile] = {}
    for arm in spec.arms:
        sim = arm.config.simulation
        if sim.data_source != "yfinance" or not sim.cache_dir:
            continue
        cache = BarCache(sim.cache_dir)
        for symbol in sim.symbols:
            path = cache.path(symbol, sim.interval, sim.start, sim.end)
            checksum = path.with_name(path.name + ".sha256")
            if path.name not in seen and checksum.exists():
                digest = checksum.read_text().split()[0]
                seen[path.name] = DataFile(symbol, path.name, digest)
    return tuple(seen.values())


# --------------------------------------------------------------------------- the report


def write_report(study: Study, out_dir: str | Path) -> Path:
    """Write ``README.md`` (and ``equity.png`` with matplotlib) to *out_dir*; the README."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    chart = _plot(study, out / "equity.png")
    path = out / "README.md"
    path.write_text(markdown(study, chart="equity.png" if chart else None))
    return path


def markdown(study: Study, chart: str | None = None) -> str:
    spec = study.spec
    first = spec.arms[0].config
    lines = [f"# {spec.title}", ""]
    rebuild = f"`trading study {spec.source}`" if spec.source else "`trading study`"
    lines += [
        f"Built on {study.built.isoformat()} by {rebuild}. Every number below comes from that "
        "command; nothing is edited by hand. Rebuild it with `make research`.",
        "",
        "## Setup",
        "",
        *_setup(spec, first),
        "",
        "## Out-of-sample results",
        "",
        "Each strategy's test windows, chained, after costs. The confidence interval is a "
        "stationary bootstrap of the out-of-sample returns. Alpha, beta and the information "
        "ratio are against an equal-weight buy and hold of the strategy's own symbols.",
        "",
        "| Strategy | CAGR | Sharpe | Sharpe 95 % CI | Max drawdown | Alpha | Beta | "
        "Information ratio | Fills | WF efficiency |",
        "|---|--:|--:|--:|--:|--:|--:|--:|--:|--:|",
    ]
    for r in study.results:
        o, wf = r.oos, r.walk_forward
        eff = "n/a" if math.isnan(wf.efficiency) else f"{wf.efficiency:.2f}"
        lines.append(
            f"| `{r.arm.name}` | {o.cagr_pct:+.2f} % | {o.sharpe_ratio:.2f} | {_ci(r)} | "
            f"{o.max_drawdown_pct:.1f} % | {o.alpha_pct:+.2f} % | {o.beta:.2f} | "
            f"{o.information_ratio:.2f} | {o.total_fills} | {eff} |"
        )
    if chart:
        lines += ["", f"![Out-of-sample equity of every strategy]({chart})"]
    lines += ["", "## Findings", "", *_findings(study), ""]
    lines += [
        "## Fitting the whole period instead",
        "",
        "A single sweep over all the data picks the parameters with the best in-sample "
        f"{spec.metric}. The deflated Sharpe ratio is the probability that the winner's true "
        "Sharpe ratio is above zero, given how many combinations were tried; compare its "
        "in-sample Sharpe ratio with what walking forward delivered.",
        "",
        "| Strategy | Combinations | Best parameters | In-sample Sharpe | Deflated Sharpe | "
        "Out-of-sample Sharpe |",
        "|---|--:|---|--:|--:|--:|",
    ]
    for r in study.results:
        best, deflated = r.sweep.best, r.sweep.deflated_sharpe
        params = ", ".join(f"`{k}={v}`" for k, v in best.params.items()) if best else "-"
        is_sharpe = f"{best.report.sharpe_ratio:.2f}" if best and best.report else "-"
        dsr = _probability(deflated.probability) if deflated else "n/a"
        lines.append(
            f"| `{r.arm.name}` | {len(r.sweep.runs)} | {params} | {is_sharpe} | {dsr} | "
            f"{r.oos.sharpe_ratio:.2f} |"
        )
    lines += ["", "## Each strategy", ""]
    for r in study.results:
        grid = ", ".join(f"`{k}` {v}" for k, v in r.arm.grid.params.items())
        lines += [f"### `{r.arm.name}`", "", f"Grid: {grid}.", "", "```text"]
        lines += [r.walk_forward.table(), "```", ""]
    if study.data:
        lines += ["## Data", "", "| Symbol | File | SHA-256 |", "|---|---|---|"]
        lines += [f"| {d.symbol} | `{d.name}` | `{d.sha256}` |" for d in study.data]
        lines += [
            "",
            "A rebuild that downloads afresh may get revised prices (Yahoo adjusts its history "
            "for every dividend), and then different checksums and numbers. With the files "
            "above in the cache, it reruns offline and reproduces this report.",
            "",
        ]
    lines += ["## Caveats", "", *_CAVEATS, ""]
    return "\n".join(lines)


_CAVEATS = (
    "- **One history.** A decade or two holds a few market regimes, not a distribution of "
    "them. The intervals above measure noise within this history, not the chance it repeats.",
    "- **Chosen today.** The ETFs were picked knowing they still trade; a fund that closed "
    "would not be here.",
    "- **Modelled costs.** Fills are simulated from daily bars at the next open, with the "
    "costs in the setup. Real fills differ; `trading compare` measures by how much.",
    "- **Small grids.** Each strategy is tuned over a handful of values. A wider search "
    "would fit the training windows better and, most likely, the test windows no better.",
    "- **Idle cash.** Unless the setup says otherwise, cash earns nothing, which understates "
    "strategies that spend time out of the market by the interest they would have earned.",
)


def _setup(spec: StudySpec, cfg: BacktestConfig) -> list[str]:
    sim, ex, pf, om = cfg.simulation, cfg.execution, cfg.portfolio, cfg.order_manager
    if sim.data_source == "yfinance":
        data = (
            f"Yahoo Finance bars (`{sim.interval}`, split- and dividend-adjusted) from "
            f"{sim.start} to {sim.end}, end exclusive"
        )
    else:
        data = f"{sim.data_source} data"
    mode = "anchored (growing)" if spec.anchored else "rolling"
    symbols = ", ".join(sim.symbols)
    costs = (
        f"commission ${ex.commission_per_share:g} a share (at least ${ex.commission_min:g} a "
        f"fill), {ex.slippage_bps:g} bp of slippage plus half of a {ex.spread_bps:g} bp spread, "
        f"and square-root market impact with a coefficient of {ex.impact:g}"
    )
    lines = [
        f"- **Data:** {data}. Symbols: {symbols}"
        + (" (strategies may override them, as noted below)." if _overridden(spec) else "."),
        f"- **Walk-forward:** {mode} windows, {spec.train_bars} bars to train, {spec.test_bars} "
        f"to test; the {spec.metric} of each training window picks the parameters.",
        f"- **Costs:** {costs}. Short positions pay {pf.borrow_rate_pct:g} % a year to "
        "borrow; cash earns "
        f"{pf.interest_rate_pct:g} %.",
        f"- **Account:** ${pf.starting_cash:,.0f}, sizing `{om.sizing}`"
        + (f" at {om.percent_equity:g} % of equity a position" if om.sizing == "percent" else "")
        + (f", buying power {pf.margin_multiplier:g}x equity" if pf.margin_multiplier else "")
        + (
            f", gross exposure capped at {cfg.risk.max_gross_leverage:g}x"
            if cfg.risk.max_gross_leverage
            else ""
        )
        + ".",
    ]
    for arm in spec.arms:
        changes = _changes(cfg, arm.config)
        if changes:
            lines.append(f"- **`{arm.name}`:** {changes}.")
    return lines


def _overridden(spec: StudySpec) -> bool:
    base = spec.arms[0].config.simulation.symbols
    return any(a.config.simulation.symbols != base for a in spec.arms)


def _changes(base: BacktestConfig, cfg: BacktestConfig) -> str:
    """The settings *cfg* changes from *base*, the strategy type aside."""
    a, b = base.to_dict(), cfg.to_dict()
    out = []
    for section, values in b.items():
        for key, value in values.items():
            if section == "strategy" and key == "type":
                continue
            if a.get(section, {}).get(key) != value:
                out.append(f"`{section}.{key}: {_yaml(value)}`")
    return ", ".join(out)


def _yaml(value: Any) -> str:
    if isinstance(value, list | tuple):
        return "[" + ", ".join(str(v) for v in value) + "]"
    if isinstance(value, bool):
        return str(value).lower()
    return "null" if value is None else str(value)


def _probability(p: float) -> str:
    if math.isnan(p):
        return "n/a"
    return "> 0.99" if p > 0.99 else "< 0.01" if p < 0.01 else f"{p:.2f}"


def _ci(result: ArmResult) -> str:
    ci = result.walk_forward.oos_confidence
    if ci is None:
        return "-"
    return f"{ci.sharpe_ratio.low:.2f} to {ci.sharpe_ratio.high:.2f}"


def _findings(study: Study) -> list[str]:
    results = study.results
    bh = next((r for r in results if r.arm.config.strategy.type == "buy_and_hold"), None)
    out = []
    if bh is not None:
        others = [r for r in results if r is not bh]
        beat = [r.arm.name for r in others if r.oos.sharpe_ratio > bh.oos.sharpe_ratio]
        out.append(
            f"- **Against buy and hold** (Sharpe ratio {bh.oos.sharpe_ratio:.2f} out of sample): "
            + (
                f"{_names(beat)} did better."
                if beat
                else "no other strategy had a higher out-of-sample Sharpe ratio."
            )
        )
    sure = [
        r.arm.name
        for r in results
        if r.walk_forward.oos_confidence and r.walk_forward.oos_confidence.sharpe_ratio.low > 0
    ]
    with_ci = [r for r in results if r.walk_forward.oos_confidence]
    if with_ci:
        out.append(
            "- **Distinguishable from luck** (95 % interval for the Sharpe ratio above zero): "
            + (f"{_names(sure)}." if sure else "none.")
        )
    fell = [
        r.arm.name
        for r in results
        if r.sweep.best
        and r.sweep.best.report
        and r.oos.sharpe_ratio < r.sweep.best.report.sharpe_ratio / 2
        and len(r.sweep.runs) > 1
    ]
    if fell:
        out.append(
            f"- **Fitting flattered** {_names(fell)}: the out-of-sample Sharpe ratio is less "
            "than half of the best in-sample one."
        )
    losers = [r.arm.name for r in results if r.oos.total_return_pct < 0]
    if losers:
        out.append(f"- **Lost money** out of sample, after costs: {_names(losers)}.")
    return out or ["- Nothing stands out."]


def _names(names: Sequence[str]) -> str:
    quoted = [f"`{n}`" for n in names]
    return quoted[0] if len(quoted) == 1 else ", ".join(quoted[:-1]) + " and " + quoted[-1]


def _plot(study: Study, path: Path) -> bool:
    try:
        import matplotlib

        matplotlib.use("Agg")
        from matplotlib.figure import Figure
        from matplotlib.ticker import FuncFormatter
    except ImportError:  # pragma: no cover - exercised only without the viz extra
        return False
    fig = Figure(figsize=(10, 5.5))
    ax = fig.subplots()
    for r in study.results:
        curve = r.walk_forward.oos_equity
        if not curve:
            continue
        start = r.arm.config.portfolio.starting_cash
        ax.plot([t for t, _ in curve], [e / start for _, e in curve], label=r.arm.name, lw=1.3)
    ax.set_yscale("log")
    ticks = FuncFormatter(lambda v, _: f"{v:g}")
    ax.yaxis.set_major_formatter(ticks)
    ax.yaxis.set_minor_formatter(ticks)
    ax.set_ylabel("Equity (log scale, 1 = start)")
    ax.set_title("Out-of-sample equity, test windows chained, after costs")
    ax.grid(True, alpha=0.3)
    ax.legend(loc="upper left", frameon=False)
    fig.tight_layout()
    fig.savefig(path, dpi=110)
    return True
