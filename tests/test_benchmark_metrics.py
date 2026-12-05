"""Alpha, beta, information ratio and tracking error against the buy-and-hold benchmark."""

from __future__ import annotations

import math
import statistics
from datetime import datetime, timedelta

import pytest

from trading.bus.event_bus import EventBus
from trading.events.types import MarketDataEvent, PortfolioUpdateEvent
from trading.metrics import stats
from trading.metrics.calculator import PerformanceMetrics, PerformanceReport
from trading.research.sweep import LOWER_IS_BETTER, METRICS, check_metric

BENCH = [0.01, -0.02, 0.015, 0.003, -0.007, 0.012]
PPY = 252
T0 = datetime(2024, 1, 2)


# --------------------------------------------------------------------------- the statistics


def test_a_series_has_a_beta_of_one_against_itself() -> None:
    assert stats.beta(BENCH, BENCH) == pytest.approx(1.0)
    assert stats.beta([2 * b for b in BENCH], BENCH) == pytest.approx(2.0)
    assert stats.beta([-b for b in BENCH], BENCH) == pytest.approx(-1.0)


def test_beta_is_covariance_over_variance() -> None:
    returns = [0.004, -0.01, 0.02, -0.001, 0.0, 0.009]
    expected = statistics.covariance(returns, BENCH) / statistics.variance(BENCH)
    assert stats.beta(returns, BENCH) == pytest.approx(expected)


def test_alpha_is_the_return_beta_does_not_explain() -> None:
    assert stats.alpha(BENCH, BENCH, PPY) == pytest.approx(0.0)
    shifted = [b + 0.0001 for b in BENCH]  # one basis point a day on top
    assert stats.alpha(shifted, BENCH, PPY) == pytest.approx(0.0001 * PPY)


def test_alpha_charges_the_risk_free_rate_on_what_beta_leaves_uninvested() -> None:
    assert stats.alpha(BENCH, BENCH, PPY, risk_free_rate=0.05) == pytest.approx(0.0)
    half = [b / 2 for b in BENCH]  # half invested: the other half should earn the rate
    assert stats.alpha(half, BENCH, PPY, risk_free_rate=0.05) == pytest.approx(-0.025)


def test_tracking_error_and_information_ratio_measure_the_active_return() -> None:
    returns = [0.012, -0.018, 0.016, 0.001, -0.004, 0.011]
    active = [r - b for r, b in zip(returns, BENCH, strict=True)]
    te = statistics.stdev(active) * math.sqrt(PPY)
    assert stats.tracking_error(returns, BENCH, PPY) == pytest.approx(te)
    assert stats.information_ratio(returns, BENCH, PPY) == pytest.approx(
        statistics.fmean(active) * PPY / te
    )


def test_undefined_values_are_zero() -> None:
    flat = [0.0] * len(BENCH)
    assert stats.beta(BENCH, flat) == 0.0
    assert stats.information_ratio(BENCH, BENCH, PPY) == 0.0  # no active risk
    for f in (stats.alpha, stats.tracking_error, stats.information_ratio):
        assert f([0.01], [0.02], PPY) == 0.0
    assert stats.beta([0.01], [0.02]) == 0.0


@pytest.mark.parametrize("f", [stats.beta, stats.alpha, stats.tracking_error])
def test_returns_and_benchmark_must_cover_the_same_periods(f: object) -> None:
    args = (BENCH, BENCH[:-1]) if f is stats.beta else (BENCH, BENCH[:-1], PPY)
    with pytest.raises(ValueError, match="differ in length"):
        f(*args)  # type: ignore[operator]


# --------------------------------------------------------------------------- the benchmark


def _metrics(
    closes: dict[str, list[float | None]], equity: list[float], risk_free_rate: float = 0.0
) -> PerformanceMetrics:
    """Bars at day *i* for each symbol with a close there, then a snapshot of *equity[i]*."""
    bus = EventBus()
    metrics = PerformanceMetrics(starting_equity=equity[0], periods_per_year=PPY,
                                 risk_free_rate=risk_free_rate)  # fmt: skip
    metrics.register(bus)
    for i, value in enumerate(equity[1:]):
        t = T0 + timedelta(days=i)
        for symbol, series in closes.items():
            close = series[i]
            if close is not None:
                bus.publish(MarketDataEvent(timestamp=t, symbol=symbol, open=close, high=close,
                                            low=close, close=close, volume=1))  # fmt: skip
        bus.publish(PortfolioUpdateEvent(timestamp=t, cash=value, equity=value, realized_pnl=0.0,
                                         unrealized_pnl=0.0))  # fmt: skip
        bus.run()
    return metrics


def test_the_benchmark_holds_every_symbol_in_equal_amounts() -> None:
    m = _metrics({"A": [10.0, 11.0, 12.0], "B": [100.0, 90.0, 120.0]}, [1.0, 1.0, 1.0, 1.0])
    assert m.benchmark_curve() == pytest.approx([1.0, 1.0, (1.1 + 0.9) / 2, (1.2 + 1.2) / 2])


def test_a_symbol_counts_as_cash_until_its_first_close_and_keeps_its_last() -> None:
    m = _metrics({"A": [10.0, 20.0, None, 30.0], "B": [None, None, 50.0, 25.0]}, [1.0] * 5)
    assert m.benchmark_curve() == pytest.approx([1.0, 1.0, 1.5, (2.0 + 1.0) / 2, (3.0 + 0.5) / 2])


def test_the_benchmark_ends_at_the_buy_and_hold_return() -> None:
    m = _metrics({"A": [10.0, 13.0, 9.0], "B": [5.0, 6.0, 7.0]}, [100.0, 100.0, 104.0, 99.0])
    assert m.benchmark_curve()[-1] - 1 == pytest.approx(m.report().benchmark_return_pct / 100)
    assert _metrics({}, [1.0, 1.0, 1.0]).benchmark_curve() == [1.0, 1.0, 1.0]


def test_the_report_measures_the_equity_against_the_benchmark() -> None:
    closes: list[float | None] = [100.0, 102.0, 99.0, 101.0, 104.0, 103.0]
    equity = [1_000.0] + [1_000.0 * (1 + (c - 100.0) / 200) for c in closes if c]  # half in
    report = _metrics({"A": closes}, equity).report()
    assert report.beta == pytest.approx(0.5, abs=0.02)
    returns = stats.simple_returns(equity)
    bench = stats.simple_returns([1.0] + [c / 100.0 for c in closes if c])
    assert report.alpha_pct == pytest.approx(round(stats.alpha(returns, bench, PPY) * 100, 4))
    assert report.information_ratio == pytest.approx(
        round(stats.information_ratio(returns, bench, PPY), 4)
    )
    assert report.tracking_error_pct == pytest.approx(
        round(stats.tracking_error(returns, bench, PPY) * 100, 4)
    )


def test_the_reports_alpha_uses_the_risk_free_rate() -> None:
    closes: list[float | None] = [100.0, 102.0, 99.0, 101.0]
    equity = [1_000.0] + [1_000.0 * (1 + (c - 100.0) / 200) for c in closes if c]  # half in
    free = _metrics({"A": closes}, equity).report().alpha_pct
    charged = _metrics({"A": closes}, equity, risk_free_rate=0.04).report().alpha_pct
    assert charged == pytest.approx(free - 2.0, abs=0.1)  # half the 4 % rate was given up


def test_the_report_shows_them() -> None:
    text = str(_metrics({"A": [10.0, 11.0, 10.5]}, [1.0, 1.0, 1.05, 1.02]).report())
    for row in ("Alpha (ann.)", "Beta", "Information ratio", "Tracking error"):
        assert row in text


def test_a_report_stored_before_them_still_loads() -> None:
    data = _metrics({"A": [10.0, 11.0, 10.5]}, [1.0, 1.0, 1.05, 1.02]).report().to_dict()
    for key in ("alpha_pct", "beta", "information_ratio", "tracking_error_pct"):
        del data[key]
    loaded = PerformanceReport.from_dict(data)
    assert (loaded.alpha_pct, loaded.beta, loaded.information_ratio) == (0.0, 0.0, 0.0)


def test_sweeps_can_rank_by_them() -> None:
    for metric in ("alpha_pct", "beta", "information_ratio", "tracking_error_pct"):
        check_metric(metric)
        assert metric in METRICS
    assert "tracking_error_pct" in LOWER_IS_BETTER
    assert "information_ratio" not in LOWER_IS_BETTER
