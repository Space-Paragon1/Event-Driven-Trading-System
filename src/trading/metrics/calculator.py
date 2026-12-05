"""Performance metrics: collects the per-bar equity curve and fills, then computes a report."""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import datetime

from trading.bus.event_bus import EventBus
from trading.events.types import (
    CashFlowEvent,
    FillEvent,
    MarketDataEvent,
    OrderCancelledEvent,
    PortfolioUpdateEvent,
    RiskVetoEvent,
)
from trading.metrics import stats
from trading.metrics.trades import Trade, TradeTracker


@dataclass(frozen=True, slots=True)
class PerformanceReport:
    """Summary statistics for one backtest. ``*_pct`` fields are percentages."""

    starting_equity: float
    final_equity: float
    n_bars: int
    total_return_pct: float
    cagr_pct: float
    annual_volatility_pct: float
    sharpe_ratio: float
    sortino_ratio: float
    max_drawdown_pct: float
    max_drawdown_bars: int
    calmar_ratio: float
    benchmark_return_pct: float  # equal-weight buy-and-hold, first close to last close
    total_trades: int  # closed round trips
    win_rate_pct: float
    profit_factor: float
    avg_trade_pnl: float
    total_fills: int
    total_commission: float
    exposure_pct: float  # share of bars with any open position
    turnover: float  # traded notional / average equity
    risk_vetoes: int
    cancelled_orders: int
    interest: float = 0.0  # net interest on cash: earned minus charged
    borrow_fees: float = 0.0  # paid on short positions (a cost, so not positive)
    # Against the buy-and-hold benchmark, bar by bar
    alpha_pct: float = 0.0  # Jensen's alpha, annualised
    beta: float = 0.0
    information_ratio: float = 0.0
    tracking_error_pct: float = 0.0  # annualised
    # Shape of the per-bar returns (not in the text report)
    skewness: float = 0.0
    kurtosis: float = 3.0  # not excess: 3 for normal returns

    def to_dict(self) -> dict[str, float | int | None]:
        """JSON-safe dict (non-finite values become ``None``)."""
        return {k: _finite_or_none(v) for k, v in asdict(self).items()}

    @classmethod
    def from_dict(cls, data: dict[str, float | int | None]) -> PerformanceReport:
        """Inverse of :meth:`to_dict` (``None`` ratios become ``inf``)."""
        values = {k: (math.inf if v is None else v) for k, v in data.items() if k in _FIELDS}
        return cls(**values)  # type: ignore[arg-type]

    def __str__(self) -> str:
        rows = [
            ("Final equity", f"${self.final_equity:,.2f}"),
            ("Total return", f"{self.total_return_pct:+.2f} %"),
            ("Buy & hold", f"{self.benchmark_return_pct:+.2f} %"),
            ("CAGR", f"{self.cagr_pct:+.2f} %"),
            ("Volatility (ann.)", f"{self.annual_volatility_pct:.2f} %"),
            ("Sharpe ratio", _fmt_ratio(self.sharpe_ratio)),
            ("Sortino ratio", _fmt_ratio(self.sortino_ratio)),
            ("Max drawdown", f"{self.max_drawdown_pct:.2f} %  ({self.max_drawdown_bars} bars)"),
            ("Calmar ratio", _fmt_ratio(self.calmar_ratio)),
            None,
            ("Alpha (ann.)", f"{self.alpha_pct:+.2f} %"),
            ("Beta", f"{self.beta:.3f}"),
            ("Information ratio", _fmt_ratio(self.information_ratio)),
            ("Tracking error", f"{self.tracking_error_pct:.2f} %"),
            None,
            ("Round trips", f"{self.total_trades}"),
            ("Win rate", f"{self.win_rate_pct:.1f} %"),
            ("Profit factor", _fmt_ratio(self.profit_factor)),
            ("Avg trade P&L", f"${self.avg_trade_pnl:,.2f}"),
            ("Fills", f"{self.total_fills}"),
            ("Commission", f"${self.total_commission:,.2f}"),
            *([("Interest", f"${self.interest:,.2f}")] if self.interest else []),
            *([("Borrow fees", f"${-self.borrow_fees:,.2f}")] if self.borrow_fees else []),
            ("Exposure", f"{self.exposure_pct:.1f} %"),
            ("Turnover", f"{self.turnover:.2f}x"),
            ("Risk vetoes", f"{self.risk_vetoes}"),
        ]
        width = 46
        lines = ["", "=" * width, "  PERFORMANCE REPORT", "=" * width]
        for row in rows:
            lines.append("-" * width if row is None else f"  {row[0]:<20}{row[1]:>24}")
        lines += ["=" * width, ""]
        return "\n".join(lines)


_FIELDS = set(PerformanceReport.__dataclass_fields__)


@dataclass(frozen=True, slots=True)
class SymbolStats:
    """Per-symbol contribution to a backtest."""

    symbol: str
    fills: int
    round_trips: int
    win_rate_pct: float
    realized_pnl: float  # before commissions
    unrealized_pnl: float
    commission: float
    net_pnl: float  # realized + unrealized - commission + borrow fees
    final_position: int
    buy_hold_return_pct: float
    borrow_fees: float = 0.0  # paid on short positions (not positive)

    def to_dict(self) -> dict[str, float | int | str]:
        return asdict(self)


class PerformanceMetrics:
    """Event-driven metrics collector.

    Records one equity point per :class:`PortfolioUpdateEvent` (one per time
    slice), every fill, and every close per symbol, then computes a
    :class:`PerformanceReport` on demand.

    Args:
        starting_equity:  Equity before the first bar.
        periods_per_year: Bars per year, used to annualise returns
            (252 for daily bars, 52 weekly, 252 × 390 for 1-minute bars).
        risk_free_rate:   Annual risk-free rate for Sharpe/Sortino.
    """

    def __init__(
        self,
        starting_equity: float = 100_000.0,
        periods_per_year: float = 252,
        risk_free_rate: float = 0.0,
    ) -> None:
        if periods_per_year <= 0:
            raise ValueError(f"periods_per_year must be positive, got {periods_per_year}")
        self.starting_equity = starting_equity
        self.periods_per_year = periods_per_year
        self.risk_free_rate = risk_free_rate
        self.equity_curve: list[tuple[datetime, float]] = []
        self.prices: defaultdict[str, list[tuple[datetime, float]]] = defaultdict(list)
        self.fills: list[FillEvent] = []
        self.last_update: PortfolioUpdateEvent | None = None
        self._trades = TradeTracker()
        self._bars_exposed = 0
        self._vetoes = 0
        self._cancelled = 0
        self.cash_flows: list[CashFlowEvent] = []

    def register(self, bus: EventBus) -> None:
        bus.subscribe(MarketDataEvent, self._on_market_data)
        bus.subscribe(FillEvent, self._on_fill)
        bus.subscribe(CashFlowEvent, self._on_cash_flow)
        bus.subscribe(PortfolioUpdateEvent, self._on_portfolio_update)
        bus.subscribe(RiskVetoEvent, self._on_veto)
        bus.subscribe(OrderCancelledEvent, self._on_cancelled)

    @property
    def trades(self) -> list[Trade]:
        return self._trades.trades

    # ------------------------------------------------------------------

    def _on_market_data(self, event: MarketDataEvent) -> None:
        self.prices[event.symbol].append((event.timestamp, event.close))

    def _on_fill(self, event: FillEvent) -> None:
        if not event.carried:  # a carried position opens a round trip but was not traded
            self.fills.append(event)
        self._trades.on_fill(event)

    def _on_cash_flow(self, event: CashFlowEvent) -> None:
        self.cash_flows.append(event)
        self._trades.on_cash_flow(event)

    def _on_portfolio_update(self, event: PortfolioUpdateEvent) -> None:
        self._trades.on_close()
        self.equity_curve.append((event.timestamp, event.equity))
        self.last_update = event
        if not event.is_flat:
            self._bars_exposed += 1

    def _on_veto(self, _event: RiskVetoEvent) -> None:
        self._vetoes += 1

    def _on_cancelled(self, _event: OrderCancelledEvent) -> None:
        self._cancelled += 1

    # ------------------------------------------------------------------

    def benchmark_curve(self) -> list[float]:
        """The benchmark's value at the start and at each equity point, from 1.0.

        The benchmark buys every symbol at its first close, in equal amounts,
        and holds: its value is the mean over symbols of the latest close
        divided by the first. A symbol that has no close yet counts as cash.
        """
        if not self.prices:
            return [1.0] * (len(self.equity_curve) + 1)
        series = list(self.prices.values())
        index = [0] * len(series)  # closes seen so far, per symbol
        curve = [1.0]
        for timestamp, _ in self.equity_curve:
            growth = []
            for k, closes in enumerate(series):
                while index[k] < len(closes) and closes[index[k]][0] <= timestamp:
                    index[k] += 1
                first = closes[0][1]
                growth.append(closes[index[k] - 1][1] / first if index[k] and first else 1.0)
            curve.append(math.fsum(growth) / len(growth))
        return curve

    def report(self) -> PerformanceReport:
        equity = [self.starting_equity, *(e for _, e in self.equity_curve)]
        returns = stats.simple_returns(equity)
        benchmark = stats.simple_returns(self.benchmark_curve())
        ppy = self.periods_per_year
        rf = self.risk_free_rate
        dd_depth, dd_bars = stats.max_drawdown(equity)
        cagr = stats.cagr(equity, ppy)
        pnls = [t.pnl for t in self.trades]
        wins = sum(1 for p in pnls if p > 0)
        n_bars = len(self.equity_curve)
        benchmarks = [stats.total_return([c for _, c in px]) for px in self.prices.values()]
        notional = math.fsum(f.quantity * f.fill_price for f in self.fills)
        mean_equity = math.fsum(equity) / len(equity)

        return PerformanceReport(
            starting_equity=round(self.starting_equity, 2),
            final_equity=round(equity[-1], 2),
            n_bars=n_bars,
            total_return_pct=round(stats.total_return(equity) * 100, 4),
            cagr_pct=round(cagr * 100, 4),
            annual_volatility_pct=round(stats.annualized_volatility(returns, ppy) * 100, 4),
            sharpe_ratio=round(stats.sharpe_ratio(returns, ppy, self.risk_free_rate), 4),
            sortino_ratio=round(stats.sortino_ratio(returns, ppy, self.risk_free_rate), 4),
            max_drawdown_pct=round(dd_depth * 100, 4),
            max_drawdown_bars=dd_bars,
            calmar_ratio=round(stats.calmar_ratio(cagr, dd_depth), 4),
            benchmark_return_pct=(
                round(math.fsum(benchmarks) / len(benchmarks) * 100, 4) if benchmarks else 0.0
            ),
            total_trades=len(pnls),
            win_rate_pct=round(wins / len(pnls) * 100, 4) if pnls else 0.0,
            profit_factor=round(stats.profit_factor(pnls), 4),
            avg_trade_pnl=round(math.fsum(pnls) / len(pnls), 2) if pnls else 0.0,
            total_fills=len(self.fills),
            total_commission=round(math.fsum(f.commission for f in self.fills), 2),
            exposure_pct=round(self._bars_exposed / n_bars * 100, 4) if n_bars else 0.0,
            turnover=round(notional / mean_equity, 4) if mean_equity > 0 else 0.0,
            risk_vetoes=self._vetoes,
            cancelled_orders=self._cancelled,
            interest=round(self._paid("interest"), 2),
            borrow_fees=round(self._paid("borrow_fee"), 2),
            alpha_pct=round(stats.alpha(returns, benchmark, ppy, rf) * 100, 4),
            beta=round(stats.beta(returns, benchmark), 4),
            information_ratio=round(stats.information_ratio(returns, benchmark, ppy), 4),
            tracking_error_pct=round(stats.tracking_error(returns, benchmark, ppy) * 100, 4),
            skewness=round(stats.skewness(returns), 4),
            kurtosis=round(stats.kurtosis(returns), 4),
        )

    def _paid(self, kind: str, symbol: str | None = None) -> float:
        return math.fsum(
            c.amount
            for c in self.cash_flows
            if c.kind == kind and (symbol is None or c.symbol == symbol)
        )

    def symbol_stats(self) -> tuple[SymbolStats, ...]:
        """Per-symbol breakdown, in first-seen order."""
        last = self.last_update
        out = []
        for symbol, px in self.prices.items():
            fills = [f for f in self.fills if f.symbol == symbol]
            trades = [t for t in self.trades if t.symbol == symbol]
            snap = next((p for p in last.positions if p.symbol == symbol), None) if last else None
            realized = snap.realized_pnl if snap else 0.0
            unrealized = snap.unrealized_pnl if snap else 0.0
            commission = math.fsum(f.commission for f in fills)
            borrow = self._paid("borrow_fee", symbol)
            wins = sum(1 for t in trades if t.pnl > 0)
            out.append(
                SymbolStats(
                    symbol=symbol,
                    fills=len(fills),
                    round_trips=len(trades),
                    win_rate_pct=round(wins / len(trades) * 100, 2) if trades else 0.0,
                    realized_pnl=round(realized, 2),
                    unrealized_pnl=round(unrealized, 2),
                    commission=round(commission, 2),
                    net_pnl=round(realized + unrealized - commission + borrow, 2),
                    final_position=snap.quantity if snap else 0,
                    buy_hold_return_pct=round(stats.total_return([c for _, c in px]) * 100, 4),
                    borrow_fees=round(borrow, 2),
                )
            )
        return tuple(out)


def _finite_or_none(value: float | int) -> float | int | None:
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def _fmt_ratio(value: float) -> str:
    return "inf" if math.isinf(value) else f"{value:.3f}"
