"""End-to-end tests for PaperTrader, with a fake broker and a clock that moves on sleep."""

from __future__ import annotations

import dataclasses
import json
import logging
import signal
import sqlite3
import threading
from collections.abc import Callable, Mapping
from contextlib import closing
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any

import pytest

from tests.fake_broker import DAY0, FakeBroker, FakeClock, daily_bars
from tests.webhook_server import FakeWebhook
from trading.config import BacktestConfig
from trading.errors import BrokerError, ConfigError, SafetyLimitError, TradingError
from trading.events.types import Direction, MarketDataEvent
from trading.live.alerts import Alerter
from trading.live.alpaca import BrokerOrder, BrokerPosition
from trading.live.trader import PaperResult, PaperTrader
from trading.logger.structured import JsonFormatter
from trading.market_data.calendar import Session
from trading.persistence.sqlite_writer import SQLiteWriter
from trading.signal.base import Signal, Strategy

DAY = 86_400.0


class AlwaysLong(Strategy):
    """Wants to be long on every bar; target-position sizing trades it once."""

    name = "always_long"

    def on_bar(self, bar: MarketDataEvent) -> Signal:
        return Direction.BUY, 1.0


def _config(**overrides: Any) -> BacktestConfig:
    """A config for AAPL; no persistence, and no heartbeat unless a test turns it on."""
    return BacktestConfig().with_overrides(
        {
            "simulation.symbols": ["AAPL"],
            "persistence.enabled": False,
            "paper.heartbeat_seconds": None,
            **overrides,
        },
        skip_none=False,
    )


def _world(days: float = 5.5, *symbols: str) -> tuple[FakeBroker, FakeClock]:
    """Daily bars from DAY0, with the clock *days* later: bars 0-4 complete, bar 5 forming."""
    clock = FakeClock(DAY0 + timedelta(days=days))
    broker = FakeBroker(clock=clock)
    for symbol in symbols or ("AAPL",):
        broker.bars[symbol] = daily_bars([100.0 + i for i in range(12)], symbol=symbol)
    return broker, clock


def _trader(
    broker: FakeBroker, clock: FakeClock, config: BacktestConfig | None = None, **kwargs: Any
) -> PaperTrader:
    kwargs.setdefault("warmup_bars", 3)
    kwargs.setdefault("poll_seconds", DAY)
    kwargs.setdefault("max_iterations", 4)
    kwargs.setdefault("strategy", AlwaysLong())
    kwargs.setdefault("sleep", clock.sleep)
    kwargs.setdefault("run_id", "t1")
    return PaperTrader(config or _config(), broker, clock=clock, **kwargs)


def _db_rows(db: Path, sql: str) -> list[tuple[Any, ...]]:
    with closing(sqlite3.connect(db)) as conn:
        return conn.execute(sql).fetchall()


# --------------------------------------------------------------------------- trading


def test_trades_bars_that_complete_during_the_session() -> None:
    broker, clock = _world()
    broker.fill_price = 106.0
    result = _trader(broker, clock).run()

    assert result.warmup_bars == 3
    assert result.bars == 3  # bars 5, 6 and 7 complete while it runs
    (sent,) = broker.submitted  # the carried warm-up BUY; later BUYs add nothing
    assert (sent["client_order_id"], sent["side"], sent["quantity"]) == ("t1-O000001", "buy", 100)
    assert result.positions == {"AAPL": 100}
    assert result.report is not None
    assert result.report.n_bars == 3
    assert clock.sleeps == [DAY] * 3  # no sleep after the last loop


def test_open_orders_are_cancelled_when_the_trader_stops() -> None:
    broker, clock = _world()
    result = _trader(broker, clock).run()  # the broker never fills
    assert broker.cancelled == ["b1"]
    assert result.positions == {"AAPL": 0}


def test_protective_exits_rest_at_the_broker_and_outlive_the_session(
    caplog: pytest.LogCaptureFixture,
) -> None:
    broker, clock = _world()
    broker.fill_on_submit = 100.0
    config = _config(**{"exits.stop_loss_pct": 5.0, "exits.take_profit_pct": 10.0})
    with caplog.at_level("INFO", logger="trading.live.execution"):
        result = _trader(broker, clock, config, max_iterations=2).run()
    assert [(o["order_type"], o["quantity"]) for o in broker.submitted] == [
        ("market", 100),
        ("oco", 100),
    ]
    oco = broker.submitted[1]
    assert (oco["side"], oco["stop_price"], oco["limit_price"]) == ("sell", 95.0, 110.0)
    assert result.positions == {"AAPL": 100}
    assert broker.open_in("AAPL") == ["b2", "b2-sl"]  # still protecting the position
    assert "Left 2 protective order(s) resting" in caplog.text


def test_a_stop_filled_at_the_broker_closes_the_position() -> None:
    broker, clock = _world()
    broker.fill_on_submit = 100.0
    config = _config(**{"exits.stop_loss_pct": 5.0, "strategy.type": "buy_and_hold"})
    trader = _trader(broker, clock, config, strategy=None, max_iterations=3)

    def sleep(seconds: float) -> None:
        clock.sleep(seconds)
        if broker.open_in("AAPL") == ["b2"]:
            broker.set("b2", status="filled", filled=100, avg=94.5)  # stopped out overnight

    trader._sleep = sleep
    result = trader.run()
    assert [o["order_type"] for o in broker.submitted] == ["market", "stop"]
    assert result.positions == {"AAPL": 0}
    assert result.report is not None
    assert result.report.total_trades == 1


def test_dry_run_simulates_fills_and_sends_nothing() -> None:
    broker, clock = _world()
    broker.positions = [BrokerPosition("AAPL", 5, 1.0)]  # pre-flight is skipped
    result = _trader(broker, clock, dry_run=True).run()
    assert broker.submitted == []
    assert result.positions == {"AAPL": 100}  # filled by the simulator at bar 5's open
    assert "dry run (simulated fills)" in str(result)
    assert result.to_dict()["dry_run"] is True


def test_several_symbols_trade_as_one_portfolio() -> None:
    broker, clock = _world(5.5, "AAPL", "MSFT")
    config = _config(**{"simulation.symbols": ["AAPL", "MSFT"]})
    result = _trader(broker, clock, config, dry_run=True).run()
    assert result.symbols == ("AAPL", "MSFT")
    assert result.bars == 3
    assert result.positions == {"AAPL": 100, "MSFT": 100}


def test_strategy_defaults_to_the_configured_one() -> None:
    broker, clock = _world()
    result = _trader(broker, clock, strategy=None, max_iterations=1).run()
    assert result.strategy == "ma_crossover"


def test_session_is_stored_as_a_paper_run(tmp_path: Path) -> None:
    db = tmp_path / "paper.db"
    broker, clock = _world()
    broker.fill_price = 106.0
    config = _config(**{"persistence.enabled": True, "persistence.db_path": str(db)})
    _trader(broker, clock, config).run()

    ((kind, finished, report),) = _db_rows(
        db, "SELECT kind, finished_at, report_json FROM runs WHERE run_id = 't1'"
    )
    assert (kind, finished is not None) == ("paper", True)
    assert json.loads(report)["n_bars"] == 3
    assert _db_rows(db, "SELECT quantity, fill_price FROM fills") == [(100, 106.0)]


def test_the_warm_up_bars_are_stored_apart_from_the_traded_ones(tmp_path: Path) -> None:
    db = tmp_path / "paper.db"
    broker, clock = _world()
    config = _config(**{"persistence.enabled": True, "persistence.db_path": str(db)})
    _trader(broker, clock, config).run()

    day = [(DAY0 + timedelta(days=n)).isoformat() for n in range(8)]
    assert _db_rows(db, "SELECT run_id, timestamp, close FROM warmup_bars") == [
        ("t1", day[2], 102.0), ("t1", day[3], 103.0), ("t1", day[4], 104.0)
    ]  # fmt: skip
    assert _db_rows(db, "SELECT timestamp FROM market_data") == [(t,) for t in day[5:8]]


# --------------------------------------------------------------------------- warm-up


def test_warm_up_requests_enough_history() -> None:
    broker, clock = _world()
    start = clock.now
    _trader(broker, clock, warmup_bars=10, max_iterations=1).run()
    # 1.5 calendar days per daily bar, plus slack for holidays.
    assert broker.bar_calls[0] == (start - timedelta(days=15) - timedelta(days=5), start)

    hourly = FakeBroker(clock=clock)
    _trader(hourly, clock, timeframe="1Hour", warmup_bars=10, max_iterations=1).run()
    assert hourly.bar_calls[0][0] == start - timedelta(hours=55) - timedelta(days=5)


def test_the_last_warm_up_signal_is_traded_at_the_start() -> None:
    """The strategy takes its current position before any new bar completes."""
    broker, clock = _world()
    result = _trader(broker, clock, max_iterations=1).run()
    assert result.bars == 0  # bar 5 is still forming
    (sent,) = broker.submitted
    assert (sent["side"], sent["quantity"], sent["order_type"]) == ("buy", 100, "market")


def test_buy_and_hold_enters_after_a_warm_up() -> None:
    """Regression: buy-and-hold signals only on its first bar, which warm-up used to swallow."""
    broker, clock = _world()
    broker.fill_price = 104.0
    config = _config(**{"strategy.type": "buy_and_hold"})
    result = _trader(broker, clock, config, strategy=None).run()
    assert [o["side"] for o in broker.submitted] == ["buy"]
    assert result.positions == {"AAPL": 100}


def test_a_flat_warm_up_signal_sends_nothing() -> None:
    class ExitThenHold(Strategy):
        name = "exit_then_hold"

        def on_bar(self, bar: MarketDataEvent) -> Signal:
            return (Direction.EXIT if bar.close < 104.0 else Direction.HOLD), 1.0

    broker, clock = _world()
    _trader(broker, clock, strategy=ExitThenHold(), max_iterations=1).run()
    assert broker.submitted == []


def test_without_history_trading_starts_with_the_next_bar() -> None:
    broker, clock = _world(0.5)  # bar 0 is still forming
    result = _trader(broker, clock, max_iterations=2).run()
    assert result.warmup_bars == 0
    assert result.bars == 1


def test_zero_warm_up_still_skips_bars_completed_before_the_start() -> None:
    broker, clock = _world()
    result = _trader(broker, clock, warmup_bars=0, max_iterations=2).run()
    assert result.warmup_bars == 0
    assert result.bars == 1  # only bar 5


# --------------------------------------------------------------------------- pre-flight


def test_refuses_an_account_that_cannot_trade() -> None:
    broker, clock = _world()
    broker.account = dataclasses.replace(broker.account, status="ACCOUNT_CLOSED")
    with pytest.raises(TradingError, match="cannot trade"):
        _trader(broker, clock).run()
    broker.account = dataclasses.replace(broker.account, status="ACTIVE", trading_blocked=True)
    with pytest.raises(TradingError, match="cannot trade"):
        _trader(broker, clock).run()


def test_refuses_existing_positions_in_traded_symbols() -> None:
    broker, clock = _world()
    broker.positions = [BrokerPosition("AAPL", -5, 100.0)]
    with pytest.raises(TradingError, match=r"already holds AAPL \(-5\)"):
        _trader(broker, clock).run()

    broker.positions = [BrokerPosition("MSFT", 5, 100.0)]  # other symbols are fine
    assert _trader(broker, clock, max_iterations=1).run().bars == 0


def test_refuses_open_orders_in_traded_symbols() -> None:
    broker, clock = _world()
    broker.open_orders = [BrokerOrder("x", "", "AAPL", "buy", "new", 1, 0, None, None)]
    with pytest.raises(TradingError, match="open orders in AAPL"):
        _trader(broker, clock).run()
    assert broker.submitted == []


def test_warns_when_virtual_cash_exceeds_buying_power(caplog: pytest.LogCaptureFixture) -> None:
    broker, clock = _world()
    broker.account = dataclasses.replace(broker.account, buying_power=50_000.0)
    _trader(broker, clock, max_iterations=1).run()
    assert "exceeds the account's buying power" in caplog.text


@pytest.mark.parametrize(
    ("market_clock", "message"),
    [
        ({"is_open": True, "next_close": "21:00Z"}, "Market is open (closes 21:00Z)"),
        ({"is_open": False, "next_open": "14:30Z"}, "Market is closed (opens 14:30Z)"),
    ],
)
def test_logs_the_market_clock(
    market_clock: dict[str, Any], message: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO")
    broker, clock = _world()
    broker.market_clock = market_clock
    _trader(broker, clock, max_iterations=1).run()
    assert message in caplog.text


def test_unavailable_market_clock_is_not_fatal(caplog: pytest.LogCaptureFixture) -> None:
    broker, clock = _world()
    broker.clock_error = BrokerError("GET /v2/clock: HTTP 503: busy", 503)
    _trader(broker, clock, max_iterations=1).run()
    assert "Market clock unavailable" in caplog.text


# --------------------------------------------------------------------------- failures


def test_transient_broker_errors_are_ridden_out(caplog: pytest.LogCaptureFixture) -> None:
    broker, clock = _world()
    broker.bar_errors = {1: BrokerError("timed out"), 2: BrokerError("timed out")}
    result = _trader(broker, clock, max_iterations=5).run()
    assert "Broker request failed (2 in a row)" in caplog.text
    assert result.bars == 4  # bars 5 and 6 arrive together once the API recovers


def test_only_failures_in_a_row_stop_the_session() -> None:
    broker, clock = _world()
    down = BrokerError("timed out")
    broker.bar_errors = {**dict.fromkeys(range(1, 5), down), **dict.fromkeys(range(6, 10), down)}
    result = _trader(broker, clock, max_iterations=10).run()  # 4 failures, 1 success, 4 more
    assert result.stopped_by == "max iterations"


def test_persistent_broker_errors_stop_the_session(tmp_path: Path) -> None:
    db = tmp_path / "paper.db"
    broker, clock = _world()
    broker.bar_errors = {i: BrokerError("down") for i in range(1, 20)}
    config = _config(**{"persistence.enabled": True, "persistence.db_path": str(db)})
    with pytest.raises(BrokerError, match="down"):
        _trader(broker, clock, config, max_iterations=None).run()
    assert clock.sleeps == [DAY] * 4  # five failures in a row
    assert _db_rows(db, "SELECT finished_at FROM runs") == [(None,)]


def test_ctrl_c_ends_the_session_cleanly(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("INFO")

    def interrupt(seconds: float) -> None:
        raise KeyboardInterrupt

    broker, clock = _world()
    result = _trader(broker, clock, sleep=interrupt, max_iterations=None).run()
    assert "Interrupted; stopping" in caplog.text
    assert result.stopped_by == "Ctrl-C"
    assert (result.bars, result.report) == (0, None)
    assert "No completed bars yet." in str(result)
    assert "positions: flat" in str(result)


# --------------------------------------------------------------------------- stop signals


def _signal_on_sleep(
    clock: FakeClock, sig: signal.Signals
) -> tuple[Callable[[float], None], list[float]]:
    """A sleep that gets *sig* part-way through its first call, and the sleeps asked for."""
    asked: list[float] = []

    def sleep(seconds: float) -> None:
        asked.append(seconds)
        if len(asked) == 1:
            signal.raise_signal(sig)  # the handler runs before this returns
        clock.sleep(seconds)

    return sleep, asked


def _signal_on_fetch(broker: FakeBroker, call: int, *signals: signal.Signals) -> None:
    """Send *signals* to this process during the broker's *call*-th bar request (from 0)."""
    fetch = broker.get_bars

    def get_bars(*args: Any, **kwargs: Any) -> dict[str, list[MarketDataEvent]]:
        if len(broker.bar_calls) == call:
            for sig in signals:
                signal.raise_signal(sig)
        return fetch(*args, **kwargs)

    broker.get_bars = get_bars  # type: ignore[method-assign]


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
def test_a_stop_signal_cuts_the_sleep_short_and_winds_down(
    sig: signal.Signals, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO")
    broker, clock = _world()
    sleep, asked = _signal_on_sleep(clock, sig)
    result = _trader(broker, clock, _stored(tmp_path), sleep=sleep, max_iterations=None).run()
    assert (asked, clock.sleeps) == ([DAY], [])  # the sleep was cut short, and not resumed
    assert broker.cancelled == ["b1"]  # the unfilled entry, as on any stop
    assert result.stopped_by == sig.name
    assert f"Stopping on {sig.name}" in caplog.text
    finished = _db_rows(tmp_path / "paper.db", "SELECT finished_at IS NOT NULL FROM runs")
    assert finished == [(1,)]


def test_a_stop_signal_lets_the_current_step_finish() -> None:
    broker, clock = _world()
    broker.fill_price = 106.0
    _signal_on_fetch(broker, 2, signal.SIGTERM)  # the second loop's request, after a day
    result = _trader(broker, clock, max_iterations=None).run()
    assert (result.bars, result.positions) == (1, {"AAPL": 100})  # bar 5 was still traded
    assert clock.sleeps == [DAY]  # and then it stopped without sleeping
    assert result.stopped_by == "SIGTERM"


def test_a_second_signal_stops_at_once(caplog: pytest.LogCaptureFixture) -> None:
    broker, clock = _world()
    _signal_on_fetch(broker, 2, signal.SIGTERM, signal.SIGTERM)
    result = _trader(broker, clock, max_iterations=None).run()
    assert result.bars == 0  # the request was abandoned
    assert broker.cancelled == ["b1"]  # but the session still wound down
    assert result.stopped_by == "SIGTERM"
    assert "SIGTERM again; stopping at once" in caplog.text


def test_a_stop_signal_during_the_warm_up_sends_nothing() -> None:
    broker, clock = _world()
    _signal_on_fetch(broker, 0, signal.SIGTERM)
    result = _trader(broker, clock, max_iterations=None).run()
    assert broker.submitted == []  # the warm-up signal is not acted on
    assert (result.bars, clock.sleeps, result.stopped_by) == (0, [], "SIGTERM")


def test_a_trader_can_run_again_after_stopping() -> None:
    broker, clock = _world()
    trader = _trader(broker, clock, dry_run=True, max_iterations=2)
    first, second = trader.run(), trader.run()
    assert clock.sleeps == [DAY, DAY]  # each run loops twice
    assert (first.bars, second.bars) == (1, 1)  # and counts only its own bars


def test_signal_handlers_are_put_back() -> None:
    before = [signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)]
    broker, clock = _world()
    _trader(broker, clock).run()
    assert [signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)] == before


def test_off_the_main_thread_signals_are_left_alone() -> None:
    broker, clock = _world()
    results: list[PaperResult] = []
    thread = threading.Thread(target=lambda: results.append(_trader(broker, clock).run()))
    thread.start()
    thread.join()
    assert [r.stopped_by for r in results] == ["max iterations"]


# --------------------------------------------------------------------------- safety limits


def test_an_engaged_kill_switch_stops_the_trader_from_starting(tmp_path: Path) -> None:
    kill = tmp_path / "KILL"
    kill.write_text("  bad fills\non the open ")
    broker, clock = _world()
    config = _config(**{"paper.kill_switch": str(kill)})
    with pytest.raises(TradingError, match=r"KILL is engaged \(bad fills on the open\)"):
        _trader(broker, clock, config).run()
    assert broker.submitted == []


def test_the_kill_switch_halts_a_running_session(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    kill = tmp_path / "KILL"
    broker, clock = _world()

    def sleep(seconds: float) -> None:
        clock.sleep(seconds)
        kill.touch()

    config = _config(**{"paper.kill_switch": str(kill)})
    result = _trader(broker, clock, config, sleep=sleep, max_iterations=None).run()
    assert clock.sleeps == [DAY]  # halted before the second step
    assert broker.cancelled == ["b1"]  # winding down as on any stop
    assert (result.stopped_by, result.halted) == ("kill switch", True)
    assert "stopped by kill switch (HALTED)" in str(result)
    assert f"Halting: kill switch {kill} is engaged" in caplog.text
    (halt,) = [r for r in caplog.records if getattr(r, "event", None) == "halt"]
    assert (halt.levelname, halt.limit) == ("ERROR", "kill switch")  # type: ignore[attr-defined]


def test_a_kill_switch_that_cannot_be_read_is_still_engaged(tmp_path: Path) -> None:
    kill = tmp_path / "KILL"
    kill.mkdir()
    broker, clock = _world()
    config = _config(**{"paper.kill_switch": str(kill)})
    with pytest.raises(TradingError, match=r"KILL is engaged; remove"):
        _trader(broker, clock, config).run()


def test_without_a_daily_order_limit_earlier_orders_are_not_counted() -> None:
    broker, clock = _world()
    config = _config().with_overrides({"paper.max_orders_per_day": None}, skip_none=False)
    _trader(broker, clock, config).run()
    assert broker.order_listings == []


def test_a_dry_run_ignores_the_kill_switch(tmp_path: Path) -> None:
    kill = tmp_path / "KILL"
    kill.touch()
    broker, clock = _world()
    config = _config(**{"paper.kill_switch": str(kill)})
    result = _trader(broker, clock, config, dry_run=True).run()
    assert (result.halted, result.stopped_by) == (False, "max iterations")


def test_the_daily_order_limit_halts_the_session() -> None:
    broker, clock = _world(5.5, "AAPL", "MSFT")
    config = _config(**{"simulation.symbols": ["AAPL", "MSFT"], "paper.max_orders_per_day": 1})
    result = _trader(broker, clock, config, max_iterations=None).run()
    assert [o["symbol"] for o in broker.submitted] == ["AAPL"]  # MSFT's entry was refused
    assert (result.stopped_by, result.halted) == ("daily order limit", True)
    assert clock.sleeps == []  # it halted at the end of its first step


def test_a_session_counts_the_orders_sent_earlier_today() -> None:
    broker, clock = _world(5.5, "AAPL", "MSFT")
    aapl = _config(**{"paper.max_orders_per_day": 2})
    _trader(broker, clock, aapl, max_iterations=1).run()  # one order in AAPL
    both = _config(**{"simulation.symbols": ["AAPL", "MSFT"], "paper.max_orders_per_day": 2})
    result = _trader(broker, clock, both, run_id="t2").run()
    assert [o["symbol"] for o in broker.submitted] == ["AAPL", "AAPL"]  # MSFT's was the third
    assert result.halted


def test_orders_sent_earlier_today_count_towards_the_limit() -> None:
    broker, clock = _world()
    config = _config(**{"paper.max_orders_per_day": 2})
    _trader(broker, clock, config, max_iterations=1).run()  # sends one order, then cancels it
    clock.sleep(3600.0)
    second = _trader(broker, clock, config, max_iterations=1, run_id="t2").run()
    assert len(broker.submitted) == 2
    assert second.halted is False  # the second order reached the limit, without exceeding it
    with pytest.raises(SafetyLimitError, match="2 orders were sent in AAPL today"):
        _trader(broker, clock, config, run_id="t3").run()
    assert broker.order_listings[-1] == datetime(2024, 1, 6, 5, tzinfo=UTC)  # since midnight
    clock.sleep(DAY)  # the next day
    _trader(broker, clock, config, max_iterations=1, run_id="t4").run()
    assert len(broker.submitted) == 3


# --------------------------------------------------------------------------- heartbeat and logs

HOURS_6 = 6 * 3600.0


def _beating(path: Path, **overrides: Any) -> BacktestConfig:
    """A config with a heartbeat every six hours, written to *path*."""
    return _config(
        **{"paper.heartbeat_seconds": HOURS_6, "paper.heartbeat_file": str(path), **overrides}
    )


def _read(path: Path) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(path.read_text())
    return data


def test_the_heartbeat_beats_while_the_trader_sleeps(tmp_path: Path) -> None:
    path = tmp_path / "heartbeat.json"
    broker, clock = _world()
    broker.fill_price = 106.0
    seen: list[dict[str, Any]] = []

    def sleep(seconds: float) -> None:
        seen.append(_read(path))
        clock.sleep(seconds)

    result = _trader(broker, clock, _beating(path), sleep=sleep, max_iterations=2).run()
    assert clock.sleeps == [HOURS_6] * 4  # a day's sleep in four naps, a beat before each
    start = DAY0 + timedelta(days=5.5)
    assert [(s["state"], s["time"]) for s in seen] == [
        ("running", (start + timedelta(hours=h)).isoformat()) for h in (0, 6, 12, 18)
    ]
    first = ("iterations", "bars", "positions", "orders_today", "last_bar")
    assert {k: seen[0][k] for k in first} == {
        "iterations": 1,
        "bars": 0,
        "positions": {"AAPL": 100},  # the carried entry filled in the first loop
        "orders_today": 1,
        "last_bar": (DAY0 + timedelta(days=4)).isoformat(),
    }
    assert result.report is not None
    assert _read(path) == {  # the last beat, once the session is over
        "time": (start + timedelta(days=1)).isoformat(),
        "run_id": "t1",
        "state": "stopped",
        "stopped_by": "max iterations",
        "dry_run": False,
        "market_open": True,  # the fake broker's market never closes
        "iterations": 2,
        "bars": 1,
        "last_bar": (DAY0 + timedelta(days=5)).isoformat(),
        "equity": round(result.report.final_equity, 2),
        "positions": {"AAPL": 100},
        "working_orders": 0,
        "orders_today": 0,  # a new trading day
        "broker_failures": 0,
    }


def test_a_heartbeat_is_logged_even_without_a_file(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("INFO")
    broker, clock = _world()
    config = _config(**{"paper.heartbeat_seconds": DAY})
    _trader(broker, clock, config, max_iterations=2).run()
    beats = [r for r in caplog.records if getattr(r, "event", None) == "heartbeat"]
    assert [b.state for b in beats] == ["running", "stopped"]  # type: ignore[attr-defined]
    assert clock.sleeps == [DAY]


def test_no_heartbeat_when_it_is_turned_off(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("INFO")
    broker, clock = _world()
    _trader(broker, clock).run()
    assert "Heartbeat" not in caplog.text


def test_the_last_beat_reports_a_halt(tmp_path: Path) -> None:
    path, kill = tmp_path / "heartbeat.json", tmp_path / "KILL"
    broker, clock = _world()

    def sleep(seconds: float) -> None:
        clock.sleep(seconds)
        kill.touch()

    config = _beating(path, **{"paper.kill_switch": str(kill)})
    _trader(broker, clock, config, sleep=sleep, max_iterations=None).run()
    assert clock.sleeps == [HOURS_6] * 4  # checked before each step, not while sleeping
    assert {k: _read(path)[k] for k in ("state", "stopped_by", "working_orders")} == {
        "state": "halted",
        "stopped_by": "kill switch",
        "working_orders": 0,  # its unfilled entry was cancelled
    }


def test_the_last_beat_reports_a_failure(tmp_path: Path) -> None:
    path = tmp_path / "heartbeat.json"
    broker, clock = _world()
    broker.bar_errors = {i: BrokerError("down") for i in range(1, 20)}
    with pytest.raises(BrokerError, match="down"):
        _trader(broker, clock, _beating(path), max_iterations=None).run()
    assert {k: _read(path)[k] for k in ("state", "broker_failures")} == {
        "state": "failed",
        "broker_failures": 5,
    }


def test_a_dry_run_beats_without_broker_orders(tmp_path: Path) -> None:
    path = tmp_path / "heartbeat.json"
    broker, clock = _world()
    _trader(broker, clock, _beating(path), dry_run=True, max_iterations=1).run()
    data = _read(path)
    assert (data["dry_run"], data["working_orders"], data["orders_today"]) == (True, None, None)


def test_a_stop_signal_cuts_a_heartbeat_nap_short(tmp_path: Path) -> None:
    path = tmp_path / "heartbeat.json"
    broker, clock = _world()
    asked: list[float] = []

    def sleep(seconds: float) -> None:
        asked.append(seconds)
        if len(asked) == 2:
            signal.raise_signal(signal.SIGTERM)
        clock.sleep(seconds)

    result = _trader(broker, clock, _beating(path), sleep=sleep, max_iterations=None).run()
    assert (asked, clock.sleeps) == ([HOURS_6] * 2, [HOURS_6])  # no nap after the signal
    assert (result.stopped_by, _read(path)["state"]) == ("SIGTERM", "stopped")


def test_every_log_line_of_a_session_carries_its_run_id(caplog: pytest.LogCaptureFixture) -> None:
    lines: list[dict[str, Any]] = []

    class Collect(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            lines.append(json.loads(self.format(record)))

    collect = Collect()
    collect.setFormatter(JsonFormatter())
    caplog.set_level("INFO")
    logging.getLogger("trading").addHandler(collect)
    try:
        broker, clock = _world()
        broker.fill_price = 106.0
        _trader(broker, clock, _config(**{"paper.heartbeat_seconds": DAY})).run()
    finally:
        logging.getLogger("trading").removeHandler(collect)
    assert lines
    assert {line.get("run_id") for line in lines} == {"t1"}
    (fill,) = [line for line in lines if line.get("event") == "fill"]
    assert (fill["order_id"], fill["direction"], fill["quantity"]) == ("O000001", "BUY", 100)
    assert any(line.get("event") == "heartbeat" for line in lines)


# --------------------------------------------------------------------------- alerts


def _alerts(**kwargs: Any) -> tuple[Alerter, FakeWebhook]:
    hook = FakeWebhook()
    return Alerter("https://hooks.example.com/secret", transport=hook, **kwargs), hook


def _sent(hook: FakeWebhook) -> list[tuple[str, str]]:
    """(kind, text) of each alert, labels dropped."""
    return [(p["kind"], p["text"].split("] ", 1)[1]) for *_, p in hook.requests]


def test_a_session_alerts_its_start_its_fills_and_its_end() -> None:
    broker, clock = _world()
    broker.fill_price = 106.0
    alerts, hook = _alerts()
    _trader(broker, clock, alerts=alerts, max_iterations=2).run()
    assert hook.texts[:2] == [
        "[paper t1] Session started: always_long on AAPL, 1Day bars",
        "[paper t1] Fill: BUY 100 AAPL @ 106.00 (order O000001)",
    ]
    kind, ended = _sent(hook)[2]
    assert kind == "session"
    assert ended.startswith("Session ended: stopped (max iterations), market open; ")
    *_, payload = hook.requests[2]
    assert (payload["run_id"], payload["data"]["positions"]) == ("t1", {"AAPL": 100})
    alerts.send("error", "after the session")
    assert len(hook.requests) == 3  # the trader closed the alerter


def test_a_halt_is_alerted_as_an_error(tmp_path: Path) -> None:
    kill = tmp_path / "KILL"
    broker, clock = _world()

    def sleep(seconds: float) -> None:
        clock.sleep(seconds)
        kill.write_text("bad fills")

    alerts, hook = _alerts(kinds=["error", "session"])
    config = _config(**{"paper.kill_switch": str(kill)})
    _trader(broker, clock, config, sleep=sleep, alerts=alerts, max_iterations=None).run()
    sent = _sent(hook)
    assert sent[1] == ("error", f"Halting: kill switch {kill} is engaged (bad fills)")
    assert sent[2][1].startswith("Session ended: halted (kill switch)")
    *_, halt = hook.requests[1]
    assert {k: halt["data"][k] for k in ("logger", "level", "event", "limit")} == {
        "logger": "trading.live.trader",
        "level": "ERROR",
        "event": "halt",
        "limit": "kill switch",
    }


def test_a_session_that_fails_alerts_the_error_instead_of_its_end() -> None:
    broker, clock = _world()
    broker.bar_errors = {i: BrokerError("down") for i in range(1, 20)}
    alerts, hook = _alerts()
    with pytest.raises(BrokerError):
        _trader(broker, clock, alerts=alerts, max_iterations=None).run()
    assert [kind for kind, _ in _sent(hook)] == ["session", "error"]
    assert _sent(hook)[1][1] == "Paper session t1 failed: down"
    *_, failed = hook.requests[1]
    assert (failed["data"]["event"], failed["data"]["error"]) == ("session_failed", "down")


def test_a_trader_that_cannot_start_alerts_why() -> None:
    broker, clock = _world()
    broker.account = dataclasses.replace(broker.account, status="ACCOUNT_CLOSED")
    alerts, hook = _alerts()
    with pytest.raises(TradingError):
        _trader(broker, clock, alerts=alerts).run()
    failed = "Paper session t1 failed: the paper account cannot trade (status ACCOUNT_CLOSED)"
    assert _sent(hook) == [("error", failed)]


def test_a_safety_limit_that_stops_a_start_is_a_warning_not_an_alert(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    kill = tmp_path / "KILL"
    kill.touch()
    broker, clock = _world()
    alerts, hook = _alerts()
    config = _config(**{"paper.kill_switch": str(kill)})
    with pytest.raises(SafetyLimitError):  # a supervisor restarting it would repeat the alert
        _trader(broker, clock, config, alerts=alerts).run()
    assert hook.requests == []
    (refused,) = [r for r in caplog.records if "not started" in r.getMessage()]
    assert refused.levelname == "WARNING"
    assert refused.getMessage().startswith(f"Paper session t1 not started: kill switch {kill}")


def test_a_dry_run_labels_its_alerts() -> None:
    broker, clock = _world()
    alerts, hook = _alerts(kinds=["fill"])
    _trader(broker, clock, dry_run=True, alerts=alerts, max_iterations=2).run()
    (text,) = hook.texts
    assert text.startswith("[dry run t1] Fill: BUY 100 AAPL @ ")


# --------------------------------------------------------------------------- market calendar


def _nyse(first: date, last: date, early: Mapping[date, time] | None = None) -> list[Session]:
    """Weekday sessions from *first* to *last*, closed on New Year's Day 2024."""
    days = (first + timedelta(days=i) for i in range((last - first).days + 1))
    return [
        Session.local(d, time(9, 30), (early or {}).get(d, time(16)))
        for d in days
        if d.weekday() < 5 and d != date(2024, 1, 1)
    ]


class Recorder(Strategy):
    """Records the bars it is given; never trades."""

    name = "recorder"

    def __init__(self) -> None:
        super().__init__()
        self.seen: list[datetime] = []

    def on_bar(self, bar: MarketDataEvent) -> Signal:
        self.seen.append(bar.timestamp)
        return Direction.HOLD, 0.0


def test_skips_days_without_a_session_and_waits_for_the_open() -> None:
    broker, clock = _world()  # Saturday 6 January, noon in New York
    broker.sessions = _nyse(date(2023, 12, 1), date(2024, 2, 29))
    strategy = Recorder()
    result = _trader(
        broker, clock, strategy=strategy, warmup_bars=10, poll_seconds=60.0, max_iterations=2
    ).run()
    days = [t.day for t in strategy.seen]
    assert days == [2, 3, 4, 5]  # not the 1st (a holiday) nor the weekend's bars
    monday = datetime(2024, 1, 8, 14, 29, tzinfo=UTC)  # a minute before the open
    assert clock.sleeps == [(monday - (DAY0 + timedelta(days=5.5))).total_seconds()]
    assert result.bars == 0


def _hour_bars(day: date, symbol: str = "AAPL") -> list[MarketDataEvent]:
    start = datetime.combine(day, time(13), UTC)  # 08:00 in New York, before the open
    return [
        dataclasses.replace(b, timestamp=start + timedelta(hours=i))
        for i, b in enumerate(daily_bars([100.0 + i for i in range(12)], symbol=symbol))
    ]


@pytest.mark.parametrize(
    ("closes", "hours"),
    [(time(16), [14, 15, 16, 17, 18, 19, 20]), (time(13), [14, 15, 16, 17])],
)
def test_intraday_bars_outside_regular_hours_are_skipped(closes: time, hours: list[int]) -> None:
    jan2 = date(2024, 1, 2)
    clock = FakeClock(datetime(2024, 1, 3, 2, tzinfo=UTC))  # that evening
    broker = FakeBroker(clock=clock)
    broker.bars["AAPL"] = _hour_bars(jan2)
    broker.sessions = _nyse(jan2, date(2024, 1, 31), early={jan2: closes})
    strategy = Recorder()
    _trader(broker, clock, strategy=strategy, timeframe="1Hour", warmup_bars=50).run()
    assert [t.hour for t in strategy.seen] == hours  # UTC: 14:00 is 09:00-10:00 in New York


def test_after_the_close_it_polls_until_the_last_bar_is_in() -> None:
    jan2 = date(2024, 1, 2)
    clock = FakeClock(datetime(2024, 1, 2, 20, 50, tzinfo=UTC))  # ten minutes before the close
    broker = FakeBroker(clock=clock)
    broker.bars["AAPL"] = _hour_bars(jan2)
    broker.sessions = _nyse(jan2, date(2024, 1, 31))
    strategy = Recorder()
    _trader(
        broker, clock, strategy=strategy, timeframe="1Hour", warmup_bars=50, poll_seconds=900.0
    ).run()
    assert strategy.seen[-1] == datetime(2024, 1, 2, 20, tzinfo=UTC)  # the session's last bar
    open_jan3 = datetime(2024, 1, 3, 14, 29, tzinfo=UTC)
    after_close = datetime(2024, 1, 2, 21, 20, tzinfo=UTC)
    assert clock.sleeps == [900.0, 900.0, (open_jan3 - after_close).total_seconds()]


def test_just_before_the_open_it_polls_as_usual() -> None:
    clock = FakeClock(datetime(2024, 1, 2, 14, 28, 30, tzinfo=UTC))  # 09:28:30 in New York
    broker = FakeBroker(clock=clock)
    broker.sessions = _nyse(date(2023, 12, 1), date(2024, 1, 31))
    _trader(broker, clock, poll_seconds=60.0, max_iterations=2).run()
    assert clock.sleeps == [60.0]


def test_the_calendar_is_fetched_again_before_it_runs_out() -> None:
    broker, clock = _world()
    _trader(broker, clock, poll_seconds=10 * DAY, max_iterations=3).run()
    assert len(broker.calendar_calls) == 2
    start, end = broker.calendar_calls[-1]
    assert end - start > timedelta(days=30)


# --------------------------------------------------------------------------- resuming


def _stored(tmp_path: Path, **overrides: Any) -> BacktestConfig:
    db = str(tmp_path / "paper.db")
    return _config(**{"persistence.enabled": True, "persistence.db_path": db, **overrides})


def _resume(broker: FakeBroker, clock: FakeClock, config: BacktestConfig, **kw: Any) -> PaperResult:
    kw.setdefault("run_id", "t2")
    kw.setdefault("max_iterations", 2)
    return _trader(broker, clock, config, resume=True, **kw).run()


EXITS = {"exits.stop_loss_pct": 5.0, "exits.take_profit_pct": 10.0}


def test_a_resumed_session_holds_the_position_without_trading_it_again(tmp_path: Path) -> None:
    broker, clock = _world()
    broker.fill_on_submit = 100.0
    config = _stored(tmp_path, **EXITS)
    _trader(broker, clock, config, max_iterations=2).run()  # long 100 at 100, OCO exit resting
    assert broker.open_in("AAPL") == ["b2", "b2-sl"]

    result = _resume(broker, clock, config)
    assert result.resumed_from == "t1"
    assert broker.cancelled == ["b2"]  # the first session's exit, replaced by this one's
    (oco,) = broker.submitted[2:]
    assert (oco["client_order_id"], oco["quantity"], oco["stop_price"]) == ("t2-X000002", 100, 95.0)
    assert broker.open_in("AAPL") == ["b3", "b3-sl"]
    assert result.positions == {"AAPL": 100}
    assert result.report is not None
    assert result.report.starting_equity == 90_000 + 100 * 105  # marked at the last close
    assert result.report.total_fills == 0

    db = tmp_path / "paper.db"
    ((resumed_from, config_json),) = _db_rows(
        db, "SELECT resumed_from, config_json FROM runs WHERE run_id = 't2'"
    )
    assert resumed_from == "t1"
    assert json.loads(config_json)["portfolio"]["starting_cash"] == 100_000  # cash + cost
    carried = "SELECT order_id, quantity, fill_price FROM fills WHERE run_id = 't2'"
    assert _db_rows(db, carried) == [("carried", 100, 100.0)]


def test_a_resumed_session_alerts_no_fills_for_the_positions_it_carries(tmp_path: Path) -> None:
    broker, clock = _world()
    broker.fill_on_submit = 100.0
    config = _stored(tmp_path, **EXITS)
    _trader(broker, clock, config, max_iterations=2).run()
    alerts, hook = _alerts()
    _resume(broker, clock, config, alerts=alerts)
    assert [kind for kind, _ in _sent(hook)] == ["session", "session"]  # no fills
    started = "[paper t2] Session started: always_long on AAPL, 1Day bars, resuming t1"
    assert hook.texts[0] == started


def test_sessions_can_be_resumed_one_after_another(tmp_path: Path) -> None:
    broker, clock = _world()
    broker.fill_on_submit = 100.0
    config = _stored(tmp_path, **EXITS)
    _trader(broker, clock, config, max_iterations=2).run()
    _resume(broker, clock, config, run_id="t2")
    result = _resume(broker, clock, config, run_id="t3")
    assert result.resumed_from == "t2"
    assert result.positions == {"AAPL": 100}
    assert [o["order_type"] for o in broker.submitted] == ["market", "oco", "oco", "oco"]
    assert broker.cancelled == ["b2", "b3"]
    chain = "SELECT run_id, resumed_from FROM runs ORDER BY started_at"
    assert _db_rows(tmp_path / "paper.db", chain) == [("t1", None), ("t2", "t1"), ("t3", "t2")]


def test_a_stop_that_filled_while_the_trader_was_down_is_counted(tmp_path: Path) -> None:
    broker, clock = _world()
    broker.fill_on_submit = 100.0
    config = _stored(tmp_path, **{"exits.stop_loss_pct": 5.0, "strategy.type": "buy_and_hold"})
    _trader(broker, clock, config, strategy=None, max_iterations=2).run()
    assert broker.open_in("AAPL") == ["b2"]
    broker.set("b2", status="filled", filled=100, avg=94.5)  # stopped out overnight

    result = _resume(broker, clock, config, strategy=None)
    assert len(broker.submitted) == 2  # not bought back: the stop ended buy-and-hold's target
    assert result.positions == {"AAPL": 0}
    assert result.report is not None
    assert result.report.starting_equity == 100_000 - 100 * 100 + 100 * 94.5


def test_a_stop_out_during_the_session_is_not_undone_by_resuming(tmp_path: Path) -> None:
    broker, clock = _world()
    broker.fill_on_submit = 100.0
    config = _stored(tmp_path, **{"exits.stop_loss_pct": 5.0, "strategy.type": "buy_and_hold"})

    def sleep(seconds: float) -> None:
        clock.sleep(seconds)
        if broker.open_in("AAPL") == ["b2"]:
            broker.set("b2", status="filled", filled=100, avg=94.5)

    _trader(broker, clock, config, strategy=None, max_iterations=3, sleep=sleep).run()
    targets = "SELECT target FROM targets WHERE run_id = 't1'"
    assert _db_rows(tmp_path / "paper.db", targets) == [(100,), (None,)]
    result = _resume(broker, clock, config, strategy=None)
    assert len(broker.submitted) == 2
    assert result.positions == {"AAPL": 0}


def test_a_resumed_session_keeps_the_interest_its_predecessor_earned(tmp_path: Path) -> None:
    broker, clock = _world()
    broker.fill_on_submit = 100.0
    config = _stored(tmp_path, **{"portfolio.interest_rate_pct": 36.0})
    _trader(broker, clock, config, max_iterations=3).run()
    db = tmp_path / "paper.db"
    earned = sum(a for (a,) in _db_rows(db, "SELECT amount FROM cash_flows WHERE run_id = 't1'"))
    assert earned > 0

    _resume(broker, clock, config)
    ((stored,),) = _db_rows(db, "SELECT config_json FROM runs WHERE run_id = 't2'")
    assert json.loads(stored)["portfolio"]["starting_cash"] == pytest.approx(100_000 + earned)


def test_a_stored_run_without_its_cash_cannot_be_resumed(tmp_path: Path) -> None:
    broker, clock = _world()
    config = _stored(tmp_path)
    SQLiteWriter(config.persistence.db_path, "old").close()  # creates the schema
    with closing(sqlite3.connect(config.persistence.db_path)) as conn:
        conn.execute(
            "INSERT INTO runs (run_id, started_at, symbols, strategy, config_json, kind) "
            "VALUES ('old', '2024-01-01T00:00:00+00:00', 'AAPL', 'x', '{}', 'paper')"
        )
        conn.commit()
    with pytest.raises(TradingError, match=r"run old has no portfolio\.starting_cash"):
        _resume(broker, clock, config)


@pytest.mark.parametrize("filled", [0, 60])
def test_a_resumed_session_finishes_an_interrupted_entry(tmp_path: Path, filled: int) -> None:
    broker, clock = _world()
    config = _stored(tmp_path, **{"strategy.type": "buy_and_hold"})

    def sleep(seconds: float) -> None:
        clock.sleep(seconds)
        if filled:
            broker.set("b1", status="partially_filled", filled=filled, avg=100.0)

    _trader(broker, clock, config, strategy=None, max_iterations=2, sleep=sleep).run()
    assert broker.cancelled == ["b1"]  # the trader stopped before the entry finished

    broker.fill_on_submit = 100.0
    result = _resume(broker, clock, config, strategy=None)
    (rest,) = broker.submitted[1:]
    assert (rest["client_order_id"], rest["side"], rest["quantity"]) == (
        "t2-O000001", "buy", 100 - filled,
    )  # fmt: skip
    assert result.positions == {"AAPL": 100}


class LongUntil(Strategy):
    """Long until *last_long*, flat afterwards."""

    name = "long_until"

    def __init__(self, last_long: datetime) -> None:
        super().__init__()
        self.last_long = last_long

    def on_bar(self, bar: MarketDataEvent) -> Signal:
        return (Direction.BUY if bar.timestamp <= self.last_long else Direction.EXIT), 1.0


def test_a_signal_from_while_the_trader_was_down_is_acted_on(tmp_path: Path) -> None:
    broker, clock = _world()
    broker.fill_on_submit = 100.0
    config = _stored(tmp_path)
    strategy = LongUntil(DAY0 + timedelta(days=6))
    _trader(broker, clock, config, strategy=strategy, max_iterations=2).run()  # to bar 5
    clock.sleep(2 * DAY)  # down while bars 6 (BUY) and 7 (EXIT) complete

    result = _resume(broker, clock, config, strategy=LongUntil(DAY0 + timedelta(days=6)))
    (exit_order,) = broker.submitted[1:]
    assert (exit_order["client_order_id"], exit_order["side"]) == ("t2-O000001", "sell")
    assert result.positions == {"AAPL": 0}


def test_an_atr_stop_keeps_its_level(tmp_path: Path) -> None:
    broker, clock = _world()
    broker.fill_on_submit = 100.0
    config = _stored(tmp_path, **{"exits.stop_loss_atr": 2.0, "exits.atr_period": 2})
    _trader(broker, clock, config, max_iterations=2).run()
    first_stop = broker.submitted[1]["stop_price"]
    broker.bars["AAPL"] = [  # far more volatile since: a new ATR stop would be much wider
        dataclasses.replace(b, high=b.close + 10, low=b.close - 10) for b in broker.bars["AAPL"]
    ]
    _resume(broker, clock, config)
    assert broker.submitted[-1]["order_type"] == "stop"
    assert broker.submitted[-1]["stop_price"] == first_stop == 98.0


def test_resuming_refuses_positions_the_previous_session_does_not_explain(
    tmp_path: Path,
) -> None:
    broker, clock = _world()
    broker.fill_on_submit = 100.0
    config = _stored(tmp_path, **EXITS)
    _trader(broker, clock, config, max_iterations=2).run()
    broker.positions = [BrokerPosition("AAPL", 10, 50.0)]  # bought by hand
    with pytest.raises(TradingError, match=r"holds AAPL \+110 where it accounts for \+100"):
        _resume(broker, clock, config)
    assert broker.cancelled == []  # its exits still protect the position


def test_resuming_refuses_orders_the_previous_session_did_not_place(tmp_path: Path) -> None:
    broker, clock = _world()
    config = _stored(tmp_path)
    broker.fill_on_submit = 100.0
    _trader(broker, clock, config, max_iterations=2).run()
    broker.open_orders = [BrokerOrder("x", "manual", "AAPL", "sell", "new", 1, 0, None, None)]
    with pytest.raises(TradingError, match="open orders in AAPL that session t1 did not place"):
        _resume(broker, clock, config)


def test_resuming_gives_up_on_orders_that_will_not_cancel(tmp_path: Path) -> None:
    broker, clock = _world()
    broker.fill_on_submit = 100.0
    config = _stored(tmp_path, **EXITS)
    _trader(broker, clock, config, max_iterations=2).run()
    broker.cancel_status = "pending_cancel"
    slept = len(clock.sleeps)
    with pytest.raises(TradingError, match=r"b2, b2-sl did not cancel within 30 s"):
        _resume(broker, clock, config)
    assert clock.sleeps[slept:] == [1.0] * 29


def test_resuming_with_no_earlier_session_starts_a_new_one(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    broker, clock = _world()
    broker.fill_on_submit = 100.0
    with caplog.at_level("INFO", logger="trading.live.trader"):
        result = _resume(broker, clock, _stored(tmp_path))
    assert result.resumed_from is None
    assert "No earlier paper session on AAPL to resume" in caplog.text
    assert result.positions == {"AAPL": 100}


def test_a_dry_run_is_never_resumed_and_never_resumes(tmp_path: Path) -> None:
    broker, clock = _world()
    broker.fill_on_submit = 100.0
    config = _stored(tmp_path)
    _trader(broker, clock, config, dry_run=True, max_iterations=2).run()
    assert _db_rows(tmp_path / "paper.db", "SELECT kind FROM runs") == [("dry-run",)]
    assert _resume(broker, clock, config).resumed_from is None
    assert _resume(broker, clock, config, run_id="t3", dry_run=True).resumed_from is None


def test_a_session_on_other_symbols_is_not_resumed(tmp_path: Path) -> None:
    broker, clock = _world(5.5, "AAPL", "MSFT")
    config = _stored(tmp_path)
    _trader(broker, clock, config, max_iterations=1).run()
    both = config.with_overrides({"simulation.symbols": ["MSFT", "AAPL"]})
    _trader(broker, clock, both, run_id="t2", max_iterations=1).run()
    assert _resume(broker, clock, config, run_id="t3").resumed_from == "t1"


# --------------------------------------------------------------------------- settings and output


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"timeframe": "2Min"}, r"paper\.timeframe: must be one of 1Min.*'2Min'"),
        ({"warmup_bars": -1}, r"paper\.warmup_bars"),
        ({"max_iterations": 0}, "max_iterations"),
        ({"settle_seconds": -1.0}, r"paper\.settle_seconds"),
        ({"poll_seconds": 0.0}, r"paper\.poll_seconds"),
        ({"resume": True}, "resuming a session needs persistence"),
    ],
)
def test_invalid_settings_are_rejected(kwargs: dict[str, Any], message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        PaperTrader(_config(), FakeBroker(), **kwargs)


def test_defaults_follow_the_timeframe() -> None:
    minute = PaperTrader(_config(), FakeBroker(), timeframe="1Min")
    assert minute.poll_seconds == 15.0  # a quarter of a bar
    assert minute.config.metrics.periods_per_year == 252 * 390
    assert PaperTrader(_config(), FakeBroker()).poll_seconds == 60.0  # capped
    explicit = _config(**{"metrics.periods_per_year": 100.0})
    assert PaperTrader(explicit, FakeBroker(), timeframe="1Min").config.periods_per_year == 100.0
    assert len(minute.run_id) == 12
    assert minute.symbols == ("AAPL",)


def test_settings_come_from_the_paper_config_section() -> None:
    config = _config(
        **{
            "paper.timeframe": "5Min",
            "paper.warmup_bars": 7,
            "paper.poll_seconds": 3.0,
            "paper.settle_seconds": 1.0,
        }
    )
    trader = PaperTrader(config, FakeBroker())
    assert (trader.timeframe, trader.warmup_bars, trader.poll_seconds) == ("5Min", 7, 3.0)
    assert trader.settle.total_seconds() == 1.0
    assert trader.config.metrics.periods_per_year == 252 * 78
    # Keyword arguments override the section, and the trader's config records the result.
    override = PaperTrader(config, FakeBroker(), timeframe="1Hour", warmup_bars=2)
    assert (override.config.paper.timeframe, override.config.paper.warmup_bars) == ("1Hour", 2)
    assert override.config.paper.poll_seconds == 3.0


def test_result_summary() -> None:
    broker, clock = _world()
    broker.fill_price = 106.0
    result = _trader(broker, clock).run()
    assert result.report is not None
    assert result.to_dict() == {
        "run_id": "t1",
        "resumed_from": None,
        "stopped_by": "max iterations",
        "halted": False,
        "strategy": "always_long",
        "symbols": ["AAPL"],
        "timeframe": "1Day",
        "dry_run": False,
        "warmup_bars": 3,
        "bars": 3,
        "positions": {"AAPL": 100},
        "metrics": result.report.to_dict(),
    }
    text = str(result)
    assert "Paper session t1: always_long on AAPL (1Day bars, Alpaca paper account)" in text
    assert (
        "3 new bar(s) traded after 3 warm-up bar(s); positions: AAPL +100; "
        "stopped by max iterations"
    ) in text
    assert "PERFORMANCE REPORT" in text
