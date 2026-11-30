"""End-to-end tests for BacktestEngine: causality, accounting invariants and determinism."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from pathlib import Path

import pytest

from tests.factories import bar
from trading.backtest.engine import BacktestEngine, BacktestResult
from trading.bus.event_bus import EventBus
from trading.config import BacktestConfig
from trading.errors import DataError
from trading.events.types import (
    Direction,
    FillEvent,
    MarketDataEvent,
    OrderEvent,
    PortfolioUpdateEvent,
)
from trading.market_data.feed import MemoryFeed, SyntheticFeed
from trading.signal.base import PortfolioStrategy, Signal, Strategy


def _config(**overrides: object) -> BacktestConfig:
    base = {"persistence.enabled": False, "simulation.n_bars": 300, "simulation.seed": 7}
    return BacktestConfig().with_overrides({**base, **overrides})


def _run(**overrides: object) -> BacktestResult:
    return BacktestEngine(_config(**overrides)).run()


class _ListFeed(MemoryFeed):
    def __init__(self, bars: list[MarketDataEvent]) -> None:
        super().__init__(bars[0].symbol if bars else "AAPL", bars)


def SyntheticFeedFactory(n: int) -> MemoryFeed:
    return MemoryFeed.load(SyntheticFeed("AAPL", n_bars=n, seed=11))


class _Scripted(Strategy):
    """Emits a fixed direction on given bar indices; HOLD elsewhere."""

    name = "scripted"

    def __init__(self, script: dict[int, Direction]) -> None:
        super().__init__()
        self._script = script
        self._i = -1

    def on_bar(self, bar: MarketDataEvent) -> Signal:
        self._i += 1
        return self._script.get(self._i, Direction.HOLD), 1.0


class _Spy:
    """Records events of interest straight off the bus."""

    def __init__(self) -> None:
        self.bars: list[MarketDataEvent] = []
        self.orders: list[OrderEvent] = []
        self.fills: list[FillEvent] = []
        self.updates: list[PortfolioUpdateEvent] = []

    def register(self, bus: EventBus) -> None:
        bus.subscribe(MarketDataEvent, self.bars.append)
        bus.subscribe(OrderEvent, self.orders.append)
        bus.subscribe(FillEvent, self.fills.append)
        bus.subscribe(PortfolioUpdateEvent, self.updates.append)


@pytest.fixture
def spy(monkeypatch: pytest.MonkeyPatch) -> _Spy:
    """Attach a spy to every bus the engine creates."""
    spy = _Spy()
    original_init = EventBus.__init__

    def init(self: EventBus) -> None:
        original_init(self)
        spy.register(self)

    monkeypatch.setattr(EventBus, "__init__", init)
    return spy


# --------------------------------------------------------------------------- causality


def test_orders_fill_at_next_bar_open_not_final_price(spy: _Spy) -> None:
    """Regression: all bars used to be queued before any signal, so every order was
    priced off the *last* bar of the backtest."""
    closes = [100.0, 101.0, 102.0, 103.0, 104.0, 200.0]
    feed = _ListFeed([bar(c, i, open=c - 0.5) for i, c in enumerate(closes)])
    strategy = _Scripted({1: Direction.BUY, 3: Direction.SELL})
    cfg = _config(**{"execution.slippage_bps": 0.0})
    BacktestEngine(cfg, feed=feed, strategy=strategy).run()

    assert [o.price for o in spy.orders] == [101.0, 103.0]  # reference = that bar's close
    assert [(f.direction, f.fill_price) for f in spy.fills] == [
        (Direction.BUY, 101.5),  # bar 2 open
        (Direction.SELL, 103.5),  # bar 4 open
    ]


def test_no_fill_uses_information_from_its_own_signal_bar(spy: _Spy) -> None:
    _run(**{"strategy.type": "random"})
    orders = {o.order_id: o for o in spy.orders}
    assert spy.fills
    for f in spy.fills:
        assert f.timestamp > orders[f.order_id].timestamp


def test_strategy_never_sees_future_bars() -> None:
    seen_at_signal: list[int] = []

    class Peeker(Strategy):
        def __init__(self, feed_bars: list[MarketDataEvent]) -> None:
            super().__init__()
            self.count = 0

        def on_bar(self, bar: MarketDataEvent) -> Signal:
            self.count += 1
            seen_at_signal.append(self.count)
            return Direction.HOLD, 0.0

    bars = [bar(100.0 + i, i) for i in range(10)]
    BacktestEngine(_config(), feed=_ListFeed(bars), strategy=Peeker(bars)).run()
    assert seen_at_signal == list(range(1, 11))


# --------------------------------------------------------------------------- accounting


@pytest.mark.parametrize("strategy", ["ma_crossover", "rsi", "random"])
@pytest.mark.parametrize("allow_short", [False, True])
def test_equity_identity_and_one_snapshot_per_bar(
    spy: _Spy, strategy: str, allow_short: bool
) -> None:
    result = _run(**{"strategy.type": strategy, "order_manager.allow_short": allow_short})
    assert len(spy.updates) == len(spy.bars) == result.report.n_bars
    for update, b in zip(spy.updates, spy.bars, strict=True):
        assert update.timestamp == b.timestamp
        expected = update.cash + update.quantity(b.symbol) * b.close
        assert update.equity == pytest.approx(expected, abs=1e-4)


def test_cash_reconciles_with_fills(spy: _Spy) -> None:
    result = _run(**{"strategy.type": "random", "order_manager.allow_short": True})
    cash = result.config.portfolio.starting_cash
    for f in spy.fills:
        cash -= f.signed_quantity * f.fill_price + f.commission
    assert spy.updates[-1].cash == pytest.approx(cash, abs=1e-4)


def test_long_only_never_goes_short(spy: _Spy) -> None:
    _run(**{"strategy.type": "random", "order_manager.allow_short": False})
    assert min(u.quantity("AAPL") for u in spy.updates) >= 0


def test_position_limit_is_never_breached(spy: _Spy) -> None:
    _run(**{
        "strategy.type": "random",
        "order_manager.allow_short": True,
        "order_manager.quantity": 400,
        "risk.max_position": 300,
    })  # fmt: skip
    assert max(abs(u.quantity("AAPL")) for u in spy.updates) <= 300


def test_report_matches_result_series() -> None:
    result = _run()
    assert result.report.final_equity == pytest.approx(result.equity_curve[-1][1], abs=0.01)
    assert result.report.total_fills == len(result.fills)
    assert result.report.total_trades == len(result.trades)


# --------------------------------------------------------------------------- determinism & wiring


def test_runs_are_deterministic() -> None:
    a, b = _run(**{"strategy.type": "random"}), _run(**{"strategy.type": "random"})
    assert a.report == b.report
    assert a.fills == b.fills


def test_different_seeds_differ() -> None:
    assert _run(**{"simulation.seed": 1}).prices != _run(**{"simulation.seed": 2}).prices


def test_custom_strategy_can_be_injected() -> None:
    feed = _ListFeed([bar(100.0 + i, i) for i in range(5)])
    result = BacktestEngine(_config(), feed=feed, strategy=_Scripted({0: Direction.BUY})).run()
    assert result.strategy == "scripted"
    assert result.report.total_fills == 1


def test_empty_feed_raises() -> None:
    with pytest.raises(DataError, match="no bars"):
        BacktestEngine(_config(), feed=_ListFeed([])).run()


def test_csv_data_source(tmp_path: Path) -> None:
    path = tmp_path / "p.csv"
    rows = [f"2024-01-{d:02d},{100 + d},{101 + d},{99 + d},{100.5 + d},1000" for d in range(2, 30)]
    path.write_text("date,open,high,low,close,volume\n" + "\n".join(rows) + "\n")
    result = _run(**{"simulation.data_source": "csv", "simulation.csv_path": str(path)})
    assert result.report.n_bars == 28


def test_persistence_writes_one_run(tmp_path: Path) -> None:
    import sqlite3
    from contextlib import closing

    db = tmp_path / "runs.db"
    result = _run(**{"persistence.enabled": True, "persistence.db_path": str(db)})
    with closing(sqlite3.connect(db)) as conn:
        (run_id,) = conn.execute("SELECT run_id FROM runs").fetchone()
        n_updates = conn.execute("SELECT COUNT(*) FROM portfolio_updates").fetchone()[0]
    assert run_id == result.run_id
    assert n_updates == result.report.n_bars


def test_disabled_persistence_creates_no_file(tmp_path: Path) -> None:
    db = tmp_path / "nope.db"
    _run(**{"persistence.enabled": False, "persistence.db_path": str(db)})
    assert not db.exists()


def test_result_str_and_dict() -> None:
    result = _run()
    assert "AAPL" in str(result)
    assert "PERFORMANCE REPORT" in str(result)
    d = result.to_dict()
    assert d["symbols"] == ["AAPL"]
    assert d["strategy"] == "ma_crossover"
    assert "sharpe_ratio" in d["metrics"]


# --------------------------------------------------------------------------- multi-symbol


MULTI = {"simulation.symbols": "AAA,BBB,CCC", "simulation.correlation": 0.5}


def test_multi_symbol_equity_identity_and_one_snapshot_per_slice(spy: _Spy) -> None:
    result = _run(**MULTI, **{"strategy.type": "random", "order_manager.allow_short": True})
    assert result.symbols == ("AAA", "BBB", "CCC")
    assert len(spy.updates) == result.report.n_bars == 300
    assert len(spy.bars) == 900
    closes = {(b.symbol, b.timestamp): b.close for b in spy.bars}
    for u in spy.updates:
        value = sum(p.quantity * closes[(p.symbol, u.timestamp)] for p in u.positions)
        assert u.equity == pytest.approx(u.cash + value, abs=1e-3)


def test_symbol_stats_add_up_to_total_pnl() -> None:
    result = _run(**MULTI, **{"strategy.type": "random"})
    total = sum(s.net_pnl for s in result.symbol_stats)
    pnl = result.report.final_equity - result.report.starting_equity
    assert total == pytest.approx(pnl, abs=0.05)
    assert "Symbol" in str(result)
    assert [s["symbol"] for s in result.to_dict()["by_symbol"]] == ["AAA", "BBB", "CCC"]


def test_rotation_and_pairs_run_end_to_end() -> None:
    rotation = _run(**MULTI, **{
        "strategy.type": "momentum_rotation", "strategy.lookback": 20,
        "order_manager.sizing": "percent", "order_manager.percent_equity": 30.0,
        "risk.max_position": None,
    })  # fmt: skip
    assert rotation.strategy == "momentum_rotation"
    assert rotation.report.total_fills > 0
    pairs = _run(**{
        "simulation.symbols": "KO,PEP", "simulation.correlation": 0.9,
        "strategy.type": "pairs", "order_manager.allow_short": True,
    })  # fmt: skip
    assert {f.symbol for f in pairs.fills} == {"KO", "PEP"}


def test_symbol_missing_from_some_slices_keeps_its_last_mark(spy: _Spy) -> None:
    a = [bar(100.0 + i, i, symbol="A") for i in range(6)]
    b = [bar(50.0, i, symbol="B") for i in (0, 2, 4)]
    strategy = _Scripted({0: Direction.BUY})
    BacktestEngine(_config(), feeds=[_ListFeed(a), _ListFeed(b)], strategy=strategy).run()
    assert len(spy.updates) == 6
    assert all(len(u.positions) == 2 for u in spy.updates)
    assert spy.updates[1].positions[1].mark == 50.0  # B had no bar at slice 1


# --------------------------------------------------------------------------- warm-up


def _warm_run(script: dict[int, Direction], **overrides: object) -> BacktestResult:
    """Ten bars, the first four of them warm-up."""
    bars = [bar(100.0 + i, i, open=99.5 + i) for i in range(10)]
    return BacktestEngine(
        _config(**overrides),
        feed=_ListFeed(bars),
        strategy=_Scripted(script),
        warmup_until=bars[4].timestamp,
    ).run()


def test_warmup_slices_do_not_count(spy: _Spy) -> None:
    result = _warm_run({6: Direction.BUY})
    assert result.report.n_bars == 6
    assert [u.timestamp for u in spy.updates] == [bar(0.0, i).timestamp for i in range(4, 10)]
    assert [o.timestamp for o in spy.orders] == [bar(0.0, 6).timestamp]
    assert [f.timestamp for f in spy.fills] == [bar(0.0, 7).timestamp]


def test_last_warmup_signal_is_carried_into_trading(spy: _Spy) -> None:
    """A warm-up BUY puts the strategy in its position at the first traded bar."""
    result = _warm_run({1: Direction.BUY, 6: Direction.BUY}, **{"execution.slippage_bps": 0.0})
    # Ordered at the last warm-up bar's close, filled at the first traded bar's open.
    assert [(o.timestamp, o.quantity) for o in spy.orders] == [(bar(0.0, 3).timestamp, 100)]
    assert [(f.timestamp, f.fill_price) for f in spy.fills] == [(bar(0.0, 4).timestamp, 103.5)]
    assert result.symbol_stats[0].final_position == 100  # the second BUY adds nothing


@pytest.mark.parametrize(
    ("script", "expected"),
    [
        ({1: Direction.BUY, 2: Direction.SELL}, -100),  # the last signal wins
        ({1: Direction.SELL, 2: Direction.HOLD}, -100),  # HOLD does not replace it
        ({1: Direction.BUY, 3: Direction.EXIT}, 0),  # an EXIT carries a flat position
        ({}, 0),  # no actionable signal: nothing to carry
    ],
)
def test_carried_position_follows_the_last_actionable_signal(
    spy: _Spy, script: dict[int, Direction], expected: int
) -> None:
    result = _warm_run(script, **{"order_manager.allow_short": True})
    assert result.symbol_stats[0].final_position == expected
    assert len(spy.orders) == (1 if expected else 0)


def test_portfolio_strategies_carry_every_symbol(spy: _Spy) -> None:
    class LongTheLeader(PortfolioStrategy):
        name = "leader"

        def on_slice(
            self, timestamp: datetime, bars: Mapping[str, MarketDataEvent]
        ) -> Mapping[str, Signal]:
            if timestamp != bar(0.0, 1).timestamp:
                return {}
            best = max(bars, key=lambda s: bars[s].close)
            return {s: (Direction.BUY if s == best else Direction.EXIT, 1.0) for s in bars}

    a = [bar(100.0 + i, i, symbol="A") for i in range(6)]
    b = [bar(50.0, i, symbol="B") for i in range(6)]
    result = BacktestEngine(
        _config(),
        feeds=[_ListFeed(a), _ListFeed(b)],
        strategy=LongTheLeader(),
        warmup_until=a[3].timestamp,
    ).run()
    assert [(o.symbol, o.timestamp) for o in spy.orders] == [("A", a[2].timestamp)]
    assert {s.symbol: s.final_position for s in result.symbol_stats} == {"A": 100, "B": 0}


def test_buy_and_hold_is_invested_from_the_first_traded_bar() -> None:
    feed = SyntheticFeedFactory(120)
    start = feed.bars[60].timestamp
    result = BacktestEngine(
        _config(**{"strategy.type": "buy_and_hold"}), feed=feed, warmup_until=start
    ).run()
    assert [f.timestamp for f in result.fills] == [start]
    assert result.report.exposure_pct == 100.0


def test_warmup_primes_indicators() -> None:
    feed = SyntheticFeedFactory(300)
    cold = BacktestEngine(_config(), feed=feed.window(start=feed.bars[150].timestamp)).run()
    warm = BacktestEngine(_config(), feed=feed, warmup_until=feed.bars[150].timestamp).run()
    assert warm.report.n_bars == cold.report.n_bars == 150
    assert warm.fills
    assert not cold.fills or warm.fills[0].timestamp <= cold.fills[0].timestamp


def test_everything_in_warmup_raises() -> None:
    bars = [bar(100.0, i) for i in range(3)]
    with pytest.raises(DataError, match="no bars"):
        BacktestEngine(_config(), feed=_ListFeed(bars), warmup_until=bar(0.0, 99).timestamp).run()


# --------------------------------------------------------------------------- realism


def test_stop_loss_exits_are_wired_in() -> None:
    result = _run(**{"strategy.type": "buy_and_hold", "exits.stop_loss_pct": 3.0,
                     "simulation.annual_volatility": 0.6})  # fmt: skip
    assert len(result.fills) >= 2
    assert result.fills[1].order_id.startswith("X")  # the protective stop


def test_limit_entries_can_expire_unfilled() -> None:
    result = _run(**{"strategy.type": "random", "order_manager.order_type": "limit",
                     "order_manager.limit_offset_bps": 200.0})  # fmt: skip
    assert result.report.cancelled_orders > 0


def test_volume_cap_creates_partial_fills() -> None:
    bars = [bar(100.0, i, volume=1_000) for i in range(5)]
    result = BacktestEngine(
        _config(**{"execution.max_volume_pct": 10.0, "order_manager.quantity": 250}),
        feed=_ListFeed(bars),
        strategy=_Scripted({0: Direction.BUY}),
    ).run()
    assert [f.quantity for f in result.fills] == [100, 100, 50]


def test_percent_sizing_respects_gross_leverage_at_order_time() -> None:
    result = _run(**MULTI, **{
        "strategy.type": "buy_and_hold", "order_manager.sizing": "percent",
        "order_manager.percent_equity": 60.0, "risk.max_position": None,
        "risk.max_gross_leverage": 1.0,
    })  # fmt: skip
    assert result.report.risk_vetoes >= 1
    assert len({f.symbol for f in result.fills}) == 1


def test_feed_and_feeds_are_exclusive() -> None:
    with pytest.raises(ValueError, match="not both"):
        BacktestEngine(feed=_ListFeed([]), feeds=[_ListFeed([])])


def test_build_feeds_per_source(tmp_path: Path) -> None:
    from trading.backtest.engine import build_feeds
    from trading.market_data.csv_loader import CSVFeed
    from trading.market_data.yfinance_loader import YFinanceFeed

    yf = build_feeds(_config(**{"simulation.data_source": "yfinance", **MULTI}))
    assert [type(f) for f in yf] == [YFinanceFeed] * 3
    template = str(tmp_path / "{symbol}.csv")
    csv = build_feeds(
        _config(**{"simulation.data_source": "csv", **MULTI, "simulation.csv_path": template})
    )
    assert [str(f.path) for f in csv if isinstance(f, CSVFeed)][1].endswith("BBB.csv")
    unseeded = build_feeds(_config(**{"simulation.seed": None, **MULTI}))
    assert len({f.market_seed for f in unseeded}) == 1  # type: ignore[attr-defined]
