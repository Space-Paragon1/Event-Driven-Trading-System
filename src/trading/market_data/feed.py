"""Feed protocol and a reproducible synthetic data source."""

from __future__ import annotations

import heapq
import math
import random
from collections.abc import Iterable, Iterator, Sequence
from datetime import datetime, timedelta
from itertools import groupby
from typing import Protocol

from trading.errors import DataError
from trading.events.types import MarketDataEvent
from trading.market_data import nyse

TRADING_DAYS_PER_YEAR = 252
CALENDARS = ("nyse", "weekdays")  # the days synthetic bars fall on
_SESSION_HOURS = 6.5  # a regular session, 9:30 to 16:00
_EARLY_HOURS = 3.5  # a session that closes at 13:00


class Feed(Protocol):
    """A source of bars for one symbol, iterated in chronological order.

    Feeds do not touch the bus: the backtest engine pulls one bar at a time and
    lets the full event cascade settle before requesting the next. That is what
    keeps the simulation causal.
    """

    symbol: str

    def __iter__(self) -> Iterator[MarketDataEvent]: ...


class SyntheticFeed:
    """Daily OHLCV bars from a geometric Brownian motion.

    Prices follow ``dS/S = mu dt + sigma dW`` sampled once per trading day,
    with a small overnight gap between the previous close and the next open.
    By default the trading days are the New York Stock Exchange's: no bars
    on its holidays, and on its early-close days a session of 3.5 hours
    instead of 6.5, with drift, variance and volume to match.
    Fully deterministic for a given *seed*, which makes it ideal for tests and
    reproducible demos. It is not a model of any real instrument.

    Several feeds built with the same *market_seed* and a positive
    *correlation* share a common market factor: each day's shock is
    ``sqrt(rho) * market + sqrt(1 - rho) * idiosyncratic``, so any two such
    feeds have return correlation *rho*.

    Args:
        symbol:             Ticker to tag bars with.
        n_bars:             Number of bars to generate.
        seed:               RNG seed (``None`` = nondeterministic).
        start_price:        Price before the first bar.
        annual_drift:       Expected annual log-return ``mu``.
        annual_volatility:  Annualised volatility ``sigma``.
        start:              Date of the first bar (rolled forward to a trading day).
        correlation:        Weight of the shared market factor, in ``[0, 1)``.
        market_seed:        Seed of the shared market factor.
        calendar:           ``nyse``, or ``weekdays`` for a full session on every
                            weekday (the bars of earlier versions).
    """

    def __init__(
        self,
        symbol: str,
        n_bars: int = TRADING_DAYS_PER_YEAR,
        seed: int | None = None,
        start_price: float = 150.0,
        annual_drift: float = 0.08,
        annual_volatility: float = 0.25,
        start: datetime = datetime(2024, 1, 2),
        correlation: float = 0.0,
        market_seed: int | None = None,
        calendar: str = "nyse",
    ) -> None:
        if n_bars < 0:
            raise ValueError(f"n_bars must be non-negative, got {n_bars}")
        if start_price <= 0:
            raise ValueError(f"start_price must be positive, got {start_price}")
        if annual_volatility < 0:
            raise ValueError(f"annual_volatility must be non-negative, got {annual_volatility}")
        if not 0.0 <= correlation < 1.0:
            raise ValueError(f"correlation must be in [0, 1), got {correlation}")
        if calendar not in CALENDARS:
            raise ValueError(f"calendar must be one of {', '.join(CALENDARS)}, got {calendar!r}")
        self.symbol = symbol
        self.n_bars = n_bars
        self.seed = seed
        self.start_price = start_price
        self.annual_drift = annual_drift
        self.annual_volatility = annual_volatility
        self.start = start
        self.correlation = correlation
        self.market_seed = market_seed
        self.calendar = calendar

    def __iter__(self) -> Iterator[MarketDataEvent]:
        rng = random.Random(self.seed)
        market = random.Random(self.market_seed)
        w_market = math.sqrt(self.correlation)
        w_own = math.sqrt(1.0 - self.correlation)
        sigma = self.annual_volatility / math.sqrt(TRADING_DAYS_PER_YEAR)
        mu = self.annual_drift / TRADING_DAYS_PER_YEAR
        prev_close = self.start_price
        day = self._trading_day(self.start)

        for _ in range(self.n_bars):
            share = self._session_share(day)  # of a regular session's time
            s = sigma * math.sqrt(share)
            open_ = round(prev_close * math.exp(rng.gauss(0.0, sigma * 0.25)), 2)
            shock = rng.gauss(0.0, s)
            if self.correlation:
                shock = s * (w_market * market.gauss(0.0, 1.0)) + w_own * shock
            close = round(open_ * math.exp(mu * share - 0.5 * s**2 + shock), 2)
            high = round(max(open_, close) * math.exp(abs(rng.gauss(0.0, s * 0.5))), 2)
            low = round(min(open_, close) * math.exp(-abs(rng.gauss(0.0, s * 0.5))), 2)
            volume = int(1_000_000 * share * math.exp(rng.gauss(0.0, 0.25)))
            yield MarketDataEvent(
                symbol=self.symbol,
                timestamp=day,
                open=open_,
                high=high,
                low=max(low, 0.01),
                close=close,
                volume=volume,
            )
            prev_close = close
            day = self._trading_day(day + timedelta(days=1))

    def _trading_day(self, day: datetime) -> datetime:
        """*day*, or the next trading day, at the same time of day."""
        if self.calendar == "weekdays":
            while day.weekday() >= 5:  # Saturday = 5, Sunday = 6
                day += timedelta(days=1)
            return day
        return datetime.combine(nyse.next_trading_day(day.date()), day.timetz())

    def _session_share(self, day: datetime) -> float:
        if self.calendar == "nyse" and day.date() in nyse.early_closes(day.year):
            return _EARLY_HOURS / _SESSION_HOURS
        return 1.0


def merge_feeds(feeds: Sequence[Feed]) -> Iterator[tuple[datetime, list[MarketDataEvent]]]:
    """Merge per-symbol feeds into chronological time slices.

    Yields ``(timestamp, bars)`` with one bar per symbol that has data at that
    timestamp, in the order the feeds were given. A symbol missing from a
    slice (a holiday on its exchange, a late listing) is simply absent; its
    last price stays in effect downstream.

    Raises:
        ValueError: if two feeds share a symbol.
        DataError:  if a feed yields bars out of order or for another symbol.
    """
    symbols = [f.symbol for f in feeds]
    duplicates = sorted({s for s in symbols if symbols.count(s) > 1})
    if duplicates:
        raise ValueError(f"duplicate symbol(s) across feeds: {', '.join(duplicates)}")
    tagged = [_tagged(i, _checked(feed)) for i, feed in enumerate(feeds)]
    merged = heapq.merge(*tagged, key=lambda item: (item[0].timestamp, item[1]))
    for timestamp, group in groupby(merged, key=lambda item: item[0].timestamp):
        yield timestamp, [bar for bar, _ in group]


def _tagged(index: int, bars: Iterable[MarketDataEvent]) -> Iterator[tuple[MarketDataEvent, int]]:
    for bar in bars:
        yield bar, index


def _checked(feed: Feed) -> Iterator[MarketDataEvent]:
    previous: datetime | None = None
    for bar in feed:
        if bar.symbol != feed.symbol:
            raise DataError(f"feed for {feed.symbol} yielded a bar for {bar.symbol}")
        if previous is not None and bar.timestamp <= previous:
            raise DataError(
                f"{feed.symbol}: bars must be in ascending time order "
                f"({bar.timestamp.isoformat()} follows {previous.isoformat()})"
            )
        previous = bar.timestamp
        yield bar


class MemoryFeed:
    """A feed over bars already in memory.

    Research tools load data once (possibly from the network) and replay it
    many times; :meth:`window` cuts a time range without copying the source.

    Args:
        symbol: Ticker the bars belong to.
        bars:   Bars in ascending time order.
    """

    def __init__(self, symbol: str, bars: Sequence[MarketDataEvent]) -> None:
        self.symbol = symbol
        self.bars = tuple(bars)

    def __iter__(self) -> Iterator[MarketDataEvent]:
        return iter(self.bars)

    def __len__(self) -> int:
        return len(self.bars)

    @classmethod
    def load(cls, feed: Feed) -> MemoryFeed:
        """Read *feed* to the end and keep its bars."""
        return cls(feed.symbol, list(feed))

    def window(self, start: datetime | None = None, end: datetime | None = None) -> MemoryFeed:
        """Bars with ``start <= timestamp < end`` (either bound may be open)."""
        return MemoryFeed(
            self.symbol,
            [
                b
                for b in self.bars
                if (start is None or b.timestamp >= start) and (end is None or b.timestamp < end)
            ],
        )


def timeline(feeds: Iterable[MemoryFeed]) -> list[datetime]:
    """Sorted, de-duplicated timestamps across *feeds*."""
    return sorted({b.timestamp for f in feeds for b in f.bars})
