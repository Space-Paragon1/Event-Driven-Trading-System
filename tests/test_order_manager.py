"""Tests for OrderManager target-position sizing."""

from __future__ import annotations

import pytest

from tests.factories import Capture, bar, fill, publish_all, signal
from trading.bus.event_bus import EventBus
from trading.events.types import Direction, OrderEvent, OrderType, RiskVetoEvent
from trading.order_manager.manager import OrderManager

BUY, SELL, HOLD = Direction.BUY, Direction.SELL, Direction.HOLD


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
