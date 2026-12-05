"""Unit tests for the paper trader's heartbeat."""

from __future__ import annotations

import dataclasses
import json
import logging
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tests.fake_broker import FakeClock
from trading.live.heartbeat import Heartbeat, TraderStatus, check_heartbeat

T = datetime(2024, 1, 2, 15, 0, tzinfo=UTC)

STATUS = TraderStatus(
    run_id="r1",
    state="running",
    dry_run=False,
    market_open=True,
    iterations=7,
    bars=3,
    last_bar=datetime(2024, 1, 2, 14, 55, tzinfo=UTC),
    equity=100_234.567,
    positions={"AAPL": 100, "MSFT": 0},
    working_orders=1,
    orders_today=4,
    broker_failures=0,
)


def test_the_status_as_a_dict() -> None:
    assert STATUS.to_dict() == {
        "run_id": "r1",
        "state": "running",
        "stopped_by": None,
        "dry_run": False,
        "market_open": True,
        "iterations": 7,
        "bars": 3,
        "last_bar": "2024-01-02T14:55:00+00:00",
        "equity": 100_234.57,
        "positions": {"AAPL": 100, "MSFT": 0},
        "working_orders": 1,
        "orders_today": 4,
        "broker_failures": 0,
    }


def test_the_status_as_text() -> None:
    assert str(STATUS) == (
        "running, market open; 3 bar(s) traded, last bar 2024-01-02 14:55 UTC; "
        "equity 100,234.57, AAPL +100; 1 working order(s), 4 sent today"
    )
    ended = dataclasses.replace(
        STATUS,
        state="halted",
        stopped_by="kill switch",
        market_open=False,
        last_bar=None,
        positions={"AAPL": 0},
        working_orders=None,
        orders_today=None,
        broker_failures=2,
    )
    assert str(ended) == (
        "halted (kill switch), market closed; 3 bar(s) traded, last bar none; "
        "equity 100,234.57, flat; 2 broker failure(s) in a row"
    )


def test_a_beat_is_due_at_once_then_every_interval() -> None:
    clock = FakeClock(T)
    beat = Heartbeat(60.0, None, clock)
    assert (beat.enabled, beat.wait(), beat.due()) == (True, 0.0, True)
    beat.beat(STATUS)
    assert (beat.wait(), beat.due()) == (60.0, False)
    clock.sleep(45)
    assert (beat.wait(), beat.due()) == (15.0, False)
    clock.sleep(20)
    assert (beat.wait(), beat.due()) == (0.0, True)  # late, but never negative


def test_a_disabled_heartbeat_is_never_due() -> None:
    beat = Heartbeat(None, None, FakeClock(T))
    assert (beat.enabled, beat.wait(), beat.due()) == (False, None, False)


def test_the_interval_must_be_positive() -> None:
    with pytest.raises(ValueError, match="interval must be positive"):
        Heartbeat(0.0, None, FakeClock(T))


def test_a_beat_logs_the_status_with_its_fields(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="trading.live.heartbeat")
    Heartbeat(60.0, None, FakeClock(T)).beat(STATUS)
    (record,) = caplog.records
    assert record.getMessage() == f"Heartbeat: {STATUS}"
    assert record.event == "heartbeat"  # type: ignore[attr-defined]
    assert record.equity == 100_234.57  # type: ignore[attr-defined]


def test_a_beat_rewrites_the_file(tmp_path: Path) -> None:
    path = tmp_path / "state" / "heartbeat.json"  # the folder is made
    clock = FakeClock(T)
    beat = Heartbeat(60.0, path, clock)
    beat.beat(STATUS)
    clock.sleep(60)
    beat.beat(dataclasses.replace(STATUS, state="stopped", stopped_by="SIGTERM"))
    data = json.loads(path.read_text())
    assert data == {
        "time": "2024-01-02T15:01:00+00:00",
        **STATUS.to_dict(),
        "state": "stopped",
        "stopped_by": "SIGTERM",
    }
    assert list(path.parent.iterdir()) == [path]  # no partial file left behind


def test_a_file_that_cannot_be_written_is_logged_not_raised(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "heartbeat.json"
    path.mkdir()  # a folder in the way
    Heartbeat(60.0, path, FakeClock(T)).beat(STATUS)
    assert f"Could not write the heartbeat file {path}" in caplog.text


def test_the_clock_drives_the_time_in_the_file(tmp_path: Path) -> None:
    path = tmp_path / "hb.json"
    clock = FakeClock(T + timedelta(hours=1, seconds=0.75))
    Heartbeat(5.0, path, clock).beat(STATUS)
    assert json.loads(path.read_text())["time"] == "2024-01-02T16:00:00+00:00"


# --------------------------------------------------------------------------- health check


def _beat_file(tmp_path: Path, age: float = 0.0, **status: object) -> tuple[Path, float]:
    """A heartbeat file written *age* seconds before the returned time."""
    path = tmp_path / "heartbeat.json"
    path.write_text(json.dumps({**STATUS.to_dict(), **status}))
    written = path.stat().st_mtime
    return path, written + age


def test_a_running_trader_that_beat_recently_is_healthy(tmp_path: Path) -> None:
    path, now = _beat_file(tmp_path, age=42.4)
    health = check_heartbeat(path, max_age=660, now=now)
    assert (health.healthy, health.message) == (True, "running; the last heartbeat was 42s ago")


def test_a_late_heartbeat_is_unhealthy(tmp_path: Path) -> None:
    path, now = _beat_file(tmp_path, age=661)
    health = check_heartbeat(path, max_age=660, now=now)
    assert (health.healthy, health.message) == (
        False,
        "the last heartbeat was 661s ago, over 660s",
    )


@pytest.mark.parametrize(
    ("status", "message"),
    [
        ({"state": "halted", "stopped_by": "kill switch"}, "the trader is halted (kill switch)"),
        ({"state": "failed", "stopped_by": None}, "the trader is failed"),
        ({"state": None}, "the trader is None"),
    ],
)
def test_a_trader_that_is_not_running_is_unhealthy(
    tmp_path: Path, status: dict[str, object], message: str
) -> None:
    path, now = _beat_file(tmp_path, **status)
    health = check_heartbeat(path, max_age=660, now=now)
    assert (health.healthy, health.message) == (False, message)


def test_a_missing_or_unreadable_heartbeat_is_unhealthy(tmp_path: Path) -> None:
    path = tmp_path / "heartbeat.json"
    assert check_heartbeat(path, 660).message == f"no heartbeat file at {path}"
    path.write_text("{not json")
    health = check_heartbeat(path, 660)
    assert not health.healthy
    assert health.message.startswith(f"cannot read the heartbeat file {path}: ")
    path.write_text("[1, 2]")
    assert check_heartbeat(path, 660).message == f"the heartbeat file {path} holds no status"


def test_the_age_comes_from_the_file_and_the_clock(tmp_path: Path) -> None:
    path, _ = _beat_file(tmp_path)
    os.utime(path, (1_000_000.0, 1_000_000.0))
    assert check_heartbeat(path, max_age=60, now=1_000_059.0).healthy
    assert not check_heartbeat(path, max_age=60, now=1_000_061.0).healthy
    assert check_heartbeat(_beat_file(tmp_path)[0], max_age=60).healthy  # now by default
