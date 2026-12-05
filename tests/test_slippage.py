"""Slippage from the spread and from market impact, beside the fixed basis points."""

from __future__ import annotations

import math
import statistics
from itertools import pairwise
from typing import Any

import pytest

from tests.factories import Capture, approved, bar, publish_all
from trading.backtest.engine import BacktestEngine, build_simulator
from trading.bus.event_bus import EventBus
from trading.config import BacktestConfig
from trading.errors import ConfigError
from trading.events.types import Direction, FillEvent, MarketDataEvent, OrderType
from trading.execution.simulator import ExecutionSimulator

BUY, SELL = Direction.BUY, Direction.SELL
CLOSES = [100.0, 102.0, 99.0, 101.0, 103.0]
VOLUMES = [10_000, 20_000, 30_000, 40_000, 50_000]


def _setup(**kwargs: float) -> tuple[EventBus, ExecutionSimulator, Capture]:
    bus = EventBus()
    sim = ExecutionSimulator(slippage_bps=0.0, commission_per_share=0.0, **kwargs)  # type: ignore[arg-type]
    sim.register(bus)
    return bus, sim, Capture(bus, FillEvent)


def _history(symbol: str = "AAPL") -> list[MarketDataEvent]:
    return [
        bar(c, i, symbol=symbol, volume=v)
        for i, (c, v) in enumerate(zip(CLOSES, VOLUMES, strict=True))
    ]


def _sigma(closes: list[float]) -> float:
    return statistics.stdev(math.log(b / a) for a, b in pairwise(closes))


def _fill(bus: EventBus, cap: Capture, direction: Direction, qty: int, **kw: object) -> float:
    """Fill a market order of *qty* on the next bar, which opens at 100; its price."""
    publish_all(bus, approved(direction, qty, **kw))  # type: ignore[arg-type]
    publish_all(bus, bar(100.0, len(CLOSES), open=100.0, high=200.0, low=1.0, volume=7))
    return float(cap[FillEvent][-1].fill_price)


def test_fills_pay_half_the_spread() -> None:
    bus, sim, cap = _setup(spread_bps=10.0)
    assert sim.slippage("AAPL", 100) == pytest.approx(5 / 10_000)
    assert _fill(bus, cap, BUY, 100) == pytest.approx(100.05)
    assert _fill(bus, cap, SELL, 100) == pytest.approx(99.95)


def test_the_spread_adds_to_the_fixed_slippage() -> None:
    sim = ExecutionSimulator(slippage_bps=2.0, spread_bps=4.0)
    assert sim.slippage("AAPL", 100) == pytest.approx(4 / 10_000)
    assert sim.fill_price(BUY, 100.0) == pytest.approx(100.04)


def test_impact_follows_the_square_root_law() -> None:
    bus, sim, cap = _setup(impact=1.0)
    publish_all(bus, *_history())
    expected = _sigma(CLOSES) * math.sqrt(2_000 / statistics.fmean(VOLUMES))
    assert sim.slippage("AAPL", 2_000) == pytest.approx(expected)
    assert sim.slippage("AAPL", 8_000) == pytest.approx(2 * expected)  # four times the size
    assert sim.fill_price(SELL, 100.0, "AAPL", 2_000) == pytest.approx(
        round(100 * (1 - expected), 4)
    )
    assert _fill(bus, cap, BUY, 2_000) == pytest.approx(round(100 * (1 + expected), 4))


def test_the_impact_coefficient_scales_it() -> None:
    bus, sim, _ = _setup(impact=0.5, spread_bps=2.0)
    publish_all(bus, *_history())
    half = _sigma(CLOSES) * math.sqrt(2_000 / statistics.fmean(VOLUMES)) / 2
    assert sim.slippage("AAPL", 2_000) == pytest.approx(1 / 10_000 + half)


def test_impact_ignores_the_bar_being_traded() -> None:
    prices = []
    for fill_volume, fill_close in ((7, 100.0), (10_000_000, 150.0)):
        bus, _, cap = _setup(impact=1.0)
        publish_all(bus, *_history(), approved(BUY, 2_000))
        publish_all(bus, bar(fill_close, 5, open=100.0, high=200.0, volume=fill_volume))
        prices.append(cap[FillEvent][0].fill_price)
    assert prices[0] == prices[1]


def test_impact_looks_back_only_over_the_window() -> None:
    bus, sim, _ = _setup(impact=1.0, volume_window=3)
    early = [bar(c, i - 10, volume=1) for i, c in enumerate([50.0, 200.0, 50.0])]
    publish_all(bus, *early, *_history())
    closes, volumes = CLOSES[-4:], VOLUMES[-3:]
    expected = _sigma(closes) * math.sqrt(2_000 / statistics.fmean(volumes))
    assert sim.slippage("AAPL", 2_000) == pytest.approx(expected)


def test_each_symbol_has_its_own_history() -> None:
    bus, sim, _ = _setup(impact=1.0)
    publish_all(bus, *_history("AAPL"))
    assert sim.slippage("MSFT", 2_000) == 0.0
    publish_all(bus, bar(10.0, 5, symbol="MSFT"))
    assert sim.slippage("AAPL", 2_000) > 0


def test_without_enough_history_there_is_no_impact() -> None:
    bus, sim, _ = _setup(impact=1.0)
    publish_all(bus, *_history()[:2])
    assert sim.slippage("AAPL", 2_000) == 0.0
    publish_all(bus, _history()[2])
    assert sim.slippage("AAPL", 2_000) > 0
    assert sim.slippage("AAPL", 0) == 0.0


def test_without_volume_there_is_no_impact() -> None:
    bus, sim, _ = _setup(impact=1.0)
    publish_all(bus, *(bar(c, i, volume=0) for i, c in enumerate(CLOSES)))
    assert sim.slippage("AAPL", 2_000) == 0.0


def test_impact_never_trades_outside_the_bar_or_past_a_limit() -> None:
    bus, _, cap = _setup(impact=1.0)
    publish_all(bus, *_history())
    publish_all(bus, approved(BUY, 10_000_000, order_id="HUGE"),
                approved(BUY, 10_000_000, order_id="LIM", order_type=OrderType.LIMIT,
                         limit_price=100.5))  # fmt: skip
    publish_all(bus, bar(101.0, 5, open=100.0, high=101.0, low=99.0, volume=7))
    prices = {f.order_id: f.fill_price for f in cap[FillEvent]}
    assert prices == {"HUGE": 101.0, "LIM": 100.5}


def test_partial_fills_pay_impact_on_what_fills() -> None:
    bus, _, cap = _setup(impact=1.0, max_volume_pct=10.0)
    publish_all(bus, *_history(), approved(BUY, 2_000))
    publish_all(bus, bar(100.0, 5, open=100.0, high=200.0, volume=5_000))  # 500 can fill
    (fill,) = cap[FillEvent]
    assert fill.quantity == 500
    expected = _sigma(CLOSES) * math.sqrt(500 / statistics.fmean(VOLUMES))
    assert fill.fill_price == pytest.approx(round(100 * (1 + expected), 4))


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [({"spread_bps": -1.0}, "spread_bps must be non-negative"),
     ({"impact": -0.1}, "impact must be non-negative"),
     ({"volume_window": 1}, "volume_window must be at least 2")],
)  # fmt: skip
def test_invalid_settings_are_refused(kwargs: dict[str, float], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        ExecutionSimulator(**kwargs)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("key", "value", "message"),
    [("spread_bps", -1, "must be >= 0"), ("impact", -1, "must be >= 0"),
     ("volume_window", 1, "must be at least 2")],
)  # fmt: skip
def test_invalid_config_is_refused(key: str, value: float, message: str) -> None:
    with pytest.raises(ConfigError, match=rf"execution\.{key}: {message}"):
        BacktestConfig.from_dict({"execution": {key: value}})


def test_the_config_sets_the_model() -> None:
    sim = build_simulator(BacktestConfig().with_overrides(
        {"execution.spread_bps": 3.0, "execution.impact": 0.7, "execution.volume_window": 5}
    ))  # fmt: skip
    assert (sim.spread_bps, sim.impact, sim.volume_window) == (3.0, 0.7, 5)
    default = build_simulator(BacktestConfig())
    assert (default.spread_bps, default.impact, default.volume_window) == (0.0, 0.0, 20)


def test_costs_lower_a_backtests_return() -> None:
    def equity(**execution: float) -> float:
        overrides: dict[str, Any] = {"persistence.enabled": False, "simulation.n_bars": 300}
        overrides |= {f"execution.{k}": v for k, v in execution.items()}
        return BacktestEngine(BacktestConfig().with_overrides(overrides)).run().report.final_equity

    free = equity()
    assert equity(spread_bps=20.0) < free
    assert equity(impact=1.0) < free


def test_the_default_model_needs_no_price_history() -> None:
    bus, _, cap = _setup()
    publish_all(bus, *(bar(0.0, i) for i in range(3)))  # no returns can be taken from these
    assert _fill(bus, cap, BUY, 100) == 100.0
