"""Tests for BrokerExecution: approved orders in, broker updates out as events."""

from __future__ import annotations

import dataclasses
from dataclasses import fields
from datetime import UTC, datetime, timedelta

import pytest

from tests.factories import Capture, approved, bar, end_of_bar
from tests.fake_broker import NOW, FakeBroker, FakeClock
from trading.backtest.engine import build_components, build_market_state
from trading.bus.event_bus import EventBus
from trading.config import BacktestConfig
from trading.errors import BrokerError
from trading.events.types import (
    CARRIED,
    ApprovedOrderEvent,
    CancelOrderEvent,
    Direction,
    FillEvent,
    MarketDataEvent,
    OrderCancelledEvent,
    OrderEvent,
    OrderType,
    RiskVetoEvent,
    TimeInForce,
)
from trading.live.execution import BrokerExecution
from trading.metrics.calculator import PerformanceMetrics
from trading.signal.base import Signal, Strategy

BUY, SELL = Direction.BUY, Direction.SELL
LIMIT, STOP = OrderType.LIMIT, OrderType.STOP


def _setup(
    broker: FakeBroker | None = None,
) -> tuple[EventBus, FakeBroker, BrokerExecution, Capture]:
    broker = broker or FakeBroker()
    bus = EventBus()
    execution = BrokerExecution(broker, prefix="s1", clock=lambda: NOW)
    execution.register(bus)
    return bus, broker, execution, Capture(bus, FillEvent, OrderCancelledEvent)


def _send(bus: EventBus, *orders: ApprovedOrderEvent) -> None:
    """Publish each order the way the pipeline does: the request, then its approval."""
    for o in orders:
        bus.publish(OrderEvent(**{f.name: getattr(o, f.name) for f in fields(OrderEvent)}))
        bus.publish(o)
    bus.run()


def _poll(bus: EventBus, execution: BrokerExecution) -> None:
    execution.poll()
    bus.run()


def _cancel(bus: EventBus, order_id: str, reason: str = "replaced by a new signal") -> None:
    bus.publish(CancelOrderEvent(symbol="AAPL", timestamp=NOW, order_id=order_id, reason=reason))
    bus.run()


def _long(bus: EventBus, broker: FakeBroker, execution: BrokerExecution, qty: int = 100) -> None:
    """Open a long position of *qty* through the broker."""
    _send(bus, approved(BUY, qty, order_id="ENTRY"))
    broker.set(f"b{len(broker.submitted)}", status="filled", filled=qty, avg=100.0)
    _poll(bus, execution)
    assert execution.position("AAPL") == qty


# --------------------------------------------------------------------------- submission


def test_market_order_is_sent_with_a_session_scoped_client_id() -> None:
    bus, broker, execution, cap = _setup()
    _send(bus, approved(BUY, 100, order_id="O1"))
    assert broker.submitted == [
        {
            "symbol": "AAPL",
            "side": "buy",
            "quantity": 100,
            "order_type": "market",
            "time_in_force": "gtc",
            "client_order_id": "s1-O1",
            "limit_price": None,
            "stop_price": None,
        }
    ]
    assert execution.working_orders == 1
    assert cap[FillEvent] == []


def test_limit_order_keeps_its_price_and_time_in_force() -> None:
    bus, broker, _, _ = _setup()
    _send(bus, approved(SELL, 50, order_type=LIMIT, limit_price=101.5, tif=TimeInForce.DAY))
    (sent,) = broker.submitted
    assert (sent["side"], sent["order_type"], sent["time_in_force"]) == ("sell", "limit", "day")
    assert sent["limit_price"] == 101.5


def test_broker_rejection_cancels_the_order() -> None:
    bus, broker, execution, cap = _setup()
    broker.reject_next = BrokerError("POST /v2/orders: HTTP 403: insufficient buying power", 403)
    _send(bus, approved(BUY, 100))
    (cancelled,) = cap[OrderCancelledEvent]
    assert cancelled.unfilled_quantity == 100
    assert cancelled.reason.startswith("rejected by broker")
    assert execution.working_orders == 0


def test_register_is_required() -> None:
    broker = FakeBroker()
    broker.reject_next = BrokerError("rejected", 403)
    execution = BrokerExecution(broker, prefix="s1")
    with pytest.raises(RuntimeError, match="register"):
        execution._on_approved(approved(BUY, 100))


# --------------------------------------------------------------------------- fills


def test_cumulative_broker_fills_become_individual_fill_events() -> None:
    bus, broker, execution, cap = _setup()
    _send(bus, approved(BUY, 100))
    broker.set("b1", status="partially_filled", filled=40, avg=100.0, at=NOW)
    _poll(bus, execution)
    later = NOW + timedelta(minutes=1)
    broker.set("b1", status="filled", filled=100, avg=100.6, at=later)
    _poll(bus, execution)

    first, second = cap[FillEvent]
    assert (first.fill_id, first.quantity, first.fill_price) == ("B000001", 40, 100.0)
    # 100 @ 100.6 in total, of which 40 @ 100.0 were already reported: 60 @ 101.0.
    assert (second.fill_id, second.quantity) == ("B000002", 60)
    assert second.fill_price == pytest.approx(101.0)
    assert second.timestamp == later
    assert second.commission == 0.0
    assert execution.position("AAPL") == 100
    assert execution.working_orders == 0
    assert cap[OrderCancelledEvent] == []


def test_fill_quantity_without_a_price_waits_for_the_price() -> None:
    bus, broker, execution, cap = _setup()
    _send(bus, approved(BUY, 100))
    broker.set("b1", status="partially_filled", filled=40)
    _poll(bus, execution)
    assert cap[FillEvent] == []
    broker.set("b1", avg=99.0)
    _poll(bus, execution)
    assert [f.quantity for f in cap[FillEvent]] == [40]


def test_fill_without_a_broker_timestamp_uses_the_clock() -> None:
    bus, broker, execution, cap = _setup()
    _send(bus, approved(BUY, 10))
    filled = broker.set("b1", status="filled", filled=10, avg=50.0)
    broker.orders["b1"] = dataclasses.replace(filled, filled_at=None)
    _poll(bus, execution)
    assert cap[FillEvent][0].timestamp == NOW


@pytest.mark.parametrize("status", ["expired", "rejected", "canceled"])
def test_terminal_broker_status_without_fills_is_reported(status: str) -> None:
    bus, broker, execution, cap = _setup()
    _send(bus, approved(BUY, 100))
    broker.set("b1", status=status)
    _poll(bus, execution)
    (cancelled,) = cap[OrderCancelledEvent]
    assert cancelled.reason == f"{status} by broker"
    assert cancelled.unfilled_quantity == 100
    assert execution.working_orders == 0


def test_status_errors_are_logged_and_retried(caplog: pytest.LogCaptureFixture) -> None:
    bus, broker, execution, cap = _setup()
    _send(bus, approved(BUY, 100))
    broker.fail_get = BrokerError("GET /v2/orders/b1: timed out")
    _poll(bus, execution)
    assert "status of O1 unavailable" in caplog.text
    broker.fail_get = None
    broker.set("b1", status="filled", filled=100, avg=100.0)
    _poll(bus, execution)
    assert len(cap[FillEvent]) == 1


# --------------------------------------------------------------------------- one order per symbol


def test_only_one_order_per_symbol_is_in_flight() -> None:
    bus, broker, _, _ = _setup()
    _send(
        bus,
        approved(BUY, 100, order_id="O1"),
        approved(BUY, 50, order_id="O2"),
        approved(BUY, 10, order_id="O3", symbol="MSFT"),
    )
    assert [s["client_order_id"] for s in broker.submitted] == ["s1-O1", "s1-O3"]


def test_waiting_order_is_resized_for_fills_that_arrived_meanwhile() -> None:
    # Target 100 is replaced by target 60 (sized against 0 filled), but 40 of
    # the first order fill before its cancel lands: only 20 more are needed.
    bus, broker, execution, cap = _setup()
    broker.cancel_status = "pending_cancel"
    _send(bus, approved(BUY, 100, order_id="O1"))
    _cancel(bus, "O1")
    _send(bus, approved(BUY, 60, order_id="O2"))
    assert len(broker.submitted) == 1  # O2 waits for O1

    broker.set("b1", status="canceled", filled=40, avg=100.0)
    _poll(bus, execution)
    assert broker.submitted[1]["quantity"] == 20
    first = cap[OrderCancelledEvent][0]
    assert (first.order_id, first.unfilled_quantity, first.reason) == (
        "O1", 60, "replaced by a new signal",
    )  # fmt: skip

    broker.set("b2", status="filled", filled=20, avg=101.0)
    _poll(bus, execution)
    assert execution.position("AAPL") == 60
    second = cap[OrderCancelledEvent][1]
    assert (second.order_id, second.unfilled_quantity) == ("O2", 40)
    assert second.reason.startswith("reduced")


def test_waiting_order_whose_target_was_reached_is_cancelled() -> None:
    bus, broker, execution, cap = _setup()
    broker.cancel_status = "pending_cancel"
    _send(bus, approved(BUY, 100, order_id="O1"))
    _cancel(bus, "O1")
    _send(bus, approved(BUY, 40, order_id="O2"))
    broker.set("b1", status="canceled", filled=40, avg=100.0)
    _poll(bus, execution)
    assert len(broker.submitted) == 1
    reasons = {e.order_id: e.reason for e in cap[OrderCancelledEvent]}
    assert reasons["O2"] == "position already reached the order's target"


def test_resized_order_never_exceeds_the_approved_quantity() -> None:
    # Risk approved SELL 100. Even though the late fill moved the position the
    # other way, the order is not enlarged past what risk approved.
    bus, broker, execution, _ = _setup()
    broker.cancel_status = "pending_cancel"
    _send(bus, approved(BUY, 100, order_id="O1"))
    _cancel(bus, "O1")
    _send(bus, approved(SELL, 100, order_id="O2"))
    broker.set("b1", status="canceled", filled=40, avg=100.0)
    _poll(bus, execution)
    assert broker.submitted[1]["quantity"] == 100


def test_waiting_orders_keep_flowing_when_one_fills_on_submission() -> None:
    # O2 and O3 wait behind O1. Once O1 fills, O2 is sent and fills at once;
    # O3 must go out in the same poll instead of waiting for the next one.
    bus, broker, execution, _ = _setup()
    _send(
        bus,
        approved(BUY, 100, order_id="O1"),
        approved(SELL, 100, order_id="O2"),
        approved(BUY, 100, order_id="O3"),
    )
    assert len(broker.submitted) == 1
    broker.fill_on_submit = 100.0
    broker.set("b1", status="filled", filled=100, avg=100.0)
    _poll(bus, execution)
    assert [s["client_order_id"] for s in broker.submitted] == ["s1-O1", "s1-O2", "s1-O3"]
    assert execution.position("AAPL") == 100
    assert execution.working_orders == 0


# --------------------------------------------------------------------------- cancellation


def test_cancelling_a_waiting_order_needs_no_broker_call() -> None:
    bus, broker, execution, cap = _setup()
    _send(bus, approved(BUY, 100, order_id="O1"), approved(BUY, 50, order_id="O2"))
    _cancel(bus, "O2", reason="")
    assert broker.cancelled == []
    (cancelled,) = cap[OrderCancelledEvent]
    assert (cancelled.order_id, cancelled.reason) == ("O2", "cancelled on request")
    assert execution.working_orders == 1


def test_cancel_for_an_unknown_order_is_ignored() -> None:
    bus, broker, _, cap = _setup()
    _cancel(bus, "NOPE")
    assert broker.cancelled == []
    assert cap[OrderCancelledEvent] == []


def test_cancel_is_sent_once_while_the_broker_works_on_it() -> None:
    bus, broker, execution, cap = _setup()
    broker.cancel_status = "pending_cancel"
    _send(bus, approved(BUY, 100))
    _cancel(bus, "O1")
    _cancel(bus, "O1")
    _poll(bus, execution)
    assert broker.cancelled == ["b1"]
    assert cap[OrderCancelledEvent] == []
    broker.set("b1", status="canceled")
    _poll(bus, execution)
    assert cap[OrderCancelledEvent][0].reason == "replaced by a new signal"


def test_failed_cancel_is_retried_on_the_next_poll(caplog: pytest.LogCaptureFixture) -> None:
    bus, broker, execution, cap = _setup()
    _send(bus, approved(BUY, 100))
    broker.fail_cancel = BrokerError("DELETE /v2/orders/b1: connection reset")
    _cancel(bus, "O1")
    assert "retrying on the next poll" in caplog.text
    assert broker.cancelled == []

    broker.fail_cancel = None
    _poll(bus, execution)
    assert broker.cancelled == ["b1"]
    assert [e.order_id for e in cap[OrderCancelledEvent]] == ["O1"]
    assert execution.working_orders == 0


def test_cancel_all_cancels_broker_orders_and_drops_local_ones() -> None:
    bus, broker, execution, cap = _setup()
    _send(
        bus,
        approved(BUY, 100, order_id="O1"),
        approved(SELL, 100, order_id="X1", order_type=STOP, stop_price=90.0, reduce_only=True),
    )
    execution.cancel_all("trader stopped")
    bus.run()
    assert broker.cancelled == ["b1"]
    assert {e.order_id: e.reason for e in cap[OrderCancelledEvent]} == {
        "O1": "trader stopped",
        "X1": "trader stopped",
    }
    assert execution.working_orders == 0


def test_vetoed_order_is_forgotten() -> None:
    bus, _, execution, _ = _setup()
    o = approved(BUY, 100)
    bus.publish(OrderEvent(**{f.name: getattr(o, f.name) for f in fields(OrderEvent)}))
    bus.publish(RiskVetoEvent(symbol="AAPL", timestamp=NOW, order_id="O1", reason="limit"))
    bus.run()
    assert execution._bases == {}


# --------------------------------------------------------------------------- daily order limit


def _limited(
    limit: int, *, sent_today: int = 0, clock: FakeClock | None = None
) -> tuple[EventBus, FakeBroker, BrokerExecution, Capture]:
    broker = FakeBroker()
    bus = EventBus()
    execution = BrokerExecution(
        broker,
        prefix="s1",
        clock=clock or (lambda: NOW),
        max_orders_per_day=limit,
        sent_today=sent_today,
    )
    execution.register(bus)
    return bus, broker, execution, Capture(bus, FillEvent, OrderCancelledEvent)


def test_entries_beyond_the_daily_limit_are_cancelled_instead_of_sent() -> None:
    bus, broker, execution, cap = _limited(3, sent_today=1)
    _long(bus, broker, execution)  # the second order today
    _send(bus, _stop())
    execution.sync()  # the third: exits always go out
    assert execution.limit_reached is None
    _send(bus, approved(BUY, 10, order_id="MORE"))
    assert len(broker.submitted) == 2
    (cancelled,) = cap[OrderCancelledEvent]
    assert cancelled.order_id == "MORE"
    assert cancelled.reason == "daily order limit reached: 3 orders sent today"
    assert execution.limit_reached == cancelled.reason
    assert execution.sent_today == 3


def test_protective_exits_go_out_beyond_the_daily_limit() -> None:
    bus, broker, execution, _ = _limited(1)
    _long(bus, broker, execution)
    _send(bus, _stop())
    execution.sync()
    assert execution.resting_orders() == ["X1"]
    assert (execution.sent_today, execution.limit_reached) == (2, None)


def test_a_crossed_exit_exits_at_market_beyond_the_daily_limit() -> None:
    bus, broker, execution, _ = _limited(1)
    _long(bus, broker, execution)
    _send(bus, _stop())
    bus.publish(bar(94.0, 1, open=97.0, low=93.0))  # through the stop before it rests
    bus.run()
    assert [(o["side"], o["order_type"]) for o in broker.submitted] == [
        ("buy", "market"),
        ("sell", "market"),
    ]
    assert execution.limit_reached is None


def test_the_daily_order_count_starts_again_each_trading_day() -> None:
    clock = FakeClock(datetime(2024, 1, 2, 20, tzinfo=UTC))  # 15:00 in New York
    bus, broker, execution, _ = _limited(1, sent_today=1, clock=clock)
    clock.sleep(4 * 3600.0)  # 19:00: the same day
    assert execution.sent_today == 1
    clock.sleep(5 * 3600.0)  # midnight in New York
    assert execution.sent_today == 0
    _send(bus, approved(BUY, 10))
    assert (len(broker.submitted), execution.sent_today) == (1, 1)


# --------------------------------------------------------------------------- protective exits


def _stop(qty: int = 100, stop: float = 95.0, order_id: str = "X1") -> ApprovedOrderEvent:
    return approved(
        SELL, qty, order_id=order_id, order_type=STOP, stop_price=stop, reduce_only=True
    )


def test_protective_stop_is_watched_locally_and_exits_at_market() -> None:
    bus, broker, execution, _ = _setup()
    _long(bus, broker, execution)
    _send(bus, _stop())
    assert len(broker.submitted) == 1  # the stop is not sent to the broker

    bus.publish(bar(99.0, 1, low=96.0))
    bus.run()
    assert len(broker.submitted) == 1

    bus.publish(bar(94.0, 2, open=97.0, low=93.0))
    bus.run()
    exit_order = broker.submitted[-1]
    assert (exit_order["side"], exit_order["quantity"], exit_order["order_type"]) == (
        "sell", 100, "market",
    )  # fmt: skip
    assert exit_order["client_order_id"] == "s1-X1"
    assert (exit_order["limit_price"], exit_order["stop_price"]) == (None, None)


def test_protective_exit_is_capped_at_the_position_left() -> None:
    bus, broker, execution, cap = _setup()
    _long(bus, broker, execution, qty=60)
    _send(bus, _stop(qty=100))
    bus.publish(bar(90.0, 1, low=89.0))
    bus.run()
    assert broker.submitted[-1]["quantity"] == 60
    broker.set("b2", status="filled", filled=60, avg=94.0)
    _poll(bus, execution)
    assert execution.position("AAPL") == 0
    (cancelled,) = cap[OrderCancelledEvent]
    assert (cancelled.order_id, cancelled.unfilled_quantity) == ("X1", 40)


def test_protective_exit_without_a_position_is_cancelled() -> None:
    bus, broker, _, cap = _setup()
    _send(bus, _stop())
    bus.publish(bar(90.0, 1, low=89.0))
    bus.run()
    assert broker.submitted == []
    (cancelled,) = cap[OrderCancelledEvent]
    assert cancelled.reason == "reduce-only: no position left to reduce"


def test_protective_exit_cancels_a_working_entry_order_first() -> None:
    bus, broker, execution, cap = _setup()
    _long(bus, broker, execution)
    _send(bus, approved(BUY, 50, order_id="ADD"), _stop())
    assert broker.submitted[-1]["client_order_id"] == "s1-ADD"

    bus.publish(bar(90.0, 1, low=89.0))
    bus.run()
    assert broker.cancelled == ["b2"]
    assert broker.submitted[-1]["client_order_id"] == "s1-X1"
    assert broker.submitted[-1]["quantity"] == 100
    reasons = {e.order_id: e.reason for e in cap[OrderCancelledEvent]}
    assert reasons["ADD"] == "cancelled to make way for a protective exit"


# --------------------------------------------------------------------------- resting exits


def _take_profit(qty: int = 100, limit: float = 110.0, order_id: str = "X2") -> ApprovedOrderEvent:
    return approved(
        SELL, qty, order_id=order_id, order_type=LIMIT, limit_price=limit, reduce_only=True
    )


def _protected(
    qty: int = 100,
) -> tuple[EventBus, FakeBroker, BrokerExecution, Capture]:
    """Long *qty* with a stop-loss and take-profit resting at the broker as one OCO order."""
    bus, broker, execution, cap = _setup()
    _long(bus, broker, execution, qty)
    _send(bus, _stop(), _take_profit())
    execution.sync()
    bus.run()
    return bus, broker, execution, cap


def test_stop_and_take_profit_rest_as_one_oco_order() -> None:
    _, broker, execution, _ = _protected()
    oco = broker.submitted[-1]
    assert (oco["order_type"], oco["side"], oco["quantity"]) == ("oco", "sell", 100)
    assert (oco["limit_price"], oco["stop_price"], oco["time_in_force"]) == (110.0, 95.0, "gtc")
    assert oco["client_order_id"] == "s1-X2"
    assert execution.resting_orders("AAPL") == ["X1", "X2"]
    assert broker.open_in("AAPL") == ["b2", "b2-sl"]


def test_a_single_protective_order_rests_as_a_plain_order() -> None:
    bus, broker, execution, _ = _setup()
    _long(bus, broker, execution, 60)
    _send(bus, _stop(qty=100))
    execution.sync()
    rest = broker.submitted[-1]
    assert (rest["order_type"], rest["quantity"], rest["stop_price"]) == ("stop", 60, 95.0)
    assert rest["time_in_force"] == "gtc"
    assert execution.resting_orders() == ["X1"]


def test_resting_exits_are_not_watched_locally() -> None:
    bus, broker, _, _ = _protected()
    bus.publish(bar(90.0, 1, low=89.0))  # through the stop: the broker handles it
    bus.run()
    assert len(broker.submitted) == 2


def test_a_filled_leg_is_reported_and_the_other_cancelled() -> None:
    bus, broker, execution, cap = _protected()
    broker.set("b2-sl", status="filled", filled=100, avg=94.9)
    _poll(bus, execution)
    (stop_fill,) = [f for f in cap[FillEvent] if f.order_id == "X1"]
    assert (stop_fill.direction, stop_fill.quantity, stop_fill.fill_price) == (SELL, 100, 94.9)
    assert [(e.order_id, e.reason) for e in cap[OrderCancelledEvent]] == [
        ("X2", "canceled by broker")
    ]
    assert execution.position("AAPL") == 0
    assert execution.working_orders == 0


def test_a_new_order_takes_resting_exits_off_the_broker_first() -> None:
    bus, broker, execution, cap = _protected()
    _send(bus, approved(SELL, 40, order_id="TRIM"))
    assert sorted(broker.cancelled) == ["b2", "b2-sl"]
    assert broker.submitted[-1]["client_order_id"] == "s1-TRIM"
    assert execution.resting_orders() == []
    assert cap[OrderCancelledEvent] == []  # still protective, now watched here

    execution.sync()  # nothing rests while TRIM is working
    assert len(broker.submitted) == 3
    broker.set("b3", status="filled", filled=40, avg=101.0)
    _poll(bus, execution)
    execution.sync()
    oco = broker.submitted[-1]
    assert (oco["order_type"], oco["quantity"]) == ("oco", 60)  # capped at the position left


def test_exits_are_watched_locally_while_another_order_works() -> None:
    bus, broker, _, _ = _protected()
    _send(bus, approved(BUY, 50, order_id="ADD", order_type=LIMIT, limit_price=99.0))
    bus.publish(bar(90.0, 1, low=89.0))  # the stop is crossed while ADD works
    bus.run()
    assert broker.cancelled[-1] == "b3"  # ADD makes way for the exit
    exit_order = broker.submitted[-1]
    assert (exit_order["client_order_id"], exit_order["order_type"]) == ("s1-X1", "market")


def test_cancelling_a_resting_exit_waits_for_the_broker() -> None:
    bus, broker, execution, cap = _protected()
    broker.cancel_status = "pending_cancel"
    for order_id in ("X1", "X2"):
        bus.publish(
            CancelOrderEvent(
                symbol="AAPL", timestamp=NOW, order_id=order_id, reason="position changed"
            )
        )
    bus.run()
    assert cap[OrderCancelledEvent] == []
    broker.set("b2", status="canceled")
    broker.set("b2-sl", status="canceled")
    _poll(bus, execution)
    assert {(e.order_id, e.reason) for e in cap[OrderCancelledEvent]} == {
        ("X1", "position changed"),
        ("X2", "position changed"),
    }


def test_a_cancel_during_an_unrest_finishes_the_order() -> None:
    bus, broker, execution, cap = _protected()
    broker.cancel_status = "pending_cancel"
    _send(bus, approved(SELL, 40, order_id="TRIM"))  # takes the exits off the broker
    _cancel(bus, "X1", reason="position changed")
    _cancel(bus, "X2", reason="position changed")
    broker.set("b2", status="canceled")
    broker.set("b2-sl", status="canceled")
    _poll(bus, execution)
    assert {e.order_id for e in cap[OrderCancelledEvent]} == {"X1", "X2"}
    assert broker.submitted[-1]["client_order_id"] == "s1-TRIM"


def test_exits_the_broker_refuses_are_watched_locally() -> None:
    bus, broker, execution, _ = _setup()
    _long(bus, broker, execution)
    _send(bus, _stop())
    broker.reject_next = BrokerError("stop price must be below the market", 422)
    execution.sync()
    execution.sync()  # not retried
    assert len(broker.submitted) == 1
    bus.publish(bar(90.0, 1, low=89.0))
    bus.run()
    assert broker.submitted[-1]["order_type"] == "market"


@pytest.mark.parametrize(("status", "retried"), [("expired", True), ("rejected", False)])
def test_a_resting_exit_the_broker_drops_returns_here(status: str, retried: bool) -> None:
    bus, broker, execution, cap = _protected()
    broker.set("b2", status=status)
    broker.set("b2-sl", status=status)
    _poll(bus, execution)
    assert cap[OrderCancelledEvent] == []
    assert execution.resting_orders() == []
    execution.sync()
    assert (broker.submitted[-1]["order_type"] == "oco" and len(broker.submitted) == 3) is retried


def test_resting_exit_without_a_position_is_cancelled() -> None:
    bus, broker, execution, cap = _setup()
    _send(bus, _stop())
    execution.sync()
    bus.run()
    assert broker.submitted == []
    assert cap[OrderCancelledEvent][0].reason == "reduce-only: no position left to reduce"


def test_shutdown_leaves_exits_resting_and_cancels_the_rest(
    caplog: pytest.LogCaptureFixture,
) -> None:
    bus, broker, execution, cap = _setup()
    _long(bus, broker, execution)
    _send(bus, _stop(), _take_profit())  # not rested yet
    _send(bus, approved(BUY, 50, order_id="MSFT-1", symbol="MSFT"))
    with caplog.at_level("INFO", logger="trading.live.execution"):
        execution.shutdown("trader stopped")
    bus.run()
    assert [e.order_id for e in cap[OrderCancelledEvent]] == ["MSFT-1"]
    assert execution.resting_orders() == ["X1", "X2"]
    assert broker.open_in("AAPL") == ["b3", "b3-sl"]
    assert "Left 2 protective order(s) resting" in caplog.text


def test_shutdown_warns_about_exits_it_could_not_rest(caplog: pytest.LogCaptureFixture) -> None:
    bus, broker, execution, _ = _setup()
    _long(bus, broker, execution)
    _send(bus, approved(BUY, 50, order_id="ADD", order_type=LIMIT, limit_price=99.0), _stop())
    broker.cancel_status = "pending_cancel"  # ADD's cancel never completes
    bus.publish(bar(90.0, 1, low=89.0))  # the stop is crossed and waits for ADD to go
    bus.run()
    with caplog.at_level("WARNING", logger="trading.live.execution"):
        execution.shutdown("trader stopped")
    assert "for AAPL could not be placed" in caplog.text
    assert broker.submitted[-1]["client_order_id"] == "s1-ADD"  # no exit was sent


def test_an_exit_added_later_rests_together_with_the_resting_one() -> None:
    bus, broker, execution, _ = _setup()
    _long(bus, broker, execution)
    _send(bus, _stop())
    execution.sync()  # the stop rests alone
    _send(bus, _take_profit())
    execution.sync()  # takes the stop down to rest both as one order
    assert broker.cancelled == ["b2"]
    _poll(bus, execution)
    execution.sync()
    assert broker.submitted[-1]["order_type"] == "oco"
    assert execution.resting_orders() == ["X1", "X2"]


def test_a_carried_position_is_held_and_can_be_protected() -> None:
    bus, broker, execution, _ = _setup()
    bus.publish(
        FillEvent(symbol="AAPL", timestamp=NOW, fill_id="C000001", order_id=CARRIED,
                  direction=BUY, quantity=100, fill_price=100.0, commission=0.0)
    )  # fmt: skip
    _send(bus, _stop())
    execution.sync()
    assert execution.position("AAPL") == 100
    assert (broker.submitted[-1]["order_type"], broker.submitted[-1]["quantity"]) == ("stop", 100)


def test_cancel_all_cancels_resting_exits_too() -> None:
    bus, broker, execution, cap = _protected()
    execution.cancel_all("kill switch")
    bus.run()
    assert broker.open_in("AAPL") == []
    assert {e.order_id for e in cap[OrderCancelledEvent]} == {"X1", "X2"}


# --------------------------------------------------------------------------- with the pipeline


class _Script(Strategy):
    name = "script"

    def __init__(self, script: dict[int, Direction]) -> None:
        super().__init__()
        self._script, self._i = script, -1

    def on_bar(self, bar: MarketDataEvent) -> Signal:
        self._i += 1
        return self._script.get(self._i, Direction.HOLD), 1.0


def test_late_fills_after_a_cancel_are_traded_back_to_the_target() -> None:
    """Regression: shares filled while a cancel was pending left the position off target."""
    broker = FakeBroker()
    config = BacktestConfig().with_overrides({"persistence.enabled": False})
    execution = BrokerExecution(broker, prefix="s1", clock=lambda: NOW)
    market = build_market_state(config)
    metrics = PerformanceMetrics(starting_equity=100_000.0, periods_per_year=252)
    bus = EventBus()
    strategy = _Script({0: BUY, 1: Direction.EXIT})
    for component in build_components(config, strategy, execution, market=market, metrics=metrics):
        component.register(bus)

    def publish(i: int) -> None:
        bus.publish(bar(100.0 + i, i))
        bus.run()
        bus.publish(end_of_bar(i))
        bus.run()

    publish(0)  # BUY: b1 buys 100
    broker.set("b1", status="partially_filled", filled=30, avg=100.0)
    _poll(bus, execution)
    broker.cancel_status = "pending_cancel"
    publish(1)  # EXIT: cancel b1, sell the 30 filled
    broker.set("b1", status="canceled", filled=50, avg=100.0)  # 20 more before the cancel
    _poll(bus, execution)
    broker.set("b2", status="filled", filled=30, avg=101.0)
    _poll(bus, execution)

    sent = [(o["side"], o["quantity"]) for o in broker.submitted]
    assert sent == [("buy", 100), ("sell", 30), ("sell", 20)]  # b3 returns to the target
    broker.set("b3", status="filled", filled=20, avg=101.0)
    _poll(bus, execution)
    assert execution.position("AAPL") == 0


def test_orders_are_sized_against_fills_the_pipeline_has_seen() -> None:
    """A fill received but still queued when an order was sized counts as a later fill."""
    bus, broker, execution, cap = _setup()
    _send(bus, approved(BUY, 100, order_id="O1"))
    broker.set("b1", status="filled", filled=100, avg=100.0)
    # O2 was sized (target +100 from flat) before the pipeline saw O1's fill.
    o2 = approved(BUY, 100, order_id="O2", i=1)
    bus.publish(OrderEvent(**{f.name: getattr(o2, f.name) for f in fields(OrderEvent)}))
    execution.poll()  # O1's fill is received now, queued behind O2's request
    bus.publish(o2)
    bus.run()
    assert len(broker.submitted) == 1  # O1's fill already reached O2's target
    assert execution.position("AAPL") == 100
    assert [e.order_id for e in cap[OrderCancelledEvent]] == ["O2"]
