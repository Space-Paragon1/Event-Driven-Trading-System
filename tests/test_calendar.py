"""Tests for the market calendar."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta

from trading.market_data.calendar import MarketCalendar, Session, day_start, trading_day

H = timedelta(hours=1)


def utc(month: int, day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2024, month, day, hour, minute, tzinfo=UTC)


def test_sessions_are_new_york_hours_in_utc() -> None:
    winter = Session.local(date(2024, 1, 2), time(9, 30), time(16, 0))
    summer = Session.local(date(2024, 7, 3), time(9, 30), time(13, 0))  # early close
    assert (winter.open, winter.close) == (utc(1, 2, 14, 30), utc(1, 2, 21))
    assert (summer.open, summer.close) == (utc(7, 3, 13, 30), utc(7, 3, 17))


# Friday 5 January and Monday 8 January 2024; the weekend in between has no session.
CALENDAR = MarketCalendar(
    [
        Session.local(date(2024, 1, 8), time(9, 30), time(16, 0)),
        Session.local(date(2024, 1, 5), time(9, 30), time(13, 0)),
    ]
)


def test_open_and_closed() -> None:
    assert CALENDAR.is_open(utc(1, 5, 14, 30))
    assert not CALENDAR.is_open(utc(1, 5, 14, 29))
    assert not CALENDAR.is_open(utc(1, 5, 18))  # closed early
    assert not CALENDAR.is_open(utc(1, 6, 15))  # Saturday
    assert CALENDAR.is_open(utc(1, 8, 20, 59))


def test_next_open_and_previous_close() -> None:
    assert CALENDAR.next_open(utc(1, 5, 18)) == utc(1, 8, 14, 30)
    assert CALENDAR.next_open(utc(1, 4, 0)) == utc(1, 5, 14, 30)
    assert CALENDAR.next_open(utc(1, 8, 15)) is None  # beyond what is known
    assert CALENDAR.previous_close(utc(1, 6, 0)) == utc(1, 5, 18)
    assert CALENDAR.previous_close(utc(1, 5, 15)) is None
    assert CALENDAR.last_close == utc(1, 8, 21)
    assert MarketCalendar([]).last_close is None


def test_bars_overlap_a_session_only_in_regular_hours() -> None:
    minute = timedelta(minutes=1)
    assert not CALENDAR.overlaps(utc(1, 5, 14, 29), utc(1, 5, 14, 30))  # pre-market
    assert CALENDAR.overlaps(utc(1, 5, 14, 30), utc(1, 5, 14, 30) + minute)
    assert CALENDAR.overlaps(utc(1, 5, 14), utc(1, 5, 15))  # an hour bar across the open
    assert CALENDAR.overlaps(utc(1, 5, 17), utc(1, 5, 18))  # the last before an early close
    assert not CALENDAR.overlaps(utc(1, 5, 18), utc(1, 5, 19))
    assert CALENDAR.overlaps(utc(1, 5, 5), utc(1, 6, 5))  # Friday's daily bar
    assert not CALENDAR.overlaps(utc(1, 6, 5), utc(1, 7, 5))  # Saturday's
    assert not CALENDAR.overlaps(utc(1, 4, 14), utc(1, 4, 15))  # before the calendar starts


def test_trading_days_are_new_york_dates() -> None:
    assert trading_day(utc(1, 3, 4, 59)) == date(2024, 1, 2)  # 23:59 in New York
    assert trading_day(utc(7, 3, 4)) == date(2024, 7, 3)  # midnight, summer time
    assert trading_day(datetime(2024, 1, 3, 1)) == date(2024, 1, 3)  # naive: exchange time
    assert day_start(date(2024, 1, 2)) == utc(1, 2, 5)
    assert day_start(date(2024, 7, 3)) == utc(7, 3, 4)
