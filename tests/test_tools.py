"""The CI tools: the throughput benchmark and the coverage badge."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(f"tools_{name}", ROOT / "tools" / f"{name}.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


bench = _load("benchmark")
badges = _load("coverage_badge")


def _result(bps: int, commit: str | None = "0123456789", date: str = "2026-01-02") -> Any:
    out = {"bars": 100, "symbols": 1, "seconds": 0.5, "bars_per_second": bps, "python": "3.12.1",
           "date": date}  # fmt: skip
    return {**out, "commit": commit} if commit else out


# --------------------------------------------------------------------------- benchmark


def test_a_measurement_counts_every_bar() -> None:
    result = bench.measure(symbols=2, bars=60, repeats=2)
    assert (result["bars"], result["symbols"]) == (120, 2)
    assert result["seconds"] > 0
    assert result["bars_per_second"] == pytest.approx(120 / result["seconds"], rel=0.05)
    cfg = bench.config(4, 50)
    assert cfg.order_manager.percent_equity == 25.0
    assert cfg.risk.max_position is None
    assert not cfg.persistence.enabled


def test_the_fastest_run_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    ticks = iter([0.0, 3.0, 10.0, 11.0, 20.0, 22.0])  # runs of 3, 1 and 2 seconds
    monkeypatch.setattr(bench.time, "perf_counter", lambda: next(ticks))
    result = bench.measure(symbols=1, bars=30, repeats=3)
    assert (result["seconds"], result["bars_per_second"]) == (1.0, 30)


def test_a_fall_below_three_quarters_of_the_median_warns() -> None:
    history = [_result(v) for v in (100, 120, 80, 1000, 100)]  # median of the last ten: 100
    assert bench.regression(history, _result(75)) is None
    message = bench.regression(history, _result(74))
    assert message == "throughput fell to 74 bars/s, 74% of the recent median (100)"
    assert bench.regression(history[:2], _result(1)) is None  # too little history
    old = [_result(1_000_000)] * 11 + [_result(100)] * 10
    assert bench.regression(old, _result(80)) is None  # only the last ten count


def test_the_page_lists_the_latest_results_first() -> None:
    assert "No measurements yet." in bench.page([])
    history = [_result(i, date=f"d{i}") for i in range(1, 41)] + [_result(99, commit=None)]
    text = bench.page(history)
    assert "**Latest:** 99 bars a second (100 bars in 0.500 s, Python 3.12.1)." in text
    rows = [line for line in text.splitlines() if line.startswith("| d") or "| - |" in line]
    assert len(rows) == bench.SHOWN
    assert rows[0] == "| 2026-01-02 | - | 99 | 0.500 |"
    assert rows[1].startswith("| d40 | [`0123456`](https://github.com/")
    assert rows[-1].startswith("| d12 |")
    assert "last 30 runs" in text


def test_the_chart_scales_to_the_best_value() -> None:
    svg = bench.chart([50.0, 100.0], width=200, height=100)
    points = svg.split('points="')[1].split('"')[0].split()
    assert points == ["40.0,50.9", "160.0,41.8"]  # 20 px between the pads; the top is 110
    assert "100 bars/s at best, 50 at worst" in svg
    assert 'points="40.0,' in bench.chart([7.0])  # one value: no division by zero


def test_the_command_appends_to_the_history(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bench, "measure", lambda *a: _result(10, commit=None))
    history, page = tmp_path / "h.json", tmp_path / "page.md"
    history.write_text(json.dumps([_result(100)] * bench.KEEP))
    assert bench.main(["--history", str(history), "--page", str(page), "--commit", "f00"]) == 0
    saved = json.loads(history.read_text())
    assert len(saved) == bench.KEEP
    assert saved[-1]["commit"] == "f00"
    assert saved[-1]["bars_per_second"] == 10
    out = capsys.readouterr().out
    assert "100 bars in 0.500 s: 10 bars a second (best of 5)" in out
    assert "::warning title=Throughput::throughput fell to 10 bars/s" in out
    assert "**Latest:** 10 bars a second" in page.read_text()


def test_the_command_starts_a_history(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bench, "measure", lambda *a: _result(10, commit=None))
    history = tmp_path / "h.json"
    history.write_text("<html>not found</html>")  # what a missing page could return
    assert bench.main(["--history", str(history)]) == 0
    assert "ignoring" in capsys.readouterr().err
    assert len(json.loads(history.read_text())) == 1
    history.write_text('{"not": "a list"}')
    bench.main(["--history", str(history)])
    assert len(json.loads(history.read_text())) == 1
    assert bench.main([]) == 0  # no history, no page: measure and print only
    assert "warning" not in capsys.readouterr().out


# --------------------------------------------------------------------------- coverage badge


@pytest.mark.parametrize(
    ("percent", "color"),
    [(100, "brightgreen"), (95, "brightgreen"), (94.9, "green"), (90, "green"),
     (89.9, "yellowgreen"), (80, "yellowgreen"), (79.9, "yellow"), (70, "yellow"),
     (69.9, "red"), (0, "red")],
)  # fmt: skip
def test_the_badge_colour_follows_the_coverage(percent: float, color: str) -> None:
    assert badges.badge(percent) == {
        "schemaVersion": 1, "label": "coverage", "message": f"{percent:.1f}%", "color": color
    }  # fmt: skip


def test_the_badge_is_written_from_the_report(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    report, out = tmp_path / "coverage.json", tmp_path / "badge.json"
    report.write_text(json.dumps({"totals": {"percent_covered": 98.876}}))
    assert badges.main([str(report), str(out)]) == 0
    assert json.loads(out.read_text())["message"] == "98.9%"
    assert capsys.readouterr().out == "coverage 98.9%\n"
    assert badges.main([str(report)]) == 2
    assert "usage" in capsys.readouterr().err
