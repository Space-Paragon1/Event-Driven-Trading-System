"""Tests for RiskManager."""

from __future__ import annotations

import pytest

from tests.factories import Capture, fill, order, publish_all, snapshot
from trading.bus.event_bus import EventBus
from trading.events.types import ApprovedOrderEvent, Direction, RiskVetoEvent
from trading.risk.manager import RiskManager

BUY, SELL = Direction.BUY, Direction.SELL


def _run(
    risk: RiskManager, *events: object
) -> tuple[list[ApprovedOrderEvent], list[RiskVetoEvent]]:
    bus = EventBus()
    risk.register(bus)
    cap = Capture(bus, ApprovedOrderEvent, RiskVetoEvent)
    publish_all(bus, *events)
    return cap[ApprovedOrderEvent], cap[RiskVetoEvent]


def test_valid_order_is_approved_unchanged() -> None:
    o = order(BUY, 50)
    (a,), vetoed = _run(RiskManager(), o)
    assert vetoed == []
    assert (a.order_id, a.direction, a.quantity, a.price) == (o.order_id, BUY, 50, o.price)


def test_order_over_position_limit_is_vetoed() -> None:
    approved, (v,) = _run(RiskManager(max_position=500), order(BUY, 600))
    assert approved == []
    assert v.order_id == "O1"
    assert "position limit" in v.reason


def test_position_limit_counts_working_orders() -> None:
    """Two approved-but-unfilled orders must not jointly breach the limit."""
    approved, vetoed = _run(
        RiskManager(max_position=150),
        order(BUY, 100, order_id="O1"),
        order(BUY, 100, order_id="O2"),
    )
    assert [a.order_id for a in approved] == ["O1"]
    assert [v.order_id for v in vetoed] == ["O2"]


def test_position_limit_counts_filled_position() -> None:
    approved, vetoed = _run(
        RiskManager(max_position=150),
        order(BUY, 100, order_id="O1"),
        fill(BUY, 100, order_id="O1"),
        order(BUY, 100, order_id="O2"),
    )
    assert len(approved) == 1
    assert len(vetoed) == 1


def test_drawdown_breaker_vetoes_new_exposure() -> None:
    risk = RiskManager(max_drawdown_pct=5.0, starting_equity=100_000.0)
    approved, (v,) = _run(risk, snapshot(94_000.0), order(BUY, 100))
    assert approved == []
    assert "drawdown" in v.reason
    assert risk.drawdown_pct == pytest.approx(6.0)


def test_drawdown_breaker_still_allows_reducing_orders() -> None:
    approved, vetoed = _run(
        RiskManager(max_drawdown_pct=5.0, starting_equity=100_000.0),
        order(BUY, 100, order_id="O1"),
        fill(BUY, 100, order_id="O1"),
        snapshot(90_000.0, position=100),
        order(SELL, 100, order_id="O2"),
    )
    assert [a.order_id for a in approved] == ["O1", "O2"]
    assert vetoed == []


def test_drawdown_is_measured_from_running_peak() -> None:
    risk = RiskManager(max_drawdown_pct=5.0, starting_equity=100_000.0)
    _, vetoed = _run(risk, snapshot(120_000.0, 0), snapshot(112_000.0, 1), order(BUY, 10))
    assert risk.drawdown_pct == pytest.approx(100 * 8_000 / 120_000)
    assert len(vetoed) == 1


def test_trading_resumes_after_recovery() -> None:
    approved, vetoed = _run(
        RiskManager(max_drawdown_pct=5.0, starting_equity=100_000.0),
        snapshot(90_000.0, 0),
        order(BUY, 10, order_id="O1"),
        snapshot(99_000.0, 1),
        order(BUY, 10, order_id="O2"),
    )
    assert [v.order_id for v in vetoed] == ["O1"]
    assert [a.order_id for a in approved] == ["O2"]


def test_daily_loss_limit_refuses_new_exposure_for_the_rest_of_the_day() -> None:
    risk = RiskManager(max_drawdown_pct=None, max_daily_loss_pct=2.0, starting_equity=100_000.0)
    approved, vetoed = _run(
        risk,
        snapshot(101_000.0, 0),  # day 0 closes up 1 %
        snapshot(99_000.0, 1),  # day 1: down 1.98 % from that close
        order(BUY, 10, order_id="O1", i=1),
        snapshot(98_900.0, 1),  # down 2.08 %
        order(BUY, 10, order_id="O2", i=1),
        order(SELL, 10, order_id="O3", i=1),  # reducing is always allowed
        snapshot(98_000.0, 2),  # day 2: down 0.91 % from day 1's close
        order(BUY, 10, order_id="O4", i=2),
    )
    assert [a.order_id for a in approved] == ["O1", "O3", "O4"]
    assert [v.reason for v in vetoed] == ["daily loss: 2.08% > 2%"]


def test_on_the_first_day_the_daily_loss_counts_from_the_starting_equity() -> None:
    risk = RiskManager(max_drawdown_pct=None, max_daily_loss_pct=5.0, starting_equity=100_000.0)
    _, (veto,) = _run(risk, snapshot(94_000.0), order(BUY, 10))
    assert risk.daily_loss_pct == pytest.approx(6.0)
    assert veto.reason.startswith("daily loss")


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_position": 0},
        {"max_drawdown_pct": 0.0},
        {"max_drawdown_pct": 150.0},
        {"max_daily_loss_pct": 0.0},
    ],
)
def test_invalid_limits_raise(kwargs: dict[str, float]) -> None:
    with pytest.raises(ValueError):  # noqa: PT011
        RiskManager(**kwargs)  # type: ignore[arg-type]


def test_reduce_only_orders_are_always_approved() -> None:
    from tests.factories import ts
    from trading.events.types import OrderEvent, OrderType

    stop = OrderEvent(
        symbol="AAPL", timestamp=ts(), order_id="X1", order_type=OrderType.STOP,
        direction=SELL, quantity=10_000, price=100.0, stop_price=90.0, reduce_only=True,
    )  # fmt: skip
    approved, vetoed = _run(RiskManager(max_position=10, max_drawdown_pct=1.0), snapshot(50_000.0),
                            stop)  # fmt: skip
    assert [a.order_id for a in approved] == ["X1"]
    assert vetoed == []


def test_position_value_limit() -> None:
    from tests.factories import bar

    approved, vetoed = _run(
        RiskManager(max_position=None, max_position_pct=10.0, starting_equity=100_000.0),
        bar(100.0),
        order(BUY, 100, order_id="ok"),  # $10k = 10 %
        order(BUY, 1, order_id="too_much"),
    )
    assert [a.order_id for a in approved] == ["ok"]
    assert "position value" in vetoed[0].reason


def test_gross_leverage_limit_spans_symbols() -> None:
    from tests.factories import bar

    approved, vetoed = _run(
        RiskManager(max_position=None, max_gross_leverage=1.0, starting_equity=100_000.0),
        bar(100.0, symbol="AAA"),
        bar(100.0, symbol="BBB"),
        order(BUY, 600, order_id="a", symbol="AAA"),
        order(SELL, 400, order_id="b", symbol="BBB"),  # gross 100 % -> ok
        order(SELL, 1, order_id="c", symbol="BBB"),
    )
    assert [a.order_id for a in approved] == ["a", "b"]
    assert "gross leverage" in vetoed[0].reason


def test_cancel_request_frees_projected_exposure() -> None:
    from tests.factories import ts
    from trading.events.types import CancelOrderEvent

    approved, vetoed = _run(
        RiskManager(max_position=150),
        order(BUY, 100, order_id="O1"),
        CancelOrderEvent(symbol="AAPL", timestamp=ts(), order_id="O1"),
        order(BUY, 100, order_id="O2"),
    )
    assert [a.order_id for a in approved] == ["O1", "O2"]
    assert vetoed == []


def test_limits_can_be_disabled() -> None:
    approved, vetoed = _run(
        RiskManager(max_position=None, max_drawdown_pct=None, starting_equity=100_000.0),
        snapshot(10_000.0),
        order(BUY, 1_000_000),
    )
    assert len(approved) == 1
    assert vetoed == []


@pytest.mark.parametrize("kwargs", [{"max_position_pct": 0.0}, {"max_gross_leverage": -1.0}])
def test_invalid_optional_limits_raise(kwargs: dict[str, float]) -> None:
    with pytest.raises(ValueError):  # noqa: PT011
        RiskManager(**kwargs)  # type: ignore[arg-type]
