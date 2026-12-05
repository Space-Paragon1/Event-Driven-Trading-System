"""Alerts: fills, errors and session start and end, posted to a webhook.

The webhook URL comes from the ``TRADING_ALERT_WEBHOOK`` environment
variable only: it is a secret, and the config is stored with every run.
Each alert is one JSON ``POST``::

    {"text": "[paper 3f9c1e2a7b4d] Fill: BUY 100 SPY @ 527.37 (order O000001)",
     "kind": "fill", "run_id": "3f9c1e2a7b4d", "time": "2024-06-03T13:30:41+00:00",
     "data": {"symbol": "SPY", "quantity": 100, ...}}

``text`` is the field Slack-style incoming webhooks display; ``data`` holds
the fields for anything that wants them.
"""

from __future__ import annotations

import functools
import json
import logging
import os
import queue
import threading
import time
import urllib.parse
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from typing import Any

from trading import __version__
from trading.bus.event_bus import EventBus
from trading.config import ALERT_KINDS
from trading.errors import ConfigError
from trading.events.types import CARRIED, FillEvent
from trading.live.alpaca import RETRY_STATUSES, Transport, urllib_transport
from trading.logger.handler import event_fields
from trading.logger.structured import extra_fields, jsonable

log = logging.getLogger(__name__)

WEBHOOK_ENV = "TRADING_ALERT_WEBHOOK"
TIMEOUT = 10.0  # seconds per request
CLOSE_TIMEOUT = 10.0  # seconds to finish sending queued alerts when a session ends
MAX_PENDING = 100  # alerts waiting to be sent; more are dropped

_STOP = object()  # tells the worker to finish


class Alerter:
    """Posts alerts to a webhook from a background thread.

    Sending never holds up trading: :meth:`send` only queues the alert. A
    request that fails is tried again (``attempts`` in all, waiting
    ``backoff`` seconds, then twice that, and so on) if it timed out or the
    webhook answered 429 or 5xx. An alert that still fails is logged as a
    warning and dropped. :meth:`close` waits up to ``CLOSE_TIMEOUT`` seconds
    for queued alerts to go out.

    Args:
        url:       The webhook, ``http://`` or ``https://``.
        kinds:     Which alerts to send: ``fill``, ``error``, ``session`` and ``report``.
        transport: HTTP function (default: :mod:`urllib`, ``TIMEOUT`` seconds).
        attempts:  Tries per alert.
        backoff:   Seconds before the second try; doubles after that.
        sleep:     Sleep function (injectable for tests).
        clock:     Current time, timezone-aware (injectable for tests).
    """

    def __init__(
        self,
        url: str,
        *,
        kinds: Iterable[str] = ALERT_KINDS,
        transport: Transport | None = None,
        attempts: int = 3,
        backoff: float = 1.0,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        parts = urllib.parse.urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ConfigError(f"{WEBHOOK_ENV} must be an http:// or https:// URL")
        self.kinds = frozenset(kinds)
        unknown = sorted(self.kinds - set(ALERT_KINDS))
        if unknown:
            raise ConfigError(f"unknown alert kind(s) {', '.join(unknown)}")
        if attempts < 1:
            raise ValueError(f"attempts must be >= 1, got {attempts}")
        self.host = parts.hostname  # safe to log, unlike the URL
        self.attempts = attempts
        self.backoff = backoff
        self._url = url
        self._transport = transport or functools.partial(urllib_transport, timeout=TIMEOUT)
        self._sleep = sleep
        self._clock = clock or (lambda: datetime.now(UTC))
        self._queue: queue.Queue[Any] = queue.Queue(maxsize=MAX_PENDING)
        self._worker: threading.Thread | None = None
        self._run_id = ""
        self._label = ""
        self.dropped = 0  # alerts not queued because too many were waiting

    def __repr__(self) -> str:
        return f"Alerter(host={self.host!r}, kinds={sorted(self.kinds)})"  # never the URL

    @classmethod
    def from_env(
        cls, kinds: Iterable[str] = ALERT_KINDS, env: Mapping[str, str] | None = None, **kwargs: Any
    ) -> Alerter | None:
        """An alerter for ``$TRADING_ALERT_WEBHOOK``, or ``None`` if it is not set."""
        url = (os.environ if env is None else env).get(WEBHOOK_ENV, "").strip()
        return cls(url, kinds=kinds, **kwargs) if url else None

    # ------------------------------------------------------------------ lifecycle

    def start(self, run_id: str, label: str) -> None:
        """Start sending; every alert's text begins with ``[label]``."""
        self._run_id, self._label = run_id, label
        self.dropped = 0
        self._queue = queue.Queue(maxsize=MAX_PENDING)
        self._worker = threading.Thread(
            target=self._work, args=(self._queue,), name="alerts", daemon=True
        )
        self._worker.start()
        log.info("Alerts (%s) go to %s", ", ".join(sorted(self.kinds)), self.host)

    def close(self, timeout: float = CLOSE_TIMEOUT) -> None:
        """Send what is queued, waiting up to *timeout* seconds, then stop."""
        worker, self._worker = self._worker, None
        if worker is None:
            return
        deadline = time.monotonic() + timeout
        stopping = False
        with suppress(queue.Full):  # the worker is stuck; join() gives up below
            self._queue.put(_STOP, timeout=timeout)
            stopping = True
        worker.join(max(0.0, deadline - time.monotonic()))
        unsent = self._queue.qsize() - stopping if worker.is_alive() else 0
        if unsent or self.dropped:
            log.warning("%d alert(s) were not sent", unsent + self.dropped)

    @contextmanager
    def errors_alerted(self) -> Iterator[None]:
        """Send an ``error`` alert for every ERROR record logged under ``trading``."""
        handler = _ErrorAlerts(self)
        logger = logging.getLogger("trading")
        logger.addHandler(handler)
        try:
            yield
        finally:
            logger.removeHandler(handler)

    def register(self, bus: EventBus) -> None:
        """Send a ``fill`` alert for every fill on *bus*."""
        bus.subscribe(FillEvent, self._on_fill)

    # ------------------------------------------------------------------ sending

    def send(self, kind: str, text: str, data: Mapping[str, Any] | None = None) -> None:
        """Queue an alert of *kind*, unless that kind is not wanted or the alerter is stopped."""
        if kind not in self.kinds or self._worker is None:
            return
        payload = {
            "text": f"[{self._label}] {text}",
            "kind": kind,
            "run_id": self._run_id,
            "time": self._clock().isoformat(timespec="seconds"),
            "data": dict(data or {}),
        }
        try:
            self._queue.put_nowait(payload)
        except queue.Full:
            self.dropped += 1

    def _on_fill(self, e: FillEvent) -> None:
        if e.order_id == CARRIED:  # a resumed position, not a trade
            return
        text = (
            f"Fill: {e.direction.name} {e.quantity} {e.symbol} @ {e.fill_price:.2f} "
            f"(order {e.order_id})"
        )
        self.send("fill", text, event_fields(e))

    def _work(self, pending: queue.Queue[Any]) -> None:
        while (payload := pending.get()) is not _STOP:
            self._deliver(payload)

    def _deliver(self, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, default=jsonable).encode()
        headers = {
            "Content-Type": "application/json",
            "User-Agent": f"event-driven-trading-system/{__version__}",
        }
        problem = ""
        for attempt in range(self.attempts):
            if attempt:
                self._sleep(self.backoff * 2 ** (attempt - 1))
            try:
                status, raw = self._transport("POST", self._url, headers, body)
            except OSError as exc:  # no response: unreachable, timed out, reset
                problem = str(exc) or type(exc).__name__
                continue
            if status < 300:
                return
            problem = f"HTTP {status}: {raw[:200].decode(errors='replace').strip()}"
            if status not in RETRY_STATUSES:
                break
        log.warning("Could not send a %s alert to %s: %s", payload["kind"], self.host, problem)


class _ErrorAlerts(logging.Handler):
    """Turns ERROR records into ``error`` alerts."""

    def __init__(self, alerter: Alerter) -> None:
        super().__init__(logging.ERROR)
        self.alerter = alerter

    def emit(self, record: logging.LogRecord) -> None:
        if record.name == log.name:  # never alert about alerts
            return
        try:
            data = {"logger": record.name, "level": record.levelname, **extra_fields(record)}
            self.alerter.send("error", record.getMessage(), data)
        except Exception:  # as logging handlers do: report it, never raise
            self.handleError(record)
