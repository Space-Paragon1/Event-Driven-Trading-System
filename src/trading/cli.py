"""Command-line interface: ``trading`` or ``python -m trading``.

``trading-backtest``, the name before 0.3.0, still works as an alias.

Commands::

    trading [run] [options]      one backtest (the default command)
    trading sweep ...            grid search over parameters
    trading walk-forward ...     walk-forward validation
    trading paper ...            paper trading on live Alpaca bars
    trading runs                 list stored runs and sweeps
    trading health ...           check a paper trader's heartbeat
    trading compare ...          compare a paper session with a backtest
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from collections.abc import Callable, Sequence
from datetime import date
from pathlib import Path
from typing import Any

from trading import __version__
from trading.backtest.engine import BacktestEngine, BacktestResult
from trading.config import DATA_FEEDS, DATA_SOURCES, TIMEFRAMES, BacktestConfig
from trading.errors import ConfigError, TradingError
from trading.logger.structured import LOG_FORMATS, JsonFormatter
from trading.order_manager.manager import SIZING_MODES
from trading.signal.registry import STRATEGIES

EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_USAGE = 2
EXIT_INTERRUPTED = 130

PROG = "trading"
LOG_FORMAT_ENV = "TRADING_LOG_FORMAT"  # the default for --log-format
COMMANDS = ("run", "sweep", "walk-forward", "paper", "runs", "health", "compare", "study")

_EPILOG = f"""\
commands:
  {PROG} [run] ...        one backtest (default)
  {PROG} sweep ...        grid search, e.g. --param strategy.fast_period=5:20:5
  {PROG} walk-forward ... tune on a window, test on the next, repeat
  {PROG} paper ...        paper-trade on live Alpaca bars
  {PROG} runs             list stored runs and sweeps
  {PROG} health ...       check a paper trader's heartbeat (for health checks)
  {PROG} compare ...      compare a paper session with a backtest over its bars
  {PROG} study SPEC       walk every strategy of a study forward; write the report
  ({PROG} COMMAND --help for details)

examples:
  {PROG} --strategy rsi --bars 500
  {PROG} --symbols AAPL,MSFT,NVDA --from 2022-01-01 --to 2024-12-31 \\
                   --strategy momentum_rotation --sizing percent --percent 33
  {PROG} --csv prices.csv --symbol SPY --json
"""


# --------------------------------------------------------------------------- parsers


def build_parser(command: str = "run") -> argparse.ArgumentParser:
    """Argument parser for *command* (``run`` is the default command)."""
    if command not in COMMANDS:
        raise ValueError(f"unknown command {command!r}")
    if command == "runs":
        p = argparse.ArgumentParser(prog=f"{PROG} runs", description="List stored runs.")
        p.add_argument("--db", dest="db_path", metavar="PATH", default="trading.db")
        p.add_argument("--limit", type=int, default=20, metavar="N")
        p.add_argument("--json", action="store_true", help="print as JSON")
        _add_verbosity(p)
        return p
    if command == "paper":
        return _paper_parser()
    if command == "health":
        return _health_parser()
    if command == "compare":
        return _compare_parser()
    if command == "study":
        return _study_parser()

    descriptions = {
        "run": "Run an event-driven backtest. Options override values from --config.",
        "sweep": "Backtest every combination of parameters on the same data and rank them.",
        "walk-forward": (
            "Walk-forward validation: pick the best parameters on a training window, "
            "score them on the following unseen window, and repeat."
        ),
    }
    p = argparse.ArgumentParser(
        prog=PROG if command == "run" else f"{PROG} {command}",
        description=descriptions[command],
        epilog=_EPILOG if command == "run" else _research_epilog(command),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    if command == "run":
        p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    p.add_argument("--config", type=Path, metavar="PATH", help="YAML config file")
    _add_data(p)
    _add_trading(p)

    out = p.add_argument_group("output")
    out.add_argument("--db", dest="db_path", metavar="PATH", help="SQLite database path")
    out.add_argument("--no-db", action="store_true", help="do not store results in SQLite")
    out.add_argument("--json", action="store_true", help="print the result as JSON")
    if command != "sweep":
        out.add_argument("--bootstrap", type=int, metavar="N",
                         help="confidence intervals for the Sharpe ratio and return, "
                              "from N resamples (e.g. 2000)")  # fmt: skip
    if command == "run":
        out.add_argument("--chart", action="store_true", help="show the chart in a window")
        out.add_argument("--save-chart", metavar="PATH", help="save the chart (PNG/SVG/PDF)")
    else:
        r = p.add_argument_group(command)
        r.add_argument("--param", action="append", required=True, metavar="KEY=VALUES",
                       help="parameter to vary: a range start:stop[:step] or a list a,b,c "
                            "(repeatable)")  # fmt: skip
        r.add_argument("--metric", default="sharpe_ratio",
                       help="report field to optimise (default: sharpe_ratio)")  # fmt: skip
        r.add_argument("--jobs", "-j", type=int, default=0, metavar="N",
                       help="worker processes (default: all CPUs)")  # fmt: skip
        if command == "sweep":
            r.add_argument("--top", type=int, default=10, metavar="N", help="rows to print")
        else:
            r.add_argument("--train", type=int, required=True, metavar="BARS",
                           help="training window length in bars")  # fmt: skip
            r.add_argument("--test", type=int, required=True, metavar="BARS",
                           help="test window length in bars")  # fmt: skip
            r.add_argument("--anchored", action="store_true",
                           help="grow the training window from the start, not rolling")  # fmt: skip
    _add_verbosity(p)
    return p


_PAPER_EPILOG = f"""\
Credentials come from APCA_API_KEY_ID and APCA_API_SECRET_KEY (paper keys from the
Alpaca dashboard). Only the paper endpoint is supported; real money is never at risk.

The strategy trades a virtual account of portfolio.starting_cash, starting flat. Bars
replayed during warm-up prime indicators, and the last warm-up signal is traded at once,
so the strategy starts in its current position. Stop with Ctrl-C: open orders are
cancelled, positions are kept with their stop-losses and take-profits resting.

--resume continues the latest session stored for the same symbols instead: its cash and
positions are rebuilt from the broker's fills, its open orders are replaced, and orders
it had not finished are completed. Use it to restart a trader after a stop or a crash.

The options below override the config file's paper section (timeframe, warmup_bars,
poll_seconds, settle_seconds, feed, resume).

examples:
  {PROG} paper --symbols SPY --strategy ma_crossover --dry-run
  {PROG} paper --config my.yaml --timeframe 15Min --warmup 200
  {PROG} paper --config my.yaml --resume
"""


def _paper_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog=f"{PROG} paper",
        description=(
            "Paper-trade the configured strategy on live Alpaca bars, sending orders to an "
            "Alpaca paper account. Options override values from --config."
        ),
        epilog=_PAPER_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--config", type=Path, metavar="PATH", help="YAML config file")
    p.add_argument("--symbols", "--symbol", dest="symbols", metavar="SYM[,SYM...]",
                   help="ticker(s), comma-separated")  # fmt: skip
    _add_trading(p)

    live = p.add_argument_group("paper trading")
    live.add_argument("--timeframe", choices=list(TIMEFRAMES),
                      help="bar size (default: 1Day)")  # fmt: skip
    live.add_argument("--warmup", type=int, metavar="BARS",
                      help="bars replayed to warm up indicators (default: 100)")  # fmt: skip
    live.add_argument("--poll", type=float, metavar="SECONDS",
                      help="seconds between loops (default: a quarter bar, 5-60)")  # fmt: skip
    live.add_argument("--feed", choices=DATA_FEEDS,
                      help="market data feed: iex (free, default) or sip (paid)")  # fmt: skip
    live.add_argument("--dry-run", action="store_true",
                      help="simulate fills on live bars; send nothing to the broker")  # fmt: skip
    live.add_argument("--resume", action="store_true", default=None,
                      help="continue the latest session on the same symbols")  # fmt: skip
    live.add_argument("--iterations", type=int, metavar="N",
                      help="stop after N loops (default: run until Ctrl-C)")  # fmt: skip

    out = p.add_argument_group("output")
    out.add_argument("--db", dest="db_path", metavar="PATH", help="SQLite database path")
    out.add_argument("--no-db", action="store_true", help="do not store the session in SQLite")
    out.add_argument("--json", action="store_true", help="print the result as JSON")
    _add_verbosity(p)
    # Data-source options do not apply: bars come from Alpaca.
    p.set_defaults(
        source=None, bars=None, seed=None, csv_path=None, start=None, end=None, interval=None,
        cache_dir=None,
    )  # fmt: skip
    return p


def _study_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog=f"{PROG} study",
        description=(
            "Run a research study: walk every strategy it lists forward on the same data, "
            "sweep each over the whole period, and write the results up as a report."
        ),
        epilog="The report is README.md, with equity.png when matplotlib is installed.",
    )
    p.add_argument("spec", type=Path, help="the study's YAML file")
    p.add_argument("--out", type=Path, metavar="DIR",
                   help="where to write the report (default: the study's directory)")  # fmt: skip
    p.add_argument("--jobs", "-j", type=int, default=0, metavar="N",
                   help="worker processes (default: all CPUs)")  # fmt: skip
    _add_verbosity(p)
    return p


def _cmd_study(args: argparse.Namespace) -> int:
    from trading.research.study import StudySpec, run_study, write_report

    spec = StudySpec.from_yaml(args.spec)
    jobs = args.jobs if args.jobs > 0 else (os.cpu_count() or 1)

    def progress(name: str) -> None:
        if not args.quiet:
            print(f"  {name}", file=sys.stderr, flush=True)

    study = run_study(spec, jobs=jobs, progress=progress)
    report = write_report(study, args.out or args.spec.parent)
    print(f"\n{spec.title}: out of sample, after costs\n\n{study.table()}\n\nWrote {report}")
    return EXIT_OK


def _health_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog=f"{PROG} health",
        description=(
            "Check a paper trader's heartbeat file. Exits 0 if the trader is running and "
            "on time, 1 if it has stopped or is stuck. Meant for container health checks."
        ),
    )
    p.add_argument("--config", type=Path, metavar="PATH",
                   help="the trader's config: where it beats, and how often")  # fmt: skip
    p.add_argument("--file", type=Path, metavar="PATH",
                   help="heartbeat file (default: paper.heartbeat_file)")  # fmt: skip
    p.add_argument("--max-age", type=float, metavar="SECONDS",
                   help="oldest healthy heartbeat (default: twice paper.heartbeat_seconds, "
                        "plus a loop)")  # fmt: skip
    _add_verbosity(p)
    return p


def _compare_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog=f"{PROG} compare",
        description=(
            "Compare a paper session with a backtest of its config over the bars it saw: "
            "fill prices, fills on one side only, commissions and equity, day by day."
        ),
        epilog=(
            "The report covers one day (the last, or --day) and the session to date. "
            "Positive bps mean the paper price was worse than the backtest's."
        ),
    )
    p.add_argument("--config", type=Path, metavar="PATH",
                   help="the trader's config: its run store, and the alerts it sends")  # fmt: skip
    p.add_argument("--db", dest="db_path", metavar="PATH",
                   help="run store (default: persistence.db_path)")  # fmt: skip
    p.add_argument("--run", metavar="RUN_ID",
                   help="a run of the session: it and the runs it resumed "
                        "(default: the latest paper session)")  # fmt: skip
    p.add_argument("--day", type=_day, metavar="YYYY-MM-DD",
                   help="the day to report (default: the last)")  # fmt: skip
    p.add_argument("--json", action="store_true", help="print the comparison as JSON")
    p.add_argument("--alert", action="store_true",
                   help="also post the day's report to $TRADING_ALERT_WEBHOOK")  # fmt: skip
    _add_verbosity(p)
    return p


def _day(text: str) -> date:
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a date (YYYY-MM-DD): {text!r}") from None


def _add_data(p: argparse.ArgumentParser) -> None:
    data = p.add_argument_group("data")
    data.add_argument("--symbols", "--symbol", dest="symbols", metavar="SYM[,SYM...]",
                      help="ticker(s), comma-separated")  # fmt: skip
    data.add_argument("--source", choices=DATA_SOURCES, help="market data source")
    data.add_argument("--bars", "--ticks", dest="bars", type=int, metavar="N",
                      help="number of synthetic bars")  # fmt: skip
    data.add_argument("--seed", type=int, help="random seed for synthetic data / random strategy")
    data.add_argument("--csv", dest="csv_path", metavar="PATH",
                      help="replay bars from CSV (use {symbol} for several symbols; "
                           "implies --source csv)")  # fmt: skip
    data.add_argument("--from", dest="start", metavar="YYYY-MM-DD",
                      help="Yahoo Finance start date (implies --source yfinance)")  # fmt: skip
    data.add_argument("--to", dest="end", metavar="YYYY-MM-DD",
                      help="Yahoo Finance end date, exclusive (implies yfinance)")  # fmt: skip
    data.add_argument("--interval", help="Yahoo Finance bar interval, e.g. 1d, 1wk, 1h")
    data.add_argument("--cache-dir", metavar="DIR",
                      help="keep Yahoo Finance downloads here, with checksums, to rerun "
                           "offline")  # fmt: skip


def _add_trading(p: argparse.ArgumentParser) -> None:
    t = p.add_argument_group("trading")
    t.add_argument("--strategy", choices=sorted(STRATEGIES), help="signal strategy")
    t.add_argument("--sizing", choices=SIZING_MODES, help="position sizing mode")
    t.add_argument("--quantity", type=int, metavar="N", help="shares per position (fixed sizing)")
    t.add_argument("--percent", dest="percent_equity", type=float, metavar="PCT",
                   help="position size in %% of equity (percent sizing)")  # fmt: skip
    t.add_argument("--allow-short", action="store_true", default=None,
                   help="let SELL signals open short positions")  # fmt: skip
    t.add_argument("--stop-loss", type=float, metavar="PCT", help="protective stop, %% from entry")
    t.add_argument("--take-profit", type=float, metavar="PCT", help="take profit, %% from entry")


def _add_verbosity(p: argparse.ArgumentParser) -> None:
    group = p.add_mutually_exclusive_group()
    group.add_argument("-v", "--verbose", action="store_true", help="log every event")
    group.add_argument("-q", "--quiet", action="store_true", help="log warnings only")
    p.add_argument("--log-format", choices=LOG_FORMATS,
                   help=f"log lines as text or as JSON objects (default: ${LOG_FORMAT_ENV}, "
                        "else text)")  # fmt: skip


def _research_epilog(command: str) -> str:
    if command == "sweep":
        return (
            "example:\n"
            f"  {PROG} sweep --param strategy.fast_period=5:20:5 \\\n"
            "      --param strategy.slow_period=20,40,60 --metric sortino_ratio\n"
        )
    return (
        "example:\n"
        f"  {PROG} walk-forward --bars 1260 --train 504 --test 126 \\\n"
        "      --param strategy.fast_period=5:20:5 --param strategy.slow_period=30:90:30\n"
    )


# --------------------------------------------------------------------------- config


def config_from_args(args: argparse.Namespace) -> BacktestConfig:
    """Load the config file (or defaults) and apply command-line overrides."""
    config = BacktestConfig.from_yaml(args.config) if args.config else BacktestConfig()

    source = args.source
    if source is None and args.csv_path:
        source = "csv"
    if source is None and (args.start or args.end):
        source = "yfinance"

    overrides: dict[str, Any] = {
        "simulation.symbols": args.symbols,
        "simulation.data_source": source,
        "simulation.n_bars": args.bars,
        "simulation.seed": args.seed,
        "simulation.csv_path": args.csv_path,
        "simulation.start": args.start,
        "simulation.end": args.end,
        "simulation.interval": args.interval,
        "simulation.cache_dir": args.cache_dir,
        "metrics.bootstrap": getattr(args, "bootstrap", None),
        "strategy.type": args.strategy,
        "order_manager.sizing": args.sizing,
        "order_manager.quantity": args.quantity,
        "order_manager.percent_equity": args.percent_equity,
        "order_manager.allow_short": args.allow_short,
        "exits.stop_loss_pct": args.stop_loss,
        "exits.take_profit_pct": args.take_profit,
        "persistence.db_path": args.db_path,
    }
    if args.no_db:
        overrides["persistence.enabled"] = False
    return config.with_overrides(overrides)


# --------------------------------------------------------------------------- commands


def render_chart(result: BacktestResult, args: argparse.Namespace) -> None:
    from trading.visualization.chart import plot_backtest

    viz = result.config.visualization
    save_path = args.save_chart
    show = args.chart
    if not (save_path or show) and viz.enabled:
        save_path = viz.save_path
        show = viz.save_path is None
    if save_path or show:
        plot_backtest(result, save_path=save_path, show=show)
        if save_path:
            logging.getLogger("trading").info("Chart saved to %s", save_path)


def _cmd_run(args: argparse.Namespace) -> int:
    config = config_from_args(args)
    result = BacktestEngine(config).run()
    render_chart(result, args)
    if args.json:
        print(json.dumps(result.to_dict(), indent=2))
    else:
        print(result)
    return EXIT_OK


def _cmd_research(args: argparse.Namespace, command: str) -> int:
    from trading.persistence.sweeps import save_sweep, save_walk_forward
    from trading.research.grid import ParamGrid
    from trading.research.sweep import load_feeds, run_sweep
    from trading.research.walkforward import run_walk_forward

    config = config_from_args(args)
    grid = ParamGrid.from_args(args.param)
    jobs = args.jobs if args.jobs > 0 else (os.cpu_count() or 1)
    log = logging.getLogger("trading")
    feeds = load_feeds(config)
    progress = _progress_printer(args)

    payload: dict[str, Any]
    if command == "sweep":
        log.info("Sweeping %d combination(s) on %d process(es)", len(grid), jobs)
        sweep = run_sweep(
            config, grid, metric=args.metric, jobs=jobs, feeds=feeds, progress=progress
        )
        sweep_id = (
            save_sweep(config.persistence.db_path, sweep, config.to_dict())
            if (config.persistence.enabled)
            else None
        )
        payload = {"sweep_id": sweep_id, **sweep.to_dict()}
        text = _sweep_text(sweep, args.top, sweep_id)
    else:
        log.info("Walk-forward over %d combination(s) per fold on %d process(es)", len(grid), jobs)
        wf = run_walk_forward(
            config,
            grid,
            train_bars=args.train,
            test_bars=args.test,
            anchored=args.anchored,
            metric=args.metric,
            jobs=jobs,
            feeds=feeds,
            progress=progress,
        )
        sweep_id = (
            save_walk_forward(config.persistence.db_path, wf, config.to_dict())
            if (config.persistence.enabled)
            else None
        )
        payload = {"sweep_id": sweep_id, **wf.to_dict()}
        text = _walk_forward_text(wf, sweep_id)

    print(json.dumps(payload, indent=2) if args.json else text)
    return EXIT_OK


def _cmd_paper(args: argparse.Namespace) -> int:
    from trading.live.alerts import Alerter
    from trading.live.alpaca import AlpacaClient
    from trading.live.trader import PaperTrader

    config = config_from_args(args).with_overrides(
        {
            "paper.timeframe": args.timeframe,
            "paper.warmup_bars": args.warmup,
            "paper.poll_seconds": args.poll,
            "paper.feed": args.feed,
            "paper.resume": args.resume,
        }
    )
    broker = AlpacaClient.from_env(data_feed=config.paper.feed)
    alerts = Alerter.from_env(config.paper.alert_on)
    trader = PaperTrader(
        config, broker, dry_run=args.dry_run, max_iterations=args.iterations, alerts=alerts
    )
    result = trader.run()
    print(json.dumps(result.to_dict(), indent=2) if args.json else result)
    return EXIT_FAILURE if result.halted else EXIT_OK


def _cmd_health(args: argparse.Namespace) -> int:
    from trading.live.heartbeat import check_heartbeat

    paper = (BacktestConfig.from_yaml(args.config) if args.config else BacktestConfig()).paper
    path = args.file or (Path(paper.heartbeat_file) if paper.heartbeat_file else None)
    if path is None:
        raise ConfigError("no heartbeat file: set paper.heartbeat_file in --config, or pass --file")
    max_age = args.max_age if args.max_age is not None else paper.heartbeat_max_age
    if max_age is None:
        raise ConfigError("paper.heartbeat_seconds is null, so the trader writes no heartbeat")
    if max_age <= 0:
        raise ConfigError(f"--max-age must be positive (got {max_age:g})")
    health = check_heartbeat(path, max_age)
    print(("healthy: " if health.healthy else "unhealthy: ") + health.message)
    return EXIT_OK if health.healthy else EXIT_FAILURE


def _cmd_compare(args: argparse.Namespace) -> int:
    from trading.live.alerts import WEBHOOK_ENV, Alerter
    from trading.live.compare import compare_session, load_session

    config = BacktestConfig.from_yaml(args.config) if args.config else BacktestConfig()
    alerts = None
    if args.alert:  # before the work, so a missing webhook fails fast
        alerts = Alerter.from_env(config.paper.alert_on)
        if alerts is None:
            raise ConfigError(f"--alert needs ${WEBHOOK_ENV}, the webhook to post to")
        if "report" not in alerts.kinds:
            raise ConfigError("--alert: paper.alert_on leaves out report")
    comparison = compare_session(load_session(args.db_path or config.persistence.db_path, args.run))
    day = comparison.day(args.day).day
    print(json.dumps(comparison.to_dict(day), indent=2) if args.json else comparison.text(day))
    if alerts is not None:
        session = comparison.session
        name = "dry run" if session.kind == "dry-run" else "paper"  # as the trader's alerts
        alerts.start(session.run_id, f"{name} {session.run_id}")
        try:
            alerts.send(
                "report",
                f"Daily report\n{comparison.text(day, table=False)}",
                comparison.to_dict(day)["summary"],
            )
        finally:
            alerts.close()
    return EXIT_OK


def _cmd_runs(args: argparse.Namespace) -> int:
    from trading.persistence.sweeps import list_runs

    if not Path(args.db_path).exists():
        raise TradingError(f"no database at {args.db_path}")
    rows = list_runs(args.db_path, args.limit)
    if args.json:
        print(json.dumps([r.__dict__ for r in rows], indent=2))
        return EXIT_OK
    if not rows:
        print("No runs stored yet.")
    for r in rows:
        print(f"{r.created:<26}{r.kind:<14}{r.id:<14}{r.label:<32}{r.summary}")
    return EXIT_OK


def _sweep_text(sweep: Any, top: int, sweep_id: str | None) -> str:
    lines = [
        f"\nSweep: {len(sweep.runs)} combinations, ranked by {sweep.metric}"
        + (f"  (stored as {sweep_id})" if sweep_id else ""),
        "",
        sweep.table(top),
    ]
    if sweep.skipped:
        reasons = sorted({r.error for r in sweep.skipped})
        lines += ["", f"Skipped {len(sweep.skipped)}: " + "; ".join(reasons[:3])]
    best = sweep.best
    if best is not None:
        params = " ".join(f"--param {k}={v}" for k, v in best.params.items())
        lines += ["", f"Best: {params}"]
        deflated = sweep.deflated_sharpe
        if deflated is not None:
            lines += ["", str(deflated)]
        lines += ["", "Beware: the best of many backtests is optimistic. Validate it with "
                      "walk-forward."]  # fmt: skip
    return "\n".join(lines) + "\n"


def _walk_forward_text(wf: Any, sweep_id: str | None) -> str:
    eff = "n/a" if wf.efficiency != wf.efficiency else f"{wf.efficiency:.2f}"
    mode = "anchored" if wf.anchored else "rolling"
    lines = [
        f"\nWalk-forward: {len(wf.folds)} folds ({mode}, train {wf.train_bars} / "
        f"test {wf.test_bars} bars), optimising {wf.metric}"
        + (f"  (stored as {sweep_id})" if sweep_id else ""),
        "",
        wf.table(),
        "",
        "Out-of-sample (test windows chained):",
        str(wf.oos_report),
        *([str(wf.oos_confidence)] if wf.oos_confidence else []),
        f"Walk-forward efficiency (OOS CAGR / IS CAGR): {eff}",
    ]
    return "\n".join(lines) + "\n"


def _progress_printer(args: argparse.Namespace) -> Callable[[int, int], None] | None:
    if args.quiet or args.json or not sys.stderr.isatty():
        return None

    def show(done: int, total: int) -> None:
        end = "\n" if done == total else ""
        print(f"\r  {done}/{total} backtests", end=end, file=sys.stderr, flush=True)

    return show


def setup_logging(args: argparse.Namespace) -> None:
    """Log to stderr at the level -v/-q ask for, as text or JSON (``args.log_format``)."""
    level = logging.DEBUG if args.verbose else logging.WARNING if args.quiet else logging.INFO
    handler = logging.StreamHandler(sys.stderr)
    if getattr(args, "log_format", None) == "json":
        handler.setFormatter(JsonFormatter())
    else:
        handler.setFormatter(logging.Formatter("%(asctime)s  %(message)s", datefmt="%H:%M:%S"))
    logging.basicConfig(level=level, handlers=[handler], force=True)
    # Third-party libraries stay quiet even with -v.
    for noisy in ("matplotlib", "PIL", "yfinance", "urllib3", "peewee"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def main(argv: Sequence[str] | None = None) -> int:
    args_list = list(sys.argv[1:] if argv is None else argv)
    command = "run"
    if args_list and args_list[0] in COMMANDS:
        command = args_list.pop(0)
    parser = build_parser(command)
    args = parser.parse_args(args_list)
    if args.log_format is None:
        args.log_format = os.environ.get(LOG_FORMAT_ENV) or "text"
        if args.log_format not in LOG_FORMATS:
            parser.error(f"{LOG_FORMAT_ENV} must be one of {', '.join(LOG_FORMATS)}")
    setup_logging(args)

    try:
        if command == "runs":
            return _cmd_runs(args)
        if command == "run":
            return _cmd_run(args)
        if command == "paper":
            return _cmd_paper(args)
        if command == "health":
            return _cmd_health(args)
        if command == "compare":
            return _cmd_compare(args)
        if command == "study":
            return _cmd_study(args)
        return _cmd_research(args, command)
    except ConfigError as exc:
        parser.print_usage(sys.stderr)
        print(f"{parser.prog}: error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except TradingError as exc:
        print(f"{parser.prog}: error: {exc}", file=sys.stderr)
        return EXIT_FAILURE
    except KeyboardInterrupt:
        print(f"\n{parser.prog}: interrupted", file=sys.stderr)
        return EXIT_INTERRUPTED


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
