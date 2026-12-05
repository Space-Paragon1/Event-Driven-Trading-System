"""Backtest engine — wires the pipeline from a config and drives it slice by slice."""

from __future__ import annotations

import contextlib
import dataclasses
import logging
import random
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from trading.bus.event_bus import Component, EventBus
from trading.config import BacktestConfig
from trading.errors import DataError
from trading.events.types import (
    Direction,
    EndOfBarEvent,
    FillEvent,
    OrderType,
    SignalEvent,
    TimeInForce,
)
from trading.execution.simulator import ExecutionSimulator
from trading.logger.handler import EventLogger
from trading.market_data.cache import BarCache
from trading.market_data.csv_loader import CSVFeed
from trading.market_data.feed import Feed, SyntheticFeed, merge_feeds
from trading.market_data.state import MarketState
from trading.market_data.yfinance_loader import YFinanceFeed
from trading.metrics.bootstrap import ConfidenceIntervals, bootstrap
from trading.metrics.calculator import PerformanceMetrics, PerformanceReport, SymbolStats
from trading.metrics.trades import Trade
from trading.order_manager.exits import ExitManager
from trading.order_manager.manager import OrderManager
from trading.persistence.sqlite_writer import SQLiteWriter
from trading.portfolio.tracker import Financing, PortfolioTracker
from trading.risk.manager import RiskManager
from trading.signal.base import AnyStrategy
from trading.signal.registry import build_strategy

log = logging.getLogger(__name__)

PriceSeries = tuple[tuple[datetime, float], ...]


@dataclass(frozen=True)
class BacktestResult:
    """Everything a run produced: the report plus the series needed to analyse or plot it."""

    run_id: str
    config: BacktestConfig
    strategy: str
    symbols: tuple[str, ...]
    report: PerformanceReport
    equity_curve: PriceSeries
    prices: Mapping[str, PriceSeries]
    fills: tuple[FillEvent, ...]
    trades: tuple[Trade, ...]
    symbol_stats: tuple[SymbolStats, ...] = field(default=())
    # The buy-and-hold benchmark's value at the start and at each equity point, from 1.0
    benchmark_curve: tuple[float, ...] = field(default=())
    confidence: ConfidenceIntervals | None = None  # with metrics.bootstrap

    @property
    def label(self) -> str:
        """Human-readable symbol list, e.g. ``"AAPL, MSFT"``."""
        return ", ".join(self.symbols)

    @property
    def start(self) -> datetime | None:
        return self.equity_curve[0][0] if self.equity_curve else None

    @property
    def end(self) -> datetime | None:
        return self.equity_curve[-1][0] if self.equity_curve else None

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "symbols": list(self.symbols),
            "strategy": self.strategy,
            "data_source": self.config.simulation.data_source,
            "start": self.start.isoformat() if self.start else None,
            "end": self.end.isoformat() if self.end else None,
            "metrics": self.report.to_dict(),
            "by_symbol": [s.to_dict() for s in self.symbol_stats],
            **({"confidence": self.confidence.to_dict()} if self.confidence else {}),
        }

    def __str__(self) -> str:
        sim = self.config.simulation
        first = self.start.date() if self.start else "-"
        last = self.end.date() if self.end else "-"
        header = (
            f"\nBacktest  {self.label} | {self.strategy} | {sim.data_source} data | "
            f"{self.report.n_bars} bars ({first} to {last})"
        )
        out = header + "\n" + str(self.report)
        if len(self.symbol_stats) > 1:
            out += "\n" + _symbol_table(self.symbol_stats)
        if self.confidence is not None:
            out += "\n" + str(self.confidence)
        return out


class BacktestEngine:
    """Builds every component from a :class:`BacktestConfig` and runs the simulation.

    **The event loop.** Feeds are merged into chronological *time slices*
    (every bar sharing a timestamp). For each slice the engine:

    1. publishes the slice's :class:`MarketDataEvent` s and drains the bus,
       which lets the whole cascade settle: fills for earlier orders, new
       signals, orders and risk decisions; then
    2. publishes an :class:`EndOfBarEvent` and drains again, which triggers
       the portfolio's mark-to-market snapshot and cross-sectional strategies.

    Only then is the next slice read. Every component therefore sees a
    strictly causal stream, and orders placed on slice *t* trade on a later
    slice.

    **Warm-up.** Slices before ``warmup_until`` are shown only to the
    strategy and the shared market state (indicators, ATR), never to the
    portfolio, risk, metrics or persistence. Walk-forward testing uses this
    so a test window starts with warmed-up indicators. When trading starts,
    each symbol's last warm-up signal is replayed (see
    :class:`WarmupSignals`), so the strategy starts in its current position.

    Args:
        config:       Run configuration.
        feeds:        Optional feed overrides, one per symbol (defaults to *config*).
        feed:         Shorthand for a single feed.
        strategy:     Optional strategy override, e.g. a custom :class:`Strategy`
                      subclass that is not in the registry.
        warmup_until: First timestamp that counts. Earlier slices only warm up.
        run_id:       Identifier for the run (random by default).
    """

    def __init__(
        self,
        config: BacktestConfig | None = None,
        *,
        feeds: Sequence[Feed] | None = None,
        feed: Feed | None = None,
        strategy: AnyStrategy | None = None,
        warmup_until: datetime | None = None,
        run_id: str | None = None,
    ) -> None:
        if feed is not None and feeds is not None:
            raise ValueError("pass feed or feeds, not both")
        self.config = config or BacktestConfig()
        self._feeds = [feed] if feed is not None else feeds
        self._strategy = strategy
        self._warmup_until = warmup_until
        self._run_id = run_id

    def run(self) -> BacktestResult:
        cfg = self.config
        run_id = self._run_id or uuid.uuid4().hex[:12]
        cash = cfg.portfolio.starting_cash

        feeds = list(self._feeds) if self._feeds is not None else build_feeds(cfg)
        symbols = tuple(f.symbol for f in feeds)
        strategy = (
            self._strategy
            if self._strategy is not None
            else build_strategy(cfg.strategy, cfg.simulation.seed, symbols)
        )
        strategy_name = strategy.name

        market = build_market_state(cfg)
        execution = build_simulator(cfg)
        metrics = PerformanceMetrics(
            starting_equity=cash,
            periods_per_year=cfg.periods_per_year,
            risk_free_rate=cfg.metrics.risk_free_rate,
        )
        components = build_components(cfg, strategy, execution, market=market, metrics=metrics)

        warmup = EventBus()
        market.register(warmup)
        strategy.register(warmup)
        carried = WarmupSignals()
        carried.register(warmup)
        bus = EventBus()
        trading = False

        with contextlib.ExitStack() as stack:
            db: SQLiteWriter | None = None
            if cfg.persistence.enabled:
                db = stack.enter_context(SQLiteWriter(cfg.persistence.db_path, run_id))
                db.start_run(symbols=symbols, strategy=strategy_name, config=cfg.to_dict())
                components.append(db)

            for timestamp, bars in merge_feeds(feeds):
                if not trading and (self._warmup_until is None or timestamp >= self._warmup_until):
                    for component in components:
                        component.register(bus)
                    trading = True
                    carried.replay(bus)
                target = bus if trading else warmup
                for bar in bars:
                    target.publish(bar)
                target.run()
                target.publish(EndOfBarEvent(timestamp=timestamp))
                target.run()

            if not metrics.equity_curve:
                source = cfg.simulation.data_source if self._feeds is None else "given"
                raise DataError(f"the {source} feed produced no bars to trade on")
            if execution.working_orders:
                log.info(
                    "%d order(s) still working when the data ended (never filled)",
                    execution.working_orders,
                )

            report = metrics.report()
            confidence = None
            if cfg.metrics.bootstrap:
                confidence = bootstrap(
                    [metrics.starting_equity, *(e for _, e in metrics.equity_curve)],
                    metrics.periods_per_year,
                    metrics.risk_free_rate,
                    resamples=cfg.metrics.bootstrap,
                    confidence=cfg.metrics.confidence,
                    block=cfg.metrics.bootstrap_block,
                )
            if db is not None:
                db.finish_run(report.to_dict())

        return BacktestResult(
            run_id=run_id,
            config=cfg,
            strategy=strategy_name,
            symbols=symbols,
            report=report,
            equity_curve=tuple(metrics.equity_curve),
            prices={sym: tuple(px) for sym, px in metrics.prices.items()},
            fills=tuple(metrics.fills),
            trades=tuple(metrics.trades),
            symbol_stats=metrics.symbol_stats(),
            benchmark_curve=tuple(metrics.benchmark_curve()),
            confidence=confidence,
        )


class WarmupSignals:
    """Carries each symbol's last warm-up signal into trading.

    The order manager trades towards the target set by a strategy's last
    BUY, SELL or EXIT, so at the end of a warm-up the strategy is already in
    a position that nothing has traded. Buy-and-hold, for example, signals
    only on its first bar, and a moving-average crossover only when the
    averages cross. Register this on the warm-up bus, then call
    :meth:`replay` on the trading bus once its components are registered:
    the signals are published again, stamped at the last warm-up bar, so the
    orders that establish the position fill on the first traded bar.
    """

    def __init__(self) -> None:
        self._last: dict[str, SignalEvent] = {}
        self._timestamp: datetime | None = None

    def register(self, bus: EventBus) -> None:
        bus.subscribe(SignalEvent, self._on_signal)
        bus.subscribe(EndOfBarEvent, self._on_end_of_bar)

    @property
    def last_bar(self) -> datetime | None:
        """Timestamp of the last warm-up bar, if there was one."""
        return self._timestamp

    def replay(self, bus: EventBus, *, after: datetime | None = None) -> int:
        """Publish the carried signals on *bus* and drain it; return how many there were.

        With *after*, only signals from later bars are carried: a resumed
        paper session skips those the previous session already acted on.
        """
        if self._timestamp is None:
            return 0
        at = self._timestamp
        signals = [
            dataclasses.replace(self._last[s], timestamp=at)
            for s in sorted(self._last)
            if after is None or self._last[s].timestamp > after
        ]
        self._last.clear()
        for signal in signals:
            bus.publish(signal)
        bus.run()
        if signals:
            log.info("Carried %d warm-up signal(s) into trading", len(signals))
        return len(signals)

    def _on_signal(self, event: SignalEvent) -> None:
        if event.direction is not Direction.HOLD:
            self._last[event.symbol] = event

    def _on_end_of_bar(self, event: EndOfBarEvent) -> None:
        self._timestamp = event.timestamp


def build_market_state(cfg: BacktestConfig) -> MarketState:
    """Shared last-close / ATR state sized for the configured ATR periods."""
    return MarketState(atr_periods={cfg.order_manager.atr_period, cfg.exits.atr_period})


def build_simulator(cfg: BacktestConfig) -> ExecutionSimulator:
    ex = cfg.execution
    return ExecutionSimulator(
        slippage_bps=ex.slippage_bps,
        commission_per_share=ex.commission_per_share,
        commission_min=ex.commission_min,
        max_volume_pct=ex.max_volume_pct,
        spread_bps=ex.spread_bps,
        impact=ex.impact,
        volume_window=ex.volume_window,
        margin_multiplier=cfg.portfolio.margin_multiplier,
        starting_equity=cfg.portfolio.starting_cash,
    )


def build_components(
    cfg: BacktestConfig,
    strategy: AnyStrategy,
    execution: Component,
    *,
    market: MarketState,
    metrics: PerformanceMetrics,
    starting_equity: float | None = None,
) -> list[Component]:
    """The pipeline in registration order, as configured (persistence not included).

    Backtests pass an :class:`ExecutionSimulator`; paper trading passes a
    broker-backed execution component instead and keeps everything else.
    *starting_equity* (default: the starting cash) is the equity sizing and
    risk use until the first portfolio snapshot; a resumed paper session
    starts with positions, so its equity is not its cash.
    """
    cash = cfg.portfolio.starting_cash
    equity = cash if starting_equity is None else starting_equity
    om, ex, rk, pf = cfg.order_manager, cfg.exits, cfg.risk, cfg.portfolio
    financing = Financing(pf.interest_rate_pct, pf.margin_rate_pct, pf.borrow_rate_pct)
    components: list[Component] = [
        market,
        execution,
        PortfolioTracker(starting_cash=cash, financing=financing),
        strategy,
        OrderManager(
            om.quantity,
            om.allow_short,
            sizing=om.sizing,
            percent_equity=om.percent_equity,
            risk_pct=om.risk_pct,
            atr_period=om.atr_period,
            atr_multiple=om.atr_multiple,
            order_type=OrderType[om.order_type.upper()],
            limit_offset_bps=om.limit_offset_bps,
            time_in_force=TimeInForce[om.time_in_force.upper()],
            starting_equity=equity,
            market=market,
        ),
    ]
    if ex.enabled:
        components.append(
            ExitManager(
                stop_loss_pct=ex.stop_loss_pct,
                take_profit_pct=ex.take_profit_pct,
                stop_loss_atr=ex.stop_loss_atr,
                atr_period=ex.atr_period,
                market=market,
            )
        )
    components += [
        RiskManager(
            rk.max_position,
            rk.max_drawdown_pct,
            starting_equity=equity,
            max_position_pct=rk.max_position_pct,
            max_gross_leverage=rk.max_gross_leverage,
            max_daily_loss_pct=rk.max_daily_loss_pct,
            market=market,
        ),
        metrics,
        EventLogger(),
    ]
    return components


def build_feeds(cfg: BacktestConfig) -> list[Feed]:
    """Construct one feed per symbol, as described by ``cfg.simulation``."""
    sim = cfg.simulation
    if sim.data_source == "yfinance":
        cache = BarCache(sim.cache_dir) if sim.cache_dir else None
        return [
            YFinanceFeed(sym, start=sim.start, end=sim.end, interval=sim.interval, cache=cache)
            for sym in sim.symbols
        ]
    if sim.data_source == "csv":
        return [CSVFeed(sim.csv_path_for(sym), symbol=sym) for sym in sim.symbols]
    # Seeded runs are reproducible; unseeded ones still share one market factor.
    market_seed = sim.seed + 1_000_003 if sim.seed is not None else random.getrandbits(32)
    return [
        SyntheticFeed(
            sym,
            n_bars=sim.n_bars,
            seed=None if sim.seed is None else sim.seed + i,
            start_price=sim.start_price,
            annual_drift=sim.annual_drift,
            annual_volatility=sim.annual_volatility,
            correlation=sim.correlation,
            market_seed=market_seed,
            calendar=sim.calendar,
        )
        for i, sym in enumerate(sim.symbols)
    ]


def _symbol_table(rows: Sequence[SymbolStats]) -> str:
    head = f"  {'Symbol':<8}{'Net P&L':>13}{'Trips':>7}{'Win %':>8}{'Fills':>7}{'B&H %':>9}"
    lines = [head, "  " + "-" * (len(head) - 2)]
    for r in rows:
        lines.append(
            f"  {r.symbol:<8}{r.net_pnl:>13,.2f}{r.round_trips:>7}{r.win_rate_pct:>8.1f}"
            f"{r.fills:>7}{r.buy_hold_return_pct:>+9.2f}"
        )
    return "\n".join(lines) + "\n"
