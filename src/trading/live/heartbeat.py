"""Heartbeat: regular proof that the paper trader is alive, with what it is doing."""

from __future__ import annotations

import json
import logging
import os
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from trading.logger.structured import jsonable

log = logging.getLogger(__name__)

STATES = ("running", "stopped", "halted", "failed")


@dataclass(frozen=True)
class TraderStatus:
    """What the paper trader is doing, as reported at each heartbeat."""

    run_id: str
    state: str  # one of STATES
    dry_run: bool
    market_open: bool
    iterations: int  # loops run
    bars: int  # slices traded on
    last_bar: datetime | None  # the newest completed bar seen
    equity: float  # of the strategy's virtual account
    positions: Mapping[str, int]
    working_orders: int | None  # at the broker; None in a dry run
    orders_today: int | None  # sent to the broker this trading day; None in a dry run
    broker_failures: int  # broker requests that failed in a row
    stopped_by: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "state": self.state,
            "stopped_by": self.stopped_by,
            "dry_run": self.dry_run,
            "market_open": self.market_open,
            "iterations": self.iterations,
            "bars": self.bars,
            "last_bar": self.last_bar.isoformat() if self.last_bar else None,
            "equity": round(self.equity, 2),
            "positions": dict(self.positions),
            "working_orders": self.working_orders,
            "orders_today": self.orders_today,
            "broker_failures": self.broker_failures,
        }

    def __str__(self) -> str:
        state = self.state + (f" ({self.stopped_by})" if self.stopped_by else "")
        market = "market open" if self.market_open else "market closed"
        last = f"{self.last_bar:%Y-%m-%d %H:%M %Z}".strip() if self.last_bar else "none"
        held = ", ".join(f"{s} {q:+d}" for s, q in self.positions.items() if q) or "flat"
        parts = [
            f"{state}, {market}",
            f"{self.bars} bar(s) traded, last bar {last}",
            f"equity {self.equity:,.2f}, {held}",
        ]
        if self.working_orders is not None:
            parts.append(f"{self.working_orders} working order(s), {self.orders_today} sent today")
        if self.broker_failures:
            parts.append(f"{self.broker_failures} broker failure(s) in a row")
        return "; ".join(parts)


class Heartbeat:
    """Logs the trader's status every *interval* seconds, and writes it to *path* if given.

    The file holds the status as JSON, with the ``time`` of the beat. It is
    replaced whole, so a reader never sees half of it, and its modification
    time says when the trader last beat: a health check (such as Docker's
    ``HEALTHCHECK``) can tell a stuck or dead trader from a quiet one.
    ``state`` is ``running`` while the trader runs, then ``stopped``,
    ``halted`` (by a safety limit) or ``failed`` (by an error).

    Args:
        interval: Seconds between beats; ``None`` disables the heartbeat.
        path:     File to rewrite at each beat, or ``None``.
        clock:    Current time, timezone-aware.
    """

    def __init__(
        self, interval: float | None, path: Path | None, clock: Callable[[], datetime]
    ) -> None:
        if interval is not None and interval <= 0:
            raise ValueError(f"interval must be positive, got {interval}")
        self.interval = interval
        self.path = path
        self._clock = clock
        self._last: datetime | None = None

    @property
    def enabled(self) -> bool:
        return self.interval is not None

    def wait(self) -> float | None:
        """Seconds until the next beat is due (0 if it is due now); ``None`` if disabled."""
        if self.interval is None:
            return None
        if self._last is None:
            return 0.0
        elapsed = (self._clock() - self._last).total_seconds()
        return max(0.0, self.interval - elapsed)

    def due(self) -> bool:
        return self.wait() == 0.0

    def beat(self, status: TraderStatus) -> None:
        """Report *status* now, whether or not a beat is due."""
        now = self._clock()
        self._last = now
        data = status.to_dict()
        log.info("Heartbeat: %s", status, extra={"event": "heartbeat", **data})
        if self.path is not None:
            self._write({"time": now.isoformat(timespec="seconds"), **data})

    def _write(self, data: dict[str, Any]) -> None:
        assert self.path is not None
        partial = self.path.with_name(self.path.name + ".tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            partial.write_text(json.dumps(data, indent=2, default=jsonable) + "\n")
            os.replace(partial, self.path)
        except OSError as exc:
            log.warning("Could not write the heartbeat file %s: %s", self.path, exc)


@dataclass(frozen=True)
class Health:
    """The verdict of :func:`check_heartbeat`."""

    healthy: bool
    message: str


def check_heartbeat(path: Path, max_age: float, now: float | None = None) -> Health:
    """Whether the heartbeat file at *path* shows a trader that is running and on time.

    Unhealthy when the file is missing or unreadable, when its ``state`` is
    not ``running`` (the trader stopped, halted or failed), or when it was
    last written more than *max_age* seconds ago (the trader is stuck or
    dead). *now* is a POSIX timestamp (default: the current time).
    """
    try:
        written = path.stat().st_mtime
        status = json.loads(path.read_text())
    except FileNotFoundError:
        return Health(False, f"no heartbeat file at {path}")
    except (OSError, ValueError) as exc:
        return Health(False, f"cannot read the heartbeat file {path}: {exc}")
    if not isinstance(status, dict):
        return Health(False, f"the heartbeat file {path} holds no status")
    age = (time.time() if now is None else now) - written
    state = status.get("state")
    if state != "running":
        stopped_by = status.get("stopped_by")
        return Health(False, f"the trader is {state}" + (f" ({stopped_by})" if stopped_by else ""))
    if age > max_age:
        return Health(False, f"the last heartbeat was {age:.0f}s ago, over {max_age:.0f}s")
    return Health(True, f"running; the last heartbeat was {age:.0f}s ago")
