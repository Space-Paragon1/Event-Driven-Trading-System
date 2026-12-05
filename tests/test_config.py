"""Tests for BacktestConfig parsing and validation."""

from __future__ import annotations

from pathlib import Path

import pytest

from trading.config import BacktestConfig
from trading.errors import ConfigError

DEFAULT_YAML = Path(__file__).resolve().parents[1] / "config" / "default.yaml"


def test_shipped_default_yaml_matches_builtin_defaults() -> None:
    """config/default.yaml documents the defaults; keep the two in sync."""
    assert BacktestConfig.from_yaml(DEFAULT_YAML) == BacktestConfig()


def test_empty_mapping_gives_defaults() -> None:
    assert BacktestConfig.from_dict({}) == BacktestConfig()
    assert BacktestConfig.from_dict(None) == BacktestConfig()


def test_partial_sections_keep_other_defaults() -> None:
    cfg = BacktestConfig.from_dict({"strategy": {"type": "rsi", "period": 10}})
    assert (cfg.strategy.type, cfg.strategy.period) == ("rsi", 10)
    assert cfg.strategy.overbought == 70.0
    assert cfg.risk == BacktestConfig().risk


def test_unknown_section_is_rejected_with_suggestion() -> None:
    with pytest.raises(ConfigError, match=r"'stratgy'.*did you mean 'strategy'"):
        BacktestConfig.from_dict({"stratgy": {}})


def test_unknown_key_is_rejected_with_suggestion() -> None:
    with pytest.raises(ConfigError, match=r"strategy\.fast_perod.*did you mean 'fast_period'"):
        BacktestConfig.from_dict({"strategy": {"fast_perod": 3}})


def test_key_in_wrong_section_is_rejected() -> None:
    with pytest.raises(ConfigError, match=r"unknown config key 'simulation\.slow_period'"):
        BacktestConfig.from_dict({"simulation": {"slow_period": 20}})


def test_renamed_key_gets_a_precise_hint() -> None:
    with pytest.raises(ConfigError, match=r"simulation\.n_ticks' was renamed to 'n_bars'"):
        BacktestConfig.from_dict({"simulation": {"n_ticks": 100}})


def test_unknown_strategy_is_rejected_not_silently_random() -> None:
    """Regression: an unknown strategy type used to fall back to the random strategy."""
    with pytest.raises(ConfigError, match=r"unknown strategy 'rsii'.*did you mean 'rsi'"):
        BacktestConfig.from_dict({"strategy": {"type": "rsii"}})


@pytest.mark.parametrize(
    ("data", "where"),
    [
        ({"simulation": {"n_bars": 0}}, "simulation.n_bars"),
        ({"simulation": {"data_source": "bloomberg"}}, "simulation.data_source"),
        ({"simulation": {"data_source": "csv"}}, "simulation.csv_path"),
        ({"strategy": {"fast_period": 30, "slow_period": 20}}, "strategy.fast_period"),
        ({"strategy": {"type": "rsi", "oversold": 80}}, "strategy.oversold"),
        ({"order_manager": {"quantity": -5}}, "order_manager.quantity"),
        ({"execution": {"slippage_bps": -1}}, "execution.slippage_bps"),
        ({"risk": {"max_drawdown_pct": 0}}, "risk.max_drawdown_pct"),
        ({"portfolio": {"starting_cash": 0}}, "portfolio.starting_cash"),
        ({"metrics": {"periods_per_year": 0}}, "metrics.periods_per_year"),
        ({"paper": {"timeframe": "2Min"}}, "paper.timeframe"),
        ({"paper": {"warmup_bars": -1}}, "paper.warmup_bars"),
        ({"paper": {"poll_seconds": 0}}, "paper.poll_seconds"),
        ({"paper": {"settle_seconds": -1}}, "paper.settle_seconds"),
        ({"paper": {"feed": "nasdaq"}}, "paper.feed"),
        ({"risk": {"max_daily_loss_pct": 0}}, "risk.max_daily_loss_pct"),
        ({"paper": {"max_orders_per_day": 0}}, "paper.max_orders_per_day"),
        ({"paper": {"kill_switch": ""}}, "paper.kill_switch"),
        ({"paper": {"heartbeat_seconds": 0}}, "paper.heartbeat_seconds"),
        ({"paper": {"heartbeat_file": ""}}, "paper.heartbeat_file"),
        ({"paper": {"heartbeat_seconds": None, "heartbeat_file": "hb"}}, "paper.heartbeat_file"),
        ({"paper": {"alert_on": ["fill", "trade"]}}, "paper.alert_on"),
    ],
)
def test_invalid_values_report_their_location(data: dict[str, object], where: str) -> None:
    with pytest.raises(ConfigError, match=where.replace(".", r"\.")):
        BacktestConfig.from_dict(data)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "data",
    [
        {"order_manager": {"quantity": "100"}},
        {"order_manager": {"quantity": 1.5}},
        {"order_manager": {"allow_short": "yes"}},
        {"risk": {"max_position": True}},
        {"simulation": "AAPL"},
    ],
)
def test_wrong_types_are_rejected(data: dict[str, object]) -> None:
    with pytest.raises(ConfigError):
        BacktestConfig.from_dict(data)  # type: ignore[arg-type]


def test_ints_are_accepted_for_floats_and_dates_for_strings(tmp_path: Path) -> None:
    path = tmp_path / "c.yaml"
    path.write_text("simulation:\n  start: 2023-01-01\nexecution:\n  slippage_bps: 2\n")
    cfg = BacktestConfig.from_yaml(path)
    assert cfg.simulation.start == "2023-01-01"
    assert cfg.execution.slippage_bps == 2.0


def test_with_overrides_validates_and_ignores_none() -> None:
    cfg = BacktestConfig().with_overrides({"strategy.type": "rsi", "simulation.symbol": None})
    assert cfg.strategy.type == "rsi"
    assert cfg.simulation.symbol == "AAPL"
    with pytest.raises(ConfigError):
        BacktestConfig().with_overrides({"strategy.type": "nope"})
    with pytest.raises(ConfigError, match="invalid override"):
        BacktestConfig().with_overrides({"strategy": "rsi"})


def test_round_trip_through_dict() -> None:
    cfg = BacktestConfig().with_overrides({"risk.max_position": 42})
    assert BacktestConfig.from_dict(cfg.to_dict()) == cfg


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({}, 252),
        ({"simulation.data_source": "yfinance", "simulation.interval": "1wk"}, 52),
        ({"simulation.data_source": "yfinance", "simulation.interval": "1h"}, 252 * 7),
        ({"metrics.periods_per_year": 12.0}, 12),
    ],
)
def test_periods_per_year(overrides: dict[str, object], expected: float) -> None:
    assert BacktestConfig().with_overrides(overrides).periods_per_year == expected


def test_bad_yaml_and_missing_file(tmp_path: Path) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_text("simulation: [unclosed\n")
    with pytest.raises(ConfigError, match="invalid YAML"):
        BacktestConfig.from_yaml(bad)
    with pytest.raises(ConfigError, match="cannot read"):
        BacktestConfig.from_yaml(tmp_path / "missing.yaml")
    top_level_list = tmp_path / "list.yaml"
    top_level_list.write_text("- 1\n")
    with pytest.raises(ConfigError, match="mapping"):
        BacktestConfig.from_yaml(top_level_list)


# ----------------------------------------------------------------- multi-symbol & new sections


def test_symbols_accept_list_string_and_legacy_alias() -> None:
    assert BacktestConfig.from_dict({"simulation": {"symbols": ["A", "B"]}}).simulation.symbols == (
        "A", "B",
    )  # fmt: skip
    cfg = BacktestConfig().with_overrides({"simulation.symbols": "A, B ,C"})
    assert cfg.simulation.symbols == ("A", "B", "C")
    assert cfg.simulation.symbol == "A"
    legacy = BacktestConfig.from_dict({"simulation": {"symbol": "MSFT"}})
    assert legacy.simulation.symbols == ("MSFT",)
    assert BacktestConfig().with_overrides({"simulation.symbol": "TSLA"}).simulation.symbols == (
        "TSLA",
    )  # fmt: skip


@pytest.mark.parametrize(
    ("section", "match"),
    [
        ({"symbols": []}, "at least one symbol"),
        ({"symbols": ["A", ""]}, "empty strings"),
        ({"symbols": ["A", "A"]}, "duplicate"),
        ({"symbols": [1, 2]}, "list of strings"),
        ({"symbols": "A", "symbol": "B"}, "not both"),
        ({"correlation": 1.0}, "correlation"),
        ({"data_source": "csv", "csv_path": "x.csv", "symbols": ["A", "B"]}, "{symbol}"),
    ],
)
def test_invalid_simulation_symbols(section: dict[str, object], match: str) -> None:
    with pytest.raises(ConfigError, match=match):
        BacktestConfig.from_dict({"simulation": section})


def test_csv_path_template_is_expanded() -> None:
    sim = BacktestConfig.from_dict(
        {"simulation": {"data_source": "csv", "csv_path": "d/{symbol}.csv", "symbols": "A,B"}}
    ).simulation
    assert sim.csv_path_for("B") == "d/B.csv"


@pytest.mark.parametrize(
    ("data", "match"),
    [
        ({"strategy": {"type": "pairs"}, "simulation": {"symbols": "A,B,C"}}, "exactly 2"),
        ({"strategy": {"type": "pairs"}, "simulation": {"symbols": "A,B"}}, "allow_short"),
        ({"strategy": {"type": "momentum_rotation"}}, "at least 2"),
        ({"strategy": {"type": "momentum_rotation", "top_k": 0}}, "top_k"),
        ({"strategy": {"type": "pairs", "exit_z": 3.0}}, "exit_z"),
        ({"order_manager": {"sizing": "kelly"}}, "sizing"),
        ({"order_manager": {"order_type": "stop"}}, "order_type"),
        ({"order_manager": {"time_in_force": "ioc"}}, "time_in_force"),
        ({"order_manager": {"percent_equity": 0}}, "percent_equity"),
        ({"execution": {"max_volume_pct": 0}}, "max_volume_pct"),
        ({"risk": {"max_gross_leverage": 0}}, "max_gross_leverage"),
        ({"risk": {"max_drawdown_pct": 0}}, "max_drawdown_pct"),
        ({"exits": {"stop_loss_pct": 5, "stop_loss_atr": 2}}, "not both"),
        ({"exits": {"take_profit_pct": 100}}, "take_profit_pct"),
    ],
)
def test_new_sections_validate(data: dict[str, object], match: str) -> None:
    with pytest.raises(ConfigError, match=match):
        BacktestConfig.from_dict(data)


def test_optional_limits_accept_null() -> None:
    cfg = BacktestConfig.from_dict(
        {"risk": {"max_position": None, "max_drawdown_pct": None, "max_gross_leverage": None}}
    )
    assert cfg.risk.max_position is None
    assert not cfg.exits.enabled
    assert BacktestConfig.from_dict({"exits": {"take_profit_pct": 5}}).exits.enabled


def test_paper_section_from_yaml(tmp_path: Path) -> None:
    path = tmp_path / "paper.yaml"
    path.write_text("paper:\n  timeframe: 15Min\n  warmup_bars: 50\n  feed: sip\n")
    paper = BacktestConfig.from_yaml(path).paper
    assert (paper.timeframe, paper.warmup_bars, paper.feed) == ("15Min", 50, "sip")
    assert paper.bar.total_seconds() == 15 * 60
    assert (paper.poll_seconds, paper.settle_seconds) == (None, 5.0)


def test_paper_typo_gets_a_suggestion() -> None:
    with pytest.raises(ConfigError, match=r"paper\.warmup.*did you mean 'warmup_bars'"):
        BacktestConfig.from_dict({"paper": {"warmup": 10}})


@pytest.mark.parametrize(
    ("paper", "poll", "max_age"),
    [
        ({}, 60.0, 660.0),  # daily bars: a minute between loops
        ({"timeframe": "1Min"}, 15.0, 615.0),  # a quarter of a bar
        ({"timeframe": "1Min", "poll_seconds": 2}, 2.0, 602.0),
        ({"timeframe": "1Hour", "heartbeat_seconds": 60}, 60.0, 180.0),
        ({"heartbeat_seconds": None}, 60.0, None),
    ],
)
def test_paper_timing_follows_the_bar_and_the_heartbeat(
    paper: dict[str, object], poll: float, max_age: float | None
) -> None:
    config = BacktestConfig.from_dict({"paper": paper})
    assert (config.paper.poll_interval, config.paper.heartbeat_max_age) == (poll, max_age)
