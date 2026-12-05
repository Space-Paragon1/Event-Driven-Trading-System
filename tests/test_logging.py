"""Tests for structured (JSON) logging and the event logger's fields."""

from __future__ import annotations

import json
import logging
import sys
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest

from trading.events.types import (
    ApprovedOrderEvent,
    Direction,
    FillEvent,
    MarketDataEvent,
    OrderCancelledEvent,
    OrderEvent,
    OrderType,
    PortfolioUpdateEvent,
    PositionSnapshot,
    RiskVetoEvent,
)
from trading.logger import handler
from trading.logger.handler import EventLogger, event_fields
from trading.logger.structured import JsonFormatter, jsonable, log_context

T = datetime(2024, 1, 2, 5, 0, tzinfo=UTC)


def _record(msg: str = "hello %s", *args: Any, **extra: Any) -> logging.LogRecord:
    logger = logging.getLogger("trading.test")
    return logger.makeRecord(
        "trading.test", logging.INFO, __file__, 1, msg, args or ("world",), None, extra=extra
    )


def _format(record: logging.LogRecord) -> dict[str, Any]:
    line = JsonFormatter().format(record)
    assert "\n" not in line  # one record, one line
    data: dict[str, Any] = json.loads(line)
    return data


def _fill() -> FillEvent:
    return FillEvent(
        symbol="AAPL",
        timestamp=T,
        fill_id="F000001",
        order_id="t1-O000001",
        direction=Direction.BUY,
        quantity=100,
        fill_price=101.5,
        commission=1.0,
    )


# --------------------------------------------------------------------------- formatter


def test_a_record_becomes_one_json_object() -> None:
    record = _record()
    record.created = T.timestamp() + 0.25
    assert _format(record) == {
        "time": "2024-01-02T05:00:00.250+00:00",
        "level": "INFO",
        "logger": "trading.test",
        "message": "hello world",
    }


def test_extra_fields_are_written_out_and_made_json_friendly() -> None:
    record = _record(event="fill", side=Direction.SELL, at=T, n=3, ratio=0.5, ok=None)
    data = _format(record)
    assert {k: data[k] for k in ("event", "side", "at", "n", "ratio", "ok")} == {
        "event": "fill",
        "side": "SELL",
        "at": "2024-01-02T05:00:00+00:00",
        "n": 3,
        "ratio": 0.5,
        "ok": None,
    }


def test_the_log_context_is_added_to_every_line_inside_it() -> None:
    with log_context(run_id="r1", mode="paper"):
        with log_context(mode="dry-run"):
            inner = _format(_record())
        outer = _format(_record(mode="from extra"))
    after = _format(_record())
    assert (inner["run_id"], inner["mode"]) == ("r1", "dry-run")
    assert (outer["run_id"], outer["mode"]) == ("r1", "from extra")  # extra fields win
    assert "run_id" not in after


def test_exceptions_and_stacks_are_kept() -> None:
    try:
        raise ValueError("boom")
    except ValueError:
        record = logging.getLogger("t").makeRecord(
            "t", logging.ERROR, __file__, 1, "failed", (), sys.exc_info(), sinfo="Stack (most..."
        )
    data = _format(record)
    assert data["exception"].endswith("ValueError: boom")
    assert data["stack"] == "Stack (most..."


def test_jsonable_covers_the_types_the_logs_carry() -> None:
    snapshot = PositionSnapshot(
        symbol="AAPL", quantity=10, avg_cost=100.0, mark=101.0, realized_pnl=0, unrealized_pnl=10
    )
    assert jsonable(T) == "2024-01-02T05:00:00+00:00"
    assert jsonable(date(2024, 1, 2)) == "2024-01-02"
    assert jsonable(Direction.BUY) == "BUY"
    assert jsonable(snapshot) == {
        "symbol": "AAPL",
        "quantity": 10,
        "avg_cost": 100.0,
        "mark": 101.0,
        "realized_pnl": 0,
        "unrealized_pnl": 10,
    }
    assert jsonable({"b", "a"}) == ["a", "b"]
    assert jsonable(Path("logs") / "x.json") == str(Path("logs") / "x.json")
    assert jsonable(object).startswith("<class")  # anything else: its repr
    assert json.loads(json.dumps({"s": snapshot, "d": Direction.SELL}, default=jsonable)) == {
        "s": jsonable(snapshot),
        "d": "SELL",
    }


# --------------------------------------------------------------------------- event logger


def test_event_fields_name_the_event_and_carry_its_fields() -> None:
    fields = event_fields(_fill())
    assert fields == {
        "event": "fill",
        "timestamp": T,
        "symbol": "AAPL",
        "fill_id": "F000001",
        "order_id": "t1-O000001",
        "direction": Direction.BUY,
        "quantity": 100,
        "fill_price": 101.5,
        "commission": 1.0,
    }


def test_event_kinds_are_snake_case() -> None:
    order = OrderEvent(
        symbol="AAPL",
        timestamp=T,
        order_id="O1",
        order_type=OrderType.MARKET,
        direction=Direction.BUY,
        quantity=1,
        price=1.0,
    )
    events = [
        MarketDataEvent(symbol="AAPL", timestamp=T, open=1, high=1, low=1, close=1, volume=1),
        ApprovedOrderEvent.from_order(order),
        RiskVetoEvent(symbol="AAPL", timestamp=T, order_id="O1", reason="r"),
        OrderCancelledEvent(
            symbol="AAPL", timestamp=T, order_id="O1", unfilled_quantity=1, reason="r"
        ),
        PortfolioUpdateEvent(timestamp=T, cash=1.0, equity=1.0, realized_pnl=0, unrealized_pnl=0),
    ]
    assert [event_fields(e)["event"] for e in events] == [
        "market_data",
        "approved_order",
        "risk_veto",
        "order_cancelled",
        "portfolio_update",
    ]


def test_logged_events_carry_their_fields(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="trading.events")
    EventLogger()._on_fill(_fill())
    (record,) = caplog.records
    assert record.getMessage().startswith("[Fill]       AAPL 2024-01-02 05:00+00:00  t1-O000001")
    data = _format(record)
    assert (data["event"], data["direction"], data["timestamp"]) == (
        "fill",
        "BUY",
        "2024-01-02T05:00:00+00:00",
    )


def test_fields_are_only_built_for_lines_that_are_logged(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(event: Any) -> dict[str, Any]:
        raise AssertionError("fields built for a line nobody logs")

    monkeypatch.setattr(handler, "event_fields", fail)
    caplog.set_level(logging.INFO, logger="trading.events")
    bar = MarketDataEvent(symbol="AAPL", timestamp=T, open=1, high=1, low=1, close=1, volume=1)
    EventLogger()._on_market_data(bar)  # DEBUG, so not logged
    assert caplog.records == []
