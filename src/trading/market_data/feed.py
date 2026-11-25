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

TRADING_DAYS_PER_YEAR = 252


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

    Prices follow ``dS/S = mu dt + sigma dW`` sampled once per business day,
    with a small overnight gap between the previous close and the next open.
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
        start:              Date of the first bar (rolled forward past weekends).
        correlation:        Weight of the shared market factor, in ``[0, 1)``.
        market_seed:        Seed of the shared market factor.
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
    ) -> None:
        if n_bars < 0:
            raise ValueError(f"n_bars must be non-negative, got {n_bars}")
        if start_price <= 0:
            raise ValueError(f"start_price must be positive, got {start_price}")
        if annual_volatility < 0:
            raise ValueError(f"annual_volatility must be non-negative, got {annual_volatility}")
        if not 0.0 <= correlation < 1.0:
            raise ValueError(f"correlation must be in [0, 1), got {correlation}")
        self.symbol = symbol
        self.n_bars = n_bars
        self.seed = seed
        self.start_price = start_price
        self.annual_drift = annual_drift
        self.annual_volatility = annual_volatility
        self.start = start
        self.correlation = correlation
        self.market_seed = market_seed

    def __iter__(self) -> Iterator[MarketDataEvent]:
        rng = random.Random(self.seed)
        market = random.Random(self.market_seed)
        w_market = math.sqrt(self.correlation)
        w_own = math.sqrt(1.0 - self.correlation)
        sigma = self.annual_volatility / math.sqrt(TRADING_DAYS_PER_YEAR)
        mu = self.annual_drift / TRADING_DAYS_PER_YEAR
        prev_close = self.start_price
        day = _roll_to_weekday(self.start)

        for _ in range(self.n_bars):
            open_ = round(prev_close * math.exp(rng.gauss(0.0, sigma * 0.25)), 2)
            shock = rng.gauss(0.0, sigma)
            if self.correlation:
                shock = sigma * (w_market * market.gauss(0.0, 1.0)) + w_own * shock
            close = round(open_ * math.exp(mu - 0.5 * sigma**2 + shock), 2)
            high = round(max(open_, close) * math.exp(abs(rng.gauss(0.0, sigma * 0.5))), 2)
            low = round(min(open_, close) * math.exp(-abs(rng.gauss(0.0, sigma * 0.5))), 2)
            volume = int(1_000_000 * math.exp(rng.gauss(0.0, 0.25)))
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
            day = _roll_to_weekday(day + timedelta(days=1))


def _roll_to_weekday(day: datetime) -> datetime:
    while day.weekday() >= 5:  # Saturday = 5, Sunday = 6
        day += timedelta(days=1)
    return day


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
