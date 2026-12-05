"""Research studies: every strategy walked forward on the same data, written up as a report."""

from __future__ import annotations

import math
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import yaml

from trading.cli import main
from trading.errors import ConfigError
from trading.events.types import MarketDataEvent
from trading.market_data.cache import BarCache
from trading.metrics.bootstrap import Interval
from trading.research import study as study_module
from trading.research.study import Study, StudySpec, markdown, run_study, write_report

SPEC: dict[str, Any] = {
    "title": "A small study",
    "base": {
        "simulation": {"symbols": ["AAA", "BBB"], "n_bars": 420, "seed": 7},
        "order_manager": {"sizing": "percent", "percent_equity": 40.0},
        "metrics": {"bootstrap": 200},
        "persistence": {"enabled": False},
    },
    "walk_forward": {"train_bars": 150, "test_bars": 80},
    "strategies": {
        "buy_and_hold": {},
        "random": None,
        "fast": {"type": "ma_crossover", "grid": {"strategy.fast_period": [3, 5],
                                                    "strategy.slow_period": 20}},
        "pairs": {"overrides": {"order_manager.allow_short": True},
                  "grid": {"strategy.entry_z": [1.5, 2.0]}},
    },
}  # fmt: skip


@pytest.fixture(scope="module")
def study() -> Study:
    return run_study(StudySpec.from_dict(SPEC, source="study.yaml"))


def test_a_spec_describes_each_strategy() -> None:
    spec = StudySpec.from_dict(SPEC)
    assert [a.name for a in spec.arms] == ["buy_and_hold", "random", "fast", "pairs"]
    fast = spec.arms[2]
    assert fast.config.strategy.type == "ma_crossover"
    assert fast.grid.params == {"strategy.fast_period": [3, 5], "strategy.slow_period": [20]}
    assert spec.arms[0].grid.params == {"strategy.type": ["buy_and_hold"]}  # no grid: one run
    assert spec.arms[3].config.order_manager.allow_short
    assert not spec.arms[0].config.order_manager.allow_short
    assert (spec.train_bars, spec.test_bars, spec.metric, spec.anchored) == (
        150, 80, "sharpe_ratio", False
    )  # fmt: skip
    assert spec.title == "A small study"


def test_a_spec_reads_from_yaml(tmp_path: Path) -> None:
    path = tmp_path / "study.yaml"
    path.write_text(yaml.safe_dump(SPEC))
    spec = StudySpec.from_yaml(path)
    assert spec.source == str(path)
    assert len(spec.arms) == 4


@pytest.mark.parametrize(
    ("change", "message"),
    [({"colour": "blue"}, "study: unknown key"),
     ({"walk_forward": {"train_bars": 150}}, "walk_forward.test_bars: a positive number"),
     ({"walk_forward": {"train_bars": 150, "test_bars": 0}}, "walk_forward.test_bars"),
     ({"walk_forward": {"train_bars": 150, "test_bars": 80, "folds": 3}}, "walk_forward: unknown"),
     ({"strategies": {}}, "list at least one strategy"),
     ({"strategies": {"x": {"type": "ma_crossover", "params": {}}}}, "strategies.x: unknown"),
     ({"strategies": {"x": {"type": "nope"}}}, "unknown strategy"),
     ({"strategies": ["rsi"]}, "strategies: expected a mapping"),
     ({"base": {"risk": {"max_position": -1}}}, "risk.max_position")],
)  # fmt: skip
def test_bad_specs_are_refused(change: dict[str, Any], message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        StudySpec.from_dict({**SPEC, **change})
    with pytest.raises(ConfigError, match="a study must be a mapping"):
        StudySpec.from_dict(["not", "a", "mapping"])


def test_unreadable_files_are_refused(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="cannot read study"):
        StudySpec.from_yaml(tmp_path / "missing.yaml")
    bad = tmp_path / "bad.yaml"
    bad.write_text("title: [unclosed")
    with pytest.raises(ConfigError, match="invalid YAML"):
        StudySpec.from_yaml(bad)


def test_every_strategy_is_walked_forward_and_swept(study: Study) -> None:
    assert [r.arm.name for r in study.results] == ["buy_and_hold", "random", "fast", "pairs"]
    fast = study.results[2]
    assert len(fast.sweep.runs) == 2
    assert len(fast.walk_forward.folds) == (420 - 150) // 80
    assert fast.oos is fast.walk_forward.oos_report
    assert all(r.walk_forward.oos_confidence is not None for r in study.results)
    assert study.data == ()  # synthetic data: nothing downloaded


def test_the_report_holds_every_result(study: Study) -> None:
    text = markdown(study, chart="equity.png")
    assert text.startswith("# A small study\n")
    assert "by `trading study study.yaml`" in text
    for r in study.results:
        o = r.oos
        assert f"| `{r.arm.name}` | {o.cagr_pct:+.2f} % | {o.sharpe_ratio:.2f} |" in text
        assert f"### `{r.arm.name}`" in text
        assert r.walk_forward.table() in text
    assert "![Out-of-sample equity of every strategy](equity.png)" in text
    assert "- **`pairs`:** `order_manager.allow_short: true`." in text
    assert "- **`fast`:**" not in text  # only its strategy differs
    assert "## Caveats" in text
    assert "## Data" not in text
    assert "![" not in markdown(study)


def test_the_findings_compare_with_buy_and_hold(study: Study) -> None:
    text = markdown(study)
    bh = study.results[0].oos.sharpe_ratio
    assert f"- **Against buy and hold** (Sharpe ratio {bh:.2f} out of sample):" in text
    assert "- **Distinguishable from luck**" in text


def test_the_report_is_written_with_its_chart(study: Study, tmp_path: Path) -> None:
    pytest.importorskip("matplotlib")
    path = write_report(study, tmp_path / "out")
    assert path == tmp_path / "out" / "README.md"
    assert (tmp_path / "out" / "equity.png").stat().st_size > 1_000
    assert "(equity.png)" in path.read_text()


def test_downloads_are_listed_with_their_checksums(tmp_path: Path) -> None:
    spec = StudySpec.from_dict({**SPEC, "base": {
        "simulation": {"symbols": ["AAA"], "data_source": "yfinance", "start": "2020-01-01",
                       "end": "2021-01-01", "cache_dir": str(tmp_path)},
    }, "strategies": {"buy_and_hold": {}}})  # fmt: skip
    bars = [MarketDataEvent(timestamp=datetime(2020, 1, 2), symbol="AAA", open=1.0, high=1.0,
                            low=1.0, close=1.0, volume=1)]  # fmt: skip
    path = BarCache(tmp_path).store("AAA", "1d", "2020-01-01", "2021-01-01", bars)
    (data,) = study_module._data_files(spec)
    digest = (tmp_path / f"{path.name}.sha256").read_text().split()[0]
    assert (data.symbol, data.name, data.sha256) == ("AAA", path.name, digest)


def test_findings_name_what_lost_and_what_fitting_flattered(study: Study) -> None:
    worse = []
    for r in study.results:
        wf = replace(r.walk_forward, oos_report=replace(r.oos, total_return_pct=-5.0,
                                                         sharpe_ratio=-1.0))  # fmt: skip
        worse.append(replace(r, walk_forward=wf))
    lines = study_module._findings(replace(study, results=tuple(worse)))
    assert any(line.startswith("- **Lost money**") and "`fast`" in line for line in lines)
    assert any(line.startswith("- **Fitting flattered**") and "`fast`" in line for line in lines)
    assert study_module._findings(replace(study, results=())) == ["- Nothing stands out."]
    assert study_module._probability(math.nan) == "n/a"
    assert study_module._probability(0.995) == "> 0.99"
    assert study_module._probability(0.001) == "< 0.01"
    assert study_module._probability(0.5) == "0.50"


def test_the_study_command_writes_the_report(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    spec = {**SPEC, "strategies": {"buy_and_hold": {}}}
    path = tmp_path / "study.yaml"
    path.write_text(yaml.safe_dump(spec))
    assert main(["study", str(path), "--jobs", "1", "-q"]) == 0
    out = capsys.readouterr().out
    assert "A small study: out of sample, after costs" in out
    assert "buy_and_hold" in out
    assert (tmp_path / "README.md").exists()
    assert main(["study", str(tmp_path / "missing.yaml")]) == 2


def _with(result: Any, sharpe: float, low: float) -> Any:
    """*result* with an out-of-sample Sharpe ratio and the low end of its interval."""
    wf = result.walk_forward
    ci = replace(wf.oos_confidence, sharpe_ratio=Interval(low, low + 1.0))
    oos = replace(wf.oos_report, sharpe_ratio=sharpe)
    return replace(result, walk_forward=replace(wf, oos_report=oos, oos_confidence=ci))


def test_findings_name_what_beat_buy_and_hold_and_luck(study: Study) -> None:
    bh, rnd, fast, pairs = study.results
    results = (_with(bh, 0.5, -0.1), _with(rnd, 0.2, -0.3), _with(fast, 0.9, 0.2),
               _with(pairs, 0.7, 0.05))  # fmt: skip
    lines = study_module._findings(replace(study, results=results))
    assert lines[0] == (
        "- **Against buy and hold** (Sharpe ratio 0.50 out of sample): `fast` and `pairs` did "
        "better."
    )
    assert lines[1] == (
        "- **Distinguishable from luck** (95 % interval for the Sharpe ratio above zero): "
        "`fast` and `pairs`."
    )
    lucky = study_module._findings(
        replace(study, results=(_with(bh, 0.5, 0.0), _with(rnd, 0.6, -1)))
    )
    assert lucky[0].endswith("`random` did better.")
    assert lucky[1].endswith("none.")
    assert study_module._names(["a", "b", "c"]) == "`a`, `b` and `c`"


def test_a_study_loads_each_strategys_data_once(study: Study) -> None:
    spec = StudySpec.from_dict({**SPEC, "strategies": {"fast": SPEC["strategies"]["fast"]}})
    with patch("trading.research.sweep.load_feeds", side_effect=AssertionError("loaded again")):
        run_study(spec)


def test_synthetic_data_lists_no_files_even_with_a_cache(tmp_path: Path) -> None:
    spec = StudySpec.from_dict(
        {**SPEC, "base": {"simulation": {"symbols": ["AAA"], "cache_dir": str(tmp_path)}},
         "strategies": {"buy_and_hold": {}}}
    )  # fmt: skip
    sim = spec.arms[0].config.simulation
    bars = [MarketDataEvent(timestamp=datetime(2024, 1, 2), symbol="AAA", open=1.0, high=1.0,
                            low=1.0, close=1.0, volume=1)]  # fmt: skip
    BarCache(tmp_path).store("AAA", sim.interval, sim.start, sim.end, bars)
    assert study_module._data_files(spec) == ()
