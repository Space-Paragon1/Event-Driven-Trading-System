"""Typed, validated configuration.

A :class:`BacktestConfig` is built from defaults, an optional YAML file, and
CLI overrides, in that order. Unknown keys and invalid values raise
:class:`~trading.errors.ConfigError` with a precise location
(``strategy.slow_period``) and, for typos, a suggestion.
"""

from __future__ import annotations

import dataclasses
import difflib
import types
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Union, get_args, get_origin, get_type_hints

import yaml

from trading.errors import ConfigError
from trading.market_data.feed import CALENDARS
from trading.order_manager.manager import SIZING_MODES
from trading.signal.registry import EXACT_SYMBOLS, MIN_SYMBOLS, NEEDS_SHORTING, STRATEGIES

DATA_SOURCES = ("synthetic", "csv", "yfinance")
ORDER_TYPES = ("market", "limit")
TIMES_IN_FORCE = ("day", "gtc")
DATA_FEEDS = ("iex", "sip")  # Alpaca market data: iex is free, sip needs a subscription
# What can go to the alert webhook: a paper trader's fills, errors and session
# starts and ends, and the daily report from ``trading compare --alert``.
ALERT_KINDS = ("fill", "error", "session", "report")

# Alpaca bar sizes for paper trading.
TIMEFRAMES: dict[str, timedelta] = {
    "1Min": timedelta(minutes=1),
    "5Min": timedelta(minutes=5),
    "15Min": timedelta(minutes=15),
    "30Min": timedelta(minutes=30),
    "1Hour": timedelta(hours=1),
    "1Day": timedelta(days=1),
}
# Bars per year for each timeframe in regular US trading hours.
TIMEFRAME_PERIODS_PER_YEAR: dict[str, float] = {
    "1Min": 252 * 390,
    "5Min": 252 * 78,
    "15Min": 252 * 26,
    "30Min": 252 * 13,
    "1Hour": 252 * 7,
    "1Day": 252,
}

# Bars per year for common yfinance intervals (US equities: 252 sessions x 6.5 h).
_PERIODS_PER_YEAR = {
    "1m": 252 * 390,
    "2m": 252 * 195,
    "5m": 252 * 78,
    "15m": 252 * 26,
    "30m": 252 * 13,
    "60m": 252 * 7,
    "90m": 252 * 5,
    "1h": 252 * 7,
    "1d": 252,
    "5d": 52,
    "1wk": 52,
    "1mo": 12,
    "3mo": 4,
}


@dataclass(frozen=True)
class SimulationConfig:
    symbols: tuple[str, ...] = ("AAPL",)
    data_source: str = "synthetic"
    seed: int | None = 42
    # synthetic
    n_bars: int = 252
    start_price: float = 150.0
    annual_drift: float = 0.08
    annual_volatility: float = 0.25
    correlation: float = 0.0
    calendar: str = "nyse"  # nyse | weekdays
    # yfinance
    start: str = "2024-01-01"
    end: str = "2024-12-31"
    interval: str = "1d"
    cache_dir: str | None = None  # keep downloads here, checksummed, to rerun offline
    # csv ("{symbol}" in the path is replaced by each symbol)
    csv_path: str | None = None

    def __post_init__(self) -> None:
        _check(bool(self.symbols), "simulation.symbols", "must list at least one symbol")
        _check(all(self.symbols), "simulation.symbols", "symbols must not be empty strings")
        dupes = sorted({s for s in self.symbols if self.symbols.count(s) > 1})
        _check(not dupes, "simulation.symbols", f"duplicate symbol(s): {', '.join(dupes)}")
        _check(
            self.data_source in DATA_SOURCES,
            "simulation.data_source",
            f"must be one of {', '.join(DATA_SOURCES)} (got {self.data_source!r})",
        )
        _check(self.n_bars > 0, "simulation.n_bars", "must be positive")
        _check(self.start_price > 0, "simulation.start_price", "must be positive")
        _check(self.annual_volatility >= 0, "simulation.annual_volatility", "must be >= 0")
        _check(0 <= self.correlation < 1, "simulation.correlation", "must be in [0, 1)")
        _check(
            self.calendar in CALENDARS,
            "simulation.calendar",
            f"must be one of {', '.join(CALENDARS)} (got {self.calendar!r})",
        )
        _check(
            self.data_source != "csv" or bool(self.csv_path),
            "simulation.csv_path",
            "is required when data_source is 'csv'",
        )
        _check(
            self.data_source != "csv"
            or len(self.symbols) == 1
            or "{symbol}" in (self.csv_path or ""),
            "simulation.csv_path",
            "must contain '{symbol}' when several symbols are configured (e.g. data/{symbol}.csv)",
        )

    @property
    def symbol(self) -> str:
        """The first symbol (the only one in a single-symbol run)."""
        return self.symbols[0]

    def csv_path_for(self, symbol: str) -> str:
        assert self.csv_path is not None
        return self.csv_path.replace("{symbol}", symbol)


@dataclass(frozen=True)
class StrategyConfig:
    type: str = "ma_crossover"
    # ma_crossover
    fast_period: int = 5
    slow_period: int = 20
    # rsi
    period: int = 14
    overbought: float = 70.0
    oversold: float = 30.0
    # momentum_rotation and pairs
    lookback: int = 60
    # momentum_rotation
    top_k: int = 1
    rebalance_every: int = 21
    # pairs
    entry_z: float = 2.0
    exit_z: float = 0.5

    def __post_init__(self) -> None:
        if self.type not in STRATEGIES:
            raise ConfigError(
                f"strategy.type: unknown strategy {self.type!r}{_suggest(self.type, STRATEGIES)} "
                f"(available: {', '.join(sorted(STRATEGIES))})"
            )
        if self.type == "ma_crossover":
            _check(self.fast_period >= 1, "strategy.fast_period", "must be >= 1")
            _check(
                self.fast_period < self.slow_period,
                "strategy.fast_period",
                f"must be less than slow_period ({self.fast_period} >= {self.slow_period})",
            )
        if self.type == "rsi":
            _check(self.period >= 2, "strategy.period", "must be >= 2")
            _check(
                0 <= self.oversold < self.overbought <= 100,
                "strategy.oversold",
                f"need 0 <= oversold < overbought <= 100 (got {self.oversold}, {self.overbought})",
            )
        if self.type == "momentum_rotation":
            _check(self.lookback >= 1, "strategy.lookback", "must be >= 1")
            _check(self.top_k >= 1, "strategy.top_k", "must be >= 1")
            _check(self.rebalance_every >= 1, "strategy.rebalance_every", "must be >= 1")
        if self.type == "pairs":
            _check(self.lookback >= 3, "strategy.lookback", "must be >= 3")
            _check(
                0 <= self.exit_z < self.entry_z,
                "strategy.exit_z",
                f"need 0 <= exit_z < entry_z (got {self.exit_z}, {self.entry_z})",
            )


@dataclass(frozen=True)
class OrderManagerConfig:
    allow_short: bool = False
    sizing: str = "fixed"  # fixed | percent | atr
    quantity: int = 100  # fixed
    percent_equity: float = 10.0  # percent
    risk_pct: float = 1.0  # atr
    atr_period: int = 14  # atr
    atr_multiple: float = 2.0  # atr
    order_type: str = "market"  # market | limit (for orders that add exposure)
    limit_offset_bps: float = 0.0
    time_in_force: str = "day"  # day | gtc (limit orders)

    def __post_init__(self) -> None:
        _check(self.quantity > 0, "order_manager.quantity", "must be positive")
        _check(
            self.sizing in SIZING_MODES,
            "order_manager.sizing",
            f"must be one of {', '.join(SIZING_MODES)} (got {self.sizing!r})",
        )
        _check(
            0 < self.percent_equity <= 1000,
            "order_manager.percent_equity",
            "must be in (0, 1000]",
        )
        _check(0 < self.risk_pct <= 100, "order_manager.risk_pct", "must be in (0, 100]")
        _check(self.atr_period >= 1, "order_manager.atr_period", "must be >= 1")
        _check(self.atr_multiple > 0, "order_manager.atr_multiple", "must be positive")
        _check(
            self.order_type in ORDER_TYPES,
            "order_manager.order_type",
            f"must be one of {', '.join(ORDER_TYPES)} (got {self.order_type!r})",
        )
        _check(self.limit_offset_bps >= 0, "order_manager.limit_offset_bps", "must be >= 0")
        _check(
            self.time_in_force in TIMES_IN_FORCE,
            "order_manager.time_in_force",
            f"must be one of {', '.join(TIMES_IN_FORCE)} (got {self.time_in_force!r})",
        )


@dataclass(frozen=True)
class ExecutionConfig:
    slippage_bps: float = 1.0
    commission_per_share: float = 0.01
    commission_min: float = 0.0
    max_volume_pct: float | None = None  # None = no participation cap
    spread_bps: float = 0.0  # quoted spread; each fill pays half
    impact: float = 0.0  # square-root impact: impact * sigma * sqrt(shares / ADV)
    volume_window: int = 20  # bars that sigma and ADV are measured over

    def __post_init__(self) -> None:
        _check(self.slippage_bps >= 0, "execution.slippage_bps", "must be >= 0")
        _check(self.spread_bps >= 0, "execution.spread_bps", "must be >= 0")
        _check(self.impact >= 0, "execution.impact", "must be >= 0")
        _check(self.volume_window >= 2, "execution.volume_window", "must be at least 2")
        _check(self.commission_per_share >= 0, "execution.commission_per_share", "must be >= 0")
        _check(self.commission_min >= 0, "execution.commission_min", "must be >= 0")
        _check(
            self.max_volume_pct is None or 0 < self.max_volume_pct <= 100,
            "execution.max_volume_pct",
            "must be in (0, 100]",
        )


@dataclass(frozen=True)
class RiskConfig:
    max_position: int | None = 500  # shares per symbol
    max_position_pct: float | None = None  # position value, % of equity
    max_gross_leverage: float | None = 2.0  # gross exposure / equity
    max_drawdown_pct: float | None = 10.0
    max_daily_loss_pct: float | None = None  # loss within a trading day, % of the prior close

    def __post_init__(self) -> None:
        _check(
            self.max_position is None or self.max_position > 0,
            "risk.max_position",
            "must be positive",
        )
        _check(
            self.max_position_pct is None or self.max_position_pct > 0,
            "risk.max_position_pct",
            "must be positive",
        )
        _check(
            self.max_gross_leverage is None or self.max_gross_leverage > 0,
            "risk.max_gross_leverage",
            "must be positive",
        )
        _check(
            self.max_drawdown_pct is None or 0 < self.max_drawdown_pct <= 100,
            "risk.max_drawdown_pct",
            "must be in (0, 100]",
        )
        _check(
            self.max_daily_loss_pct is None or 0 < self.max_daily_loss_pct <= 100,
            "risk.max_daily_loss_pct",
            "must be in (0, 100]",
        )


@dataclass(frozen=True)
class ExitsConfig:
    stop_loss_pct: float | None = None
    stop_loss_atr: float | None = None  # alternative: stop distance in ATRs
    take_profit_pct: float | None = None
    atr_period: int = 14

    def __post_init__(self) -> None:
        _check(
            self.stop_loss_pct is None or 0 < self.stop_loss_pct < 100,
            "exits.stop_loss_pct",
            "must be in (0, 100)",
        )
        _check(
            self.take_profit_pct is None or 0 < self.take_profit_pct < 100,
            "exits.take_profit_pct",
            "must be in (0, 100)",
        )
        _check(
            self.stop_loss_atr is None or self.stop_loss_atr > 0,
            "exits.stop_loss_atr",
            "must be positive",
        )
        _check(
            self.stop_loss_pct is None or self.stop_loss_atr is None,
            "exits.stop_loss_atr",
            "set stop_loss_pct or stop_loss_atr, not both",
        )
        _check(self.atr_period >= 1, "exits.atr_period", "must be >= 1")

    @property
    def enabled(self) -> bool:
        levels = (self.stop_loss_pct, self.stop_loss_atr, self.take_profit_pct)
        return any(v is not None for v in levels)


@dataclass(frozen=True)
class PortfolioConfig:
    starting_cash: float = 100_000.0
    # Buying power as a multiple of equity: 1 for a cash account, 2 for Reg T margin.
    # Orders the account cannot fund are rejected. None: no check.
    margin_multiplier: float | None = 2.0
    # Annual rates in percent, accrued on calendar days (actual/360)
    interest_rate_pct: float = 0.0  # paid on cash
    margin_rate_pct: float = 0.0  # charged on borrowed cash
    borrow_rate_pct: float = 0.0  # charged on the value of short positions

    def __post_init__(self) -> None:
        _check(self.starting_cash > 0, "portfolio.starting_cash", "must be positive")
        _check(
            self.margin_multiplier is None or self.margin_multiplier > 0,
            "portfolio.margin_multiplier",
            "must be positive",
        )
        for name in ("interest_rate_pct", "margin_rate_pct", "borrow_rate_pct"):
            _check(getattr(self, name) >= 0, f"portfolio.{name}", "must be >= 0")


@dataclass(frozen=True)
class MetricsConfig:
    periods_per_year: float | None = None  # None = infer from the data source / interval
    risk_free_rate: float = 0.0
    # Bootstrap confidence intervals for the Sharpe ratio and return: resamples, 0 = off
    bootstrap: int = 0
    confidence: float = 0.95
    bootstrap_block: int | None = None  # mean block length in bars; None = bars ** (1/3)

    def __post_init__(self) -> None:
        _check(
            self.periods_per_year is None or self.periods_per_year > 0,
            "metrics.periods_per_year",
            "must be positive",
        )
        _check(self.bootstrap >= 0, "metrics.bootstrap", "must be >= 0")
        _check(0 < self.confidence < 1, "metrics.confidence", "must be in (0, 1)")
        _check(
            self.bootstrap_block is None or self.bootstrap_block >= 1,
            "metrics.bootstrap_block",
            "must be at least 1",
        )


@dataclass(frozen=True)
class PersistenceConfig:
    enabled: bool = True
    db_path: str = "trading.db"


@dataclass(frozen=True)
class VisualizationConfig:
    enabled: bool = False
    save_path: str | None = "equity_curve.png"  # None = open an interactive window


@dataclass(frozen=True)
class PaperConfig:
    """Settings for ``trading paper``; backtests ignore them."""

    timeframe: str = "1Day"
    warmup_bars: int = 100
    poll_seconds: float | None = None  # None = a quarter of a bar, between 5 and 60 s
    settle_seconds: float = 5.0
    feed: str = "iex"
    resume: bool = False  # continue the latest session on the same symbols
    max_orders_per_day: int | None = 200  # orders sent to the broker per trading day
    kill_switch: str | None = None  # a file whose existence halts trading
    heartbeat_seconds: float | None = 300.0  # how often to report that the trader is alive
    heartbeat_file: str | None = None  # rewritten with the trader's status at each heartbeat
    alert_on: tuple[str, ...] = ALERT_KINDS  # alerts sent to $TRADING_ALERT_WEBHOOK, if set

    def __post_init__(self) -> None:
        _check(
            self.timeframe in TIMEFRAMES,
            "paper.timeframe",
            f"must be one of {', '.join(TIMEFRAMES)} (got {self.timeframe!r})",
        )
        _check(self.warmup_bars >= 0, "paper.warmup_bars", "must be >= 0")
        _check(
            self.poll_seconds is None or self.poll_seconds > 0,
            "paper.poll_seconds",
            "must be positive",
        )
        _check(self.settle_seconds >= 0, "paper.settle_seconds", "must be >= 0")
        _check(
            self.feed in DATA_FEEDS,
            "paper.feed",
            f"must be one of {', '.join(DATA_FEEDS)} (got {self.feed!r})",
        )
        _check(
            self.max_orders_per_day is None or self.max_orders_per_day > 0,
            "paper.max_orders_per_day",
            "must be positive",
        )
        _check(self.kill_switch is None or bool(self.kill_switch), "paper.kill_switch", "is empty")
        _check(
            self.heartbeat_seconds is None or self.heartbeat_seconds > 0,
            "paper.heartbeat_seconds",
            "must be positive",
        )
        _check(
            self.heartbeat_file is None or bool(self.heartbeat_file),
            "paper.heartbeat_file",
            "is empty",
        )
        _check(
            self.heartbeat_file is None or self.heartbeat_seconds is not None,
            "paper.heartbeat_file",
            "needs paper.heartbeat_seconds",
        )
        unknown = [kind for kind in self.alert_on if kind not in ALERT_KINDS]
        _check(
            not unknown,
            "paper.alert_on",
            f"unknown alert {', '.join(map(repr, unknown))}; choose from {', '.join(ALERT_KINDS)}",
        )

    @property
    def bar(self) -> timedelta:
        """Length of one bar."""
        return TIMEFRAMES[self.timeframe]

    @property
    def poll_interval(self) -> float:
        """Seconds between loops: ``poll_seconds``, or a quarter of a bar between 5 and 60."""
        return self.poll_seconds or max(5.0, min(60.0, self.bar.total_seconds() / 4))

    @property
    def heartbeat_max_age(self) -> float | None:
        """How old the heartbeat file may get before the trader counts as stuck.

        Twice the heartbeat interval plus a loop: a beat can wait for the loop
        step in progress. ``None`` when the heartbeat is off.
        """
        if self.heartbeat_seconds is None:
            return None
        return 2 * self.heartbeat_seconds + self.poll_interval


@dataclass(frozen=True)
class BacktestConfig:
    simulation: SimulationConfig = field(default_factory=SimulationConfig)
    strategy: StrategyConfig = field(default_factory=StrategyConfig)
    order_manager: OrderManagerConfig = field(default_factory=OrderManagerConfig)
    execution: ExecutionConfig = field(default_factory=ExecutionConfig)
    risk: RiskConfig = field(default_factory=RiskConfig)
    exits: ExitsConfig = field(default_factory=ExitsConfig)
    portfolio: PortfolioConfig = field(default_factory=PortfolioConfig)
    metrics: MetricsConfig = field(default_factory=MetricsConfig)
    persistence: PersistenceConfig = field(default_factory=PersistenceConfig)
    visualization: VisualizationConfig = field(default_factory=VisualizationConfig)
    paper: PaperConfig = field(default_factory=PaperConfig)

    def __post_init__(self) -> None:
        kind, n = self.strategy.type, len(self.simulation.symbols)
        if kind in EXACT_SYMBOLS and n != EXACT_SYMBOLS[kind]:
            raise ConfigError(
                f"strategy.type: {kind!r} needs exactly {EXACT_SYMBOLS[kind]} symbols "
                f"in simulation.symbols (got {n})"
            )
        if kind in MIN_SYMBOLS and n < MIN_SYMBOLS[kind]:
            raise ConfigError(
                f"strategy.type: {kind!r} needs at least {MIN_SYMBOLS[kind]} symbols "
                f"in simulation.symbols (got {n})"
            )
        if kind in NEEDS_SHORTING and not self.order_manager.allow_short:
            raise ConfigError(
                f"strategy.type: {kind!r} trades both long and short; "
                "set order_manager.allow_short: true"
            )

    # ------------------------------------------------------------------

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> BacktestConfig:
        """Build a config from a nested mapping (e.g. parsed YAML), validating everything."""
        data = data or {}
        if not isinstance(data, dict):
            raise ConfigError(f"config must be a mapping, got {type(data).__name__}")
        sections = {f.name: f for f in fields(cls)}
        _reject_unknown(data, sections, prefix="")
        kwargs: dict[str, Any] = {}
        for name, value in data.items():
            section_cls = get_type_hints(cls)[name]
            kwargs[name] = _build_section(section_cls, value, name)
        return cls(**kwargs)

    @classmethod
    def from_yaml(cls, path: str | Path) -> BacktestConfig:
        path = Path(path)
        try:
            text = path.read_text()
        except OSError as exc:
            raise ConfigError(f"cannot read config file {path}: {exc.strerror}") from exc
        try:
            data = yaml.safe_load(text)
        except yaml.YAMLError as exc:
            raise ConfigError(f"{path}: invalid YAML: {exc}") from exc
        return cls.from_dict(data)

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    def with_overrides(
        self, overrides: Mapping[str, Any], *, skip_none: bool = True
    ) -> BacktestConfig:
        """Return a copy with dotted-key overrides applied, e.g. ``{"strategy.type": "rsi"}``.

        By default ``None`` values are ignored so callers can pass optional CLI
        arguments directly. With ``skip_none=False`` they are applied, which
        disables optional limits such as ``risk.max_position``.
        """
        nested = self.to_dict()
        for dotted, value in overrides.items():
            if value is None and skip_none:
                continue
            section, _, key = dotted.partition(".")
            if section not in nested or not key:
                raise ConfigError(f"invalid override key {dotted!r}")
            key = _ALIASES.get(dotted, key)
            nested[section][key] = value
        return BacktestConfig.from_dict(nested)

    @property
    def periods_per_year(self) -> float:
        """Bars per year used to annualise metrics."""
        if self.metrics.periods_per_year is not None:
            return self.metrics.periods_per_year
        if self.simulation.data_source == "yfinance":
            return _PERIODS_PER_YEAR.get(self.simulation.interval, 252)
        return 252


# ----------------------------------------------------------------------
# helpers


def _check(ok: bool, where: str, message: str) -> None:
    if not ok:
        raise ConfigError(f"{where}: {message}")


def _suggest(name: str, options: Any) -> str:
    match = difflib.get_close_matches(name, list(options), n=1)
    return f" (did you mean {match[0]!r}?)" if match else ""


# Keys renamed since earlier versions, so old config files get a precise hint.
_RENAMED = {"simulation.n_ticks": "n_bars"}
# Old keys still accepted as aliases.
_ALIASES = {"simulation.symbol": "symbols"}


def _reject_unknown(data: dict[str, Any], known: Any, prefix: str) -> None:
    for key in data:
        if key not in known:
            where = f"{prefix}{key}"
            if where in _RENAMED:
                raise ConfigError(f"config key {where!r} was renamed to {_RENAMED[where]!r}")
            raise ConfigError(f"unknown config key {where!r}{_suggest(str(key), known)}")


def _build_section(section_cls: type[Any], value: Any, name: str) -> Any:
    if value is None:
        return section_cls()
    if not isinstance(value, dict):
        raise ConfigError(f"{name}: expected a mapping, got {type(value).__name__}")
    hints = get_type_hints(section_cls)
    known = {f.name for f in fields(section_cls)}
    value = dict(value)
    for dotted, new in _ALIASES.items():
        section, _, old = dotted.partition(".")
        if section == name and old in value:
            if new in value:
                raise ConfigError(f"set {name}.{new} or its alias {dotted}, not both")
            value[new] = value.pop(old)
    _reject_unknown(value, known, prefix=f"{name}.")
    kwargs = {key: _coerce(raw, hints[key], f"{name}.{key}") for key, raw in value.items()}
    return section_cls(**kwargs)


def _coerce(value: Any, annotation: Any, where: str) -> Any:
    """Validate *value* against a simple annotation.

    Supported: ``str``, ``int``, ``float``, ``bool`` and ``tuple[str, ...]``
    (from a list or a comma-separated string), each optionally ``| None``.
    """
    origin = get_origin(annotation)
    if origin is Union or origin is types.UnionType:
        args = [a for a in get_args(annotation) if a is not type(None)]
        if value is None:
            return None
        annotation = args[0]
        origin = get_origin(annotation)

    if origin is tuple:
        items = [v.strip() for v in value.split(",")] if isinstance(value, str) else value
        if isinstance(items, (list, tuple)) and all(isinstance(v, str) for v in items):
            return tuple(items)
        raise ConfigError(f"{where}: expected a list of strings, got {value!r}")

    if annotation is bool:
        if isinstance(value, bool):
            return value
    elif annotation is int:
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    elif annotation is float:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
    elif annotation is str:
        if isinstance(value, str):
            return value
        if isinstance(value, date):  # YAML parses unquoted 2024-01-01 as a date
            return value.isoformat()
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return str(value)
    else:  # pragma: no cover - guards against adding an unsupported field type
        raise TypeError(f"unsupported config annotation {annotation!r} for {where}")

    raise ConfigError(f"{where}: expected {annotation.__name__}, got {value!r}")
