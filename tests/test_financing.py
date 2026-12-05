"""Interest on cash and borrow fees on shorts, accrued between bars."""

from __future__ import annotations

import logging
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from trading.backtest.engine import BacktestEngine, BacktestResult
from trading.bus.event_bus import EventBus
from trading.config import BacktestConfig
from trading.errors import ConfigError
from trading.events.types import (
    CashFlowEvent,
    Direction,
    EndOfBarEvent,
    Event,
    FillEvent,
    MarketDataEvent,
    PortfolioUpdateEvent,
)
from trading.market_data.feed import MemoryFeed
from trading.metrics.calculator import PerformanceReport
from trading.portfolio.tracker import Financing, PortfolioTracker
from trading.signal.base import Signal, Strategy

T0 = datetime(2024, 1, 5)  # a Friday


class _Account:
    """A tracker on a bus, with what it published."""

    def __init__(self, cash: float = 100_000.0, **rates: float) -> None:
        self.bus = EventBus()
        self.tracker = PortfolioTracker(cash, financing=Financing(**rates))
        self.tracker.register(self.bus)
        self.events: list[Event] = []
        self.bus.subscribe(CashFlowEvent, self.events.append)
        self.bus.subscribe(PortfolioUpdateEvent, self.events.append)

    def trade(self, quantity: int, price: float, at: datetime = T0) -> None:
        direction = Direction.BUY if quantity > 0 else Direction.SELL
        self.bus.publish(
            FillEvent(
                timestamp=at,
                symbol="XYZ",
                fill_id="F",
                order_id="O",
                direction=direction,
                quantity=abs(quantity),
                fill_price=price,
                commission=0.0,
            )
        )
        self.bus.run()

    def close(self, at: datetime, price: float = 50.0) -> list[CashFlowEvent]:
        """Close a bar at *price*; the cash flows it paid."""
        self.events.clear()
        self.bus.publish(MarketDataEvent(timestamp=at, symbol="XYZ", open=price, high=price,
                                         low=price, close=price, volume=1_000))  # fmt: skip
        self.bus.publish(EndOfBarEvent(timestamp=at))
        self.bus.run()
        return [e for e in self.events if isinstance(e, CashFlowEvent)]


def test_cash_earns_interest_for_the_time_it_is_held() -> None:
    account = _Account(interest_rate_pct=3.6)
    assert account.close(T0) == []  # nothing held before the first close
    (interest,) = account.close(T0 + timedelta(days=10))
    assert (interest.kind, interest.symbol) == ("interest", None)
    assert interest.amount == pytest.approx(100_000 * 0.036 * 10 / 360)
    assert account.tracker.cash == pytest.approx(100_100.0)


def test_the_snapshot_after_a_close_includes_its_payments() -> None:
    account = _Account(interest_rate_pct=3.6)
    account.close(T0)
    account.close(T0 + timedelta(days=10))
    flow, update = account.events
    assert isinstance(flow, CashFlowEvent)
    assert isinstance(update, PortfolioUpdateEvent)
    assert update.cash == pytest.approx(100_100.0)


def test_a_friday_close_is_held_over_the_weekend() -> None:
    account = _Account(interest_rate_pct=3.6)
    account.close(T0)
    (monday,) = account.close(T0 + timedelta(days=3))
    assert monday.amount == pytest.approx(100_000 * 0.036 * 3 / 360)


def test_interest_compounds_from_one_close_to_the_next() -> None:
    account = _Account(interest_rate_pct=36.0)
    account.close(T0)
    first = account.close(T0 + timedelta(days=10))[0].amount
    second = account.close(T0 + timedelta(days=20))[0].amount
    assert second == pytest.approx((100_000 + first) * 0.36 * 10 / 360)


def test_borrowed_cash_is_charged_the_margin_rate() -> None:
    account = _Account(interest_rate_pct=3.6, margin_rate_pct=7.2)
    account.trade(3_000, 50.0)  # 150,000 of stock on 100,000 of cash
    account.close(T0)
    (interest,) = account.close(T0 + timedelta(days=10))
    assert interest.amount == pytest.approx(-50_000 * 0.072 * 10 / 360)


def test_a_short_pays_a_borrow_fee_on_its_value_at_the_last_close() -> None:
    account = _Account(borrow_rate_pct=36.0)
    account.trade(-100, 50.0)
    account.close(T0, price=50.0)
    (fee,) = account.close(T0 + timedelta(days=10), price=60.0)  # the fee is on 5,000, not 6,000
    assert (fee.kind, fee.symbol) == ("borrow_fee", "XYZ")
    assert fee.amount == pytest.approx(-5_000 * 0.36 * 10 / 360)
    (next_fee,) = account.close(T0 + timedelta(days=20), price=60.0)
    assert next_fee.amount == pytest.approx(-6_000 * 0.36 * 10 / 360)


def test_a_long_position_pays_no_borrow_fee() -> None:
    account = _Account(borrow_rate_pct=36.0)
    account.trade(100, 50.0)
    account.close(T0)
    assert account.close(T0 + timedelta(days=10)) == []


def test_without_rates_nothing_is_paid() -> None:
    account = _Account()
    account.trade(-100, 50.0)
    account.close(T0)
    assert account.close(T0 + timedelta(days=10)) == []
    assert not Financing().enabled


def test_rates_cannot_be_negative() -> None:
    with pytest.raises(ValueError, match="borrow_rate_pct must be >= 0"):
        Financing(borrow_rate_pct=-1.0)
    with pytest.raises(ConfigError, match=r"portfolio\.margin_rate_pct: must be >= 0"):
        BacktestConfig.from_dict({"portfolio": {"margin_rate_pct": -1}})


# --------------------------------------------------------------------------- in a backtest


class ShortThenCover(Strategy):
    """Short from the first bar, cover on the tenth."""

    name = "short_then_cover"

    def __init__(self) -> None:
        super().__init__()
        self.bars = 0

    def on_bar(self, bar: MarketDataEvent) -> Signal:
        self.bars += 1
        return (Direction.SELL, 1.0) if self.bars < 10 else (Direction.EXIT, 1.0)


class ShortThenLong(ShortThenCover):
    """Short from the first bar, then go straight to long on the tenth."""

    name = "short_then_long"

    def on_bar(self, bar: MarketDataEvent) -> Signal:
        self.bars += 1
        return (Direction.SELL, 1.0) if self.bars < 10 else (Direction.BUY, 1.0)


def _backtest(
    tmp_path: Path | None = None, strategy: Strategy | None = None, **portfolio: float
) -> BacktestResult:
    bars = [
        MarketDataEvent(timestamp=T0 + timedelta(days=i), symbol="XYZ", open=50.0 + i,
                        high=51.0 + i, low=49.0 + i, close=50.0 + i, volume=1_000_000)
        for i in range(20)
    ]  # fmt: skip
    overrides: dict[str, Any] = {
        "simulation.symbols": ["XYZ"],
        "order_manager.allow_short": True,
        "persistence.enabled": tmp_path is not None,
        **{f"portfolio.{k}": v for k, v in portfolio.items()},
    }
    if tmp_path is not None:
        overrides["persistence.db_path"] = str(tmp_path / "runs.db")
    config = BacktestConfig().with_overrides(overrides)
    feed = MemoryFeed("XYZ", bars)
    strategy = strategy or ShortThenCover()
    return BacktestEngine(config, feed=feed, strategy=strategy, run_id="fin").run()


def test_borrow_fees_cost_the_backtest_exactly_what_was_paid() -> None:
    free, charged = _backtest(), _backtest(borrow_rate_pct=10.0)
    fees = charged.report.borrow_fees
    assert fees < 0
    assert charged.report.final_equity == pytest.approx(free.report.final_equity + fees, abs=0.01)
    assert free.report.borrow_fees == 0.0


def test_borrow_fees_count_against_the_short_trade_and_its_symbol() -> None:
    free, charged = _backtest(), _backtest(borrow_rate_pct=10.0)
    ((free_trade,), (charged_trade,)) = free.trades, charged.trades
    assert charged_trade.pnl == pytest.approx(free_trade.pnl + charged.report.borrow_fees, abs=0.01)
    (stats,) = charged.symbol_stats
    assert stats.borrow_fees == charged.report.borrow_fees
    assert stats.net_pnl == pytest.approx(
        free.symbol_stats[0].net_pnl + stats.borrow_fees, abs=0.02
    )


def test_a_short_flipped_to_long_keeps_its_own_fees() -> None:
    free = _backtest(strategy=ShortThenLong())
    charged = _backtest(strategy=ShortThenLong(), borrow_rate_pct=10.0)
    (free_short,), (short,) = free.trades, charged.trades  # the long is still open
    assert short.side == "SHORT"
    assert short.pnl == pytest.approx(free_short.pnl + charged.report.borrow_fees, abs=0.01)


class AlwaysShort(Strategy):
    name = "always_short"

    def on_bar(self, bar: MarketDataEvent) -> Signal:
        return Direction.SELL, 1.0


def test_each_symbol_pays_the_fees_of_its_own_short() -> None:
    feeds = [
        MemoryFeed(sym, [MarketDataEvent(timestamp=T0 + timedelta(days=i), symbol=sym, open=px,
                                         high=px, low=px, close=px, volume=1_000_000)
                         for i in range(10)])
        for sym, px in (("CHEAP", 10.0), ("DEAR", 100.0))
    ]  # fmt: skip
    config = BacktestConfig().with_overrides({
        "simulation.symbols": ["CHEAP", "DEAR"], "order_manager.allow_short": True,
        "persistence.enabled": False, "portfolio.borrow_rate_pct": 10.0,
    })  # fmt: skip
    result = BacktestEngine(config, feeds=feeds, strategy=AlwaysShort()).run()
    cheap, dear = result.symbol_stats
    assert dear.borrow_fees == pytest.approx(10 * cheap.borrow_fees, abs=0.02)
    assert cheap.borrow_fees + dear.borrow_fees == pytest.approx(result.report.borrow_fees)


def test_the_report_shows_financing_only_when_there_is_some() -> None:
    plain = str(_backtest().report)
    assert "Interest" not in plain
    assert "Borrow fees" not in plain
    text = str(_backtest(interest_rate_pct=5.0, borrow_rate_pct=10.0).report)
    assert "Interest" in text
    assert "Borrow fees" in text


def test_interest_is_reported_net() -> None:
    report = _backtest(interest_rate_pct=5.0).report
    assert report.interest > 0
    assert _backtest(interest_rate_pct=5.0, borrow_rate_pct=10.0).report.interest > 0


def test_cash_flows_are_stored_with_the_run(tmp_path: Path) -> None:
    result = _backtest(tmp_path, borrow_rate_pct=10.0)
    with closing(sqlite3.connect(tmp_path / "runs.db")) as conn:
        rows = conn.execute("SELECT kind, symbol, amount FROM cash_flows WHERE run_id = 'fin'")
        stored = rows.fetchall()
    assert {(kind, symbol) for kind, symbol, _ in stored} == {("borrow_fee", "XYZ")}
    assert sum(a for *_, a in stored) == pytest.approx(result.report.borrow_fees, abs=0.01)


def test_a_report_stored_before_financing_still_loads() -> None:
    data = _backtest().report.to_dict()
    del data["interest"], data["borrow_fees"]
    loaded = PerformanceReport.from_dict(data)
    assert (loaded.interest, loaded.borrow_fees) == (0.0, 0.0)


def test_cash_flows_are_logged_at_debug(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG, logger="trading.events"):
        _backtest(borrow_rate_pct=10.0)
    flows = [r for r in caplog.records if getattr(r, "event", None) == "cash_flow"]
    assert flows
    assert all(r.levelno == logging.DEBUG for r in flows)
    assert flows[0].getMessage().startswith("[CashFlow]   XYZ ")
