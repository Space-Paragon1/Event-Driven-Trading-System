"""A local cache of downloaded bars, with checksums, so research reruns offline."""

from __future__ import annotations

import csv
import hashlib
import logging
import os
import re
from collections.abc import Sequence
from pathlib import Path

from trading.errors import DataError
from trading.events.types import MarketDataEvent
from trading.market_data.csv_loader import CSVFeed

log = logging.getLogger(__name__)

_UNSAFE = re.compile(r"[^\w.^=-]")  # keeps ^GSPC, BRK-B, EURUSD=X, ES=F readable


class BarCache:
    """Downloaded bars kept as CSV files, each checked against a SHA-256 checksum.

    Each download is stored as one CSV named after the request,
    ``{symbol}_{interval}_{start}_{end}.csv``, in the format :class:`CSVFeed`
    reads, with floats written exactly. Beside it, ``{name}.csv.sha256`` holds its
    checksum as ``sha256sum`` writes it, so ``shasum -a 256 -c *.sha256`` in
    the directory checks the whole cache.

    A cached file is used only if it still matches its checksum. One that
    does not, or has no checksum, raises :class:`DataError` rather than
    being downloaded again, since data that changes under a study should be
    noticed, not replaced. Delete the file to download it again.

    Args:
        directory: Where the files go; created when the first is stored.
    """

    def __init__(self, directory: str | Path) -> None:
        self.directory = Path(directory)

    def path(self, symbol: str, interval: str, start: str, end: str) -> Path:
        """The file the bars for this request are, or would be, cached in."""
        name = "_".join(_UNSAFE.sub("_", part) for part in (symbol, interval, start, end))
        return self.directory / f"{name}.csv"

    def load(
        self, symbol: str, interval: str, start: str, end: str
    ) -> list[MarketDataEvent] | None:
        """The cached bars for this request, or ``None`` if there are none.

        Raises:
            DataError: if the cached file has no checksum or does not match it.
        """
        path = self.path(symbol, interval, start, end)
        if not path.exists():
            return None
        expected = _read_checksum(path)
        actual = _sha256(path)
        if actual != expected:
            raise DataError(
                f"{path}: the file does not match its checksum, so it changed after it was "
                f"cached (sha256 {actual[:12]}…, expected {expected[:12]}…); delete it to "
                "download it again"
            )
        bars = list(CSVFeed(path, symbol=symbol))
        log.info(
            "%s: %d bars from the cache (%s, sha256 %s…)", symbol, len(bars), path, actual[:12]
        )
        return bars

    def store(
        self, symbol: str, interval: str, start: str, end: str, bars: Sequence[MarketDataEvent]
    ) -> Path:
        """Cache *bars* for this request; the file they are in.

        The CSV is written under a temporary name and renamed into place
        after its checksum, so an interrupted write never leaves a cached
        file without one.
        """
        path = self.path(symbol, interval, start, end)
        self.directory.mkdir(parents=True, exist_ok=True)
        partial = path.with_name(path.name + ".partial")
        with partial.open("w", newline="") as fh:
            writer = csv.writer(fh, lineterminator="\n")
            writer.writerow(("date", "open", "high", "low", "close", "volume"))
            for b in bars:
                when = b.timestamp.strftime("%Y-%m-%d %H:%M:%S")
                writer.writerow((when, repr(b.open), repr(b.high), repr(b.low), repr(b.close),
                                 b.volume))  # fmt: skip
        digest = _sha256(partial)
        checksum = _checksum_path(path)
        checksum_partial = checksum.with_name(checksum.name + ".partial")
        checksum_partial.write_text(f"{digest}  {path.name}\n")
        os.replace(checksum_partial, checksum)
        os.replace(partial, path)
        log.info("%s: cached %d bars in %s (sha256 %s…)", symbol, len(bars), path, digest[:12])
        return path


def _checksum_path(path: Path) -> Path:
    return path.with_name(path.name + ".sha256")


def _read_checksum(path: Path) -> str:
    checksum = _checksum_path(path)
    try:
        line = checksum.read_text().strip()
    except FileNotFoundError:
        raise DataError(
            f"{path} has no checksum file ({checksum.name}); delete it to download it again"
        ) from None
    digest, _, name = line.partition("  ")
    if name != path.name or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise DataError(f"{checksum}: not a SHA-256 checksum of {path.name}")
    return digest


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()
