"""Orders the account cannot fund are rejected by the simulator, as a broker would."""

from __future__ import annotations

import pytest

from tests.factories import Capture, approved, bar, publish_all, ts
from trading.backtest.engine import BacktestEngine, build_simulator
from trading.bus.event_bus import EventBus
from trading.config import BacktestConfig
from trading.errors import ConfigError
from trading.events.types import (
    Direction,
    FillEvent,
    OrderCancelledEvent,
    OrderType,
    PortfolioUpdateEvent,
)
from trading.execution.simulator import ExecutionSimulator

BUY, SELL = Direction.BUY, Direction.SELL


def _account(
    equity: float = 10_000.0, multiplier: float | None = 1.0
) -> tuple[EventBus, ExecutionSimulator, Capture]:
    bus = EventBus()
    sim = ExecutionSimulator(slippage_bps=0.0, commission_per_share=0.0,
                             margin_multiplier=multiplier, starting_equity=equity)  # fmt: skip
    sim.register(bus)
    return bus, sim, Capture(bus, FillEvent, OrderCancelledEvent)


def _rejections(cap: Capture) -> list[OrderCancelledEvent]:
    return [c for c in cap[OrderCancelledEvent] if "buying power" in c.reason]


def test_a_cash_account_cannot_buy_more_than_its_cash() -> None:
    bus, sim, cap = _account()
    publish_all(bus, approved(BUY, 300, price=50.0, order_id="BIG"))
    (rejected,) = cap[OrderCancelledEvent]
    assert (rejected.order_id, rejected.unfilled_quantity) == ("BIG", 300)
    assert rejected.reason == (
        "rejected: insufficient buying power: needs 15,000.00, has 10,000.00"
    )
    assert sim.working_orders == 0


def test_an_order_within_buying_power_is_filled() -> None:
    bus, _, cap = _account()
    publish_all(bus, approved(BUY, 200, price=50.0), bar(50.0, 1))
    assert [f.quantity for f in cap[FillEvent]] == [200]
    assert cap[OrderCancelledEvent] == []


def test_open_orders_hold_buying_power() -> None:
    bus, sim, cap = _account()
    publish_all(bus, bar(50.0, 0), approved(BUY, 120, price=50.0, order_id="A"),
                approved(BUY, 120, price=50.0, order_id="B", symbol="MSFT"))  # fmt: skip
    assert [r.order_id for r in _rejections(cap)] == ["B"]  # A holds 6,000 of the 10,000
    assert sim.buying_power() == pytest.approx(4_000.0)


def test_positions_hold_buying_power_at_their_last_close() -> None:
    bus, sim, cap = _account()
    publish_all(bus, approved(BUY, 100, price=50.0), bar(50.0, 1), bar(80.0, 2))
    assert sim.buying_power() == pytest.approx(10_000 - 100 * 80.0)
    publish_all(bus, approved(BUY, 50, price=80.0, order_id="MORE", symbol="MSFT"))
    assert [r.order_id for r in _rejections(cap)] == ["MORE"]


def test_equity_comes_from_the_latest_snapshot() -> None:
    bus, _, cap = _account()
    publish_all(bus, PortfolioUpdateEvent(timestamp=ts(1), cash=20_000.0, equity=20_000.0,
                                          realized_pnl=0.0, unrealized_pnl=0.0))  # fmt: skip
    publish_all(bus, approved(BUY, 300, price=50.0))
    assert _rejections(cap) == []


def test_a_margin_account_can_borrow_up_to_its_multiplier() -> None:
    bus, _, cap = _account(multiplier=2.0)
    publish_all(bus, approved(BUY, 400, price=50.0, order_id="OK"),
                approved(BUY, 1, price=50.0, order_id="ONE_MORE"))  # fmt: skip
    assert [r.order_id for r in _rejections(cap)] == ["ONE_MORE"]


def test_a_short_needs_buying_power_too() -> None:
    bus, _, cap = _account()
    publish_all(bus, approved(SELL, 300, price=50.0))
    assert len(_rejections(cap)) == 1


def test_orders_that_reduce_exposure_always_go_through() -> None:
    bus, sim, cap = _account()
    publish_all(bus, approved(BUY, 200, price=50.0), bar(50.0, 1), bar(200.0, 2))
    assert sim.buying_power() == pytest.approx(10_000 - 40_000)  # the stock quadrupled
    publish_all(bus, approved(SELL, 100, price=200.0, order_id="TRIM"),
                approved(SELL, 100, order_id="STOP", order_type=OrderType.STOP,
                         stop_price=150.0, reduce_only=True))  # fmt: skip
    assert _rejections(cap) == []


def test_a_protective_stop_goes_through_beside_a_pending_exit() -> None:
    bus, _, cap = _account()
    publish_all(bus, approved(BUY, 100, price=50.0), bar(50.0, 1), bar(200.0, 2))
    publish_all(bus, approved(SELL, 100, price=200.0, order_id="EXIT", order_type=OrderType.LIMIT,
                              limit_price=210.0),
                approved(SELL, 100, order_id="STOP", order_type=OrderType.STOP, stop_price=150.0,
                         reduce_only=True))  # fmt: skip
    # Once the exit fills the stop has nothing left to reduce: it never opens a 15,000 short.
    assert _rejections(cap) == []


def test_resting_stops_do_not_free_buying_power() -> None:
    bus, sim, _ = _account()
    publish_all(bus, approved(BUY, 100, price=50.0), bar(50.0, 1))
    publish_all(bus, approved(SELL, 100, order_id="STOP", order_type=OrderType.STOP,
                              stop_price=40.0, reduce_only=True))  # fmt: skip
    assert sim.buying_power() == pytest.approx(5_000.0)


def test_a_flip_goes_through_even_without_buying_power() -> None:
    bus, sim, cap = _account()
    publish_all(bus, approved(BUY, 100, price=50.0), bar(50.0, 1), bar(200.0, 2))
    assert sim.buying_power() == pytest.approx(-10_000.0)
    publish_all(bus, approved(SELL, 200, price=200.0, order_id="FLIP"))  # long 100 to short 100
    assert _rejections(cap) == []


def test_a_flip_needs_only_the_exposure_it_adds() -> None:
    bus, _, cap = _account()
    publish_all(bus, approved(BUY, 100, price=50.0), bar(50.0, 1))
    publish_all(bus, approved(SELL, 200, price=50.0, order_id="FLIP"))  # long 100 to short 100
    assert _rejections(cap) == []
    publish_all(bus, bar(50.0, 2))
    publish_all(bus, approved(SELL, 200, price=50.0, order_id="DEEPER"))  # short 300: 15,000
    assert [r.order_id for r in _rejections(cap)] == ["DEEPER"]


def test_limit_and_stop_orders_are_valued_at_their_price() -> None:
    bus, _, cap = _account()
    publish_all(
        bus,
        approved(BUY, 300, price=50.0, order_id="CHEAP", order_type=OrderType.LIMIT,
                 limit_price=30.0),
        approved(SELL, 100, price=50.0, order_id="FITS", symbol="MSFT", order_type=OrderType.STOP,
                 stop_price=10.0),
        approved(SELL, 1, price=50.0, order_id="OVER", symbol="IBM", order_type=OrderType.STOP,
                 stop_price=10.0),
    )  # fmt: skip
    # 9,000 at the limit, then 1,000 at the stop, use the 10,000 up: one more share is over.
    assert [r.order_id for r in _rejections(cap)] == ["OVER"]
    bus2, _, cap2 = _account()
    publish_all(bus2, approved(BUY, 300, price=20.0, order_type=OrderType.LIMIT, limit_price=40.0))
    assert len(_rejections(cap2)) == 1


def test_without_a_multiplier_nothing_is_checked() -> None:
    bus, sim, cap = _account(multiplier=None)
    publish_all(bus, approved(BUY, 10_000, price=50.0))
    assert sim.buying_power() is None
    assert cap[OrderCancelledEvent] == []
    with pytest.raises(ValueError, match="margin_multiplier must be positive"):
        ExecutionSimulator(margin_multiplier=0.0)


def test_the_config_sets_the_multiplier() -> None:
    assert BacktestConfig().portfolio.margin_multiplier == 2.0
    sim = build_simulator(
        BacktestConfig().with_overrides(
            {"portfolio.margin_multiplier": 1.0, "portfolio.starting_cash": 5_000.0}
        )
    )
    assert (sim.margin_multiplier, sim.buying_power()) == (1.0, 5_000.0)
    off = BacktestConfig().with_overrides({"portfolio.margin_multiplier": None}, skip_none=False)
    assert build_simulator(off).buying_power() is None
    with pytest.raises(ConfigError, match=r"portfolio\.margin_multiplier: must be positive"):
        BacktestConfig.from_dict({"portfolio": {"margin_multiplier": 0}})


def test_a_backtest_that_cannot_fund_its_orders_does_not_trade() -> None:
    config = BacktestConfig().with_overrides({
        "persistence.enabled": False, "strategy.type": "buy_and_hold", "simulation.n_bars": 30,
        "order_manager.quantity": 400, "portfolio.starting_cash": 50_000.0,
        "portfolio.margin_multiplier": 1.0, "risk.max_position": None,
        "risk.max_gross_leverage": None,
    }, skip_none=False)  # fmt: skip
    report = BacktestEngine(config).run().report  # 400 shares near 150 is 60,000
    assert report.total_fills == 0
    assert report.cancelled_orders > 0
    margin = config.with_overrides({"portfolio.margin_multiplier": 2.0})
    assert BacktestEngine(margin).run().report.total_fills == 1
