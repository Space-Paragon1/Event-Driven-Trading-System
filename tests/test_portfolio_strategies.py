"""Tests for cross-sectional strategies and the PortfolioStrategy base class."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime

import pytest

from tests.factories import Capture, bar, end_of_bar, publish_all
from trading.bus.event_bus import EventBus
from trading.config import StrategyConfig
from trading.events.types import Direction, MarketDataEvent, SignalEvent
from trading.signal.base import PortfolioStrategy, Signal
from trading.signal.buy_and_hold import BuyAndHoldStrategy
from trading.signal.pairs import PairsStrategy
from trading.signal.registry import build_strategy
from trading.signal.rotation import MomentumRotationStrategy

BUY, SELL, HOLD, EXIT = Direction.BUY, Direction.SELL, Direction.HOLD, Direction.EXIT


def _signals(strategy: object, *events: object) -> list[SignalEvent]:
    bus = EventBus()
    strategy.register(bus)  # type: ignore[attr-defined]
    cap = Capture(bus, SignalEvent)
    publish_all(bus, *events)
    return cap[SignalEvent]


def _slices(prices: Mapping[str, list[float]]) -> list[object]:
    """Bars for each symbol at each index, each slice followed by an end-of-bar."""
    n = len(next(iter(prices.values())))
    events: list[object] = []
    for i in range(n):
        events += [bar(px[i], i, symbol=sym) for sym, px in prices.items()]
        events.append(end_of_bar(i))
    return events


def _by_slice(signals: list[SignalEvent]) -> list[dict[str, Direction]]:
    out: dict[datetime, dict[str, Direction]] = {}
    for s in signals:
        out.setdefault(s.timestamp, {})[s.symbol] = s.direction
    return list(out.values())


# --------------------------------------------------------------------------- base class


def test_portfolio_strategy_fills_hold_for_unmentioned_symbols() -> None:
    class First(PortfolioStrategy):
        def on_slice(
            self, timestamp: datetime, bars: Mapping[str, MarketDataEvent]
        ) -> Mapping[str, Signal]:
            return {min(bars): (BUY, 3.0)}

    sigs = _signals(First(), *_slices({"B": [1.0], "A": [1.0]}))
    assert [(s.symbol, s.direction, s.strength) for s in sigs] == [("A", BUY, 1.0), ("B", HOLD, 0)]


def test_portfolio_strategy_rejects_signals_for_absent_symbols() -> None:
    class Rogue(PortfolioStrategy):
        def on_slice(
            self, timestamp: datetime, bars: Mapping[str, MarketDataEvent]
        ) -> Mapping[str, Signal]:
            return {"ZZZ": (BUY, 1.0)}

    with pytest.raises(ValueError, match="ZZZ"):
        _signals(Rogue(), *_slices({"A": [1.0]}))


def test_portfolio_strategy_ignores_empty_slices_and_requires_register() -> None:
    class Noop(PortfolioStrategy):
        def on_slice(
            self, timestamp: datetime, bars: Mapping[str, MarketDataEvent]
        ) -> Mapping[str, Signal]:
            return {}

    assert _signals(Noop(), end_of_bar()) == []
    with pytest.raises(RuntimeError, match="register"):
        Noop()._on_end_of_bar(end_of_bar())


# --------------------------------------------------------------------------- buy and hold


def test_buy_and_hold_buys_each_symbol_once() -> None:
    sigs = _signals(
        BuyAndHoldStrategy(),
        bar(1.0, 0, symbol="A"), bar(1.0, 0, symbol="B"), bar(1.0, 1, symbol="A"),
    )  # fmt: skip
    assert [(s.symbol, s.direction) for s in sigs] == [("A", BUY), ("B", BUY), ("A", HOLD)]


# --------------------------------------------------------------------------- rotation


def test_rotation_holds_the_leader_and_rebalances_on_schedule() -> None:
    prices = {
        "UP": [100.0, 101.0, 102.0, 103.0, 104.0, 105.0],
        "FLATISH": [100.0, 100.5, 101.0, 101.0, 101.0, 101.0],
        "LATE": [100.0, 100.0, 100.0, 100.0, 120.0, 130.0],
    }
    s = MomentumRotationStrategy(lookback=2, top_k=1, rebalance_every=2)
    slices = _by_slice(_signals(s, *_slices(prices)))
    # Warm-up (lookback + 1 bars), then rebalance at slices 2 and 4.
    assert slices[0] == slices[1] == {"UP": HOLD, "FLATISH": HOLD, "LATE": HOLD}
    assert slices[2] == {"UP": BUY, "FLATISH": EXIT, "LATE": EXIT}
    assert slices[3] == {"UP": HOLD, "FLATISH": HOLD, "LATE": HOLD}
    assert slices[4] == {"UP": EXIT, "FLATISH": EXIT, "LATE": BUY}


def test_rotation_goes_to_cash_when_everything_falls() -> None:
    prices = {"A": [100.0, 99.0, 98.0], "B": [100.0, 95.0, 90.0]}
    s = MomentumRotationStrategy(lookback=2, top_k=1, rebalance_every=1)
    assert _by_slice(_signals(s, *_slices(prices)))[2] == {"A": EXIT, "B": EXIT}
    assert s.momentum("A") == pytest.approx(-0.02)
    assert s.momentum("NOPE") is None


@pytest.mark.parametrize("kwargs", [{"lookback": 0}, {"top_k": 0}, {"rebalance_every": 0}])
def test_rotation_validates(kwargs: dict[str, int]) -> None:
    with pytest.raises(ValueError):  # noqa: PT011
        MomentumRotationStrategy(**kwargs)


# --------------------------------------------------------------------------- pairs


def _pair_prices() -> dict[str, list[float]]:
    """B drifts smoothly; A tracks it, then spikes rich, then converges back."""
    b = [100.0 + 0.5 * i + (0.3 if i % 2 else -0.3) for i in range(30)]
    a = [x * 1.0 + (0.2 if i % 3 else -0.2) for i, x in enumerate(b)]
    a[24] += 8.0  # A rich -> short A / buy B
    a[25] += 0.1  # back in line -> exit
    return {"A": a, "B": b}


def test_pairs_enters_on_divergence_and_exits_on_convergence() -> None:
    s = PairsStrategy("A", "B", lookback=20, entry_z=2.0, exit_z=0.5)
    slices = _by_slice(_signals(s, *_slices(_pair_prices())))
    entries = [i for i, sl in enumerate(slices) if sl == {"A": SELL, "B": BUY}]
    exits = [i for i, sl in enumerate(slices) if sl == {"A": EXIT, "B": EXIT}]
    assert entries == [24]
    assert exits
    assert exits[0] > 24
    assert all(sl == {"A": HOLD, "B": HOLD} for sl in slices[:19])  # warm-up


def test_pairs_long_spread_when_a_is_cheap() -> None:
    prices = _pair_prices()
    prices["A"][24] -= 16.0
    s = PairsStrategy("A", "B", lookback=20)
    slices = _by_slice(_signals(s, *_slices(prices)))
    assert slices[24] == {"A": BUY, "B": SELL}
    assert s.state in (0, 1)


def test_pairs_needs_both_legs_in_the_slice() -> None:
    s = PairsStrategy("A", "B", lookback=3)
    sigs = _signals(s, bar(1.0, 0, symbol="A"), end_of_bar(0))
    assert [x.direction for x in sigs] == [HOLD]
    assert s.zscore() is None


def test_pairs_flat_window_has_no_zscore() -> None:
    s = PairsStrategy("A", "B", lookback=3)
    _signals(s, *_slices({"A": [1.0] * 4, "B": [2.0] * 4}))
    assert s.zscore() is None


@pytest.mark.parametrize(
    ("args", "kwargs"),
    [(("A", "A"), {}), (("A", "B"), {"lookback": 2}), (("A", "B"), {"entry_z": 1, "exit_z": 1})],
)
def test_pairs_validates(args: tuple[str, str], kwargs: dict[str, float]) -> None:
    with pytest.raises(ValueError):  # noqa: PT011
        PairsStrategy(*args, **kwargs)  # type: ignore[arg-type]


def test_registry_builds_portfolio_strategies() -> None:
    rot = build_strategy(StrategyConfig(type="momentum_rotation", top_k=2), None, ["A", "B", "C"])
    assert isinstance(rot, MomentumRotationStrategy)
    assert rot.top_k == 2
    pairs = build_strategy(StrategyConfig(type="pairs"), None, ["KO", "PEP"])
    assert isinstance(pairs, PairsStrategy)
    assert (pairs.leg_a, pairs.leg_b) == ("KO", "PEP")
    assert isinstance(build_strategy(StrategyConfig(type="buy_and_hold")), BuyAndHoldStrategy)
