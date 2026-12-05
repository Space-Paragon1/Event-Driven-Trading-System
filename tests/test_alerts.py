"""Tests for webhook alerts."""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

import pytest

from tests.webhook_server import FakeWebhook, serve_webhook
from trading.bus.event_bus import EventBus
from trading.errors import ConfigError
from trading.events.types import CARRIED, Direction, FillEvent
from trading.live import alerts as alerts_module
from trading.live.alerts import MAX_PENDING, Alerter

URL = "https://hooks.example.com/services/T000/B000/secret-token"
T = datetime(2024, 6, 3, 13, 30, 41, tzinfo=UTC)


def _alerter(hook: FakeWebhook, sleeps: list[float] | None = None, **kwargs: Any) -> Alerter:
    sleep = sleeps.append if sleeps is not None else lambda seconds: None
    alerter = Alerter(URL, transport=hook, sleep=sleep, clock=lambda: T, **kwargs)
    alerter.start("r1", "paper r1")
    return alerter


def _fill(order_id: str = "O000001") -> FillEvent:
    return FillEvent(
        symbol="SPY",
        timestamp=datetime(2024, 5, 31, 4, tzinfo=UTC),
        fill_id="F000001",
        order_id=order_id,
        direction=Direction.BUY,
        quantity=100,
        fill_price=527.37,
        commission=1.0,
    )


# --------------------------------------------------------------------------- sending


def test_an_alert_is_posted_as_json(caplog: pytest.LogCaptureFixture) -> None:
    hook = FakeWebhook()
    alerter = _alerter(hook)
    alerter.send("session", "Session started", {"symbols": ("SPY",), "at": T})
    alerter.close()
    assert "WARNING" not in caplog.text  # delivered: nothing to report
    ((method, url, headers, payload),) = hook.requests
    assert (method, url, headers["Content-Type"]) == ("POST", URL, "application/json")
    assert headers["User-Agent"].startswith("event-driven-trading-system/")
    assert payload == {
        "text": "[paper r1] Session started",
        "kind": "session",
        "run_id": "r1",
        "time": "2024-06-03T13:30:41+00:00",
        "data": {"symbols": ["SPY"], "at": "2024-06-03T13:30:41+00:00"},
    }


def test_only_the_chosen_kinds_are_sent() -> None:
    hook = FakeWebhook()
    alerter = _alerter(hook, kinds=["error"])
    alerter.send("fill", "a fill")
    alerter.send("error", "an error")
    alerter.close()
    assert hook.texts == ["[paper r1] an error"]


def test_nothing_is_sent_before_start_or_after_close() -> None:
    hook = FakeWebhook()
    alerter = Alerter(URL, transport=hook)
    alerter.send("error", "too early")
    alerter.close()  # closing an alerter that never started is harmless
    alerter.start("r1", "paper r1")
    alerter.close()
    alerter.send("error", "too late")
    assert hook.requests == []


def test_an_alerter_can_start_again() -> None:
    hook = FakeWebhook()
    alerter = _alerter(hook)
    alerter.send("error", "first")
    alerter.close()
    alerter.start("r2", "dry run r2")
    alerter.send("error", "second")
    alerter.close()
    assert hook.texts == ["[paper r1] first", "[dry run r2] second"]


# --------------------------------------------------------------------------- failures


def test_failed_requests_are_tried_again_with_backoff() -> None:
    hook = FakeWebhook(OSError("timed out"), 503)
    sleeps: list[float] = []
    alerter = _alerter(hook, sleeps)
    alerter.send("error", "boom")
    alerter.close()
    assert len(hook.requests) == 3
    assert sleeps == [1.0, 2.0]


def test_a_refused_alert_is_not_tried_again(caplog: pytest.LogCaptureFixture) -> None:
    hook = FakeWebhook(404)
    alerter = _alerter(hook)
    alerter.send("session", "hello")
    alerter.close()
    assert len(hook.requests) == 1
    assert (
        "Could not send a session alert to hooks.example.com: HTTP 404: invalid_token"
        in caplog.text
    )
    assert "secret-token" not in caplog.text  # the URL is a secret


def test_an_alert_that_keeps_failing_is_dropped_with_a_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    hook = FakeWebhook(OSError(), OSError(), OSError(), 200)
    alerter = _alerter(hook, attempts=3)
    alerter.send("error", "lost")
    alerter.send("error", "delivered")
    alerter.close()
    assert len(hook.requests) == 4
    assert "Could not send a error alert to hooks.example.com: OSError" in caplog.text


class _Stuck:
    """A transport that blocks until released, and says when a request is waiting."""

    def __init__(self) -> None:
        self.waiting = threading.Event()
        self.release = threading.Event()
        self.texts: list[str] = []

    def __call__(
        self, method: str, url: str, headers: Mapping[str, str], body: bytes | None
    ) -> tuple[int, bytes]:
        self.waiting.set()
        assert self.release.wait(10)
        self.texts.append(json.loads(body or b"{}")["text"])
        return 200, b""


def test_alerts_beyond_the_queue_are_dropped(caplog: pytest.LogCaptureFixture) -> None:
    stuck = _Stuck()
    alerter = Alerter(URL, transport=stuck)
    alerter.start("r1", "paper r1")
    alerter.send("error", "in flight")
    assert stuck.waiting.wait(10)  # the worker holds the first alert, so the queue is empty
    for n in range(MAX_PENDING + 3):
        alerter.send("error", f"queued {n}")
    assert alerter.dropped == 3
    stuck.release.set()
    alerter.close()
    assert len(stuck.texts) == 1 + MAX_PENDING
    assert "3 alert(s) were not sent" in caplog.text


def test_closing_gives_up_on_a_stuck_webhook(caplog: pytest.LogCaptureFixture) -> None:
    stuck = _Stuck()
    alerter = Alerter(URL, transport=stuck)
    alerter.start("r1", "paper r1")
    alerter.send("error", "in flight")
    assert stuck.waiting.wait(10)
    alerter.send("error", "queued")
    alerter.close(timeout=0.1)  # returns although the request never finishes
    assert "1 alert(s) were not sent" in caplog.text
    stuck.release.set()  # let the worker finish


# --------------------------------------------------------------------------- set-up


@pytest.mark.parametrize(
    "url", ["ftp://example.com/x", "hooks.slack.com/T0/B0/x", "https:///T0/B0/x"]
)
def test_the_webhook_must_be_an_http_url(url: str) -> None:
    with pytest.raises(ConfigError, match="TRADING_ALERT_WEBHOOK must be an http") as info:
        Alerter(url)
    assert url not in str(info.value)


def test_unknown_kinds_and_attempts_are_rejected() -> None:
    with pytest.raises(ConfigError, match="unknown alert kind"):
        Alerter(URL, kinds=["fill", "trade"])
    with pytest.raises(ValueError, match="attempts"):
        Alerter(URL, attempts=0)


def test_the_webhook_comes_from_the_environment() -> None:
    assert Alerter.from_env(env={}) is None
    assert Alerter.from_env(env={"TRADING_ALERT_WEBHOOK": "  "}) is None
    alerter = Alerter.from_env(["fill"], env={"TRADING_ALERT_WEBHOOK": URL})
    assert alerter is not None
    assert (alerter.host, alerter.kinds) == ("hooks.example.com", frozenset({"fill"}))
    assert "secret-token" not in repr(alerter)


# --------------------------------------------------------------------------- sources


def test_errors_logged_under_trading_become_alerts() -> None:
    hook = FakeWebhook()
    alerter = _alerter(hook)
    with alerter.errors_alerted():
        logging.getLogger("trading.test").error("boom %d", 1, extra={"event": "halt"})
        logging.getLogger("trading.test").warning("only a warning")
        logging.getLogger("elsewhere").error("not ours")
        alerts_module.log.error("about alerts themselves")
    logging.getLogger("trading.test").error("after the block")
    alerter.close()
    ((*_, payload),) = hook.requests
    assert (payload["text"], payload["kind"]) == ("[paper r1] boom 1", "error")
    assert payload["data"] == {"logger": "trading.test", "level": "ERROR", "event": "halt"}


def test_a_record_that_cannot_be_formatted_is_reported_not_alerted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hook = FakeWebhook()
    alerter = _alerter(hook)
    reported: list[str] = []
    monkeypatch.setattr(logging.Handler, "handleError", lambda self, r: reported.append(r.msg))
    record = logging.getLogger("trading.test").makeRecord(
        "trading.test", logging.ERROR, __file__, 1, "%d orders", ("many",), None
    )
    alerts_module._ErrorAlerts(alerter).handle(record)  # formatting it raises TypeError
    alerter.close()
    assert (hook.requests, reported) == ([], ["%d orders"])  # reported as logging does


def test_fills_on_the_bus_are_alerted_but_not_carried_positions() -> None:
    hook = FakeWebhook()
    alerter = _alerter(hook)
    bus = EventBus()
    alerter.register(bus)
    bus.publish(_fill(order_id=CARRIED))  # a resumed session's position
    bus.publish(_fill())
    bus.run()
    alerter.close()
    ((*_, payload),) = hook.requests
    assert payload["text"] == "[paper r1] Fill: BUY 100 SPY @ 527.37 (order O000001)"
    assert payload["kind"] == "fill"
    data = payload["data"]
    assert (data["direction"], data["quantity"], data["timestamp"]) == (
        "BUY",
        100,
        "2024-05-31T04:00:00+00:00",
    )


# --------------------------------------------------------------------------- over HTTP


def test_alerts_reach_a_real_webhook_over_http() -> None:
    with serve_webhook(503) as server:
        alerter = Alerter(server.url, backoff=0.01)
        alerter.start("r1", "paper r1")
        alerter.send("session", "over the wire")
        alerter.close()
    assert [p["text"] for p in server.posts] == ["[paper r1] over the wire"] * 2  # retried
    assert server.paths == ["/hooks/secret-token"] * 2
    assert server.headers[0]["Content-Type"] == "application/json"
