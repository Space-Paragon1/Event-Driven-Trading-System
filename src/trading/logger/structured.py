"""Structured logging: one JSON object per line, for log collectors.

:class:`JsonFormatter` writes each record as a JSON object with ``time``
(UTC), ``level``, ``logger`` and ``message``, then the fields of the
current :func:`log_context` (such as a paper session's ``run_id``), then
any ``extra`` fields passed to the logging call, such as ``event`` and the
event's fields from :class:`~trading.logger.handler.EventLogger`.
"""

from __future__ import annotations

import dataclasses
import json
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, date, datetime
from enum import Enum
from pathlib import PurePath
from typing import Any

LOG_FORMATS = ("text", "json")

_context: ContextVar[dict[str, Any]] = ContextVar("trading_log_context")

# Attributes every LogRecord has; anything else on a record came from ``extra``.
_RECORD_FIELDS = frozenset(logging.LogRecord("", 0, "", 0, "", (), None).__dict__) | {
    "message",
    "asctime",
    "taskName",
}


@contextmanager
def log_context(**fields: Any) -> Iterator[None]:
    """Add *fields* to every JSON log line written inside the ``with`` block."""
    token = _context.set({**_context.get({}), **fields})
    try:
        yield
    finally:
        _context.reset(token)


class JsonFormatter(logging.Formatter):
    """Format each record as one line of JSON."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "time": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        payload.update(_context.get({}))
        payload.update(extra_fields(record))
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        if record.stack_info:
            payload["stack"] = self.formatStack(record.stack_info)
        return json.dumps(payload, default=jsonable)


def extra_fields(record: logging.LogRecord) -> dict[str, Any]:
    """The fields passed to the logging call as ``extra``."""
    return {
        key: value
        for key, value in record.__dict__.items()
        if key not in _RECORD_FIELDS and not key.startswith("_")
    }


def jsonable(value: Any) -> Any:
    """A JSON-friendly stand-in for *value*, for ``json.dumps(default=...)``."""
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, Enum):
        return value.name
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return dataclasses.asdict(value)
    if isinstance(value, set | frozenset):
        return sorted(value, key=str)
    if isinstance(value, PurePath):
        return str(value)
    return repr(value)
