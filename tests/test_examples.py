"""The examples in examples/ run, and their strategies do what they say."""

from __future__ import annotations

import functools
import importlib.util
from datetime import timedelta
from pathlib import Path
from types import ModuleType

import pytest

from tests.fake_broker import DAY0, FakeBroker, FakeClock, daily_bars
from trading.events.types import Direction, MarketDataEvent
from trading.live.trader import PaperTrader

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"


def _load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(f"example_{name}", EXAMPLES / f"{name}.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _bar(i: int, close: float) -> MarketDataEvent:
    return MarketDataEvent(timestamp=DAY0 + timedelta(days=i), symbol="X", open=close,
                           high=close, low=close, close=close, volume=1_000)  # fmt: skip


def test_the_breakout_buys_new_highs_and_exits_new_lows() -> None:
    strategy = _load("custom_strategy").Breakout(entry=3, exit=2)
    closes = [10, 11, 10, 11, 13, 11, 12, 12.5, 11.5]
    signals = [strategy.on_bar(_bar(i, c)) for i, c in enumerate(closes)]
    assert [d for d, _ in signals] == [
        Direction.HOLD, Direction.HOLD, Direction.HOLD,  # warming up: three bars of history
        Direction.HOLD,  # 11 only equals the high of the last three
        Direction.BUY,  # 13 > max(11, 10, 11)
        Direction.HOLD,  # 11 is not below min(11, 13)
        Direction.HOLD,
        Direction.HOLD,  # 12.5 beats the last two bars but not the last three (13)
        Direction.EXIT,  # 11.5 < min(12, 12.5), though not below 11 three bars back
    ]  # fmt: skip


def test_the_custom_strategy_example_compares_with_buy_and_hold(
    capsys: pytest.CaptureFixture[str],
) -> None:
    _load("custom_strategy").main()
    out = capsys.readouterr().out
    assert "PERFORMANCE REPORT" in out
    assert "\nbreakout " in out
    assert "\nbuy and hold " in out


def test_the_sweep_example_deflates_its_winner(capsys: pytest.CaptureFixture[str]) -> None:
    _load("sweep").main()
    out = capsys.readouterr().out
    assert "best of 18:" in out
    assert "probability the true Sharpe ratio is above zero:" in out


def test_the_walk_forward_example_reports_out_of_sample(capsys: pytest.CaptureFixture[str]) -> None:
    _load("walk_forward").main()
    out = capsys.readouterr().out
    assert "test window" in out
    assert "95 % confidence" in out
    assert "walk-forward efficiency" in out


def test_the_streak_fader_buys_losing_streaks_and_exits_on_a_gain() -> None:
    strategy = _load("paper_trading").FadeLosingStreaks(streak=2)
    signals = [strategy.on_bar(_bar(i, c)) for i, c in enumerate([10, 9, 8, 7, 7, 8, 7])]
    assert [d for d, _ in signals] == [
        Direction.HOLD, Direction.HOLD,  # warming up
        Direction.BUY,  # 10 > 9 > 8
        Direction.BUY,  # 9 > 8 > 7
        Direction.HOLD,  # flat: no streak, no gain
        Direction.EXIT,  # 7 -> 8
        Direction.HOLD,
    ]  # fmt: skip


def test_the_paper_example_needs_keys(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("APCA_API_KEY_ID", raising=False)
    monkeypatch.delenv("APCA_API_SECRET_KEY", raising=False)
    assert _load("paper_trading").main([]) == 2
    assert "Alpaca paper-trading keys not found" in capsys.readouterr().err


def test_the_paper_example_trades_a_dry_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    clock = FakeClock(DAY0 + timedelta(days=30.5))
    broker = FakeBroker(clock=clock)
    falling = [100.0 - i for i in range(40)]
    broker.bars = {s: daily_bars(falling, symbol=s) for s in ("SPY", "QQQ")}
    module = _load("paper_trading")
    monkeypatch.setattr(module.AlpacaClient, "from_env", lambda **_: broker)
    monkeypatch.setattr(module, "PaperTrader", functools.partial(
        PaperTrader, clock=clock, sleep=clock.sleep, run_id="example"))  # fmt: skip
    monkeypatch.chdir(tmp_path)  # the example's paper.db

    assert module.main(["--iterations", "2"]) == 0
    out = capsys.readouterr().out
    assert "Paper session example: fade_streaks on SPY, QQQ" in out
    assert broker.submitted == []  # a dry run sends nothing
    assert (tmp_path / "paper.db").exists()
