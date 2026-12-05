"""The New York Stock Exchange's trading calendar, worked out from its rules.

Synthetic data uses it to trade on the days the exchange is open and to
close early when it does; paper trading reads the broker's calendar instead
(see :mod:`trading.market_data.calendar`).

The exchange is closed on weekends, on its regular holidays and on the
unscheduled closures listed in :data:`SPECIAL_CLOSURES`. The regular
holidays and their rules:

- New Year's Day: on a Sunday, observed on Monday; on a Saturday, not
  observed at all (the year before is not cut short);
- Martin Luther King Jr. Day (third Monday of January), Washington's
  Birthday (third Monday of February), Memorial Day (last Monday of May),
  Labor Day (first Monday of September) and Thanksgiving (fourth Thursday
  of November);
- Good Friday, two days before Easter Sunday;
- Juneteenth (from 2022), Independence Day and Christmas: on a Saturday,
  observed on the Friday before; on a Sunday, on the Monday after.

It closes at 1 pm, New York time, on the day after Thanksgiving, and on
July 3 and December 24 when it trades on them, with the
exceptions in :data:`SPECIAL_EARLY_CLOSES` and :data:`FULL_DAYS`.

The rules and the exceptions agree with the exchange's calendar from 2000 on.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date, time, timedelta
from functools import cache

from trading.market_data.calendar import Session

OPEN = time(9, 30)
CLOSE = time(16)
EARLY_CLOSE = time(13)
FIRST_YEAR = 2000  # the rules are checked from here on

# Closures the rules do not predict: national days of mourning and emergencies.
SPECIAL_CLOSURES = {
    date(2001, 9, 11): "September 11 attacks",
    date(2001, 9, 12): "September 11 attacks",
    date(2001, 9, 13): "September 11 attacks",
    date(2001, 9, 14): "September 11 attacks",
    date(2004, 6, 11): "Mourning for Ronald Reagan",
    date(2007, 1, 2): "Mourning for Gerald Ford",
    date(2012, 10, 29): "Hurricane Sandy",
    date(2012, 10, 30): "Hurricane Sandy",
    date(2018, 12, 5): "Mourning for George H. W. Bush",
    date(2025, 1, 9): "Mourning for Jimmy Carter",
}
# Early closes the rules do not predict, and a day they wrongly cut short.
SPECIAL_EARLY_CLOSES = {
    date(2002, 7, 5): "Day after Independence Day",
    date(2003, 12, 26): "Day after Christmas",
}
FULL_DAYS = frozenset({date(2002, 7, 3)})

_MONDAY, _THURSDAY, _SATURDAY, _SUNDAY = 0, 3, 5, 6


@cache
def holidays(year: int) -> dict[date, str]:
    """The days the exchange is closed in *year*, besides weekends, with their names."""
    days = {
        _nth_weekday(year, 1, _MONDAY, 3): "Martin Luther King Jr. Day",
        _nth_weekday(year, 2, _MONDAY, 3): "Washington's Birthday",
        easter(year) - timedelta(days=2): "Good Friday",
        _nth_weekday(year, 5, _MONDAY, -1): "Memorial Day",
        _observed(date(year, 7, 4)): "Independence Day",
        _nth_weekday(year, 9, _MONDAY, 1): "Labor Day",
        _nth_weekday(year, 11, _THURSDAY, 4): "Thanksgiving",
        _observed(date(year, 12, 25)): "Christmas",
    }
    new_year = date(year, 1, 1)
    if new_year.weekday() != _SATURDAY:
        days[_observed(new_year)] = "New Year's Day"
    if year >= 2022:
        days[_observed(date(year, 6, 19))] = "Juneteenth"
    days.update((day, name) for day, name in SPECIAL_CLOSURES.items() if day.year == year)
    return dict(sorted(days.items()))


@cache
def early_closes(year: int) -> dict[date, str]:
    """The trading days in *year* that close at 1 pm, with the holiday they precede."""
    days = {_nth_weekday(year, 11, _THURSDAY, 4) + timedelta(days=1): "Day after Thanksgiving"}
    for day, name in ((date(year, 7, 3), "Independence Day"), (date(year, 12, 24), "Christmas")):
        if day not in FULL_DAYS:  # on a Friday, it is the holiday itself
            days[day] = f"Day before {name}"
    days.update((day, name) for day, name in SPECIAL_EARLY_CLOSES.items() if day.year == year)
    return {day: name for day, name in sorted(days.items()) if is_trading_day(day)}


def is_trading_day(day: date) -> bool:
    """Whether the exchange opens on *day*."""
    return day.weekday() < _SATURDAY and day not in holidays(day.year)


def next_trading_day(day: date) -> date:
    """*day* if the exchange opens on it, or else the next day it does."""
    while not is_trading_day(day):
        day += timedelta(days=1)
    return day


def trading_days(start: date, end: date) -> Iterator[date]:
    """The days the exchange opens, from *start* to *end* inclusive."""
    day = next_trading_day(start)
    while day <= end:
        yield day
        day = next_trading_day(day + timedelta(days=1))


def session(day: date) -> Session:
    """The regular session on trading day *day*."""
    if not is_trading_day(day):
        raise ValueError(f"the exchange is closed on {day}")
    return Session.local(day, OPEN, EARLY_CLOSE if day in early_closes(day.year) else CLOSE)


def sessions(start: date, end: date) -> list[Session]:
    """The regular sessions from *start* to *end* inclusive."""
    return [session(day) for day in trading_days(start, end)]


def easter(year: int) -> date:
    """Easter Sunday in the Gregorian calendar (the anonymous algorithm)."""
    a, b, c = year % 19, year // 100, year % 100
    d, e = divmod(b, 4)
    g = (8 * b + 13) // 25
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7  # noqa: E741 - the algorithm's own name
    m = (a + 11 * h + 19 * l) // 433
    month = (h + l - 7 * m + 90) // 25
    return date(year, month, (h + l - 7 * m + 33 * month + 19) % 32)


def _observed(day: date) -> date:
    """A holiday on a weekend is observed on the nearest weekday."""
    if day.weekday() == _SATURDAY:
        return day - timedelta(days=1)
    if day.weekday() == _SUNDAY:
        return day + timedelta(days=1)
    return day


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    """The *n*-th *weekday* of *month* (1 is the first, -1 the last)."""
    if n > 0:
        first = date(year, month, 1)
        return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))
    last = date(year + month // 12, month % 12 + 1, 1) - timedelta(days=1)
    return last - timedelta(days=(last.weekday() - weekday) % 7)
