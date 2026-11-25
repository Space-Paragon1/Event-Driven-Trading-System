"""Tests for ExecutionSimulator."""

from __future__ import annotations

import pytest

from tests.factories import Capture, approved, bar, publish_all
from trading.bus.event_bus import EventBus
from trading.events.types import (
    CancelOrderEvent,
    Direction,
    FillEvent,
    OrderCancelledEvent,
    OrderType,
    TimeInForce,
)
from trading.execution.simulator import ExecutionSimulator

BUY, SELL = Direction.BUY, Direction.SELL
LIMIT, STOP = OrderType.LIMIT, OrderType.STOP


def _setup(**kwargs: float) -> tuple[EventBus, ExecutionSimulator, Capture]:
    bus = EventBus()
    sim = ExecutionSimulator(**kwargs)
    sim.register(bus)
    return bus, sim, Capture(bus, FillEvent, OrderCancelledEvent)


def _free(**kwargs: float) -> tuple[EventBus, ExecutionSimulator, Capture]:
    """A simulator without costs, so prices are easy to assert."""
    return _setup(slippage_bps=0.0, commission_per_share=0.0, **kwargs)


# --------------------------------------------------------------------------- market orders


def test_order_is_not_filled_until_next_bar() -> None:
    bus, sim, cap = _setup()
    publish_all(bus, bar(100.0, 0), approved(BUY, i=0))
    assert cap[FillEvent] == []
    assert sim.working_orders == 1

    publish_all(bus, bar(102.0, 1, open=101.0))
    (f,) = cap[FillEvent]
    assert f.timestamp == bar(0.0, 1).timestamp
    assert sim.working_orders == 0


def test_fills_at_next_open_with_adverse_slippage() -> None:
    bus, _, cap = _setup(slippage_bps=10, commission_per_share=0.0)
    publish_all(
        bus,
        approved(BUY, order_id="B"),
        approved(SELL, order_id="S"),
        bar(close=250.0, i=1, open=200.0, low=190.0, high=260.0),
    )
    by_id = {f.order_id: f for f in cap[FillEvent]}
    assert by_id["B"].fill_price == pytest.approx(200.0 * 1.001)
    assert by_id["S"].fill_price == pytest.approx(200.0 * 0.999)


def test_slippage_never_trades_outside_the_bar() -> None:
    bus, _, cap = _setup(slippage_bps=50, commission_per_share=0.0)
    publish_all(bus, approved(SELL), bar(close=105.0, i=1, open=100.0, low=100.0))
    assert cap[FillEvent][0].fill_price == 100.0


def test_zero_slippage_fills_exactly_at_open() -> None:
    bus, _, cap = _free()
    publish_all(bus, approved(BUY), bar(close=99.0, i=1, open=98.76))
    assert cap[FillEvent][0].fill_price == 98.76


def test_fill_mirrors_order() -> None:
    bus, _, cap = _setup()
    o = approved(SELL, 500, order_id="X42")
    publish_all(bus, o, bar(100.0, 1))
    f = cap[FillEvent][0]
    assert (f.order_id, f.direction, f.quantity, f.symbol) == ("X42", SELL, 500, "AAPL")


def test_commission_per_share() -> None:
    bus, _, cap = _setup(commission_per_share=0.005)
    publish_all(bus, approved(BUY, 300), bar(100.0, 1))
    assert cap[FillEvent][0].commission == pytest.approx(1.5)


def test_minimum_commission() -> None:
    bus, _, cap = _setup(commission_per_share=0.005, commission_min=1.0)
    publish_all(bus, approved(BUY, 10, order_id="small"), approved(BUY, 1000, order_id="big"),
                bar(100.0, 1))  # fmt: skip
    by_id = {f.order_id: f.commission for f in cap[FillEvent]}
    assert by_id == {"small": 1.0, "big": 5.0}


def test_bars_for_other_symbols_do_not_fill() -> None:
    bus, sim, cap = _setup()
    publish_all(bus, approved(BUY, symbol="AAPL"), bar(100.0, 1, symbol="MSFT"))
    assert cap[FillEvent] == []
    assert sim.working_orders == 1


def test_fill_ids_are_unique() -> None:
    bus, _, cap = _setup()
    publish_all(bus, *[approved(BUY, order_id=f"O{i}") for i in range(5)], bar(100.0, 1))
    ids = [f.fill_id for f in cap[FillEvent]]
    assert len(set(ids)) == 5


# --------------------------------------------------------------------------- limit orders


@pytest.mark.parametrize(
    ("direction", "limit", "bar_kwargs", "expected"),
    [
        (BUY, 99.0, {"open": 100.0, "low": 98.0, "high": 101.0}, 99.0),  # touched intrabar
        (BUY, 99.0, {"open": 97.0, "low": 96.0, "high": 101.0}, 97.0),  # gapped: better price
        (SELL, 101.0, {"open": 100.0, "low": 99.0, "high": 102.0}, 101.0),
        (SELL, 101.0, {"open": 103.0, "low": 99.0, "high": 104.0}, 103.0),
    ],
)
def test_limit_fill_prices(
    direction: Direction, limit: float, bar_kwargs: dict[str, float], expected: float
) -> None:
    bus, _, cap = _free()
    publish_all(bus, approved(direction, order_type=LIMIT, limit_price=limit),
                bar(100.0, 1, **bar_kwargs))  # fmt: skip
    assert cap[FillEvent][0].fill_price == expected


def test_limit_never_fills_worse_than_limit_even_with_slippage() -> None:
    bus, _, cap = _setup(slippage_bps=100, commission_per_share=0.0)
    publish_all(bus, approved(BUY, order_type=LIMIT, limit_price=100.0),
                bar(100.0, 1, open=99.9, low=99.0, high=101.0))  # fmt: skip
    assert cap[FillEvent][0].fill_price == 100.0


def test_untouched_day_limit_expires() -> None:
    bus, sim, cap = _free()
    publish_all(bus, approved(BUY, order_type=LIMIT, limit_price=90.0, tif=TimeInForce.DAY),
                bar(100.0, 1, low=95.0))  # fmt: skip
    assert cap[FillEvent] == []
    (c,) = cap[OrderCancelledEvent]
    assert (c.unfilled_quantity, sim.working_orders) == (100, 0)
    assert "expired" in c.reason


def test_untouched_gtc_limit_keeps_working() -> None:
    bus, sim, cap = _free()
    publish_all(
        bus,
        approved(BUY, order_type=LIMIT, limit_price=90.0, tif=TimeInForce.GTC),
        bar(100.0, 1, low=95.0),
        bar(100.0, 2, low=95.0),
    )
    assert sim.working_orders == 1
    publish_all(bus, bar(92.0, 3, open=93.0, low=89.0))
    assert cap[FillEvent][0].fill_price == 90.0


# --------------------------------------------------------------------------- stop orders


@pytest.mark.parametrize(
    ("direction", "stop", "bar_kwargs", "expected"),
    [
        (SELL, 95.0, {"open": 100.0, "low": 94.0, "high": 101.0}, 95.0),  # triggered intrabar
        (SELL, 95.0, {"open": 90.0, "low": 88.0, "high": 92.0}, 90.0),  # gap: fills at open
        (BUY, 105.0, {"open": 100.0, "low": 99.0, "high": 106.0}, 105.0),
        (BUY, 105.0, {"open": 108.0, "low": 107.0, "high": 110.0}, 108.0),
    ],
)
def test_stop_fill_prices(
    direction: Direction, stop: float, bar_kwargs: dict[str, float], expected: float
) -> None:
    bus, _, cap = _free()
    publish_all(bus, approved(direction, order_type=STOP, stop_price=stop),
                bar(100.0, 1, **bar_kwargs))  # fmt: skip
    assert cap[FillEvent][0].fill_price == expected


def test_untriggered_stop_keeps_working() -> None:
    bus, sim, cap = _free()
    publish_all(bus, approved(SELL, order_type=STOP, stop_price=90.0), bar(100.0, 1, low=95.0))
    assert cap[FillEvent] == []
    assert sim.working_orders == 1


def test_stop_is_assumed_to_trade_before_take_profit() -> None:
    """A bar that touches both protective levels takes the conservative (stop) exit."""
    bus, _, cap = _free()
    publish_all(
        bus,
        approved(BUY, 100, order_id="entry"),
        bar(100.0, 1),
        approved(SELL, 100, order_id="tp", order_type=LIMIT, limit_price=110.0, reduce_only=True),
        approved(SELL, 100, order_id="sl", order_type=STOP, stop_price=90.0, reduce_only=True),
        bar(100.0, 2, open=100.0, low=85.0, high=115.0),
    )
    assert [f.order_id for f in cap[FillEvent]] == ["entry", "sl"]
    (c,) = cap[OrderCancelledEvent]
    assert c.order_id == "tp"
    assert "reduce-only" in c.reason


# --------------------------------------------------------------------------- reduce-only


def test_reduce_only_is_capped_at_the_position() -> None:
    bus, _, cap = _free()
    publish_all(
        bus,
        approved(BUY, 60, order_id="entry"),
        bar(100.0, 1),
        approved(SELL, 100, order_id="exit", reduce_only=True),
        bar(100.0, 2),
    )
    exit_fill = cap[FillEvent][1]
    assert (exit_fill.order_id, exit_fill.quantity) == ("exit", 60)


def test_reduce_only_without_position_is_cancelled() -> None:
    bus, sim, cap = _free()
    publish_all(bus, approved(SELL, 100, reduce_only=True), bar(100.0, 1))
    assert cap[FillEvent] == []
    assert cap[OrderCancelledEvent][0].unfilled_quantity == 100
    assert sim.working_orders == 0


def test_untriggered_reduce_only_is_cancelled_once_flat() -> None:
    bus, sim, cap = _free()
    publish_all(
        bus,
        approved(BUY, 100, order_id="entry"),
        bar(100.0, 1),
        approved(SELL, 100, order_id="sl", order_type=STOP, stop_price=50.0, reduce_only=True),
        approved(SELL, 100, order_id="exit"),
        bar(100.0, 2),
    )
    assert [f.order_id for f in cap[FillEvent]] == ["entry", "exit"]
    assert [c.order_id for c in cap[OrderCancelledEvent]] == ["sl"]
    assert sim.working_orders == 0


# --------------------------------------------------------------------------- volume and cancels


def test_volume_cap_splits_a_large_order_across_bars() -> None:
    bus, sim, cap = _free(max_volume_pct=10.0)
    publish_all(bus, approved(BUY, 250), bar(100.0, 1, volume=1_000))
    assert [f.quantity for f in cap[FillEvent]] == [100]
    assert sim.working_orders == 1
    publish_all(bus, bar(100.0, 2, volume=1_000), bar(100.0, 3, volume=1_000))
    assert [f.quantity for f in cap[FillEvent]] == [100, 100, 50]
    assert sim.working_orders == 0


def test_volume_cap_is_shared_by_orders_in_the_same_bar() -> None:
    bus, _, cap = _free(max_volume_pct=5.0)
    publish_all(bus, approved(BUY, 40, order_id="a"), approved(BUY, 40, order_id="b"),
                bar(100.0, 1, volume=1_000))  # fmt: skip
    assert [(f.order_id, f.quantity) for f in cap[FillEvent]] == [("a", 40), ("b", 10)]


def test_volume_capped_day_order_cancels_the_rest() -> None:
    bus, _, cap = _free(max_volume_pct=10.0)
    publish_all(bus, approved(BUY, 250, order_type=LIMIT, limit_price=101.0, tif=TimeInForce.DAY),
                bar(100.0, 1, volume=1_000))  # fmt: skip
    assert cap[FillEvent][0].quantity == 100
    assert cap[OrderCancelledEvent][0].unfilled_quantity == 150


def test_cancel_request_removes_working_order() -> None:
    bus, sim, cap = _free()
    o = approved(BUY, order_id="O9")
    cancel = CancelOrderEvent(symbol="AAPL", timestamp=o.timestamp, order_id="O9", reason="test")
    publish_all(bus, o, cancel, bar(100.0, 1))
    assert cap[FillEvent] == []
    assert cap[OrderCancelledEvent][0].reason == "test"
    assert sim.working_orders == 0


def test_cancel_for_unknown_order_is_ignored() -> None:
    bus, _, cap = _free()
    publish_all(bus, CancelOrderEvent(symbol="AAPL", timestamp=bar(1.0).timestamp, order_id="?"))
    assert cap[OrderCancelledEvent] == []


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"slippage_bps": -1}, "non-negative"),
        ({"commission_per_share": -0.01}, "non-negative"),
        ({"commission_min": -1}, "non-negative"),
        ({"max_volume_pct": 0}, "max_volume_pct"),
        ({"max_volume_pct": 101}, "max_volume_pct"),
    ],
)
def test_invalid_parameters_raise(kwargs: dict[str, float], match: str) -> None:
    with pytest.raises(ValueError, match=match):
        ExecutionSimulator(**kwargs)


def test_unregistered_simulator_raises() -> None:
    sim = ExecutionSimulator()
    sim._on_approved(approved(BUY))
    with pytest.raises(RuntimeError, match="register"):
        sim._on_bar(bar(100.0, 1))
