"""Tests for the command-line interface."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from trading import __version__
from trading.cli import EXIT_FAILURE, EXIT_OK, EXIT_USAGE, main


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


def test_version(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        main(["--version"])
    assert __version__ in capsys.readouterr().out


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
