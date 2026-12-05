"""Tests for the PerformanceMetrics collector and report."""

from __future__ import annotations

import dataclasses
import json
import math

import pytest

from tests.factories import bar, fill, publish_all, snapshot
from trading.bus.event_bus import EventBus
from trading.events.types import CARRIED, Direction
from trading.metrics.calculator import PerformanceMetrics, PerformanceReport

START = 100_000.0


def _report(*events: object, periods_per_year: float = 252) -> PerformanceReport:
    bus = EventBus()
    m = PerformanceMetrics(starting_equity=START, periods_per_year=periods_per_year)
    m.register(bus)
    publish_all(bus, *events)
    return m.report()


def test_return_and_final_equity() -> None:
    r = _report(snapshot(105_000.0, 0), snapshot(110_000.0, 1))
    assert r.total_return_pct == pytest.approx(10.0)
    assert r.final_equity == 110_000.0
    assert r.n_bars == 2


def test_drawdown_is_measured_on_every_bar() -> None:
    """Regression: equity used to be sampled only on fills, hiding intra-trade drawdowns."""
    r = _report(snapshot(110_000.0, 0, position=100), snapshot(88_000.0, 1, position=100),
                snapshot(111_000.0, 2, position=100))  # fmt: skip
    assert r.max_drawdown_pct == pytest.approx(20.0)
    assert r.max_drawdown_bars == 1


def test_win_rate_counts_round_trips_not_fills() -> None:
    """Regression: every fill used to count as a 'trade', and buys could be 'wins'."""
    r = _report(
        fill(Direction.BUY, 100, 10.0, i=0),
        fill(Direction.SELL, 100, 12.0, i=1),  # +200
        fill(Direction.BUY, 100, 12.0, i=2),
        fill(Direction.SELL, 100, 11.0, i=3),  # -100
        fill(Direction.BUY, 100, 11.0, i=4),  # still open
    )
    assert r.total_fills == 5
    assert r.total_trades == 2
    assert r.win_rate_pct == pytest.approx(50.0)
    assert r.profit_factor == pytest.approx(2.0)
    assert r.avg_trade_pnl == pytest.approx(50.0)


def test_a_carried_position_opens_a_round_trip_but_is_not_a_fill() -> None:
    carried = dataclasses.replace(fill(Direction.BUY, 100, 10.0, i=0), order_id=CARRIED)
    r = _report(carried, fill(Direction.SELL, 100, 12.0, i=1), snapshot(START, 1))
    assert (r.total_fills, r.total_trades, r.avg_trade_pnl) == (1, 1, pytest.approx(200.0))
    assert r.turnover == pytest.approx(1_200.0 / START)


def test_benchmark_and_exposure() -> None:
    r = _report(
        bar(100.0, 0), snapshot(START, 0, position=0),
        bar(110.0, 1), snapshot(START, 1, position=100),
        bar(120.0, 2), snapshot(START, 2, position=100),
        bar(125.0, 3), snapshot(START, 3, position=0),
    )  # fmt: skip
    assert r.benchmark_return_pct == pytest.approx(25.0)
    assert r.exposure_pct == pytest.approx(50.0)


def test_annualisation_uses_periods_per_year() -> None:
    events = [snapshot(START * (1 + 0.01 * ((-1) ** i)), i) for i in range(20)]
    daily = _report(*events, periods_per_year=252)
    weekly = _report(*events, periods_per_year=52)
    # Report values are rounded to 4 dp, hence the loose tolerance.
    assert daily.sharpe_ratio / weekly.sharpe_ratio == pytest.approx(math.sqrt(252 / 52), rel=1e-3)


def test_empty_run_reports_zeros() -> None:
    r = _report()
    assert (r.total_trades, r.win_rate_pct, r.sharpe_ratio, r.final_equity) == (0, 0.0, 0.0, START)


def test_to_dict_is_json_safe() -> None:
    r = _report(snapshot(101_000.0, 0), snapshot(102_000.0, 1))  # no drawdown -> Calmar = inf
    assert math.isinf(r.calmar_ratio)
    d = r.to_dict()
    assert d["calmar_ratio"] is None
    json.dumps(d, allow_nan=False)


def test_str_contains_key_metrics() -> None:
    text = str(_report(snapshot(101_000.0, 0)))
    for label in ("PERFORMANCE REPORT", "Total return", "Sharpe ratio", "Max drawdown", "Win rate"):
        assert label in text


def test_invalid_periods_per_year() -> None:
    with pytest.raises(ValueError, match="periods_per_year"):
        PerformanceMetrics(periods_per_year=0)


def test_benchmark_is_equal_weight_across_symbols() -> None:
    r = _report(
        bar(100.0, 0, symbol="AAA"), bar(50.0, 0, symbol="BBB"),
        bar(110.0, 1, symbol="AAA"), bar(40.0, 1, symbol="BBB"),
    )  # fmt: skip
    assert r.benchmark_return_pct == pytest.approx((10.0 - 20.0) / 2)


def test_turnover_vetoes_and_cancellations_are_counted() -> None:
    from tests.factories import ts
    from trading.events.types import OrderCancelledEvent, RiskVetoEvent

    r = _report(
        snapshot(START, 0),
        fill(Direction.BUY, 100, 500.0, i=0),
        fill(Direction.SELL, 100, 500.0, i=1),
        RiskVetoEvent(symbol="AAPL", timestamp=ts(), order_id="O9", reason="x"),
        OrderCancelledEvent(
            symbol="AAPL", timestamp=ts(), order_id="O8", unfilled_quantity=5, reason="y"
        ),
        snapshot(START, 1),
    )
    assert r.turnover == pytest.approx(100_000 / START)
    assert (r.risk_vetoes, r.cancelled_orders) == (1, 1)


def test_symbol_stats_break_down_pnl() -> None:
    bus = EventBus()
    m = PerformanceMetrics(starting_equity=START)
    m.register(bus)
    from trading.portfolio.tracker import PortfolioTracker

    PortfolioTracker(START).register(bus)
    from tests.factories import end_of_bar

    publish_all(
        bus,
        bar(10.0, 0, symbol="AAA"), bar(20.0, 0, symbol="BBB"),
        fill(Direction.BUY, 100, 10.0, commission=1.0, symbol="AAA", order_id="a1"),
        end_of_bar(0),
        bar(12.0, 1, symbol="AAA"), bar(20.0, 1, symbol="BBB"),
        fill(Direction.SELL, 100, 12.0, commission=1.0, symbol="AAA", i=1, order_id="a2"),
        end_of_bar(1),
    )  # fmt: skip
    stats = {s.symbol: s for s in m.symbol_stats()}
    assert stats["AAA"].net_pnl == pytest.approx(198.0)
    assert (stats["AAA"].round_trips, stats["AAA"].win_rate_pct) == (1, 100.0)
    assert stats["AAA"].buy_hold_return_pct == pytest.approx(20.0)
    assert stats["BBB"].fills == 0
    assert stats["BBB"].to_dict()["symbol"] == "BBB"


def test_report_round_trips_through_dict() -> None:
    r = _report(snapshot(101_000.0, 0), snapshot(102_000.0, 1))
    assert PerformanceReport.from_dict(r.to_dict()) == r
