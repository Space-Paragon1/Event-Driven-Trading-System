"""Paper trading: run a configured strategy on live bars against an Alpaca paper account."""

from __future__ import annotations

import logging
import math
import signal
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import FrameType
from typing import Any, Protocol, TypeVar

from trading.backtest.engine import (
    WarmupSignals,
    build_components,
    build_market_state,
    build_simulator,
)
from trading.bus.event_bus import Component, EventBus
from trading.config import TIMEFRAME_PERIODS_PER_YEAR, BacktestConfig
from trading.errors import BrokerError, ConfigError, SafetyLimitError, TradingError
from trading.events.types import CARRIED, Direction, EndOfBarEvent, FillEvent, MarketDataEvent
from trading.live.alerts import Alerter
from trading.live.alpaca import Account
from trading.live.execution import Broker, BrokerExecution
from trading.live.heartbeat import Heartbeat, TraderStatus
from trading.live.resume import (
    PreviousSession,
    ResumedState,
    SessionBroker,
    find_previous_session,
    reconcile,
)
from trading.logger.structured import log_context
from trading.market_data.calendar import MarketCalendar, Session, day_start, trading_day
from trading.market_data.feed import MemoryFeed, merge_feeds
from trading.market_data.state import MarketState
from trading.metrics.calculator import PerformanceMetrics, PerformanceReport
from trading.order_manager.exits import ExitManager
from trading.order_manager.manager import OrderManager
from trading.persistence.sqlite_writer import SQLiteWriter
from trading.portfolio.tracker import PortfolioTracker
from trading.signal.base import AnyStrategy
from trading.signal.registry import build_strategy

log = logging.getLogger(__name__)

MAX_CONSECUTIVE_ERRORS = 5
OPEN_LEAD = timedelta(minutes=1)  # wake this long before the open, to queue orders for it
CALENDAR_AHEAD = timedelta(days=30)  # how far ahead to fetch the market calendar
STOP_SIGNALS = ("SIGTERM", "SIGINT")  # stop gracefully: finish the current step, then wind down

_C = TypeVar("_C")


class PaperBroker(Broker, SessionBroker, Protocol):
    """Everything the paper trader needs from a broker (see :class:`AlpacaClient`)."""

    def get_account(self) -> Account: ...

    def get_clock(self) -> dict[str, Any]: ...

    def get_calendar(self, start: date, end: date) -> list[Session]: ...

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
    resumed_from: str | None = None  # the session this one continued
    stopped_by: str | None = None  # a signal, "Ctrl-C", "max iterations" or a safety limit
    halted: bool = False  # stopped by a safety limit: the kill switch or the daily order limit

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "resumed_from": self.resumed_from,
            "stopped_by": self.stopped_by,
            "halted": self.halted,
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
        resumed = f", resuming {self.resumed_from}" if self.resumed_from else ""
        stopped = f"; stopped by {self.stopped_by}" if self.stopped_by else ""
        stopped += " (HALTED)" if self.halted else ""
        head = (
            f"\nPaper session {self.run_id}: {self.strategy} on {', '.join(self.symbols)} "
            f"({self.timeframe} bars, {mode}{resumed})\n"
            f"  {self.bars} new bar(s) traded after {self.warmup_bars} warm-up bar(s); "
            f"positions: {held}{stopped}\n"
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
    3. sleeps ``poll_seconds``, or until just before the next open once the
       market has closed (see :mod:`trading.market_data.calendar`).

    **Stopping.** SIGTERM or SIGINT (Ctrl-C) lets the current step finish,
    or cuts a sleep short, then winds the session down as below. A second
    signal stops at once, as an unhandled Ctrl-C would. Signals are only
    handled when :meth:`run` is called from the main thread.

    **Safety limits** halt the trader: it winds down as on a stop signal and
    reports ``halted``. While the ``paper.kill_switch`` file exists it
    refuses to start, and it halts before the next step once the file
    appears. ``paper.max_orders_per_day`` caps the orders sent to the
    broker in the traded symbols per trading day, counting those sent
    earlier that day, so a restart does not reset it; the trader refuses to
    start once the cap is reached and halts when it is reached (see
    :class:`BrokerExecution`). Refusing to start raises
    :class:`SafetyLimitError`, logged as a warning rather than an error, so a
    supervisor that keeps restarting a halted trader does not repeat the
    halt's alert. A dry run sends nothing and ignores both limits.
    ``risk.max_daily_loss_pct`` only refuses new exposure for the day (see
    :class:`RiskManager`).

    Before trading it replays the most recent ``warmup_bars`` completed bars
    through the strategy only, so indicators start warm. Each symbol's last
    warm-up signal is then carried into trading (see :class:`WarmupSignals`),
    so the strategy takes its current position straight away instead of
    waiting for its next signal.

    The strategy trades a virtual account of ``portfolio.starting_cash``
    inside the paper account. To keep the two in step, a new session refuses
    to start while the paper account holds positions or open orders in the
    traded symbols. On exit (``max_iterations`` reached, a stop signal or an
    error) it cancels its open orders but leaves protective exits resting at
    the broker, because positions are left as they are.

    **Resuming** (``resume``, ``paper.resume``) continues the latest session
    stored for the same symbols instead (see :mod:`trading.live.resume`):
    its virtual cash and positions are rebuilt from the broker's fills and
    must match the paper account, its open orders are cancelled, and the
    new session starts holding its positions. Their protective exits are
    placed again (ATR stops keep their level), and the order manager takes
    up the targets the previous session was still working towards, ordering
    any shortfall an interrupted order left. Only warm-up signals from bars
    the previous session never saw are carried into trading. With no
    earlier session, it starts a new one.

    **Heartbeat.** Every ``paper.heartbeat_seconds``, while it trades and
    while it sleeps, the trader logs its status (see :class:`TraderStatus`)
    and rewrites ``paper.heartbeat_file`` with it, if set. A last beat
    reports how the session ended. See :class:`Heartbeat`.

    **Alerts.** Given an :class:`Alerter`, the trader sends the kinds it
    was built for: ``fill`` for every fill, ``error`` for every ERROR it
    logs (a halt, or the error that ended the session), and ``session``
    when the session starts trading and when it ends.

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
        resume:         Overrides ``paper.resume``: continue the latest session
                        stored for the same symbols. Needs persistence; a
                        dry run ignores it.
        max_iterations: Stop after this many loops (default: run until interrupted).
        clock:          Current time, timezone-aware (injectable for tests).
        sleep:          Sleep function (injectable for tests).
        strategy:       Optional strategy instance instead of ``config.strategy``.
        run_id:         Session identifier (random by default).
        alerts:         Where to send alerts (see :class:`Alerter`), if anywhere.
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
        resume: bool | None = None,
        max_iterations: int | None = None,
        clock: Callable[[], datetime] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        strategy: AnyStrategy | None = None,
        run_id: str | None = None,
        alerts: Alerter | None = None,
    ) -> None:
        if max_iterations is not None and max_iterations < 1:
            raise ConfigError(f"max_iterations must be >= 1, got {max_iterations}")
        config = config.with_overrides(
            {
                "paper.timeframe": timeframe,
                "paper.warmup_bars": warmup_bars,
                "paper.poll_seconds": poll_seconds,
                "paper.settle_seconds": settle_seconds,
                "paper.resume": resume,
            }
        )
        paper = config.paper
        if paper.resume and dry_run:
            log.info("A dry run starts a new session; paper.resume is ignored")
            config = config.with_overrides({"paper.resume": False})
            paper = config.paper
        if paper.resume and not config.persistence.enabled:
            raise ConfigError("resuming a session needs persistence: it is read from the run store")
        if config.metrics.periods_per_year is None:
            config = config.with_overrides(
                {"metrics.periods_per_year": TIMEFRAME_PERIODS_PER_YEAR[paper.timeframe]}
            )
        self.config = config
        self.broker = broker
        self.timeframe = paper.timeframe
        self.bar = paper.bar
        self.warmup_bars = paper.warmup_bars
        self.poll_seconds = paper.poll_interval
        self.settle = timedelta(seconds=paper.settle_seconds)
        self.dry_run = dry_run
        self.resume = paper.resume
        self.max_orders_per_day = paper.max_orders_per_day
        self.kill_switch = Path(paper.kill_switch) if paper.kill_switch else None
        self.max_iterations = max_iterations
        self._clock = clock or (lambda: datetime.now(UTC))
        self._sleep = sleep
        self._strategy = strategy
        self.run_id = run_id or uuid.uuid4().hex[:12]
        self.alerts = alerts
        self._last: datetime | None = None
        self._calendar = MarketCalendar([])
        self._calendar_from: date | None = None
        self._stopped_by: str | None = None
        self._halted = False
        self._sent_today = 0  # orders sent to the broker today before the session started
        self._sleeping = False
        self.heartbeat = Heartbeat(
            paper.heartbeat_seconds,
            Path(paper.heartbeat_file) if paper.heartbeat_file else None,
            self._clock,
        )
        # The session's moving parts, for the heartbeat.
        self._tracker: PortfolioTracker | None = None
        self._exec: BrokerExecution | None = None
        self._iteration = 0
        self._traded = 0
        self._failures = 0

    @property
    def symbols(self) -> tuple[str, ...]:
        return self.config.simulation.symbols

    def run(self) -> PaperResult:
        """Trade until ``max_iterations`` loops have run or a stop signal arrives."""
        self._stopped_by = None
        self._halted = False
        self._sleeping = False
        self._iteration = self._traded = self._failures = 0
        with log_context(run_id=self.run_id), self._stop_signals(), self._alerting():
            try:
                return self._run()
            except SafetyLimitError as exc:  # not news: the limit was alerted when it halted
                log.warning("Paper session %s not started: %s", self.run_id, exc)
                raise
            except Exception as exc:
                log.error(
                    "Paper session %s failed: %s",
                    self.run_id,
                    exc,
                    extra={"event": "session_failed", "error": str(exc)},
                )
                raise

    def _run(self) -> PaperResult:
        cfg = self.config
        previous: PreviousSession | None = None
        if not self.dry_run:
            previous = self._preflight()
        self._log_clock()

        strategy = self._strategy or build_strategy(cfg.strategy, cfg.simulation.seed, self.symbols)
        market = build_market_state(cfg)
        warm = EventBus()
        market.register(warm)
        strategy.register(warm)
        carried = WarmupSignals()
        carried.register(warm)
        warmed = 0
        warmup: list[MarketDataEvent] = []  # stored, so the session can be replayed
        for timestamp, bars in self._warmup_slices():
            _publish_slice(warm, timestamp, bars)
            warmup.extend(bars)
            warmed += 1
        log.info("Warmed up on %d bar(s); trading from the next completed bar", warmed)

        # Take over from the previous session as late as possible: from here
        # until the first loop rests them again, its positions have no exits.
        resumed: ResumedState | None = None
        equity = cfg.portfolio.starting_cash
        if previous is not None:
            resumed = reconcile(
                self.broker, previous, self.symbols, bar=self.bar, sleep=self._sleep
            )
            log.info("Resuming session %s: %s", previous.run_id, resumed.describe())
            # The carried positions are bought back at cost, leaving the cash they had.
            cfg = cfg.with_overrides({"portfolio.starting_cash": resumed.cash + resumed.cost})
            equity = _marked_equity(resumed, market)

        broker_exec = (
            None
            if self.dry_run
            else BrokerExecution(
                self.broker,
                prefix=self.run_id,
                clock=self._clock,
                max_orders_per_day=self.max_orders_per_day,
                sent_today=self._sent_today,
            )
        )
        execution: Component = broker_exec if broker_exec is not None else build_simulator(cfg)
        metrics = PerformanceMetrics(
            starting_equity=equity,
            periods_per_year=cfg.periods_per_year,
            risk_free_rate=cfg.metrics.risk_free_rate,
        )
        components = build_components(
            cfg, strategy, execution, market=market, metrics=metrics, starting_equity=equity
        )
        self._tracker = _find(components, PortfolioTracker)
        self._exec = broker_exec
        if resumed is not None and cfg.exits.stop_loss_atr is not None:
            exits = _find(components, ExitManager)
            for symbol, stop in resumed.stops.items():
                exits.keep_stop(symbol, stop)  # the ATR it was set with is gone

        bus = EventBus()
        for component in components:
            component.register(bus)
        if self.alerts is not None:
            self.alerts.register(bus)
        writer: SQLiteWriter | None = None
        if cfg.persistence.enabled:
            writer = SQLiteWriter(cfg.persistence.db_path, self.run_id, clock=self._clock)
            writer.start_run(
                symbols=self.symbols,
                strategy=strategy.name,
                config=cfg.to_dict(),
                kind="dry-run" if self.dry_run else "paper",
                resumed_from=previous.run_id if previous else None,
            )
            writer.record_warmup(warmup)
            writer.register(bus)

        ok = False
        try:
            started = f"Session started: {strategy.name} on {self._names}, {self.timeframe} bars"
            self._alert("session", started + (f", resuming {previous.run_id}" if previous else ""))
            if resumed is not None:
                _take_over(bus, resumed, components, at=carried.last_bar or self._clock())
            if self._stopped_by is None:  # no new orders if told to stop during the warm-up
                carried.replay(bus, after=previous.seen_until if previous else None)
            if writer is not None:
                writer.commit()  # what the next session resumes from
            self._loop(bus, broker_exec, writer)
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
            self._beat("halted" if self._halted else "stopped" if ok else "failed")

        # A failure raised above, and run() alerts it as an error.
        status = self._status("halted" if self._halted else "stopped")
        self._alert("session", f"Session ended: {status}", status.to_dict())
        return PaperResult(
            run_id=self.run_id,
            strategy=strategy.name,
            symbols=self.symbols,
            timeframe=self.timeframe,
            dry_run=self.dry_run,
            warmup_bars=warmed,
            bars=self._traded,
            report=report,
            positions={s.symbol: s.final_position for s in metrics.symbol_stats()},
            resumed_from=previous.run_id if previous else None,
            stopped_by=self._stopped_by,
            halted=self._halted,
        )

    # ------------------------------------------------------------------ steps

    def _preflight(self) -> PreviousSession | None:
        """Check the account; return the session to resume, if resuming one."""
        account = self.broker.get_account()
        if account.status != "ACTIVE" or account.trading_blocked:
            raise TradingError(f"the paper account cannot trade (status {account.status})")
        engaged = self._kill_switch()
        if engaged:
            raise SafetyLimitError(f"{engaged}; remove the file to trade")
        if self.max_orders_per_day is not None:
            today = day_start(trading_day(self._clock()))
            self._sent_today = len(self.broker.list_orders(self.symbols, after=today))
            if self._sent_today >= self.max_orders_per_day:
                raise SafetyLimitError(
                    f"{self._sent_today} orders were sent in {self._names} today, the "
                    f"paper.max_orders_per_day limit; the trader can start again tomorrow"
                )
        if self.resume:
            previous = find_previous_session(self.config.persistence.db_path, self.symbols)
            if previous is not None:
                return previous  # its positions and orders are checked when reconciling
            log.info("No earlier paper session on %s to resume; starting a new one", self._names)
        held = [p for p in self.broker.get_positions() if p.symbol in self.symbols and p.quantity]
        if held:
            listed = ", ".join(f"{p.symbol} ({p.quantity:+d})" for p in held)
            raise TradingError(
                f"the paper account already holds {listed}. A new session starts flat; "
                "close these positions first, trade other symbols, or --resume the session "
                "that holds them."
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
        return None

    @property
    def _names(self) -> str:
        return ", ".join(self.symbols)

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
        self._refresh_calendar(start, now)
        history = self.broker.get_bars(self.symbols, self.timeframe, start=start, end=now)
        feeds = []
        for symbol in self.symbols:
            complete = [b for b in history.get(symbol, []) if self._complete(b, now)]
            if complete:
                newest = complete[-1].timestamp
                self._last = newest if self._last is None else max(self._last, newest)
            done = [b for b in complete if self._in_session(b)]
            feeds.append(MemoryFeed(symbol, done[-self.warmup_bars :] if self.warmup_bars else []))
        if self._last is None:
            self._last = now - self.bar - self.settle
        yield from merge_feeds(feeds)

    def _loop(
        self, bus: EventBus, broker_exec: BrokerExecution | None, writer: SQLiteWriter | None
    ) -> None:
        try:
            while self._stopped_by is None:
                if self.max_iterations is not None and self._iteration >= self.max_iterations:
                    self._stopped_by = "max iterations"
                    break
                self._iteration += 1
                try:
                    if broker_exec is not None:
                        engaged = self._kill_switch()
                        if engaged:
                            self._halt("kill switch", engaged)
                            break
                        broker_exec.poll()
                        bus.run()
                    for timestamp, bars in self._new_slices():
                        _publish_slice(bus, timestamp, bars)
                        self._traded += 1
                    if broker_exec is not None:
                        broker_exec.sync()  # rest new protective orders at the broker
                        bus.run()
                        if broker_exec.limit_reached:
                            self._halt("daily order limit", broker_exec.limit_reached)
                    if writer is not None:
                        writer.commit()
                    self._failures = 0
                except BrokerError as exc:
                    self._failures += 1
                    log.warning("Broker request failed (%d in a row): %s", self._failures, exc)
                    if self._failures >= MAX_CONSECUTIVE_ERRORS:
                        raise
                if self._stopped_by is None and (
                    self.max_iterations is None or self._iteration < self.max_iterations
                ):
                    self._rest(self._pause())
        except KeyboardInterrupt:
            self._stopped_by = self._stopped_by or "Ctrl-C"
            log.info("Interrupted; stopping")
        if self._stopped_by in STOP_SIGNALS:
            log.info("Stopping on %s", self._stopped_by)

    def _new_slices(self) -> list[tuple[datetime, list[MarketDataEvent]]]:
        last = self._last
        assert last is not None
        now = self._clock()
        self._refresh_calendar(last, now)
        bars = self.broker.get_bars(
            self.symbols, self.timeframe, start=last + timedelta(seconds=1), end=now
        )
        complete = {
            symbol: [
                b for b in bars.get(symbol, []) if b.timestamp > last and self._complete(b, now)
            ]
            for symbol in self.symbols
        }
        # Bars outside the session are skipped, but never fetched again.
        self._last = max((b[-1].timestamp for b in complete.values() if b), default=last)
        feeds = [
            MemoryFeed(symbol, [b for b in complete[symbol] if self._in_session(b)])
            for symbol in self.symbols
        ]
        slices = list(merge_feeds(feeds))
        if slices:
            log.info("%d new bar(s) up to %s", len(slices), slices[-1][0].isoformat())
        return slices

    def _complete(self, bar: MarketDataEvent, now: datetime) -> bool:
        return bar.timestamp + self.bar + self.settle <= now

    # ------------------------------------------------------------------ stopping

    def _kill_switch(self) -> str | None:
        """Why the kill switch is engaged (with the note in its file), or ``None``."""
        path = self.kill_switch
        if path is None or not path.exists():
            return None
        try:
            note = " ".join(path.read_text(errors="replace").split())[:200]
        except OSError:
            note = ""
        return f"kill switch {path} is engaged" + (f" ({note})" if note else "")

    def _halt(self, name: str, reason: str) -> None:
        log.error("Halting: %s", reason, extra={"event": "halt", "limit": name, "reason": reason})
        self._stopped_by = self._stopped_by or name
        self._halted = True

    @contextmanager
    def _stop_signals(self) -> Iterator[None]:
        """Handle the stop signals for the duration, then put the old handlers back."""
        if threading.current_thread() is not threading.main_thread():
            yield  # only the main thread may handle signals
            return
        signals = [getattr(signal, name) for name in STOP_SIGNALS]
        previous = {sig: signal.getsignal(sig) for sig in signals}
        for sig in signals:
            signal.signal(sig, self._on_signal)
        try:
            yield
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler if handler is not None else signal.SIG_DFL)

    def _on_signal(self, signum: int, frame: FrameType | None) -> None:
        name = signal.Signals(signum).name
        if self._stopped_by in STOP_SIGNALS:
            log.warning("%s again; stopping at once", name)
            raise KeyboardInterrupt
        self._stopped_by = name
        log.warning(
            "%s received; stopping after the current step (repeat it to stop at once)", name
        )
        if self._sleeping:
            raise _Wakeup

    def _rest(self, seconds: float) -> None:
        """Sleep for *seconds* unless told to stop, beating the heartbeat when it is due."""
        while seconds > 0 and self._stopped_by is None:
            self._beat()
            until_beat = self.heartbeat.wait()
            nap = seconds if until_beat is None else min(seconds, until_beat)
            self._nap(nap)
            seconds -= nap

    def _nap(self, seconds: float) -> None:
        """Sleep for *seconds*, unless told to stop; a stop signal cuts it short.

        The handler raises :class:`_Wakeup` only for the first signal and only
        while ``_sleeping``, which is true only inside the ``try``.
        """
        try:
            self._sleeping = True
            if self._stopped_by is None:
                self._sleep(seconds)
            self._sleeping = False
        except _Wakeup:
            pass
        finally:
            self._sleeping = False

    # ------------------------------------------------------------------ alerts

    @contextmanager
    def _alerting(self) -> Iterator[None]:
        """Send alerts for the duration, if there is somewhere to send them."""
        alerts = self.alerts
        if alerts is None:
            yield
            return
        alerts.start(self.run_id, f"{'dry run' if self.dry_run else 'paper'} {self.run_id}")
        try:
            with alerts.errors_alerted():
                yield
        finally:
            alerts.close()

    def _alert(self, kind: str, text: str, data: Mapping[str, Any] | None = None) -> None:
        if self.alerts is not None:
            self.alerts.send(kind, text, data)

    # ------------------------------------------------------------------ heartbeat

    def _beat(self, state: str = "running") -> None:
        """Report the status: when a beat is due while running, and always once finished."""
        if self.heartbeat.enabled and (state != "running" or self.heartbeat.due()):
            self.heartbeat.beat(self._status(state))

    def _status(self, state: str) -> TraderStatus:
        tracker = self._tracker
        assert tracker is not None
        broker_exec = self._exec
        now = self._clock()
        return TraderStatus(
            run_id=self.run_id,
            state=state,
            stopped_by=self._stopped_by,
            dry_run=self.dry_run,
            market_open=self._calendar.is_open(now),
            iterations=self._iteration,
            bars=self._traded,
            last_bar=self._last,
            equity=tracker.equity,
            positions={s: tracker.position(s).quantity for s in self.symbols},
            working_orders=broker_exec.working_orders if broker_exec else None,
            orders_today=broker_exec.sent_today if broker_exec else None,
            broker_failures=self._failures,
        )

    # ------------------------------------------------------------------ market calendar

    def _refresh_calendar(self, since: datetime, now: datetime) -> None:
        """Make sure the calendar covers *since* up to well beyond *now*."""
        known_until = self._calendar.last_close
        if (
            self._calendar_from is not None
            and since.date() >= self._calendar_from
            and known_until is not None
            and known_until > now + CALENDAR_AHEAD / 2
        ):
            return
        start = since.date() - timedelta(days=1)
        self._calendar = MarketCalendar(
            self.broker.get_calendar(start, (now + CALENDAR_AHEAD).date())
        )
        self._calendar_from = start

    def _in_session(self, bar: MarketDataEvent) -> bool:
        """Whether *bar* falls in regular trading hours (daily bars always do)."""
        return self._calendar.overlaps(bar.timestamp, bar.timestamp + self.bar)

    def _pause(self) -> float:
        """Seconds until the next loop: the poll interval, or longer while the market is closed.

        A closed market is polled until its last bar has completed, then left
        until just before the next open. Bars that completed meanwhile (such
        as a daily bar) are traded then, so their orders queue for the open.
        """
        now = self._clock()
        calendar = self._calendar
        closed_at = calendar.previous_close(now)
        next_open = calendar.next_open(now)
        if (
            calendar.is_open(now)
            or next_open is None
            or closed_at is None
            or now < closed_at + self.settle + timedelta(seconds=self.poll_seconds)
        ):
            return self.poll_seconds
        wait = (next_open - OPEN_LEAD - now).total_seconds()
        if wait <= self.poll_seconds:
            return self.poll_seconds
        log.info(
            "Market closed; waiting %s for the open at %s",
            _duration(wait),
            next_open.isoformat(timespec="minutes"),
        )
        return wait


def _take_over(
    bus: EventBus, resumed: ResumedState, components: Sequence[Component], *, at: datetime
) -> None:
    """Open the session holding the previous one's positions, and resume its targets."""
    for n, (symbol, pos) in enumerate(sorted(resumed.positions.items()), start=1):
        bus.publish(
            FillEvent(
                symbol=symbol,
                timestamp=at,
                fill_id=f"C{n:06d}",
                order_id=CARRIED,
                direction=Direction.BUY if pos.quantity > 0 else Direction.SELL,
                quantity=abs(pos.quantity),
                fill_price=pos.avg_cost,
                commission=0.0,
            )
        )
    bus.run()  # every component now holds the positions; exits are placed for them
    if resumed.targets:
        _find(components, OrderManager).resume(resumed.targets, at)
        bus.run()


class _Wakeup(Exception):
    """Raised by the signal handler to cut a sleep short."""


def _duration(seconds: float) -> str:
    minutes = round(seconds / 60)
    return f"{minutes // 60}h {minutes % 60:02d}m"


def _marked_equity(resumed: ResumedState, market: MarketState) -> float:
    """The resumed account's equity at the last warm-up closes."""
    return resumed.cash + math.fsum(
        pos.quantity * (market.last_close(symbol) or pos.avg_cost)
        for symbol, pos in resumed.positions.items()
    )


def _find(components: Sequence[Component], kind: type[_C]) -> _C:
    return next(c for c in components if isinstance(c, kind))


def _publish_slice(bus: EventBus, timestamp: datetime, bars: Sequence[MarketDataEvent]) -> None:
    for bar in bars:
        bus.publish(bar)
    bus.run()
    bus.publish(EndOfBarEvent(timestamp=timestamp))
    bus.run()
