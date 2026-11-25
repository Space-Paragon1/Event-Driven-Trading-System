"""Tests for SyntheticFeed."""

from __future__ import annotations

import itertools

import pytest

from trading.market_data.feed import SyntheticFeed


def test_emits_requested_number_of_bars() -> None:
    assert len(list(SyntheticFeed("TEST", n_bars=37, seed=0))) == 37


def test_symbol_attached() -> None:
    assert all(b.symbol == "MSFT" for b in SyntheticFeed("MSFT", n_bars=5, seed=1))


def test_deterministic_for_seed() -> None:
    assert list(SyntheticFeed("X", n_bars=50, seed=7)) == list(
        SyntheticFeed("X", n_bars=50, seed=7)
    )
    assert list(SyntheticFeed("X", n_bars=50, seed=7)) != list(
        SyntheticFeed("X", n_bars=50, seed=8)
    )


def test_iterating_twice_replays_the_same_bars() -> None:
    feed = SyntheticFeed("X", n_bars=20, seed=3)
    assert list(feed) == list(feed)


def test_ohlcv_constraints() -> None:
    for b in SyntheticFeed("TEST", n_bars=500, seed=99, annual_volatility=0.8):
        assert b.low <= min(b.open, b.close) <= max(b.open, b.close) <= b.high
        assert b.low > 0
        assert b.volume > 0


def test_timestamps_are_increasing_weekdays() -> None:
    stamps = [b.timestamp for b in SyntheticFeed("TEST", n_bars=30, seed=7)]
    assert stamps == sorted(set(stamps))
    assert all(t.weekday() < 5 for t in stamps)


def test_zero_volatility_follows_drift_deterministically() -> None:
    closes = [b.close for b in SyntheticFeed("X", n_bars=10, seed=1, annual_volatility=0.0)]
    assert closes == sorted(closes)  # positive drift, no noise


@pytest.mark.parametrize(
    "kwargs", [{"n_bars": -1}, {"start_price": 0.0}, {"annual_volatility": -0.1}]
)
def test_invalid_parameters_raise(kwargs: dict[str, float]) -> None:
    with pytest.raises(ValueError):  # noqa: PT011
        SyntheticFeed("X", **kwargs)  # type: ignore[arg-type]


# --------------------------------------------------------------------------- multi-symbol


def _returns(feed: SyntheticFeed) -> list[float]:
    closes = [b.close for b in feed]
    return [b / a - 1 for a, b in itertools.pairwise(closes)]


def test_shared_market_factor_correlates_feeds() -> None:
    import statistics

    a = SyntheticFeed("A", n_bars=1500, seed=1, correlation=0.8, market_seed=99)
    b = SyntheticFeed("B", n_bars=1500, seed=2, correlation=0.8, market_seed=99)
    rho = statistics.correlation(_returns(a), _returns(b))
    assert rho == pytest.approx(0.8, abs=0.08)
    independent = SyntheticFeed("B", n_bars=1500, seed=2, market_seed=99)
    assert abs(statistics.correlation(_returns(a), _returns(independent))) < 0.15


def test_zero_correlation_ignores_market_seed() -> None:
    assert list(SyntheticFeed("X", n_bars=30, seed=5)) == list(
        SyntheticFeed("X", n_bars=30, seed=5, market_seed=123)
    )


def test_invalid_correlation() -> None:
    with pytest.raises(ValueError, match="correlation"):
        SyntheticFeed("X", correlation=1.0)


def test_merge_feeds_groups_bars_by_timestamp() -> None:
    from tests.factories import bar
    from trading.market_data.feed import MemoryFeed, merge_feeds

    a = MemoryFeed("A", [bar(1.0, 0, symbol="A"), bar(1.0, 1, symbol="A"), bar(1.0, 3, symbol="A")])
    b = MemoryFeed("B", [bar(2.0, 1, symbol="B"), bar(2.0, 2, symbol="B")])
    slices = [(ts.day, [x.symbol for x in xs]) for ts, xs in merge_feeds([a, b])]
    assert slices == [(2, ["A"]), (3, ["A", "B"]), (4, ["B"]), (5, ["A"])]


def test_merge_feeds_rejects_bad_input() -> None:
    from tests.factories import bar
    from trading.errors import DataError
    from trading.market_data.feed import MemoryFeed, merge_feeds

    with pytest.raises(ValueError, match="duplicate"):
        list(merge_feeds([MemoryFeed("A", []), MemoryFeed("A", [])]))
    backwards = MemoryFeed("A", [bar(1.0, 1, symbol="A"), bar(1.0, 0, symbol="A")])
    with pytest.raises(DataError, match="ascending"):
        list(merge_feeds([backwards]))
    wrong = MemoryFeed("A", [bar(1.0, 0, symbol="Z")])
    with pytest.raises(DataError, match="yielded a bar for Z"):
        list(merge_feeds([wrong]))


def test_memory_feed_window_and_timeline() -> None:
    from tests.factories import bar, ts
    from trading.market_data.feed import MemoryFeed, timeline

    feed = MemoryFeed.load(MemoryFeed("A", [bar(1.0, i, symbol="A") for i in range(5)]))
    assert len(feed.window(ts(1), ts(3))) == 2
    assert len(feed.window(start=ts(3))) == 2
    assert len(feed.window(end=ts(1))) == 1
    other = MemoryFeed("B", [bar(1.0, 7, symbol="B")])
    assert timeline([feed, other]) == [ts(i) for i in (0, 1, 2, 3, 4, 7)]


def test_market_state_tracks_close_and_atr() -> None:
    from tests.factories import bar
    from trading.bus.event_bus import EventBus
    from trading.market_data.state import MarketState

    state = MarketState(atr_periods=[2])
    bus = EventBus()
    state.register(bus)
    for i in range(3):
        bus.publish(bar(100.0 + i, i, high=102.0 + i, low=99.0 + i))
    bus.run()
    assert state.last_close("AAPL") == 102.0
    assert state.atr("AAPL", 2) == pytest.approx(3.0)
    assert state.atr("MSFT", 2) is None
    assert state.symbols == ["AAPL"]
    with pytest.raises(KeyError, match="not tracked"):
        state.atr("AAPL", 14)
    with pytest.raises(ValueError, match="ATR period"):
        MarketState(atr_periods=[0])
