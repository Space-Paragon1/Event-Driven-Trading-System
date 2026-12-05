"""Tests for OrderManager target-position sizing."""

from __future__ import annotations

import pytest

from tests.factories import Capture, bar, fill, publish_all, signal, snapshot, ts
from trading.bus.event_bus import EventBus
from trading.events.types import (
    CARRIED,
    CancelOrderEvent,
    Direction,
    OrderCancelledEvent,
    OrderEvent,
    OrderType,
    RiskVetoEvent,
    TargetEvent,
)
from trading.order_manager.manager import OrderManager

BUY, SELL, HOLD, EXIT = Direction.BUY, Direction.SELL, Direction.HOLD, Direction.EXIT


def _setup(**kwargs: object) -> tuple[EventBus, Capture]:
    bus = EventBus()
    OrderManager(**kwargs).register(bus)  # type: ignore[arg-type]
    return bus, Capture(bus, OrderEvent)


def _orders(*events: object, **kwargs: object) -> list[OrderEvent]:
    bus, cap = _setup(**kwargs)
    publish_all(bus, *events)
    return cap[OrderEvent]


def test_buy_from_flat_orders_target_quantity() -> None:
    (o,) = _orders(signal(BUY), quantity=250)
    assert (o.direction, o.quantity, o.order_type) == (BUY, 250, OrderType.MARKET)


def test_hold_creates_no_order() -> None:
    assert _orders(signal(HOLD)) == []


def test_sell_from_flat_long_only_creates_no_order() -> None:
    assert _orders(signal(SELL)) == []


def test_sell_from_flat_with_shorting_opens_short() -> None:
    (o,) = _orders(signal(SELL), quantity=100, allow_short=True)
    assert (o.direction, o.quantity) == (SELL, 100)


def test_repeated_buys_do_not_stack_while_order_is_working() -> None:
    """Regression: fixed-size orders used to pile up exposure on every BUY signal."""
    orders = _orders(signal(BUY, 0), signal(BUY, 1), signal(BUY, 2))
    assert len(orders) == 1


def test_sell_after_fill_exits_long_position() -> None:
    orders = _orders(signal(BUY, 0), fill(BUY, 100, order_id="O000001"), signal(SELL, 1))
    assert [(o.direction, o.quantity) for o in orders] == [(BUY, 100), (SELL, 100)]


def test_reversal_with_shorting_orders_twice_the_size() -> None:
    orders = _orders(
        signal(BUY, 0), fill(BUY, 100, order_id="O000001"), signal(SELL, 1), allow_short=True
    )
    assert [(o.direction, o.quantity) for o in orders] == [(BUY, 100), (SELL, 200)]


def test_vetoed_order_is_dropped_from_projection() -> None:
    bus, cap = _setup()
    publish_all(bus, signal(BUY, 0))
    first = cap[OrderEvent][0]
    veto = RiskVetoEvent(
        symbol="AAPL", timestamp=first.timestamp, order_id=first.order_id, reason="test"
    )
    publish_all(bus, veto, signal(BUY, 1))
    assert len(cap[OrderEvent]) == 2


def test_reference_price_is_latest_close() -> None:
    (o,) = _orders(bar(101.0, 0), bar(105.5, 1), signal(BUY, 1))
    assert o.price == 105.5


def test_order_ids_are_unique_and_sequential() -> None:
    orders = _orders(
        signal(BUY, 0),
        fill(BUY, 100, order_id="O000001"),
        signal(SELL, 1),
        fill(SELL, 100, order_id="O000002"),
        signal(BUY, 2),
    )
    assert [o.order_id for o in orders] == ["O000001", "O000002", "O000003"]


def test_invalid_quantity_raises() -> None:
    with pytest.raises(ValueError, match="quantity"):
        OrderManager(quantity=0)


# --------------------------------------------------------------------------- sizing & order types


def test_exit_signal_flattens_long_and_short() -> None:
    from trading.events.types import Direction as D

    long_exit = _orders(signal(BUY, 0), fill(BUY, 100, order_id="O000001"), signal(D.EXIT, 1))
    assert [(o.direction, o.quantity) for o in long_exit][-1] == (SELL, 100)
    short_exit = _orders(signal(SELL, 0), fill(SELL, 100, order_id="O000001"), signal(D.EXIT, 1),
                         allow_short=True)  # fmt: skip
    assert [(o.direction, o.quantity) for o in short_exit][-1] == (BUY, 100)


def test_exit_when_flat_does_nothing() -> None:
    assert _orders(signal(Direction.EXIT)) == []


def test_percent_sizing_uses_latest_equity_and_close() -> None:
    from tests.factories import snapshot

    (o,) = _orders(bar(50.0), snapshot(200_000.0), signal(BUY), sizing="percent",
                   percent_equity=10.0)  # fmt: skip
    assert o.quantity == 400  # 10 % of $200k at $50


def test_percent_sizing_before_any_price_sends_nothing() -> None:
    assert _orders(signal(BUY), sizing="percent") == []


def test_atr_sizing_waits_for_warm_up_then_risks_a_fixed_fraction() -> None:
    warm = [bar(100.0, i, high=101.0, low=99.0) for i in range(3)]
    assert _orders(*warm[:2], signal(BUY, 1), sizing="atr", atr_period=3) == []
    (o,) = _orders(*warm, signal(BUY, 2), sizing="atr", atr_period=3, atr_multiple=2.0,
                   risk_pct=1.0, starting_equity=100_000.0)  # fmt: skip
    assert o.quantity == 250  # $1,000 risk / (2 x ATR 2.0)


def test_limit_entries_and_market_exits() -> None:
    from trading.events.types import TimeInForce

    orders = _orders(
        bar(100.0, 0),
        signal(BUY, 0),
        fill(BUY, 100, order_id="O000001"),
        signal(SELL, 1),
        order_type=OrderType.LIMIT,
        limit_offset_bps=50.0,
        time_in_force=TimeInForce.GTC,
    )
    entry, exit_ = orders
    assert (entry.order_type, entry.limit_price, entry.time_in_force) == (
        OrderType.LIMIT, 99.5, TimeInForce.GTC,
    )  # fmt: skip
    assert exit_.order_type is OrderType.MARKET


def test_opposite_signal_cancels_and_replaces_working_order() -> None:
    from trading.events.types import CancelOrderEvent

    bus, cap = _setup(allow_short=True)
    cancels = Capture(bus, CancelOrderEvent)
    publish_all(bus, signal(BUY, 0), signal(SELL, 1))
    assert [(o.direction, o.quantity) for o in cap[OrderEvent]] == [(BUY, 100), (SELL, 100)]
    assert [c.order_id for c in cancels[CancelOrderEvent]] == ["O000001"]


def test_expired_order_is_dropped_from_projection() -> None:
    from trading.events.types import OrderCancelledEvent

    bus, cap = _setup()
    publish_all(bus, signal(BUY, 0))
    first = cap[OrderEvent][0]
    gone = OrderCancelledEvent(
        symbol="AAPL",
        timestamp=first.timestamp,
        order_id=first.order_id,
        unfilled_quantity=100,
        reason="expired",
    )
    publish_all(bus, gone, signal(BUY, 1))
    assert len(cap[OrderEvent]) == 2


def test_partial_fill_keeps_the_rest_working() -> None:
    orders = _orders(signal(BUY, 0), fill(BUY, 40, order_id="O000001"), signal(BUY, 1))
    assert len(orders) == 1  # 40 filled + 60 working == target


# --------------------------------------------------------------------------- late fills
#
# A broker can fill part of an order after the manager cancelled it. These
# tests script that sequence: O000001 buys, a new signal replaces it with
# O000002, and O000001 fills again before its cancel takes effect.


def _gone(order_id: str, unfilled: int) -> OrderCancelledEvent:
    return OrderCancelledEvent(
        symbol="AAPL",
        timestamp=ts(2),
        order_id=order_id,
        unfilled_quantity=unfilled,
        reason="canceled by broker",
    )


def _replaced_with_late_fill(bus: EventBus, cap: Capture) -> None:
    """Target +100 replaced by target 0 after 30 shares, then 20 late shares: position 50."""
    publish_all(bus, signal(BUY, 0), fill(BUY, 30, order_id="O000001"), signal(EXIT, 1))
    assert [(o.direction, o.quantity) for o in cap[OrderEvent]] == [(BUY, 100), (SELL, 30)]
    publish_all(bus, fill(BUY, 20, order_id="O000001", i=1), _gone("O000001", 50))


def test_late_fills_on_a_replaced_order_are_ordered_back_to_the_target() -> None:
    bus, cap = _setup()
    _replaced_with_late_fill(bus, cap)
    assert len(cap[OrderEvent]) == 2  # O000002 is still working: wait for it
    publish_all(bus, fill(SELL, 30, order_id="O000002", i=2))
    correction = cap[OrderEvent][-1]
    assert (correction.order_id, correction.direction, correction.quantity) == (
        "O000003",
        SELL,
        20,
    )


def test_correction_waits_until_the_replacement_is_finished() -> None:
    bus, cap = _setup()
    _replaced_with_late_fill(bus, cap)
    publish_all(bus, fill(SELL, 10, order_id="O000002", i=2))  # partly filled: still working
    assert len(cap[OrderEvent]) == 2
    publish_all(bus, _gone("O000002", 20))  # the rest was cancelled: position 40
    assert [(o.direction, o.quantity) for o in cap[OrderEvent]][-1] == (SELL, 40)


def test_a_replaced_order_that_fills_completely_late_is_corrected() -> None:
    bus, cap = _setup()
    publish_all(bus, signal(BUY, 0), fill(BUY, 30, order_id="O000001"), signal(EXIT, 1))
    publish_all(bus, fill(BUY, 70, order_id="O000001", i=1))  # all of it: no cancel event
    publish_all(bus, fill(SELL, 30, order_id="O000002", i=2))
    assert [(o.direction, o.quantity) for o in cap[OrderEvent]][-1] == (SELL, 70)
    publish_all(bus, fill(SELL, 70, order_id="O000003", i=2))
    assert len(cap[OrderEvent]) == 3


def test_a_signal_back_to_the_filled_position_only_cancels() -> None:
    bus, cap = _setup(allow_short=True)
    cancels = Capture(bus, CancelOrderEvent)
    publish_all(bus, signal(BUY, 0), fill(BUY, 100, order_id="O000001"), signal(SELL, 1))
    publish_all(bus, signal(BUY, 2))  # back to +100, which is already filled
    assert len(cap[OrderEvent]) == 2
    assert [c.order_id for c in cancels[CancelOrderEvent]] == ["O000002"]


def test_a_vetoed_correction_is_not_retried() -> None:
    bus, cap = _setup()
    _replaced_with_late_fill(bus, cap)
    publish_all(bus, fill(SELL, 30, order_id="O000002", i=2))
    veto = RiskVetoEvent(symbol="AAPL", timestamp=ts(2), order_id="O000003", reason="limit")
    publish_all(bus, veto)
    assert len(cap[OrderEvent]) == 3


def test_late_fills_that_land_on_the_target_need_no_correction() -> None:
    """Late fills in the replacement's direction shrink it (broker execution) and land on target."""
    bus, cap = _setup(sizing="percent", percent_equity=10.0)
    publish_all(bus, bar(100.0), signal(BUY, 0), fill(BUY, 30, order_id="O000001"))
    publish_all(bus, snapshot(200_000.0, 1, position=30), signal(BUY, 1))  # target 100 -> 200
    assert [(o.direction, o.quantity) for o in cap[OrderEvent]] == [(BUY, 100), (BUY, 170)]
    publish_all(bus, fill(BUY, 20, order_id="O000001", i=1), _gone("O000001", 50))
    publish_all(bus, fill(BUY, 150, order_id="O000002", i=2), _gone("O000002", 20))
    assert len(cap[OrderEvent]) == 2  # 30 + 20 + 150 == 200


def test_a_protective_exit_ends_the_target() -> None:
    """After a stop-out, late fills are not "corrected" back into the position."""
    bus, cap = _setup(allow_short=True)
    publish_all(bus, signal(BUY, 0), fill(BUY, 30, order_id="O000001"), signal(SELL, 1))
    assert [(o.direction, o.quantity) for o in cap[OrderEvent]][-1] == (SELL, 130)
    publish_all(bus, fill(BUY, 20, order_id="O000001", i=1))  # late: position 50
    publish_all(bus, fill(SELL, 50, order_id="X000001", i=1))  # protective stop: flat
    publish_all(bus, _gone("O000001", 50), fill(SELL, 130, order_id="O000002", i=2))
    assert len(cap[OrderEvent]) == 2  # position -130, target -100: but the stop ended it


def test_target_changes_are_published() -> None:
    bus, _ = _setup()
    cap = Capture(bus, TargetEvent)
    publish_all(bus, signal(BUY, 0), signal(BUY, 1), fill(BUY, 100, order_id="O000001"))
    publish_all(bus, fill(SELL, 100, order_id="X000001", i=2))  # a stop-out ends it
    publish_all(bus, fill(BUY, 5, order_id="X000002", i=3))  # nothing left to end
    assert [(e.target, e.timestamp) for e in cap[TargetEvent]] == [(100, ts(0)), (None, ts(2))]


def test_resume_restores_targets_and_orders_only_the_shortfall() -> None:
    bus = EventBus()
    om = OrderManager()
    om.register(bus)
    cap = Capture(bus, OrderEvent, TargetEvent)
    carried = [fill(BUY, 60, order_id=CARRIED), fill(BUY, 100, order_id=CARRIED, symbol="MSFT")]
    publish_all(bus, *carried)
    om.resume({"MSFT": 100, "AAPL": 100}, ts(1))
    bus.run()
    assert [(o.symbol, o.direction, o.quantity) for o in cap[OrderEvent]] == [("AAPL", BUY, 40)]
    assert [(e.symbol, e.target) for e in cap[TargetEvent]] == [("AAPL", 100), ("MSFT", 100)]
    publish_all(bus, signal(BUY, 2, symbol="MSFT"))  # the same target again: nothing new
    assert len(cap[TargetEvent]) == 2


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"sizing": "kelly"}, "sizing"),
        ({"order_type": OrderType.STOP}, "order_type"),
        ({"limit_offset_bps": -1.0}, "limit_offset_bps"),
    ],
)
def test_invalid_options_raise(kwargs: dict[str, object], match: str) -> None:
    with pytest.raises(ValueError, match=match):
        OrderManager(**kwargs)  # type: ignore[arg-type]


def test_signal_before_register_raises() -> None:
    with pytest.raises(RuntimeError, match="register"):
        OrderManager()._on_signal(signal(BUY))
