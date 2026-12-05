"""Comparing a paper session with a backtest over the same bars (``trading compare``)."""

from __future__ import annotations

import dataclasses
import json
import math
import sqlite3
import statistics
from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from tests.fake_broker import DAY0, FakeBroker, FakeClock, daily_bars
from tests.webhook_server import serve_webhook
from trading.bus.event_bus import EventBus
from trading.cli import EXIT_FAILURE, EXIT_OK, EXIT_USAGE, main
from trading.config import BacktestConfig
from trading.errors import TradingError
from trading.events.types import Direction, FillEvent, MarketDataEvent
from trading.live.compare import (
    Comparison,
    DayComparison,
    FillComparison,
    PaperSession,
    compare_session,
    load_session,
)
from trading.live.trader import PaperTrader
from trading.persistence.sqlite_writer import SQLiteWriter
from trading.signal.base import Signal, Strategy

ZERO_COSTS = {"execution.slippage_bps": 0.0, "execution.commission_per_share": 0.0}
CROSSOVER = {"strategy.type": "ma_crossover", "strategy.fast_period": 3, "strategy.slow_period": 8}


class AlwaysLong(Strategy):
    name = "always_long"

    def on_bar(self, bar: MarketDataEvent) -> Signal:
        return Direction.BUY, 1.0


@pytest.fixture(autouse=True)
def _clean_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TRADING_ALERT_WEBHOOK", raising=False)
    monkeypatch.delenv("TRADING_LOG_FORMAT", raising=False)


def _config(**overrides: Any) -> BacktestConfig:
    return BacktestConfig().with_overrides(
        {"simulation.symbols": ["AAPL"], "paper.heartbeat_seconds": None, **overrides},
        skip_none=False,
    )


def _day(n: int) -> date:
    """The New York date of daily bar *n* (``DAY0`` is midnight in New York)."""
    return (DAY0 + timedelta(days=n)).date()


def _at(n: int, hour: int = 10) -> datetime:
    """*hour* o'clock in New York on the day of bar *n*."""
    return DAY0 + timedelta(days=n, hours=hour)


def _fill(n: int, price: float, *, direction: Direction = Direction.BUY, **kw: Any) -> FillEvent:
    kw.setdefault("quantity", 100)
    kw.setdefault("commission", 0.0)
    return FillEvent(
        symbol="AAPL",
        timestamp=_at(n),
        fill_id=f"F{n}{direction.name}",
        order_id=f"s1-O{n}",
        direction=direction,
        fill_price=price,
        **kw,
    )


def _session(first: int = 3, **kw: Any) -> PaperSession:
    """Bars 0-7 closing at 100, 101, ...; each opens at the close before."""
    bars = daily_bars([100.0 + i for i in range(8)])
    kw.setdefault("run_ids", ("s1",))
    kw.setdefault("kind", "paper")
    kw.setdefault("strategy", "always_long")
    kw.setdefault("symbols", ("AAPL",))
    kw.setdefault("config", _config(**ZERO_COSTS))
    kw.setdefault("fills", ())
    kw.setdefault("equity", ())
    return PaperSession(bars=tuple(bars), first_bar=bars[first].timestamp, **kw)


def _dry_run(db: Path, **overrides: Any) -> None:
    """Store a dry run of a moving-average crossover that buys and sells."""
    clock = FakeClock(DAY0 + timedelta(days=30.5))
    broker = FakeBroker(clock=clock)
    broker.bars["AAPL"] = daily_bars([100 + 10 * math.sin(i / 4) for i in range(60)])
    config = _config(**{"persistence.db_path": str(db), **CROSSOVER, **overrides})
    kw = {"warmup_bars": 20, "poll_seconds": 86_400, "max_iterations": 20, "run_id": "r1"}
    trader = PaperTrader(config, broker, clock=clock, sleep=clock.sleep, dry_run=True, **kw)
    trader.run()


def _paper(broker: FakeBroker, clock: FakeClock, db: Path, run_id: str, **kw: Any) -> None:
    config = _config(**{"persistence.db_path": str(db), **ZERO_COSTS})
    PaperTrader(config, broker, clock=clock, sleep=clock.sleep, warmup_bars=3,
                poll_seconds=86_400, strategy=AlwaysLong(), run_id=run_id, **kw).run()  # fmt: skip


def _world() -> tuple[FakeBroker, FakeClock]:
    """Bars 0-4 complete; the session warms up on 2-4 and trades from bar 5, open 104."""
    clock = FakeClock(DAY0 + timedelta(days=5.5))
    broker = FakeBroker(clock=clock)
    broker.bars["AAPL"] = daily_bars([100.0 + i for i in range(12)])
    return broker, clock


def _store(db: Path, run_id: str, kind: str, *, at: int, bars: int = 1, **kw: Any) -> None:
    """A stored run that saw *bars* bars, started on day *at*."""
    writer = SQLiteWriter(str(db), run_id, clock=lambda: _at(at))
    writer.start_run(symbols=["AAPL"], strategy="always_long", kind=kind,
                     config=kw.pop("config", _config().to_dict()), **kw)  # fmt: skip
    bus = EventBus()
    writer.register(bus)
    for bar in daily_bars([100.0] * bars):
        bus.publish(bar)
    bus.run()
    writer.close()


# --------------------------------------------------------------------------- one fill group


def test_a_dearer_buy_and_a_cheaper_sell_both_cost() -> None:
    buy = FillComparison(_day(1), "AAPL", Direction.BUY, 100, 101.0, 100, 100.0)
    sell = FillComparison(_day(1), "AAPL", Direction.SELL, 100, 99.0, 100, 100.0)
    better = FillComparison(_day(1), "AAPL", Direction.SELL, 100, 101.0, 100, 100.0)
    assert buy.cost_bps == pytest.approx(100.0)
    assert sell.cost_bps == pytest.approx(100.0)
    assert better.cost_bps == pytest.approx(-100.0)
    assert buy.matched
    assert "+100.0 bps" in buy.describe()


def test_a_fill_on_one_side_only_has_no_cost() -> None:
    paper = FillComparison(_day(1), "AAPL", Direction.BUY, 100, 101.0, 0, None)
    backtest = FillComparison(_day(1), "AAPL", Direction.SELL, 0, None, 50, 100.0)
    assert (paper.matched, paper.cost_bps) == (False, None)
    assert (backtest.matched, backtest.cost_bps) == (False, None)
    assert paper.describe().endswith("only on paper")
    assert backtest.describe().endswith("only in the backtest")
    assert "backtest none" in paper.describe()


def test_another_quantity_is_pointed_out() -> None:
    short = FillComparison(_day(1), "AAPL", Direction.BUY, 60, 100.0, 100, 100.0)
    assert short.describe().endswith("+0.0 bps, other quantity")


def test_the_gap_is_paper_equity_against_the_backtests() -> None:
    assert DayComparison(_day(1), 101.0, 100.0, ()).gap_pct == pytest.approx(1.0)
    assert DayComparison(_day(1), None, 100.0, ()).gap_pct is None  # the trader was down


# --------------------------------------------------------------------------- the summary


def _comparison(*days: DayComparison, **kw: Any) -> Comparison:
    kw.setdefault("paper_commission", 0.0)
    kw.setdefault("backtest_commission", 0.0)
    kw.setdefault("pending_fills", 0)
    return Comparison(session=_session(), days=days, **kw)


def test_the_mean_cost_is_weighted_by_value_and_counts_matched_fills_only() -> None:
    dear = FillComparison(_day(3), "AAPL", Direction.BUY, 100, 101.0, 100, 100.0)
    even = FillComparison(_day(4), "AAPL", Direction.SELL, 300, 100.0, 300, 100.0)
    extra = FillComparison(_day(4), "AAPL", Direction.BUY, 1000, 50.0, 0, None)
    partial = FillComparison(_day(5), "AAPL", Direction.BUY, 100, 100.0, 200, 100.0)
    missed = FillComparison(_day(5), "AAPL", Direction.SELL, 0, None, 100, 100.0)
    c = _comparison(
        DayComparison(_day(3), 1.0, 1.0, (dear,)),
        DayComparison(_day(4), 1.0, 1.0, (even, extra)),
        DayComparison(_day(5), 1.0, 1.0, (partial, missed)),
    )
    assert c.mean_cost_bps == pytest.approx(100 * 10_100 / (10_100 + 30_000 + 10_000))
    assert c.worst == dear
    assert c.counts() == {"matched": 3, "paper_only": 1, "backtest_only": 1, "other_quantity": 1}


def test_without_matched_fills_there_is_no_cost() -> None:
    c = _comparison(DayComparison(_day(3), 1.0, 1.0, ()))
    assert (c.mean_cost_bps, c.worst) == (None, None)
    assert "prices" not in c.text()


def test_returns_run_from_the_starting_cash_to_the_last_marked_day() -> None:
    c = _comparison(
        DayComparison(_day(3), 101_000.0, 100_500.0, ()),
        DayComparison(_day(4), None, 102_000.0, ()),
    )
    assert c.paper_return_pct == pytest.approx(1.0)
    assert c.backtest_return_pct == pytest.approx(2.0)
    nothing = _comparison(DayComparison(_day(3), None, None, ()))
    assert (nothing.paper_return_pct, nothing.backtest_return_pct) == (None, None)


def test_tracking_error_compares_daily_returns_on_days_both_marked() -> None:
    c = _comparison(
        DayComparison(_day(3), 101_000.0, 100_000.0, ()),
        DayComparison(_day(4), 102_010.0, 101_000.0, ()),
        DayComparison(_day(5), None, 102_000.0, ()),  # down: the next return spans two days
        DayComparison(_day(6), 103_000.0, 103_000.0, ()),
    )
    diffs = [0.01 - 0.0, 0.01 - 0.01, (103_000 / 102_010 - 1) - (103_000 / 101_000 - 1)]
    expected = statistics.stdev(diffs) * math.sqrt(252) * 100
    assert c.tracking_error_pct == pytest.approx(expected)
    assert f"{expected:.2f}% a year" in c.text()


def test_tracking_error_needs_two_days() -> None:
    c = _comparison(DayComparison(_day(3), 100_000.0, 100_000.0, ()))
    assert c.tracking_error_pct is None
    assert "tracking" not in c.text()


def test_a_day_is_found_by_date_and_defaults_to_the_last() -> None:
    first, last = DayComparison(_day(3), 1.0, 1.0, ()), DayComparison(_day(4), 2.0, 2.0, ())
    c = _comparison(first, last)
    assert (c.day(), c.day(_day(3))) == (last, first)
    with pytest.raises(TradingError, match=f"no bars on {_day(9)}; it traded from {_day(3)}"):
        c.day(_day(9))


# --------------------------------------------------------------------------- replaying


def test_the_backtest_starts_in_the_position_the_session_started_in() -> None:
    session = _session(fills=(_fill(3, 102.51),), equity=[(_at(3, 23), 100_049.0)])
    c = compare_session(session, AlwaysLong())

    first = c.day(_day(3))
    (buy,) = first.fills  # the warm-up's BUY, at bar 3's open in the backtest
    assert (buy.paper_quantity, buy.backtest_quantity, buy.backtest_price) == (100, 100, 102.0)
    assert buy.cost_bps == pytest.approx(50.0)
    assert first.backtest_equity == pytest.approx(100_000 - 10_200 + 10_300)
    assert first.paper_equity == 100_049.0
    assert [d.day for d in c.days] == [_day(n) for n in range(3, 8)]
    assert [d.fills for d in c.days[1:]] == [()] * 4  # AlwaysLong holds


def test_equity_is_taken_at_the_end_of_each_day() -> None:
    marks = [(_at(3, 15), 2.0), (_at(3, 11), 1.0), (_at(5), 3.0)]  # out of order; day 4 missing
    c = compare_session(_session(equity=marks), AlwaysLong())
    assert [d.paper_equity for d in c.days[:3]] == [2.0, None, 3.0]
    assert "-" in c.text().splitlines()[-4].split()  # day 4's paper equity in the table


def test_paper_fills_after_the_last_bar_wait_for_it() -> None:
    session = _session(fills=(_fill(3, 102.0), _fill(8, 107.0, direction=Direction.SELL)))
    c = compare_session(session, AlwaysLong())
    assert c.pending_fills == 1
    assert c.counts()["paper_only"] == 0
    assert f"1 paper fill(s) after {_day(7)}" in c.text()


def test_a_paper_fill_on_a_day_without_a_bar_is_still_shown() -> None:
    session = _session(fills=(_fill(3, 102.0), _fill(5, 104.0, direction=Direction.SELL)))
    gap = dataclasses.replace(
        session, bars=tuple(b for b in session.bars if b.timestamp != _at(5, 0))
    )
    day = compare_session(gap, AlwaysLong()).day(_day(5))
    assert (day.paper_equity, day.backtest_equity) == (None, None)
    assert [f.describe().endswith("only on paper") for f in day.fills] == [True]


def test_commissions_are_summed_on_both_sides() -> None:
    session = _session(fills=(_fill(3, 102.0, commission=0.5),),
                       config=_config(**{"execution.commission_per_share": 0.01}))  # fmt: skip
    c = compare_session(session, AlwaysLong())
    assert (c.paper_commission, c.backtest_commission) == (0.5, pytest.approx(1.0))


def test_the_config_must_build_the_strategy_that_was_traded() -> None:
    with pytest.raises(TradingError, match="traded always_long, but its config builds ma_cross"):
        compare_session(_session())


# --------------------------------------------------------------------------- stored sessions


def test_a_dry_run_matches_its_backtest_exactly(tmp_path: Path) -> None:
    _dry_run(tmp_path / "t.db")
    c = compare_session(load_session(tmp_path / "t.db"))

    assert c.session.warmup_bars == 20
    assert c.counts()["matched"] >= 2  # it bought and sold
    assert c.counts()["matched"] == len(c.fills)
    assert c.mean_cost_bps == 0.0
    assert all(d.gap_pct == 0.0 for d in c.days)
    assert c.paper_commission == c.backtest_commission > 0
    assert c.tracking_error_pct == 0.0
    assert "after 20 warm-up bar(s)" in c.text()


def test_without_its_warm_up_a_session_is_replayed_cold(tmp_path: Path) -> None:
    _dry_run(tmp_path / "t.db")
    with closing(sqlite3.connect(tmp_path / "t.db")) as conn, conn:
        conn.execute("DELETE FROM warmup_bars")
    session = load_session(tmp_path / "t.db")
    assert session.warmup_bars == 0
    assert "without a warm-up (the session did not store one)" in compare_session(session).text()


def test_paper_prices_are_compared_with_the_backtests(tmp_path: Path) -> None:
    broker, clock = _world()
    broker.fill_price = 106.0
    _paper(broker, clock, tmp_path / "t.db", "t1", max_iterations=3)
    c = compare_session(load_session(tmp_path / "t.db"), AlwaysLong())

    (buy,) = c.fills
    assert (buy.day, buy.paper_price, buy.backtest_price) == (_day(5), 106.0, 104.0)
    assert buy.cost_bps == pytest.approx((106 / 104 - 1) * 10_000)
    assert c.days[0].paper_equity == pytest.approx(100_000 - 10_600 + 10_500)
    assert c.paper_commission == 0.0


def test_a_resumed_session_is_compared_as_one(tmp_path: Path) -> None:
    broker, clock = _world()
    broker.fill_on_submit = 104.0  # bar 5's open, like the backtest
    _paper(broker, clock, tmp_path / "t.db", "t1", max_iterations=2)
    _paper(broker, clock, tmp_path / "t.db", "t2", max_iterations=2, resume=True)
    session = load_session(tmp_path / "t.db")
    c = compare_session(session, AlwaysLong())

    assert session.run_ids == ("t1", "t2")
    assert [f.order_id for f in session.fills] == ["O000001"]  # not the carried position
    assert len({b.timestamp for b in session.bars}) == len(session.bars)  # each bar once
    assert [d.day for d in c.days] == [_day(5), _day(6)]  # one bar each
    assert all(d.gap_pct == pytest.approx(0.0) for d in c.days)
    assert c.counts()["matched"] == 1
    assert "Paper session t2: always_long on AAPL, 1Day bars, resumed 1x: t1 t2" in c.text()


def test_the_latest_paper_session_is_chosen_before_a_newer_dry_run(tmp_path: Path) -> None:
    db = tmp_path / "t.db"
    _store(db, "old", "paper", at=1)
    _store(db, "p1", "paper", at=2)
    _store(db, "d1", "dry-run", at=3)
    _store(db, "b1", "backtest", at=4)
    assert load_session(db).run_ids == ("p1",)
    assert load_session(db, "d1").kind == "dry-run"


def test_a_dry_run_is_chosen_when_there_is_no_paper_session(tmp_path: Path) -> None:
    _store(tmp_path / "t.db", "d1", "dry-run", at=1)
    assert load_session(tmp_path / "t.db").run_ids == ("d1",)


@pytest.mark.parametrize(
    ("runs", "run_id", "message"),
    [
        ([], None, "holds no paper sessions"),
        ([("b1", "backtest", {})], None, "holds no paper sessions"),
        ([("b1", "backtest", {})], "b1", "run b1 is a backtest, not a paper session"),
        ([("p1", "paper", {})], "p2", "no run p2 in"),
        ([("p1", "paper", {"bars": 0})], None, "paper session p1 has not traded a bar yet"),
        ([("p2", "paper", {"resumed_from": "p1"})], None, "run p2 resumed run p1, which is not"),
        ([("p1", "paper", {"config": {"nonsense": {}}})], None, "config this version cannot read"),
    ],
)
def test_sessions_that_cannot_be_compared(
    tmp_path: Path, runs: list[tuple[str, str, dict[str, Any]]], run_id: str | None, message: str
) -> None:
    db = tmp_path / "t.db"
    SQLiteWriter(str(db), "none").close()
    for i, (rid, kind, kw) in enumerate(runs):
        _store(db, rid, kind, at=i, **kw)
    with pytest.raises(TradingError, match=message):
        load_session(db, run_id)


def test_a_missing_store_cannot_be_compared(tmp_path: Path) -> None:
    with pytest.raises(TradingError, match="no database at"):
        load_session(tmp_path / "missing.db")


def test_the_comparison_is_json(tmp_path: Path) -> None:
    _dry_run(tmp_path / "t.db")
    c = compare_session(load_session(tmp_path / "t.db"))
    data = json.loads(json.dumps(c.to_dict(c.days[0].day)))
    assert data["run_ids"] == ["r1"]
    assert data["kind"] == "dry-run"
    assert (data["strategy"], data["timeframe"]) == ("ma_crossover", "1Day")
    assert data["day"]["day"] == c.days[0].day.isoformat()
    assert data["summary"]["days"] == len(data["days"]) == len(c.days)
    assert data["summary"]["mean_cost_bps"] == 0.0
    assert data["summary"]["worst"]["cost_bps"] == 0.0


# --------------------------------------------------------------------------- trading compare


def test_compare_prints_the_last_days_report(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _dry_run(tmp_path / "t.db")
    assert main(["compare", "--db", str(tmp_path / "t.db"), "-q"]) == EXIT_OK
    out = capsys.readouterr().out
    assert out.startswith("Dry run r1: ma_crossover on AAPL, 1Day bars\n")
    assert "Session to date: " in out
    assert out.rstrip().splitlines()[-1].startswith(str(_day(48)))  # the table, to the last day


def test_compare_reads_the_store_from_the_config(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _dry_run(tmp_path / "t.db")
    config = tmp_path / "paper.yaml"
    config.write_text(f"persistence:\n  db_path: {tmp_path / 't.db'}\n")
    assert main(["compare", "--config", str(config), "--day", str(_day(35)), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["day"]["day"] == str(_day(35))


@pytest.mark.parametrize(
    ("args", "code", "error"),
    [
        (["--day", "2023-01-01"], EXIT_FAILURE, "the session has no bars on 2023-01-01"),
        (["--run", "nope"], EXIT_FAILURE, "no run nope in"),
        (["--alert"], EXIT_USAGE, "--alert needs $TRADING_ALERT_WEBHOOK"),
    ],
)
def test_compare_errors(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], args: list[str], code: int, error: str
) -> None:
    _dry_run(tmp_path / "t.db")
    assert main(["compare", "--db", str(tmp_path / "t.db"), *args]) == code
    out, err = capsys.readouterr()
    assert error in err
    assert out == ""


def test_compare_needs_a_date(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["compare", "--day", "2024-13-01"])
    assert exc.value.code == EXIT_USAGE
    assert "not a date (YYYY-MM-DD): '2024-13-01'" in capsys.readouterr().err


def test_compare_will_not_alert_when_the_config_leaves_out_reports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / "paper.yaml"
    config.write_text("paper:\n  alert_on: [error]\n")
    monkeypatch.setenv("TRADING_ALERT_WEBHOOK", "https://hooks.example.com/x")
    assert main(["compare", "--config", str(config), "--alert"]) == EXIT_USAGE
    assert "paper.alert_on leaves out report" in capsys.readouterr().err


def test_compare_posts_the_days_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _dry_run(tmp_path / "t.db")
    with serve_webhook() as server:
        monkeypatch.setenv("TRADING_ALERT_WEBHOOK", server.url)
        assert main(["compare", "--db", str(tmp_path / "t.db"), "--alert", "-q"]) == EXIT_OK
    printed = capsys.readouterr().out
    (post,) = server.posts
    assert post["kind"] == "report"
    assert post["text"].startswith("[dry run r1] Daily report\nDry run r1: ")
    assert "Session to date: " in post["text"]
    assert "Fills (paper/backtest)" in printed
    assert "Fills (paper/backtest)" not in post["text"]  # no table in a chat message
    assert post["data"]["mean_cost_bps"] == 0.0
