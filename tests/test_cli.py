"""Tests for the command-line interface."""

from __future__ import annotations

import dataclasses
import json
import os
import sqlite3
import tomllib
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from tests.fake_broker import FakeBroker, daily_bars
from tests.webhook_server import serve_webhook
from trading import __version__
from trading.cli import EXIT_FAILURE, EXIT_OK, EXIT_USAGE, main


@pytest.fixture(autouse=True)
def _clean_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Settings from the developer's environment never reach these tests."""
    monkeypatch.delenv("TRADING_ALERT_WEBHOOK", raising=False)
    monkeypatch.delenv("TRADING_LOG_FORMAT", raising=False)


def test_default_run_prints_report(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--no-db", "--bars", "60", "-q"]) == EXIT_OK
    out = capsys.readouterr().out
    assert "PERFORMANCE REPORT" in out
    assert "ma_crossover" in out


def test_json_output_is_clean_and_parseable(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--no-db", "--bars", "60", "--strategy", "rsi", "--json"]) == EXIT_OK
    out, err = capsys.readouterr()
    data = json.loads(out)  # logs go to stderr, so stdout is pure JSON
    assert data["strategy"] == "rsi"
    assert data["metrics"]["n_bars"] == 60
    assert "[" not in out.splitlines()[0]
    assert err is not None


def test_ticks_alias_still_works(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--no-db", "--ticks", "40", "--json", "-q"]) == EXIT_OK
    assert json.loads(capsys.readouterr().out)["metrics"]["n_bars"] == 40


def test_config_file_and_overrides(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cfg = tmp_path / "c.yaml"
    cfg.write_text("simulation:\n  symbol: MSFT\n  n_bars: 50\nstrategy:\n  type: random\n")
    assert main(["--config", str(cfg), "--no-db", "--json", "--symbol", "NVDA", "-q"]) == EXIT_OK
    data = json.loads(capsys.readouterr().out)
    assert (data["symbols"], data["strategy"], data["metrics"]["n_bars"]) == (
        ["NVDA"], "random", 50,
    )  # fmt: skip


def test_csv_flag_implies_csv_source(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "p.csv"
    path.write_text("date,open,high,low,close,volume\n2024-01-02,1,1,1,1,1\n2024-01-03,1,1,1,1,1\n")
    assert main(["--csv", str(path), "--no-db", "--json", "-q"]) == EXIT_OK
    assert json.loads(capsys.readouterr().out)["data_source"] == "csv"


def test_db_path_flag(tmp_path: Path) -> None:
    db = tmp_path / "out.db"
    assert main(["--bars", "30", "--db", str(db), "-q"]) == EXIT_OK
    assert db.exists()


def test_save_chart(tmp_path: Path) -> None:
    pytest.importorskip("matplotlib")
    out = tmp_path / "chart.png"
    assert main(["--no-db", "--bars", "60", "--save-chart", str(out), "-q"]) == EXIT_OK
    assert out.stat().st_size > 10_000


def test_config_error_exits_with_usage_code(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = tmp_path / "c.yaml"
    cfg.write_text("strategy:\n  type: momentum\n")
    assert main(["--config", str(cfg)]) == EXIT_USAGE
    assert "unknown strategy 'momentum'" in capsys.readouterr().err


def test_data_error_exits_with_failure_code(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["--csv", str(tmp_path / "missing.csv"), "--no-db"]) == EXIT_FAILURE
    assert "cannot open" in capsys.readouterr().err


def test_invalid_choice_is_rejected_by_argparse() -> None:
    with pytest.raises(SystemExit) as exc:
        main(["--strategy", "nope"])
    assert exc.value.code == EXIT_USAGE


def test_log_format_comes_from_the_environment(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("TRADING_LOG_FORMAT", "json")
    assert main(["--no-db", "--bars", "40", "-v"]) == EXIT_OK
    lines = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    bar = next(line for line in lines if line.get("event") == "market_data")
    assert {"symbol", "timestamp", "open", "close", "volume"} <= bar.keys()

    assert main(["--no-db", "--bars", "40", "-v", "--log-format", "text"]) == EXIT_OK
    assert not capsys.readouterr().err.startswith("{")  # the option wins


def test_an_unknown_log_format_in_the_environment_is_a_usage_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("TRADING_LOG_FORMAT", "xml")
    with pytest.raises(SystemExit) as info:
        main(["--no-db", "--bars", "40"])
    assert info.value.code == EXIT_USAGE
    assert "TRADING_LOG_FORMAT must be one of text, json" in capsys.readouterr().err


def test_version(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        main(["--version"])
    assert capsys.readouterr().out.strip() == f"trading {__version__}"


def test_package_metadata_matches_the_code() -> None:
    pyproject = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text())
    project = pyproject["project"]
    assert project["version"] == __version__
    # `trading-backtest` was the command's name before 0.3.0 and stays as an alias.
    assert project["scripts"] == {
        "trading": "trading.cli:main",
        "trading-backtest": "trading.cli:main",
    }


# --------------------------------------------------------------------------- trading flags


def test_trading_flags_reach_the_config() -> None:
    from trading.cli import build_parser, config_from_args

    args = build_parser().parse_args(
        ["--symbols", "SPY,QQQ", "--sizing", "percent", "--percent", "40", "--allow-short",
         "--stop-loss", "5", "--take-profit", "12", "--no-db"]
    )  # fmt: skip
    cfg = config_from_args(args)
    assert cfg.simulation.symbols == ("SPY", "QQQ")
    assert (cfg.order_manager.sizing, cfg.order_manager.percent_equity) == ("percent", 40)
    assert cfg.order_manager.allow_short
    assert (cfg.exits.stop_loss_pct, cfg.exits.take_profit_pct) == (5, 12)
    assert not cfg.persistence.enabled
    # Flags left out keep the config's values.
    assert not config_from_args(build_parser().parse_args([])).order_manager.allow_short


def test_multi_symbol_run(capsys: pytest.CaptureFixture[str]) -> None:
    argv = ["run", "--symbols", "AAA,BBB,CCC", "--strategy", "momentum_rotation",
            "--sizing", "percent", "--percent", "30", "--bars", "120",
            "--no-db", "--json", "-q"]  # fmt: skip
    assert main(argv) == EXIT_OK
    data = json.loads(capsys.readouterr().out)
    assert data["symbols"] == ["AAA", "BBB", "CCC"]
    assert [s["symbol"] for s in data["by_symbol"]] == ["AAA", "BBB", "CCC"]


def test_keyboard_interrupt(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from trading.cli import EXIT_INTERRUPTED

    def interrupted(self: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr("trading.cli.BacktestEngine.run", interrupted)
    assert main(["--no-db", "-q"]) == EXIT_INTERRUPTED
    assert "interrupted" in capsys.readouterr().err


# --------------------------------------------------------------------------- research commands

SWEEP = ["--bars", "300", "--seed", "4", "--param", "strategy.fast_period=5,10",
         "--param", "strategy.slow_period=20,40", "-j", "1"]  # fmt: skip


def test_sweep_command(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db = tmp_path / "s.db"
    assert main(["sweep", *SWEEP, "--db", str(db), "-q"]) == EXIT_OK
    out = capsys.readouterr().out
    assert "Sweep: 4 combinations, ranked by sharpe_ratio  (stored as " in out
    assert "Best: --param strategy.fast_period=" in out
    assert "walk-forward" in out
    assert db.exists()


def test_sweep_command_json_and_skipped(capsys: pytest.CaptureFixture[str]) -> None:
    argv = ["sweep", "--bars", "200", "--param", "strategy.fast_period=10,30",
            "--param", "strategy.slow_period=20", "--metric", "total_return_pct",
            "--no-db", "--json", "-j", "1"]  # fmt: skip
    assert main(argv) == EXIT_OK
    data = json.loads(capsys.readouterr().out)
    assert data["sweep_id"] is None
    assert data["metric"] == "total_return_pct"
    assert [r["error"] is None for r in data["runs"]] == [True, False]


def test_sweep_text_lists_skipped(capsys: pytest.CaptureFixture[str]) -> None:
    argv = ["sweep", "--bars", "200", "--param", "strategy.fast_period=10,30",
            "--param", "strategy.slow_period=20", "--no-db", "-q", "-j", "1"]  # fmt: skip
    assert main(argv) == EXIT_OK
    assert "Skipped 1: invalid: strategy.fast_period" in capsys.readouterr().out


def test_sweep_with_nothing_valid(capsys: pytest.CaptureFixture[str]) -> None:
    argv = ["sweep", "--bars", "100", "--param", "strategy.fast_period=30",
            "--param", "strategy.slow_period=20", "--no-db", "-q"]  # fmt: skip
    assert main(argv) == EXIT_OK
    assert "Best:" not in capsys.readouterr().out


def test_walk_forward_command(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db = tmp_path / "w.db"
    argv = ["walk-forward", *SWEEP, "--train", "150", "--test", "75", "--db", str(db), "-q"]
    assert main(argv) == EXIT_OK
    out = capsys.readouterr().out
    assert "Walk-forward: 2 folds (rolling, train 150 / test 75 bars)" in out
    assert "Out-of-sample (test windows chained):" in out
    assert "Walk-forward efficiency" in out

    assert main(["runs", "--db", str(db)]) == EXIT_OK
    assert "walk_forward" in capsys.readouterr().out
    assert main(["runs", "--db", str(db), "--json"]) == EXIT_OK
    (row,) = json.loads(capsys.readouterr().out)
    assert row["kind"] == "walk_forward"


def test_walk_forward_command_json(capsys: pytest.CaptureFixture[str]) -> None:
    argv = ["walk-forward", *SWEEP, "--train", "100", "--test", "100", "--anchored",
            "--no-db", "--json"]  # fmt: skip
    assert main(argv) == EXIT_OK
    data = json.loads(capsys.readouterr().out)
    assert data["anchored"]
    assert len(data["folds"]) == 2
    assert data["out_of_sample"]["n_bars"] == 200


def test_walk_forward_requires_windows() -> None:
    with pytest.raises(SystemExit) as exc:
        main(["walk-forward", "--param", "strategy.fast_period=5"])
    assert exc.value.code == EXIT_USAGE


@pytest.mark.parametrize(
    ("param", "message"),
    [
        ("fast_period=5", "expected section.key=values"),
        ("simulation.seed=1,2", "fixed for a whole sweep"),
        ("strategy.nope=1", "unknown parameter"),
    ],
)
def test_sweep_usage_errors(param: str, message: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["sweep", "--bars", "50", "--param", param, "--no-db"]) == EXIT_USAGE
    assert message in capsys.readouterr().err


def test_runs_command(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db = tmp_path / "r.db"
    assert main(["runs", "--db", str(db)]) == EXIT_FAILURE
    assert "no database" in capsys.readouterr().err

    assert main(["--bars", "30", "--db", str(db), "-q"]) == EXIT_OK
    capsys.readouterr()
    assert main(["runs", "--db", str(db)]) == EXIT_OK
    assert "backtest" in capsys.readouterr().out


def test_runs_command_on_empty_database(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from trading.persistence.schema import connect

    db = tmp_path / "e.db"
    connect(str(db)).close()
    assert main(["runs", "--db", str(db)]) == EXIT_OK
    assert "No runs stored yet." in capsys.readouterr().out


def test_progress_is_shown_on_a_terminal(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.stderr.isatty", lambda: True)
    assert main(["sweep", *SWEEP, "--no-db"]) == EXIT_OK
    assert "4/4 backtests" in capsys.readouterr().err


def test_build_parser_rejects_unknown_commands() -> None:
    from trading.cli import build_parser

    with pytest.raises(ValueError, match="unknown command"):
        build_parser("deploy")


# --------------------------------------------------------------------------- health


def _heartbeat(tmp_path: Path, age: float = 0.0, state: str = "running") -> Path:
    path = tmp_path / "heartbeat.json"
    path.write_text(json.dumps({"state": state, "stopped_by": None}))
    written = datetime.now(UTC).timestamp() - age
    os.utime(path, (written, written))
    return path


def _health_config(tmp_path: Path, path: Path, heartbeat_seconds: str = "60") -> Path:
    config = tmp_path / "paper.yaml"
    config.write_text(
        f"paper:\n  heartbeat_seconds: {heartbeat_seconds}\n  heartbeat_file: {path}\n"
        "  poll_seconds: 10\n"
    )
    return config


def test_health_reads_where_and_how_often_the_trader_beats_from_its_config(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _health_config(tmp_path, _heartbeat(tmp_path, age=120))  # 2 x 60 + 10 allowed
    assert main(["health", "--config", str(config)]) == EXIT_OK
    assert capsys.readouterr().out.startswith("healthy: running; the last heartbeat was 1")

    config = _health_config(tmp_path, _heartbeat(tmp_path, age=140))
    assert main(["health", "--config", str(config)]) == EXIT_FAILURE
    assert capsys.readouterr().out.startswith("unhealthy: the last heartbeat was 14")


def test_health_options_override_the_config(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    other = tmp_path / "other"
    other.mkdir()
    path = _heartbeat(other, age=500)
    config = _health_config(tmp_path, tmp_path / "missing.json")
    args = ["health", "--config", str(config), "--file", str(path), "--max-age", "600"]
    assert main(args) == EXIT_OK
    assert main(["health", "--file", str(path), "--max-age", "60"]) == EXIT_FAILURE
    assert main(["health", "--file", str(path)]) == EXIT_OK  # default: 2 x 300 + 60 = 660
    assert main(["health", "--file", str(_heartbeat(tmp_path, state="halted"))]) == EXIT_FAILURE
    assert "unhealthy: the trader is halted" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("args", "error"),
    [
        ([], "no heartbeat file: set paper.heartbeat_file in --config, or pass --file"),
        (["--file", "hb.json", "--max-age", "0"], "--max-age must be positive (got 0)"),
    ],
)
def test_health_needs_a_file_and_a_positive_age(
    args: list[str], error: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["health", *args]) == EXIT_USAGE
    assert error in capsys.readouterr().err


def test_health_needs_a_heartbeat_to_check(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _health_config(tmp_path, tmp_path / "hb.json", heartbeat_seconds="null")
    config.write_text("paper:\n  heartbeat_seconds: null\n")
    assert main(["health", "--config", str(config), "--file", "hb.json"]) == EXIT_USAGE
    assert "paper.heartbeat_seconds is null" in capsys.readouterr().err


# --------------------------------------------------------------------------- paper


@pytest.fixture
def paper_broker(monkeypatch: pytest.MonkeyPatch) -> FakeBroker:
    """Replace the Alpaca client with a fake serving ten completed daily SPY bars."""
    from trading.live.alpaca import AlpacaClient

    midnight = datetime.now(UTC).replace(hour=5, minute=0, second=0, microsecond=0)
    broker = FakeBroker(clock=lambda: datetime.now(UTC))
    broker.bars["SPY"] = daily_bars(
        [400.0 + i for i in range(10)], symbol="SPY", start=midnight - timedelta(days=11)
    )
    feeds: list[str] = []
    broker.feeds = feeds  # type: ignore[attr-defined]

    def from_env(cls: type[AlpacaClient], **kwargs: Any) -> FakeBroker:
        feeds.append(kwargs["data_feed"])
        return broker

    monkeypatch.setattr(AlpacaClient, "from_env", classmethod(from_env))
    return broker


def test_paper_command_runs_a_session(
    paper_broker: FakeBroker, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "paper.db"
    args = ["paper", "--symbols", "SPY", "--warmup", "3", "--iterations", "1", "--feed", "sip"]
    assert main([*args, "--db", str(db), "--json", "-q"]) == EXIT_OK
    data = json.loads(capsys.readouterr().out)
    assert (data["symbols"], data["timeframe"], data["dry_run"]) == (["SPY"], "1Day", False)
    assert (data["warmup_bars"], data["bars"], data["metrics"]) == (3, 0, None)
    assert paper_broker.feeds == ["sip"]  # type: ignore[attr-defined]
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT kind FROM runs").fetchall() == [("paper",)]


def test_a_halted_paper_session_exits_with_a_failure(
    paper_broker: FakeBroker, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    kill = tmp_path / "KILL"
    config = tmp_path / "paper.yaml"
    config.write_text(f"paper:\n  kill_switch: {kill}\npersistence:\n  enabled: false\n")
    from trading.live import trader

    class Trader(trader.PaperTrader):  # engages the kill switch instead of sleeping
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, sleep=lambda seconds: kill.touch(), **kwargs)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(trader, "PaperTrader", Trader)
        code = main(["paper", "--config", str(config), "--symbols", "SPY", "--warmup", "3"])
    assert code == EXIT_FAILURE
    assert "stopped by kill switch (HALTED)" in capsys.readouterr().out


def test_paper_logs_can_be_json(
    paper_broker: FakeBroker, capsys: pytest.CaptureFixture[str]
) -> None:
    args = ["paper", "--symbol", "SPY", "--dry-run", "--warmup", "3", "--iterations", "1"]
    assert main([*args, "--no-db", "--json", "--log-format", "json"]) == EXIT_OK
    out, err = capsys.readouterr()
    lines = [json.loads(line) for line in err.splitlines()]  # every line is a JSON object
    (beat,) = [line for line in lines if line.get("event") == "heartbeat"]
    assert (beat["state"], beat["run_id"]) == ("stopped", json.loads(out)["run_id"])
    assert {"time", "level", "logger", "message"} <= beat.keys()


def test_paper_sends_alerts_to_the_webhook_in_the_environment(
    paper_broker: FakeBroker, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    args = ["paper", "--symbol", "SPY", "--dry-run", "--warmup", "3", "--iterations", "1"]
    with serve_webhook() as server:
        monkeypatch.setenv("TRADING_ALERT_WEBHOOK", server.url)
        assert main([*args, "--no-db", "--json", "-q"]) == EXIT_OK
    run_id = json.loads(capsys.readouterr().out)["run_id"]
    texts = [post["text"] for post in server.posts]
    assert [text.split("] ")[0] for text in texts] == [f"[dry run {run_id}"] * 2
    assert "Session started: " in texts[0]
    assert "Session ended: stopped (max iterations)" in texts[1]


def test_paper_refuses_a_webhook_that_is_not_a_url(
    paper_broker: FakeBroker, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("TRADING_ALERT_WEBHOOK", "hooks.example.com/secret-token")
    assert main(["paper", "--symbol", "SPY", "--dry-run"]) == EXIT_USAGE
    err = capsys.readouterr().err
    assert "TRADING_ALERT_WEBHOOK must be an http:// or https:// URL" in err
    assert "secret-token" not in err


def test_paper_dry_run_prints_a_summary(
    paper_broker: FakeBroker, capsys: pytest.CaptureFixture[str]
) -> None:
    args = ["paper", "--symbol", "SPY", "--dry-run", "--warmup", "3", "--iterations", "1"]
    assert main([*args, "--no-db", "-q"]) == EXIT_OK
    out = capsys.readouterr().out
    assert "Paper session" in out
    assert "dry run (simulated fills)" in out
    assert paper_broker.submitted == []


def test_paper_options_reach_the_trader(
    paper_broker: FakeBroker, monkeypatch: pytest.MonkeyPatch
) -> None:
    import trading.live.trader as trader_module

    seen: dict[str, Any] = {}

    class Recorder(trader_module.PaperTrader):
        def __init__(self, config: Any, broker: Any, **kwargs: Any) -> None:
            seen.update(kwargs, config=config)
            super().__init__(config, broker, **kwargs)

    monkeypatch.setattr(trader_module, "PaperTrader", Recorder)
    args = ["paper", "--symbols", "SPY", "--timeframe", "15Min", "--poll", "7", "--warmup", "0"]
    args += ["--iterations", "1", "--strategy", "rsi", "--quantity", "5", "--no-db", "-q"]
    assert main(args) == EXIT_OK
    assert (seen["max_iterations"], seen["dry_run"]) == (1, False)
    config = seen["config"]
    paper = config.paper
    assert (paper.timeframe, paper.poll_seconds, paper.warmup_bars) == ("15Min", 7.0, 0)
    assert (config.strategy.type, config.order_manager.quantity) == ("rsi", 5)
    assert config.persistence.enabled is False


def test_paper_reads_its_config_section(
    paper_broker: FakeBroker, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "paper.yaml"
    path.write_text("simulation:\n  symbols: [SPY]\npaper:\n  warmup_bars: 4\n  feed: sip\n")
    db = tmp_path / "paper.db"
    args = ["paper", "--config", str(path), "--iterations", "1", "--db", str(db), "--json", "-q"]
    assert main(args) == EXIT_OK
    data = json.loads(capsys.readouterr().out)
    assert (data["symbols"], data["warmup_bars"]) == (["SPY"], 4)
    assert paper_broker.feeds == ["sip"]  # type: ignore[attr-defined]
    with closing(sqlite3.connect(db)) as conn:
        (stored,) = conn.execute("SELECT config_json FROM runs").fetchone()
    assert json.loads(stored)["paper"]["warmup_bars"] == 4

    # Options override the file.
    assert main([*args[:5], "--warmup", "2", "--feed", "iex", "--no-db", "--json", "-q"]) == 0
    assert json.loads(capsys.readouterr().out)["warmup_bars"] == 2
    assert paper_broker.feeds == ["sip", "iex"]  # type: ignore[attr-defined]


def test_paper_resume_continues_the_stored_session(
    paper_broker: FakeBroker, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "paper.db"
    args = ["paper", "--symbols", "SPY", "--warmup", "3", "--iterations", "1", "--db", str(db)]
    assert main([*args, "--json", "-q"]) == EXIT_OK
    first = json.loads(capsys.readouterr().out)["run_id"]
    assert main([*args, "--resume", "--json", "-q"]) == EXIT_OK
    assert json.loads(capsys.readouterr().out)["resumed_from"] == first


def test_paper_without_credentials_is_a_usage_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("APCA_API_KEY_ID", raising=False)
    monkeypatch.delenv("APCA_API_SECRET_KEY", raising=False)
    assert main(["paper", "--dry-run", "--no-db"]) == EXIT_USAGE
    assert "APCA_API_KEY_ID" in capsys.readouterr().err


def test_paper_refusal_is_reported(
    paper_broker: FakeBroker, capsys: pytest.CaptureFixture[str]
) -> None:
    paper_broker.account = dataclasses.replace(paper_broker.account, status="ACCOUNT_CLOSED")
    assert main(["paper", "--symbols", "SPY", "--no-db", "-q"]) == EXIT_FAILURE
    assert "cannot trade" in capsys.readouterr().err


def test_paper_rejects_backtest_data_options(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as info:
        main(["paper", "--bars", "100"])
    assert info.value.code == EXIT_USAGE
    assert "unrecognized arguments: --bars" in capsys.readouterr().err


def test_paper_help_explains_credentials(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as info:
        main(["paper", "--help"])
    assert info.value.code == EXIT_OK
    assert "APCA_API_KEY_ID" in capsys.readouterr().out
