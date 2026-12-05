"""US equity trading sessions: when the market opens and closes.

The broker publishes the calendar (see :meth:`AlpacaClient.get_calendar`):
one regular session per trading day, so weekends and holidays have none
and early-close days end early. Times are New York local; they are kept
here in UTC.

A *trading day* is a New York calendar date (see :func:`trading_day`).
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from zoneinfo import ZoneInfo

NEW_YORK = ZoneInfo("America/New_York")


def trading_day(t: datetime) -> date:
    """The New York date at *t*. A naive *t* is taken to be exchange time already."""
    return t.astimezone(NEW_YORK).date() if t.tzinfo is not None else t.date()


def day_start(day: date) -> datetime:
    """Midnight in New York at the start of *day*, in UTC."""
    return datetime.combine(day, time(), NEW_YORK).astimezone(UTC)


@dataclass(frozen=True, order=True)
class Session:
    """One trading day's regular session, ``[open, close)`` in UTC."""

    open: datetime
    close: datetime

    @classmethod
    def local(cls, day: date, opens: time, closes: time) -> Session:
        """The session on *day* from New York local times."""
        return cls(
            datetime.combine(day, opens, NEW_YORK).astimezone(UTC),
            datetime.combine(day, closes, NEW_YORK).astimezone(UTC),
        )


class MarketCalendar:
    """Regular trading sessions, sorted, for questions about a point in time."""

    def __init__(self, sessions: Iterable[Session]) -> None:
        self.sessions = sorted(sessions)
        self._opens = [s.open for s in self.sessions]
        self._closes = [s.close for s in self.sessions]

    @property
    def last_close(self) -> datetime | None:
        """End of the last known session: the calendar says nothing after it."""
        return self.sessions[-1].close if self.sessions else None

    def is_open(self, t: datetime) -> bool:
        i = bisect_right(self._opens, t) - 1
        return i >= 0 and t < self.sessions[i].close

    def next_open(self, t: datetime) -> datetime | None:
        """The first open after *t*, if the calendar reaches that far."""
        i = bisect_right(self._opens, t)
        return self._opens[i] if i < len(self._opens) else None

    def previous_close(self, t: datetime) -> datetime | None:
        """The last close at or before *t*."""
        i = bisect_right(self._closes, t) - 1
        return self._closes[i] if i >= 0 else None

    def overlaps(self, start: datetime, end: datetime) -> bool:
        """Whether ``[start, end)``, such as a bar's span, overlaps a session.

        A daily bar overlaps its trading day's session. An intraday bar
        overlaps only during regular hours: pre- and post-market bars do
        not, nor do bars after an early close.
        """
        i = bisect_left(self._opens, end) - 1  # the last session opening before *end*
        return i >= 0 and self.sessions[i].close > start
