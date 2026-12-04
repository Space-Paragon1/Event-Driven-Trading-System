"""Paper trading: run a configured strategy on live bars against an Alpaca paper account."""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from trading.backtest.engine import (
    WarmupSignals,
    build_components,
    build_market_state,
    build_simulator,
)
from trading.bus.event_bus import Component, EventBus
from trading.config import TIMEFRAME_PERIODS_PER_YEAR, BacktestConfig
from trading.errors import BrokerError, ConfigError, TradingError
from trading.events.types import EndOfBarEvent, MarketDataEvent
from trading.live.alpaca import Account, BrokerOrder, BrokerPosition
from trading.live.execution import Broker, BrokerExecution
from trading.market_data.feed import MemoryFeed, merge_feeds
from trading.metrics.calculator import PerformanceMetrics, PerformanceReport
from trading.persistence.sqlite_writer import SQLiteWriter
from trading.signal.base import AnyStrategy
from trading.signal.registry import build_strategy

log = logging.getLogger(__name__)

MAX_CONSECUTIVE_ERRORS = 5


class PaperBroker(Broker, Protocol):
    """Everything the paper trader needs from a broker (see :class:`AlpacaClient`)."""

    def get_account(self) -> Account: ...

    def get_clock(self) -> dict[str, Any]: ...

    def get_positions(self) -> list[BrokerPosition]: ...

    def list_open_orders(self, symbols: Sequence[str]) -> list[BrokerOrder]: ...

    def get_bars(
        self,
        symbols: Sequence[str],
        timeframe: str,
        start: datetime,
        end: datetime | None = None,
    ) -> dict[str, list[MarketDataEvent]]: ...


@dataclass(frozen=True)
class PaperResult:
    """Summary of a paper-trading session."""

    run_id: str
    strategy: str
    symbols: tuple[str, ...]
    timeframe: str
    dry_run: bool
    warmup_bars: int
    bars: int  # slices traded on
    report: PerformanceReport | None
    positions: Mapping[str, int]

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "strategy": self.strategy,
            "symbols": list(self.symbols),
            "timeframe": self.timeframe,
            "dry_run": self.dry_run,
            "warmup_bars": self.warmup_bars,
            "bars": self.bars,
            "positions": dict(self.positions),
            "metrics": self.report.to_dict() if self.report else None,
        }

    def __str__(self) -> str:
        mode = "dry run (simulated fills)" if self.dry_run else "Alpaca paper account"
        held = ", ".join(f"{s} {q:+d}" for s, q in self.positions.items() if q) or "flat"
        head = (
            f"\nPaper session {self.run_id}: {self.strategy} on {', '.join(self.symbols)} "
            f"({self.timeframe} bars, {mode})\n"
            f"  {self.bars} new bar(s) traded after {self.warmup_bars} warm-up bar(s); "
            f"positions: {held}\n"
        )
        return head + (str(self.report) if self.report else "  No completed bars yet.\n")


class PaperTrader:
    """Run the backtest pipeline on live bars, sending orders to an Alpaca paper account.

    The pipeline is the one the backtester uses (strategy, order manager,
    exits, risk, portfolio, metrics, persistence) with
    :class:`BrokerExecution` in place of the simulator. Each loop it:

    1. polls the broker for fills and cancellations of working orders;
    2. fetches bars that have completed since the last loop and feeds them
       through the pipeline slice by slice, exactly like a backtest;
    3. sleeps ``poll_seconds``.

    Before trading it replays the most recent ``warmup_bars`` completed bars
    through the strategy only, so indicators start warm. Each symbol's last
    warm-up signal is then carried into trading (see :class:`WarmupSignals`),
    so the strategy takes its current position straight away instead of
    waiting for its next signal.

    The strategy trades a virtual account of ``portfolio.starting_cash``
    inside the paper account. To keep the two in step, the trader refuses to
    start while the paper account holds positions or open orders in the
    traded symbols. On exit (``max_iterations`` reached, Ctrl-C or an error)
    it cancels its open orders but leaves protective exits resting at the
    broker, because positions are left as they are.

    With ``dry_run`` the bars are live but fills come from the execution
    simulator, and nothing is sent to the broker.

    Args:
        config:         Strategy, sizing, exits, risk, persistence and ``paper``
                        settings. ``simulation.symbols`` are the symbols to
                        trade; the rest of ``simulation`` is ignored.
        broker:         Alpaca client (or a compatible fake).
        timeframe:      Overrides ``paper.timeframe``: ``1Min``, ``5Min``,
                        ``15Min``, ``30Min``, ``1Hour`` or ``1Day``.
        warmup_bars:    Overrides ``paper.warmup_bars``, the completed bars
                        replayed before trading.
        poll_seconds:   Overrides ``paper.poll_seconds``, the delay between
                        loops (default: a quarter of a bar, 5–60 s).
        settle_seconds: Overrides ``paper.settle_seconds``, the wait after a
                        bar's end before treating it as complete.
        dry_run:        Simulate fills instead of sending orders.
        max_iterations: Stop after this many loops (default: run until interrupted).
        clock:          Current time, timezone-aware (injectable for tests).
        sleep:          Sleep function (injectable for tests).
        strategy:       Optional strategy instance instead of ``config.strategy``.
        run_id:         Session identifier (random by default).
    """

    def __init__(
        self,
        config: BacktestConfig,
        broker: PaperBroker,
        *,
        timeframe: str | None = None,
        warmup_bars: int | None = None,
        poll_seconds: float | None = None,
        settle_seconds: float | None = None,
        dry_run: bool = False,
        max_iterations: int | None = None,
        clock: Callable[[], datetime] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        strategy: AnyStrategy | None = None,
        run_id: str | None = None,
    ) -> None:
        if max_iterations is not None and max_iterations < 1:
            raise ConfigError(f"max_iterations must be >= 1, got {max_iterations}")
        config = config.with_overrides(
            {
                "paper.timeframe": timeframe,
                "paper.warmup_bars": warmup_bars,
                "paper.poll_seconds": poll_seconds,
                "paper.settle_seconds": settle_seconds,
            }
        )
        paper = config.paper
        if config.metrics.periods_per_year is None:
            config = config.with_overrides(
                {"metrics.periods_per_year": TIMEFRAME_PERIODS_PER_YEAR[paper.timeframe]}
            )
        self.config = config
        self.broker = broker
        self.timeframe = paper.timeframe
        self.bar = paper.bar
        self.warmup_bars = paper.warmup_bars
        default_poll = max(5.0, min(60.0, self.bar.total_seconds() / 4))
        self.poll_seconds = paper.poll_seconds or default_poll
        self.settle = timedelta(seconds=paper.settle_seconds)
        self.dry_run = dry_run
        self.max_iterations = max_iterations
        self._clock = clock or (lambda: datetime.now(UTC))
        self._sleep = sleep
        self._strategy = strategy
        self.run_id = run_id or uuid.uuid4().hex[:12]
        self._last: datetime | None = None

    @property
    def symbols(self) -> tuple[str, ...]:
        return self.config.simulation.symbols

    def run(self) -> PaperResult:
        """Trade until ``max_iterations`` loops have run or the user presses Ctrl-C."""
        cfg = self.config
        if not self.dry_run:
            self._preflight()
        self._log_clock()

        strategy = self._strategy or build_strategy(cfg.strategy, cfg.simulation.seed, self.symbols)
        market = build_market_state(cfg)
        broker_exec = (
            None
            if self.dry_run
            else BrokerExecution(self.broker, prefix=self.run_id, clock=self._clock)
        )
        execution: Component = broker_exec if broker_exec is not None else build_simulator(cfg)
        metrics = PerformanceMetrics(
            starting_equity=cfg.portfolio.starting_cash,
            periods_per_year=cfg.periods_per_year,
            risk_free_rate=cfg.metrics.risk_free_rate,
        )
        components = build_components(cfg, strategy, execution, market=market, metrics=metrics)

        warm = EventBus()
        market.register(warm)
        strategy.register(warm)
        carried = WarmupSignals()
        carried.register(warm)
        warmed = 0
        for timestamp, bars in self._warmup_slices():
            _publish_slice(warm, timestamp, bars)
            warmed += 1
        log.info("Warmed up on %d bar(s); trading from the next completed bar", warmed)

        bus = EventBus()
        for component in components:
            component.register(bus)
        writer: SQLiteWriter | None = None
        if cfg.persistence.enabled:
            writer = SQLiteWriter(cfg.persistence.db_path, self.run_id)
            writer.start_run(
                symbols=self.symbols, strategy=strategy.name, config=cfg.to_dict(), kind="paper"
            )
            writer.register(bus)

        traded = 0
        ok = False
        try:
            carried.replay(bus)
            traded = self._loop(bus, broker_exec, writer)
            ok = True
        finally:
            if broker_exec is not None:
                try:
                    broker_exec.shutdown("trader stopped")
                    bus.run()
                except BrokerError as exc:  # pragma: no cover - best effort on the way out
                    log.error("Could not cancel open orders: %s. Check the Alpaca dashboard.", exc)
            report = metrics.report() if metrics.equity_curve else None
            if writer is not None:
                if ok:
                    writer.finish_run(report.to_dict() if report else {})
                writer.close()

        return PaperResult(
            run_id=self.run_id,
            strategy=strategy.name,
            symbols=self.symbols,
            timeframe=self.timeframe,
            dry_run=self.dry_run,
            warmup_bars=warmed,
            bars=traded,
            report=report,
            positions={s.symbol: s.final_position for s in metrics.symbol_stats()},
        )

    # ------------------------------------------------------------------ steps

    def _preflight(self) -> None:
        account = self.broker.get_account()
        if account.status != "ACTIVE" or account.trading_blocked:
            raise TradingError(f"the paper account cannot trade (status {account.status})")
        held = [p for p in self.broker.get_positions() if p.symbol in self.symbols and p.quantity]
        if held:
            listed = ", ".join(f"{p.symbol} ({p.quantity:+d})" for p in held)
            raise TradingError(
                f"the paper account already holds {listed}. The strategy starts flat; "
                "close these positions first or trade other symbols."
            )
        open_orders = self.broker.list_open_orders(self.symbols)
        if open_orders:
            listed = ", ".join(sorted({o.symbol for o in open_orders}))
            raise TradingError(f"the paper account has open orders in {listed}; cancel them first")
        cash = self.config.portfolio.starting_cash
        if cash > account.buying_power:
            log.warning(
                "portfolio.starting_cash (%.2f) exceeds the account's buying power (%.2f); "
                "large orders may be rejected",
                cash,
                account.buying_power,
            )

    def _log_clock(self) -> None:
        try:
            clock = self.broker.get_clock()
        except BrokerError as exc:
            log.warning("Market clock unavailable: %s", exc)
            return
        if clock.get("is_open"):
            log.info("Market is open (closes %s)", clock.get("next_close"))
        else:
            log.info("Market is closed (opens %s); waiting for new bars", clock.get("next_open"))

    def _warmup_slices(self) -> Iterator[tuple[datetime, list[MarketDataEvent]]]:
        now = self._clock()
        # Calendar time that holds enough bars: trading days are about 5/7 of
        # all days, and a trading day holds about 6.5 of 24 hours of bars.
        factor = 1.5 if self.bar >= timedelta(days=1) else 5.5
        start = now - self.bar * max(self.warmup_bars, 1) * factor - timedelta(days=5)
        history = self.broker.get_bars(self.symbols, self.timeframe, start=start, end=now)
        feeds = []
        for symbol in self.symbols:
            done = [b for b in history.get(symbol, []) if self._complete(b, now)]
            if done:
                newest = done[-1].timestamp
                self._last = newest if self._last is None else max(self._last, newest)
            feeds.append(MemoryFeed(symbol, done[-self.warmup_bars :] if self.warmup_bars else []))
        if self._last is None:
            self._last = now - self.bar - self.settle
        yield from merge_feeds(feeds)

    def _loop(
        self, bus: EventBus, broker_exec: BrokerExecution | None, writer: SQLiteWriter | None
    ) -> int:
        traded = 0
        failures = 0
        iteration = 0
        try:
            while self.max_iterations is None or iteration < self.max_iterations:
                iteration += 1
                try:
                    if broker_exec is not None:
                        broker_exec.poll()
                        bus.run()
                    for timestamp, bars in self._new_slices():
                        _publish_slice(bus, timestamp, bars)
                        traded += 1
                    if broker_exec is not None:
                        broker_exec.sync()  # rest new protective orders at the broker
                        bus.run()
                    if writer is not None:
                        writer.commit()
                    failures = 0
                except BrokerError as exc:
                    failures += 1
                    log.warning("Broker request failed (%d in a row): %s", failures, exc)
                    if failures >= MAX_CONSECUTIVE_ERRORS:
                        raise
                if self.max_iterations is None or iteration < self.max_iterations:
                    self._sleep(self.poll_seconds)
        except KeyboardInterrupt:
            log.info("Interrupted; stopping")
        return traded

    def _new_slices(self) -> list[tuple[datetime, list[MarketDataEvent]]]:
        assert self._last is not None
        now = self._clock()
        bars = self.broker.get_bars(
            self.symbols, self.timeframe, start=self._last + timedelta(seconds=1), end=now
        )
        feeds = [
            MemoryFeed(
                symbol,
                [
                    b
                    for b in bars.get(symbol, [])
                    if b.timestamp > self._last and self._complete(b, now)
                ],
            )
            for symbol in self.symbols
        ]
        slices = list(merge_feeds(feeds))
        if slices:
            self._last = slices[-1][0]
            log.info("%d new bar(s) up to %s", len(slices), self._last.isoformat())
        return slices

    def _complete(self, bar: MarketDataEvent, now: datetime) -> bool:
        return bar.timestamp + self.bar + self.settle <= now


def _publish_slice(bus: EventBus, timestamp: datetime, bars: Sequence[MarketDataEvent]) -> None:
    for bar in bars:
        bus.publish(bar)
    bus.run()
    bus.publish(EndOfBarEvent(timestamp=timestamp))
    bus.run()
