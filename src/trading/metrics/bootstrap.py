"""Bootstrap confidence intervals for the Sharpe ratio and the total return.

A backtest's Sharpe ratio is one draw from a noisy process: the same strategy
on another stretch of similar data would score differently. Resampling the
per-bar returns shows how differently. Returns are resampled in blocks (the
stationary bootstrap of Politis and Romano, 1994) so that volatility
clustering and other short-range dependence survive the resampling, which
plain resampling of single bars would destroy, understating the uncertainty.
"""

from __future__ import annotations

import math
import random
from collections.abc import Sequence
from dataclasses import dataclass

from trading.metrics import stats

DEFAULT_RESAMPLES = 2_000


@dataclass(frozen=True, slots=True)
class Interval:
    low: float
    high: float

    def __contains__(self, value: float) -> bool:
        return self.low <= value <= self.high


@dataclass(frozen=True, slots=True)
class ConfidenceIntervals:
    """Percentile intervals from a stationary bootstrap of per-bar returns."""

    confidence: float  # e.g. 0.95
    resamples: int
    block: int  # mean block length, in bars
    sharpe_ratio: Interval
    total_return_pct: Interval

    def to_dict(self) -> dict[str, float | int | list[float]]:
        return {
            "confidence": self.confidence,
            "resamples": self.resamples,
            "block": self.block,
            "sharpe_ratio": [self.sharpe_ratio.low, self.sharpe_ratio.high],
            "total_return_pct": [self.total_return_pct.low, self.total_return_pct.high],
        }

    def __str__(self) -> str:
        s, r = self.sharpe_ratio, self.total_return_pct
        return (
            f"{self.confidence * 100:g} % confidence (stationary bootstrap, "
            f"{self.resamples} resamples, mean block {self.block} bars)\n"
            f"  Sharpe ratio      {s.low:>9.3f}  to {s.high:>9.3f}\n"
            f"  Total return      {r.low:>+8.2f} %  to {r.high:>+8.2f} %\n"
        )


def bootstrap(
    equity: Sequence[float],
    periods_per_year: float,
    risk_free_rate: float = 0.0,
    *,
    resamples: int = DEFAULT_RESAMPLES,
    confidence: float = 0.95,
    block: int | None = None,
    seed: int = 0,
) -> ConfidenceIntervals:
    """Confidence intervals for the Sharpe ratio and total return of *equity*.

    Each resample draws as many per-bar returns as the curve has, in blocks
    of random length averaging *block* bars (``n ** (1/3)`` by default, the
    usual rate for block bootstraps), and the interval is the central
    *confidence* share of the resampled statistics. The same curve and *seed*
    always give the same intervals.

    Raises:
        ValueError: on fewer than 1 resample, a confidence outside (0, 1) or
            a block shorter than 1 bar.
    """
    if resamples < 1:
        raise ValueError(f"resamples must be at least 1, got {resamples}")
    if not 0 < confidence < 1:
        raise ValueError(f"confidence must be in (0, 1), got {confidence}")
    if block is not None and block < 1:
        raise ValueError(f"block must be at least 1 bar, got {block}")
    returns = stats.simple_returns(equity)
    block = block or default_block(len(returns))
    rng = random.Random(seed)
    sharpes, totals = [], []
    for _ in range(resamples):
        sample = resample(returns, block, rng)
        sharpes.append(stats.sharpe_ratio(sample, periods_per_year, risk_free_rate))
        totals.append((math.prod(1.0 + r for r in sample) - 1.0) * 100.0)
    tail = (1.0 - confidence) / 2.0
    return ConfidenceIntervals(
        confidence=confidence,
        resamples=resamples,
        block=block,
        sharpe_ratio=Interval(quantile(sharpes, tail), quantile(sharpes, 1.0 - tail)),
        total_return_pct=Interval(quantile(totals, tail), quantile(totals, 1.0 - tail)),
    )


def default_block(n: int) -> int:
    """Mean block length for *n* returns: ``n ** (1/3)``, at least 1."""
    root: float = math.cbrt(n)
    return max(1, round(root))


def resample(returns: Sequence[float], block: int, rng: random.Random) -> list[float]:
    """A stationary-bootstrap resample of *returns*, of the same length.

    Blocks start at random bars and run for a geometric number of bars with
    mean *block*, wrapping from the last bar to the first.
    """
    n = len(returns)
    out: list[float] = []
    log_stay = math.log(1.0 - 1.0 / block) if block > 1 else -math.inf
    while len(out) < n:
        start = rng.randrange(n)
        length = 1 + int(math.log(1.0 - rng.random()) / log_stay)  # geometric, mean *block*
        end = start + min(length, n - len(out))
        out.extend(returns[start:end] if end <= n else [*returns[start:], *returns[: end - n]])
    return out


def quantile(values: Sequence[float], q: float) -> float:
    """The *q* quantile of *values*, interpolating linearly between order statistics."""
    ordered = sorted(values)
    position = q * (len(ordered) - 1)
    lo = math.floor(position)
    hi = min(lo + 1, len(ordered) - 1)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (position - lo)
