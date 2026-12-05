"""Strategy registry — the single source of truth for strategy names."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING

from trading.signal.base import AnyStrategy
from trading.signal.buy_and_hold import BuyAndHoldStrategy
from trading.signal.ma_crossover import MACrossoverStrategy
from trading.signal.pairs import PairsStrategy
from trading.signal.random_strategy import RandomStrategy
from trading.signal.rotation import MomentumRotationStrategy
from trading.signal.rsi import RSIStrategy

if TYPE_CHECKING:
    from trading.config import StrategyConfig

StrategyFactory = Callable[["StrategyConfig", "int | None", Sequence[str]], AnyStrategy]

STRATEGIES: dict[str, StrategyFactory] = {
    "ma_crossover": lambda cfg, _seed, _syms: MACrossoverStrategy(cfg.fast_period, cfg.slow_period),
    "rsi": lambda cfg, _seed, _syms: RSIStrategy(cfg.period, cfg.overbought, cfg.oversold),
    "random": lambda _cfg, seed, _syms: RandomStrategy(seed),
    "buy_and_hold": lambda _cfg, _seed, _syms: BuyAndHoldStrategy(),
    "momentum_rotation": lambda cfg, _seed, _syms: MomentumRotationStrategy(
        cfg.lookback, cfg.top_k, cfg.rebalance_every
    ),
    "pairs": lambda cfg, _seed, syms: PairsStrategy(
        syms[0], syms[1], cfg.lookback, cfg.entry_z, cfg.exit_z
    ),
}
"""Strategy names and the factories that build them from config, seed and symbols.

Add an entry at module level to use a strategy of your own by name, in config
files, sweeps (whose worker processes import that module too) and studies::

    STRATEGIES["breakout"] = lambda cfg, seed, symbols: Breakout()
"""

# Strategies that need a minimum number of symbols, and shorting.
MIN_SYMBOLS = {"pairs": 2, "momentum_rotation": 2}
EXACT_SYMBOLS = {"pairs": 2}
NEEDS_SHORTING = {"pairs"}


def build_strategy(
    cfg: StrategyConfig, seed: int | None = None, symbols: Sequence[str] = ("AAPL",)
) -> AnyStrategy:
    """Instantiate the strategy named by ``cfg.type``."""
    try:
        factory = STRATEGIES[cfg.type]
    except KeyError:
        known = ", ".join(sorted(STRATEGIES))
        raise ValueError(f"unknown strategy {cfg.type!r} (expected one of: {known})") from None
    return factory(cfg, seed, symbols)
