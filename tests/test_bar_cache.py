"""Downloaded bars are cached locally with checksums, so research reruns offline."""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from trading.backtest.engine import build_feeds
from trading.cli import build_parser, config_from_args
from trading.config import BacktestConfig
from trading.errors import DataError
from trading.events.types import MarketDataEvent
from trading.market_data import yfinance_loader
from trading.market_data.cache import BarCache
from trading.market_data.calendar import NEW_YORK
from trading.market_data.yfinance_loader import YFinanceFeed

BARS = [
    MarketDataEvent(timestamp=datetime(2024, 1, 2), symbol="SPY", open=470.123456789012,
                    high=473.3, low=469.0000000001, close=472.65, volume=123_456_789),
    MarketDataEvent(timestamp=datetime(2024, 1, 3, 9, 30), symbol="SPY", open=0.1 + 0.2,
                    high=1e-7, low=3.0, close=1 / 3, volume=0),
]  # fmt: skip
KEY = ("SPY", "1d", "2024-01-01", "2024-01-05")


def _feed(tmp_path: Path, end: str = "2024-01-05") -> YFinanceFeed:
    return YFinanceFeed("SPY", "2024-01-01", end, cache=BarCache(tmp_path))


def _offline() -> Any:
    return patch.object(yfinance_loader.YFinanceFeed, "_download", side_effect=AssertionError)


def test_bars_come_back_exactly_as_they_were_stored(tmp_path: Path) -> None:
    cache = BarCache(tmp_path)
    assert cache.load(*KEY) is None
    path = cache.store(*KEY, BARS)
    assert path == tmp_path / "SPY_1d_2024-01-01_2024-01-05.csv"
    assert cache.load(*KEY) == BARS


def test_the_checksum_is_in_the_format_sha256sum_writes(tmp_path: Path) -> None:
    path = BarCache(tmp_path).store(*KEY, BARS)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    assert (tmp_path / f"{path.name}.sha256").read_text() == f"{digest}  {path.name}\n"
    assert path.read_text().splitlines()[:2] == [
        "date,open,high,low,close,volume",
        "2024-01-02 00:00:00,470.123456789012,473.3,469.0000000001,472.65,123456789",
    ]


@pytest.mark.skipif(sys.platform == "win32", reason="shasum is not on Windows")
def test_shasum_can_check_the_cache(tmp_path: Path) -> None:
    BarCache(tmp_path).store(*KEY, BARS)
    check = subprocess.run(["shasum", "-a", "256", "-c", "SPY_1d_2024-01-01_2024-01-05.csv.sha256"],
                           cwd=tmp_path, capture_output=True, text=True, check=False)  # fmt: skip
    assert check.returncode == 0, check.stdout + check.stderr


def test_a_changed_file_is_refused(tmp_path: Path) -> None:
    cache = BarCache(tmp_path)
    path = cache.store(*KEY, BARS)
    path.write_text(path.read_text().replace("472.65", "472.66"))
    with pytest.raises(DataError, match=r"does not match its checksum.*delete it to download"):
        cache.load(*KEY)


def test_a_file_without_a_checksum_is_refused(tmp_path: Path) -> None:
    cache = BarCache(tmp_path)
    path = cache.store(*KEY, BARS)
    (tmp_path / f"{path.name}.sha256").unlink()
    with pytest.raises(DataError, match="has no checksum file"):
        cache.load(*KEY)


def test_a_checksum_for_another_file_is_refused(tmp_path: Path) -> None:
    cache = BarCache(tmp_path)
    path = cache.store(*KEY, BARS)
    checksum = tmp_path / f"{path.name}.sha256"
    checksum.write_text(checksum.read_text().replace("SPY_", "QQQ_"))
    with pytest.raises(DataError, match="not a SHA-256 checksum of SPY_"):
        cache.load(*KEY)
    checksum.write_text(f"{'x' * 64}  {path.name}\n")
    with pytest.raises(DataError, match="not a SHA-256 checksum"):
        cache.load(*KEY)


def test_an_interrupted_write_leaves_nothing_to_load(tmp_path: Path) -> None:
    cache = BarCache(tmp_path)
    renamed: list[str] = []
    replace = os.replace  # the patch below replaces it on the os module itself

    def fails_second(src: str, dst: str) -> None:  # the disk fills up between the renames
        if renamed:
            raise OSError("disk full")
        renamed.append(str(dst))
        replace(src, dst)

    failing = patch("trading.market_data.cache.os.replace", fails_second)
    with failing, pytest.raises(OSError, match="disk full"):
        cache.store(*KEY, BARS)
    assert cache.load(*KEY) is None  # the checksum went in first: no file without one
    cache.store(*KEY, BARS)
    assert cache.load(*KEY) == BARS


def test_the_directory_is_created_when_the_first_file_is_stored(tmp_path: Path) -> None:
    cache = BarCache(tmp_path / "data" / "cache")
    cache.store(*KEY, BARS)
    assert cache.load(*KEY) == BARS


def test_unusual_symbols_make_safe_file_names(tmp_path: Path) -> None:
    cache = BarCache(tmp_path)
    assert cache.path("^GSPC", "1d", "2024-01-01", "2024-02-01").name == (
        "^GSPC_1d_2024-01-01_2024-02-01.csv"
    )
    assert cache.path("EURUSD=X", "1h", "a", "b").name == "EURUSD=X_1h_a_b.csv"
    assert cache.path("../BRK B", "1d", "a", "b").name == ".._BRK_B_1d_a_b.csv"


# --------------------------------------------------------------------------- with the feed


def test_the_first_run_downloads_and_later_runs_read_the_cache(tmp_path: Path) -> None:
    with patch.object(YFinanceFeed, "_download", return_value=iter(BARS)) as download:
        assert list(_feed(tmp_path)) == BARS
    download.assert_called_once()
    with _offline():
        assert list(_feed(tmp_path)) == BARS


def test_another_range_is_downloaded_again(tmp_path: Path) -> None:
    with patch.object(YFinanceFeed, "_download", side_effect=lambda: iter(BARS)) as download:
        list(_feed(tmp_path))
        list(_feed(tmp_path, end="2024-01-04"))
    assert download.call_count == 2
    assert len(list(tmp_path.glob("*.csv"))) == 2


def test_a_range_that_is_not_over_is_not_cached(tmp_path: Path) -> None:
    tomorrow = (date.today() + timedelta(days=2)).isoformat()
    with patch.object(YFinanceFeed, "_download", side_effect=lambda: iter(BARS)) as download:
        list(_feed(tmp_path, end=tomorrow))
        list(_feed(tmp_path, end=tomorrow))
    assert download.call_count == 2
    assert list(tmp_path.iterdir()) == []


def test_a_range_ending_today_in_new_york_is_over() -> None:
    today = datetime.now(NEW_YORK).date()
    assert yfinance_loader._over(today.isoformat())
    assert not yfinance_loader._over((today + timedelta(days=1)).isoformat())
    assert not yfinance_loader._over("not a date")


def test_without_a_cache_every_run_downloads(tmp_path: Path) -> None:
    feed = YFinanceFeed("SPY", "2024-01-01", "2024-01-05")
    with patch.object(YFinanceFeed, "_download", side_effect=lambda: iter(BARS)) as download:
        assert list(feed) == BARS
        list(feed)
    assert download.call_count == 2


# --------------------------------------------------------------------------- configuration


def test_the_config_and_the_cli_set_the_cache_directory(tmp_path: Path) -> None:
    cfg = BacktestConfig().with_overrides(
        {"simulation.data_source": "yfinance", "simulation.cache_dir": str(tmp_path)}
    )
    (feed,) = build_feeds(cfg)
    assert isinstance(feed, YFinanceFeed)
    assert feed.cache is not None
    assert feed.cache.directory == tmp_path
    (plain,) = build_feeds(cfg.with_overrides({"simulation.cache_dir": None}, skip_none=False))
    assert isinstance(plain, YFinanceFeed)
    assert plain.cache is None
    args = build_parser().parse_args(["--from", "2020-01-01", "--cache-dir", str(tmp_path)])
    assert config_from_args(args).simulation.cache_dir == str(tmp_path)
