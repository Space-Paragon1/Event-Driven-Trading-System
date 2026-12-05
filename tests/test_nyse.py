"""The NYSE calendar worked out from rules, and synthetic bars that follow it."""

from __future__ import annotations

import hashlib
import math
from collections import Counter
from datetime import UTC, date, datetime

import pytest

from trading.backtest.engine import build_feeds
from trading.config import BacktestConfig
from trading.errors import ConfigError
from trading.market_data import nyse
from trading.market_data.calendar import MarketCalendar
from trading.market_data.feed import SyntheticFeed

# From the exchange's published calendar (as exchange_calendars' XNYS has it).
TRADING_DAYS = {
    2000: 252, 2001: 248, 2002: 252, 2003: 252, 2004: 252, 2005: 252, 2006: 251, 2007: 251,
    2008: 253, 2009: 252, 2010: 252, 2011: 252, 2012: 250, 2013: 252, 2014: 252, 2015: 252,
    2016: 252, 2017: 251, 2018: 251, 2019: 252, 2020: 253, 2021: 252, 2022: 251, 2023: 250,
    2024: 252, 2025: 250, 2026: 251, 2027: 251,
}  # fmt: skip
EARLY_CLOSES = {
    2000: ("07-03", "11-24"), 2001: ("07-03", "11-23", "12-24"),
    2002: ("07-05", "11-29", "12-24"), 2003: ("07-03", "11-28", "12-24", "12-26"),
    2004: ("11-26",), 2005: ("11-25",), 2006: ("07-03", "11-24"),
    2007: ("07-03", "11-23", "12-24"), 2008: ("07-03", "11-28", "12-24"),
    2009: ("11-27", "12-24"), 2010: ("11-26",), 2011: ("11-25",),
    2012: ("07-03", "11-23", "12-24"), 2013: ("07-03", "11-29", "12-24"),
    2014: ("07-03", "11-28", "12-24"), 2015: ("11-27", "12-24"), 2016: ("11-25",),
    2017: ("07-03", "11-24"), 2018: ("07-03", "11-23", "12-24"),
    2019: ("07-03", "11-29", "12-24"), 2020: ("11-27", "12-24"), 2021: ("11-26",),
    2022: ("11-25",), 2023: ("07-03", "11-24"), 2024: ("07-03", "11-29", "12-24"),
    2025: ("07-03", "11-28", "12-24"), 2026: ("11-27", "12-24"), 2027: ("11-26",),
}  # fmt: skip


# --------------------------------------------------------------------------- the calendar


def test_trading_days_per_year_match_the_exchanges_calendar() -> None:
    days = Counter(d.year for d in nyse.trading_days(date(2000, 1, 1), date(2027, 12, 31)))
    assert dict(days) == TRADING_DAYS


def test_every_trading_day_matches_the_exchanges_calendar() -> None:
    days = nyse.trading_days(date(2000, 1, 1), date(2027, 12, 31))
    digest = hashlib.sha256("\n".join(d.isoformat() for d in days).encode()).hexdigest()
    assert digest == "ec74c24c5c0198e0d84bed0465d368b0ec59b579932e970f3d6e48cb1aa21c99"


def test_memorial_day_is_the_last_monday_of_may() -> None:
    assert nyse.holidays(2021)[date(2021, 5, 31)] == "Memorial Day"  # May had five Mondays


def test_early_closes_match_the_exchanges_calendar() -> None:
    found = {y: tuple(d.strftime("%m-%d") for d in nyse.early_closes(y)) for y in TRADING_DAYS}
    assert found == EARLY_CLOSES


def test_the_holidays_of_2026() -> None:
    assert nyse.holidays(2026) == {
        date(2026, 1, 1): "New Year's Day",
        date(2026, 1, 19): "Martin Luther King Jr. Day",
        date(2026, 2, 16): "Washington's Birthday",
        date(2026, 4, 3): "Good Friday",
        date(2026, 5, 25): "Memorial Day",
        date(2026, 6, 19): "Juneteenth",
        date(2026, 7, 3): "Independence Day",  # a Saturday, so the Friday before
        date(2026, 9, 7): "Labor Day",
        date(2026, 11, 26): "Thanksgiving",
        date(2026, 12, 25): "Christmas",
    }


def test_new_years_day_on_a_saturday_is_not_observed() -> None:
    assert nyse.is_trading_day(date(2021, 12, 31))  # Friday; 2022 began on a Saturday
    assert "New Year's Day" not in nyse.holidays(2022).values()
    assert date(2023, 1, 2) in nyse.holidays(2023)  # a Sunday, so the Monday after


def test_juneteenth_is_a_holiday_from_2022() -> None:
    assert nyse.is_trading_day(date(2021, 6, 18))
    assert nyse.holidays(2022)[date(2022, 6, 20)] == "Juneteenth"  # a Sunday


def test_special_closures_are_holidays() -> None:
    assert nyse.holidays(2012)[date(2012, 10, 29)] == "Hurricane Sandy"
    assert not nyse.is_trading_day(date(2025, 1, 9))


def test_the_day_before_an_observed_independence_day_is_a_full_day() -> None:
    assert nyse.session(date(2026, 7, 2)).close == datetime(2026, 7, 2, 20, tzinfo=UTC)


@pytest.mark.parametrize(
    ("year", "easter"),
    [(2000, date(2000, 4, 23)), (2008, date(2008, 3, 23)), (2024, date(2024, 3, 31)),
     (2026, date(2026, 4, 5)), (2038, date(2038, 4, 25)), (2285, date(2285, 3, 22))],
)  # fmt: skip
def test_easter(year: int, easter: date) -> None:
    assert nyse.easter(year) == easter


def test_sessions_are_in_utc_across_daylight_saving() -> None:
    winter, summer, early = (
        nyse.session(date(2024, 1, 3)),
        nyse.session(date(2024, 7, 1)),
        nyse.session(date(2024, 12, 24)),
    )
    assert (winter.open, winter.close) == (
        datetime(2024, 1, 3, 14, 30, tzinfo=UTC), datetime(2024, 1, 3, 21, tzinfo=UTC)
    )  # fmt: skip
    assert (summer.open.hour, summer.close.hour) == (13, 20)
    assert early.close == datetime(2024, 12, 24, 18, tzinfo=UTC)  # 1 pm in New York


def test_there_is_no_session_on_a_holiday() -> None:
    with pytest.raises(ValueError, match="the exchange is closed on 2024-12-25"):
        nyse.session(date(2024, 12, 25))


def test_trading_days_run_from_start_to_end_inclusive() -> None:
    days = list(nyse.trading_days(date(2024, 12, 21), date(2024, 12, 31)))
    assert days == [date(2024, 12, d) for d in (23, 24, 26, 27, 30, 31)]
    assert nyse.next_trading_day(date(2024, 12, 25)) == date(2024, 12, 26)
    assert nyse.next_trading_day(date(2024, 12, 26)) == date(2024, 12, 26)


def test_sessions_make_a_market_calendar() -> None:
    calendar = MarketCalendar(nyse.sessions(date(2024, 11, 27), date(2024, 12, 2)))
    assert calendar.is_open(datetime(2024, 11, 29, 17, 59, tzinfo=UTC))
    assert not calendar.is_open(datetime(2024, 11, 29, 18, tzinfo=UTC))  # closed early
    assert calendar.next_open(datetime(2024, 11, 27, 22, tzinfo=UTC)) == datetime(
        2024, 11, 29, 14, 30, tzinfo=UTC
    )  # past Thanksgiving


# --------------------------------------------------------------------------- synthetic bars


def test_synthetic_bars_fall_on_trading_days() -> None:
    bars = list(SyntheticFeed("SPY", n_bars=252, seed=1, start=datetime(2024, 1, 1)))
    days = [b.timestamp.date() for b in bars]
    assert days == list(nyse.trading_days(date(2024, 1, 1), date(2024, 12, 31)))
    assert all(b.timestamp.time() == datetime.min.time() for b in bars)


def test_an_early_close_has_a_shorter_session() -> None:
    nyse_bars = list(SyntheticFeed("SPY", n_bars=200, seed=3))
    weekday_bars = list(SyntheticFeed("SPY", n_bars=200, seed=3, calendar="weekdays"))
    # Same random draws: the bars agree until the first early close (3 July 2024).
    k = next(i for i, b in enumerate(nyse_bars) if b.timestamp.date() == date(2024, 7, 3))
    assert [(b.open, b.close) for b in nyse_bars[:k]] == [
        (b.open, b.close) for b in weekday_bars[:k]
    ]
    early, full = nyse_bars[k], weekday_bars[k]
    share = 3.5 / 6.5
    assert early.open == full.open
    assert early.volume == pytest.approx(full.volume * share, abs=1)
    sigma, mu = 0.25 / math.sqrt(252), 0.08 / 252
    z_full = (math.log(full.close / full.open) - (mu - sigma**2 / 2)) / sigma
    s = sigma * math.sqrt(share)
    z_early = (math.log(early.close / early.open) - (mu * share - s**2 / 2)) / s
    assert z_early == pytest.approx(z_full, abs=0.01)  # the same shock, scaled down


def test_weekdays_reproduce_the_bars_of_earlier_versions() -> None:
    bars = list(SyntheticFeed("AAPL", n_bars=300, seed=7, market_seed=3, calendar="weekdays"))
    assert bars[-1].timestamp == datetime(2025, 2, 24)
    assert (bars[-1].open, bars[-1].close, bars[-1].volume) == (199.4, 196.41, 1_202_277)
    assert any(b.timestamp == datetime(2024, 1, 15) for b in bars)  # trades on holidays


def test_an_unknown_calendar_is_refused() -> None:
    with pytest.raises(ValueError, match="calendar must be one of nyse, weekdays"):
        SyntheticFeed("SPY", calendar="lse")
    with pytest.raises(ConfigError, match=r"simulation\.calendar"):
        BacktestConfig.from_dict({"simulation": {"calendar": "lse"}})


def test_the_config_picks_the_calendar() -> None:
    (feed,) = build_feeds(BacktestConfig().with_overrides({"simulation.calendar": "weekdays"}))
    assert isinstance(feed, SyntheticFeed)
    assert feed.calendar == "weekdays"
    (default,) = build_feeds(BacktestConfig())
    assert isinstance(default, SyntheticFeed)
    assert default.calendar == "nyse"
