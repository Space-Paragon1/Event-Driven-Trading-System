"""Tests for ExitManager (protective stop-loss / take-profit orders)."""

from __future__ import annotations

import pytest

from tests.factories import Capture, approved, bar, fill, publish_all
from trading.bus.event_bus import EventBus
from trading.events.types import (
    CancelOrderEvent,
    Direction,
    FillEvent,
    OrderCancelledEvent,
    OrderEvent,
    OrderType,
    TimeInForce,
)
from trading.execution.simulator import ExecutionSimulator
from trading.order_manager.exits import ExitManager

BUY, SELL = Direction.BUY, Direction.SELL


def _setup(**kwargs: float) -> tuple[EventBus, ExitManager, Capture]:
    bus = EventBus()
    exits = ExitManager(**kwargs)
    exits.register(bus)
    return bus, exits, Capture(bus, OrderEvent, CancelOrderEvent)


def test_long_entry_gets_stop_and_take_profit() -> None:
    bus, exits, cap = _setup(stop_loss_pct=5.0, take_profit_pct=10.0)
    publish_all(bus, bar(100.0), fill(BUY, 100, 100.0))
    stop, tp = cap[OrderEvent]
    assert (stop.order_type, stop.direction, stop.quantity, stop.stop_price) == (
        OrderType.STOP, SELL, 100, 95.0,
    )  # fmt: skip
    assert (tp.order_type, tp.direction, tp.limit_price) == (OrderType.LIMIT, SELL, 110.0)
    assert all(o.reduce_only and o.time_in_force is TimeInForce.GTC for o in (stop, tp))
    assert (stop.tag, tp.tag) == ("stop_loss", "take_profit")
    assert exits.protective_orders("AAPL") == [stop.order_id, tp.order_id]


def test_a_kept_stop_level_is_used_for_the_next_stop_only() -> None:
    bus, exits, cap = _setup(stop_loss_atr=2.0, atr_period=1)
    exits.keep_stop("AAPL", 91.5)
    publish_all(bus, bar(100.0, high=102.0, low=98.0), fill(BUY, 100, 100.0))
    publish_all(bus, fill(BUY, 100, 100.0, i=1))
    stops = [o.stop_price for o in cap[OrderEvent] if o.order_type is OrderType.STOP]
    assert stops == [91.5, 92.0]  # then 100 - 2 x ATR 4


def test_short_entry_mirrors_levels() -> None:
    bus, _, cap = _setup(stop_loss_pct=5.0, take_profit_pct=10.0)
    publish_all(bus, fill(SELL, 50, 200.0))
    stop, tp = cap[OrderEvent]
    assert (stop.direction, stop.stop_price) == (BUY, 210.0)
    assert (tp.direction, tp.limit_price) == (BUY, 180.0)


def test_position_change_replaces_protection() -> None:
    bus, exits, cap = _setup(stop_loss_pct=10.0)
    publish_all(bus, fill(BUY, 100, 100.0, order_id="a"), fill(BUY, 100, 110.0, order_id="b"))
    first, second = cap[OrderEvent]
    assert [c.order_id for c in cap[CancelOrderEvent]] == [first.order_id]
    assert (second.quantity, second.stop_price) == (200, 94.5)  # avg cost 105
    assert exits.protective_orders("AAPL") == [second.order_id]


def test_flat_position_cancels_protection_and_places_none() -> None:
    bus, exits, cap = _setup(stop_loss_pct=10.0, take_profit_pct=10.0)
    publish_all(bus, fill(BUY, 100, 100.0, order_id="a"), fill(SELL, 100, 101.0, order_id="b"))
    assert len(cap[OrderEvent]) == 2
    assert len(cap[CancelOrderEvent]) == 2
    assert exits.protective_orders("AAPL") == []


def test_atr_stop_uses_atr_at_fill_time() -> None:
    bus, _, cap = _setup(stop_loss_atr=2.0, atr_period=2)
    publish_all(bus, bar(100.0, 0, high=101.0, low=99.0), fill(BUY, 10, 100.0, order_id="early"))
    assert cap[OrderEvent] == []  # ATR not warm yet
    publish_all(bus, bar(100.0, 1, high=101.0, low=99.0), fill(BUY, 10, 100.0, order_id="late"))
    (stop,) = cap[OrderEvent]
    assert stop.stop_price == pytest.approx(96.0)  # 100 - 2 x ATR(2.0)


def test_cancelled_protective_order_is_forgotten() -> None:
    bus, exits, cap = _setup(stop_loss_pct=5.0)
    publish_all(bus, fill(BUY, 100, 100.0))
    (stop,) = cap[OrderEvent]
    gone = OrderCancelledEvent(symbol="AAPL", timestamp=stop.timestamp, order_id=stop.order_id,
                               unfilled_quantity=100, reason="test")  # fmt: skip
    publish_all(bus, gone)
    assert exits.protective_orders("AAPL") == []


def test_stop_fill_closes_position_through_execution() -> None:
    """End to end with the simulator: the stop exits and the take-profit is cancelled."""
    bus = EventBus()
    sim = ExecutionSimulator(slippage_bps=0.0, commission_per_share=0.0)
    sim.register(bus)
    exits = ExitManager(stop_loss_pct=5.0, take_profit_pct=10.0)
    exits.register(bus)
    # Approve protective orders automatically (stands in for the risk manager).
    bus.subscribe(OrderEvent, lambda o: bus.publish(approved(
        o.direction, o.quantity, order_id=o.order_id, order_type=o.order_type,
        limit_price=o.limit_price, stop_price=o.stop_price, reduce_only=True, i=1,
    )))  # fmt: skip
    cap = Capture(bus, FillEvent, OrderCancelledEvent)

    publish_all(bus, approved(BUY, 100, order_id="entry"), bar(100.0, 1, open=100.0))
    publish_all(bus, bar(96.0, 2, open=99.0, low=94.0, high=99.5))

    assert [(f.order_id, f.fill_price) for f in cap[FillEvent]] == [
        ("entry", 100.0), ("X000001", 95.0),
    ]  # fmt: skip
    assert [c.order_id for c in cap[OrderCancelledEvent]] == ["X000002"]
    assert sim.working_orders == 0
    assert exits.protective_orders("AAPL") == []


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"stop_loss_pct": 0.0}, "stop_loss_pct"),
        ({"take_profit_pct": 100.0}, "take_profit_pct"),
        ({"stop_loss_atr": -1.0}, "stop_loss_atr"),
        ({"stop_loss_pct": 5.0, "stop_loss_atr": 2.0}, "not both"),
    ],
)
def test_invalid_parameters_raise(kwargs: dict[str, float], match: str) -> None:
    with pytest.raises(ValueError, match=match):
        ExitManager(**kwargs)  # type: ignore[arg-type]


def test_enabled_flag_and_unregistered_use() -> None:
    assert not ExitManager().enabled
    assert ExitManager(take_profit_pct=5.0).enabled
    with pytest.raises(RuntimeError, match="register"):
        ExitManager(stop_loss_pct=5.0)._on_fill(fill(BUY))
