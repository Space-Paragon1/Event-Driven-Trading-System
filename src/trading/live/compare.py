"""Comparing a paper session with a backtest over the same bars.

A paper session stores every bar it saw: the warm-up bars it started from
and the bars it traded. Replaying them through a backtest of the same config
shows what the strategy would have done if trading worked the way the
simulator assumes. The differences are what trading on a real account costs:

- **prices**: the broker's fills against the simulator's (the next bar's
  open, plus slippage);
- **fills on one side only, or for other quantities**: orders that filled
  late, partly or never, and stops that triggered on one side only;
- **commissions**: the simulator charges them, Alpaca does not;
- **downtime**: bars the trader missed are traded late, when it is back.

:func:`load_session` reads a session from the run store, and
:func:`compare_session` replays it and compares the two day by day, in New
York days. ``trading compare`` prints the result and can post a day's report
to the alert webhook.
"""

from __future__ import annotations

import json
import math
import sqlite3
import statistics
from collections import defaultdict
from collections.abc import Iterable, Sequence
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any

from trading.backtest.engine import BacktestEngine
from trading.config import BacktestConfig
from trading.errors import ConfigError, TradingError
from trading.events.types import CARRIED, Direction, FillEvent, MarketDataEvent
from trading.market_data.calendar import trading_day
from trading.market_data.feed import MemoryFeed
from trading.persistence.schema import connect
from trading.signal.base import AnyStrategy
from trading.signal.registry import build_strategy

PAPER_KINDS = ("paper", "dry-run")  # runs that are paper sessions
TRADING_DAYS = 252  # to annualise the tracking error


# --------------------------------------------------------------------------- the session


@dataclass(frozen=True)
class PaperSession:
    """A stored paper session: what it saw and what it did.

    A session resumed after a restart spans several runs, each resuming the
    one before; ``run_ids`` lists them oldest first.
    """

    run_ids: tuple[str, ...]
    kind: str  # "paper" or "dry-run"
    strategy: str
    symbols: tuple[str, ...]
    config: BacktestConfig  # the first run's, with the session's starting cash
    bars: tuple[MarketDataEvent, ...]  # every bar it saw, warm-up included, in time order
    first_bar: datetime  # the first bar it traded; earlier ones only warmed it up
    fills: tuple[FillEvent, ...]  # its trades in time order, without carried positions
    equity: tuple[tuple[datetime, float], ...]  # its marked equity after each bar it traded

    @property
    def run_id(self) -> str:
        """The latest run."""
        return self.run_ids[-1]

    @property
    def warmup_bars(self) -> int:
        """How many bar times came before the first traded one."""
        return len({b.timestamp for b in self.bars if b.timestamp < self.first_bar})

    @property
    def starting_equity(self) -> float:
        return self.config.portfolio.starting_cash


def load_session(db_path: str | Path, run_id: str | None = None) -> PaperSession:
    """Read a paper session from the run store at *db_path*.

    Args:
        db_path: The run store.
        run_id:  A run of the session. The session is that run and the runs it
                 resumed, one after another. By default, the latest paper
                 session, or the latest dry run if there is none.

    Raises:
        TradingError: if there is no such session, or it has not traded a bar.
    """
    if not Path(db_path).exists():
        raise TradingError(f"no database at {db_path}")
    with closing(connect(str(db_path))) as conn:
        chain = _chain(conn, str(db_path), run_id)
        run_ids = tuple(row[0] for row in chain)
        _, kind, strategy, symbols, config_json, _ = chain[0]
        try:
            config = BacktestConfig.from_dict(json.loads(config_json))
        except ConfigError as exc:
            raise TradingError(
                f"run {run_ids[0]} has a config this version cannot read: {exc}"
            ) from exc

        bars: dict[tuple[str, datetime], MarketDataEvent] = {}
        traded: list[datetime] = []
        for rid in run_ids:  # a later run's warm-up repeats bars an earlier one saw
            for table in ("warmup_bars", "market_data"):
                for bar in _bars(conn, table, rid):
                    bars.setdefault((bar.symbol, bar.timestamp), bar)
                    if table == "market_data":
                        traded.append(bar.timestamp)
        if not traded:
            raise TradingError(f"paper session {run_ids[-1]} has not traded a bar yet")

        fills = [fill for rid in run_ids for fill in _fills(conn, rid)]
        equity: dict[datetime, float] = {}
        for rid in run_ids:  # a resumed run marks the bar its predecessor marked last
            for timestamp, value in conn.execute(
                "SELECT timestamp, equity FROM portfolio_updates WHERE run_id = ? ORDER BY rowid",
                (rid,),
            ):
                equity[datetime.fromisoformat(timestamp)] = float(value)

    order = {symbol: i for i, symbol in enumerate(symbols.split(","))}
    return PaperSession(
        run_ids=run_ids,
        kind=kind,
        strategy=strategy,
        symbols=tuple(order),
        config=config,
        bars=tuple(sorted(bars.values(), key=lambda b: (b.timestamp, order.get(b.symbol, 0)))),
        first_bar=min(traded),
        fills=tuple(sorted(fills, key=lambda f: f.timestamp)),
        equity=tuple(sorted(equity.items())),
    )


_Run = tuple[str, str, str, str, str, str | None]


def _chain(conn: sqlite3.Connection, db_path: str, run_id: str | None) -> list[_Run]:
    """*run_id* and the runs it resumed, oldest first."""
    if run_id is None:
        latest = conn.execute(
            "SELECT run_id FROM runs WHERE kind IN ('paper', 'dry-run') "
            "ORDER BY kind = 'paper' DESC, started_at DESC, rowid DESC LIMIT 1"
        ).fetchone()
        if latest is None:
            raise TradingError(f"{db_path} holds no paper sessions")
        run_id = latest[0]
    chain: list[_Run] = []
    wanted: str | None = run_id
    while wanted is not None:
        row: _Run | None = conn.execute(
            "SELECT run_id, kind, strategy, symbols, config_json, resumed_from FROM runs "
            "WHERE run_id = ?",
            (wanted,),
        ).fetchone()
        if row is None:
            if chain:
                raise TradingError(
                    f"run {chain[-1][0]} resumed run {wanted}, which is not in {db_path}"
                )
            raise TradingError(f"no run {wanted} in {db_path}")
        if row[1] not in PAPER_KINDS:
            raise TradingError(f"run {wanted} is a {row[1]}, not a paper session")
        if any(r[0] == wanted for r in chain):  # pragma: no cover - the trader never does this
            raise TradingError(f"run {wanted} resumes itself")
        chain.append(row)
        wanted = row[5]
    return chain[::-1]


def _bars(conn: sqlite3.Connection, table: str, run_id: str) -> Iterable[MarketDataEvent]:
    for symbol, timestamp, open_, high, low, close, volume in conn.execute(
        f"SELECT symbol, timestamp, open, high, low, close, volume FROM {table} "
        "WHERE run_id = ? ORDER BY rowid",
        (run_id,),
    ):
        yield MarketDataEvent(
            symbol=symbol,
            timestamp=datetime.fromisoformat(timestamp),
            open=open_,
            high=high,
            low=low,
            close=close,
            volume=volume,
        )


def _fills(conn: sqlite3.Connection, run_id: str) -> Iterable[FillEvent]:
    for (
        fill_id,
        order_id,
        symbol,
        timestamp,
        direction,
        quantity,
        price,
        commission,
    ) in conn.execute(
        "SELECT fill_id, order_id, symbol, timestamp, direction, quantity, fill_price, "
        "commission FROM fills WHERE run_id = ? AND order_id != ? ORDER BY rowid",
        (run_id, CARRIED),
    ):
        yield FillEvent(
            symbol=symbol,
            timestamp=datetime.fromisoformat(timestamp),
            fill_id=fill_id,
            order_id=order_id,
            direction=Direction[direction],
            quantity=quantity,
            fill_price=price,
            commission=commission,
        )


# --------------------------------------------------------------------------- the comparison


@dataclass(frozen=True)
class FillComparison:
    """One day's fills in one symbol and direction, on paper and in the backtest."""

    day: date
    symbol: str
    direction: Direction
    paper_quantity: int
    paper_price: float | None  # average, weighted by quantity
    backtest_quantity: int
    backtest_price: float | None

    @property
    def matched(self) -> bool:
        """Both sides traded."""
        return self.paper_quantity > 0 and self.backtest_quantity > 0

    @property
    def cost_bps(self) -> float | None:
        """How much worse the paper price was, in basis points (negative: better)."""
        if self.paper_price is None or self.backtest_price is None:
            return None
        diff = (self.paper_price - self.backtest_price) / self.backtest_price
        return diff * self.direction.sign * 10_000

    @property
    def notional(self) -> float:
        """What the paper fills were worth."""
        return self.paper_quantity * (self.paper_price or 0.0)

    def describe(self) -> str:
        name = f"{self.symbol} {self.direction.name}"
        paper = _side(self.paper_quantity, self.paper_price)
        backtest = _side(self.backtest_quantity, self.backtest_price)
        cost = self.cost_bps
        if cost is None:
            verdict = "only on paper" if self.paper_quantity else "only in the backtest"
        else:
            verdict = f"{cost:+.1f} bps"
            if self.paper_quantity != self.backtest_quantity:
                verdict += ", other quantity"
        return f"{name:<11} paper {paper:<18} backtest {backtest:<18} {verdict}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "day": self.day.isoformat(),
            "symbol": self.symbol,
            "direction": self.direction.name,
            "paper_quantity": self.paper_quantity,
            "paper_price": self.paper_price,
            "backtest_quantity": self.backtest_quantity,
            "backtest_price": self.backtest_price,
            "cost_bps": self.cost_bps,
        }


@dataclass(frozen=True)
class DayComparison:
    """Equity at the end of a day, and the day's fills, on paper and in the backtest.

    The paper equity is ``None`` for a day the trader did not mark, because it
    was down.
    """

    day: date
    paper_equity: float | None
    backtest_equity: float | None
    fills: tuple[FillComparison, ...]

    @property
    def gap_pct(self) -> float | None:
        """Paper equity against the backtest's, in percent."""
        if self.paper_equity is None or not self.backtest_equity:
            return None
        return (self.paper_equity / self.backtest_equity - 1) * 100

    def to_dict(self) -> dict[str, Any]:
        return {
            "day": self.day.isoformat(),
            "paper_equity": self.paper_equity,
            "backtest_equity": self.backtest_equity,
            "gap_pct": self.gap_pct,
            "fills": [f.to_dict() for f in self.fills],
        }


@dataclass(frozen=True)
class Comparison:
    """A paper session against a backtest of its config over its bars."""

    session: PaperSession
    days: tuple[DayComparison, ...]
    paper_commission: float
    backtest_commission: float
    pending_fills: int  # paper fills after the last bar, which the backtest cannot have yet

    # ------------------------------------------------------------------ summary

    @property
    def fills(self) -> tuple[FillComparison, ...]:
        return tuple(f for d in self.days for f in d.fills)

    @property
    def paper_return_pct(self) -> float | None:
        marked = [d.paper_equity for d in self.days if d.paper_equity is not None]
        return (marked[-1] / self.session.starting_equity - 1) * 100 if marked else None

    @property
    def backtest_return_pct(self) -> float | None:
        marked = [d.backtest_equity for d in self.days if d.backtest_equity is not None]
        return (marked[-1] / self.session.starting_equity - 1) * 100 if marked else None

    @property
    def mean_cost_bps(self) -> float | None:
        """The paper prices' cost against the backtest's, weighted by value."""
        matched = [f for f in self.fills if f.matched]
        total = math.fsum(f.notional for f in matched)
        if not total:
            return None
        return math.fsum(f.notional * (f.cost_bps or 0.0) for f in matched) / total

    @property
    def worst(self) -> FillComparison | None:
        """The matched fills with the highest cost."""
        matched = [f for f in self.fills if f.matched]
        return max(matched, key=lambda f: f.cost_bps or 0.0) if matched else None

    @property
    def tracking_error_pct(self) -> float | None:
        """Annualised spread of daily paper returns around the backtest's, in percent.

        Only days marked on both sides count. ``None`` before there are two.
        """
        paper, backtest = self.session.starting_equity, self.session.starting_equity
        diffs = []
        for d in self.days:
            if d.paper_equity is None or d.backtest_equity is None:
                continue
            diffs.append(d.paper_equity / paper - d.backtest_equity / backtest)
            paper, backtest = d.paper_equity, d.backtest_equity
        if len(diffs) < 2:
            return None
        return statistics.stdev(diffs) * math.sqrt(TRADING_DAYS) * 100

    def counts(self) -> dict[str, int]:
        fills = self.fills
        return {
            "matched": sum(f.matched for f in fills),
            "paper_only": sum(f.backtest_quantity == 0 for f in fills),
            "backtest_only": sum(f.paper_quantity == 0 for f in fills),
            "other_quantity": sum(
                f.matched and f.paper_quantity != f.backtest_quantity for f in fills
            ),
        }

    # ------------------------------------------------------------------ days

    def day(self, day: date | None = None) -> DayComparison:
        """The comparison for *day*, by default the last.

        Raises:
            TradingError: if the session has no bar on *day*.
        """
        if day is None:
            return self.days[-1]
        for d in self.days:
            if d.day == day:
                return d
        first, last = self.days[0].day, self.days[-1].day
        raise TradingError(f"the session has no bars on {day}; it traded from {first} to {last}")

    # ------------------------------------------------------------------ output

    def text(self, day: date | None = None, *, table: bool = True) -> str:
        """The report on *day* (by default the last), the session so far and, with *table*,
        every day's equity."""
        today = self.day(day)
        lines = [*self._header(), "", *_day_lines(today), "", *self._summary()]
        if table:
            lines += ["", *self._table()]
        return "\n".join(lines)

    def _header(self) -> list[str]:
        s = self.session
        name = "Dry run" if s.kind == "dry-run" else "Paper session"
        resumed = f", resumed {len(s.run_ids) - 1}x: {' '.join(s.run_ids)}" if s.run_ids[1:] else ""
        traded = len({b.timestamp for b in s.bars if b.timestamp >= s.first_bar})
        warm = (
            f"after {s.warmup_bars} warm-up bar(s)"
            if s.warmup_bars
            else "without a warm-up (the session did not store one)"
        )
        return [
            f"{name} {s.run_id}: {s.strategy} on {', '.join(s.symbols)}, "
            f"{s.config.paper.timeframe} bars{resumed}",
            f"Backtest: the same config over the same {traded} bar(s), {warm}",
        ]

    def _summary(self) -> list[str]:
        first, last = self.days[0].day, self.days[-1].day
        n = self.counts()
        lines = [
            f"Session to date: {first} to {last}, {len(self.days)} day(s)",
            f"  return      paper {_pct(self.paper_return_pct)}   "
            f"backtest {_pct(self.backtest_return_pct)}",
            f"  fills       {n['matched']} matched, {n['paper_only']} only on paper, "
            f"{n['backtest_only']} only in the backtest, {n['other_quantity']} with another "
            "quantity",
        ]
        worst, mean = self.worst, self.mean_cost_bps
        if worst is not None and mean is not None:
            lines.append(
                f"  prices      {mean:+.1f} bps against the backtest (positive is worse); "
                f"worst {worst.cost_bps:+.1f} bps, {worst.symbol} {worst.direction.name} "
                f"on {worst.day}"
            )
        lines.append(
            f"  commission  paper {self.paper_commission:,.2f}   "
            f"backtest {self.backtest_commission:,.2f}"
        )
        tracking = self.tracking_error_pct
        if tracking is not None:
            lines.append(f"  tracking    {tracking:.2f}% a year (daily returns, paper - backtest)")
        if self.pending_fills:
            lines.append(
                f"  pending     {self.pending_fills} paper fill(s) after {last}, compared once "
                "the next bar is in"
            )
        return lines

    def _table(self) -> list[str]:
        lines = [f"{'Day':<12}{'Paper':>15}{'Backtest':>15}{'Gap':>9}   Fills (paper/backtest)"]
        for d in self.days:
            paper = sum(f.paper_quantity > 0 for f in d.fills)
            backtest = sum(f.backtest_quantity > 0 for f in d.fills)
            lines.append(
                f"{d.day.isoformat():<12}{_money(d.paper_equity):>15}"
                f"{_money(d.backtest_equity):>15}{_pct(d.gap_pct):>9}   {paper}/{backtest}"
            )
        return lines

    def to_dict(self, day: date | None = None) -> dict[str, Any]:
        """The whole comparison, with *day* (by default the last) as ``day``."""
        s, worst = self.session, self.worst
        return {
            "run_ids": list(s.run_ids),
            "kind": s.kind,
            "strategy": s.strategy,
            "symbols": list(s.symbols),
            "timeframe": s.config.paper.timeframe,
            "warmup_bars": s.warmup_bars,
            "day": self.day(day).to_dict(),
            "summary": {
                "first_day": self.days[0].day.isoformat(),
                "last_day": self.days[-1].day.isoformat(),
                "days": len(self.days),
                "paper_return_pct": self.paper_return_pct,
                "backtest_return_pct": self.backtest_return_pct,
                **self.counts(),
                "mean_cost_bps": self.mean_cost_bps,
                "worst": worst.to_dict() if worst is not None else None,
                "paper_commission": self.paper_commission,
                "backtest_commission": self.backtest_commission,
                "tracking_error_pct": self.tracking_error_pct,
                "pending_fills": self.pending_fills,
            },
            "days": [d.to_dict() for d in self.days],
        }


def compare_session(session: PaperSession, strategy: AnyStrategy | None = None) -> Comparison:
    """Backtest *session*'s config over its bars, and compare the two.

    The backtest warms up on the bars the session warmed up on and starts in
    the position the session started in.

    Args:
        session:  The paper session.
        strategy: The strategy it traded, if its config cannot build it (a
                  custom strategy, not in the registry).

    Raises:
        TradingError: if the config builds a strategy other than the one traded.
    """
    config = session.config.with_overrides({"persistence.enabled": False})
    if strategy is None:
        strategy = build_strategy(config.strategy, config.simulation.seed, session.symbols)
    if strategy.name != session.strategy:
        raise TradingError(
            f"session {session.run_id} traded {session.strategy}, but its config builds "
            f"{strategy.name}"
        )
    feeds = [
        MemoryFeed(symbol, [b for b in session.bars if b.symbol == symbol])
        for symbol in session.symbols
    ]
    backtest = BacktestEngine(
        config, feeds=feeds, strategy=strategy, warmup_until=session.first_bar
    ).run()

    backtest_equity = _end_of_day(backtest.equity_curve)
    paper_equity = _end_of_day(session.equity)
    last = max(backtest_equity)
    paper_fills = [f for f in session.fills if trading_day(f.timestamp) <= last]
    fills = _fill_groups(paper_fills, backtest.fills)
    days = sorted(set(backtest_equity) | {day for day, _, _ in fills})
    return Comparison(
        session=session,
        days=tuple(
            DayComparison(
                day=day,
                paper_equity=paper_equity.get(day),
                backtest_equity=backtest_equity.get(day),
                fills=tuple(c for key, c in sorted(fills.items()) if key[0] == day),
            )
            for day in days
        ),
        paper_commission=math.fsum(f.commission for f in paper_fills),
        backtest_commission=math.fsum(f.commission for f in backtest.fills),
        pending_fills=len(session.fills) - len(paper_fills),
    )


def _end_of_day(curve: Iterable[tuple[datetime, float]]) -> dict[date, float]:
    return {trading_day(t): equity for t, equity in sorted(curve)}


def _fill_groups(
    paper: Sequence[FillEvent], backtest: Sequence[FillEvent]
) -> dict[tuple[date, str, str], FillComparison]:
    totals: dict[tuple[date, str, str], list[float]] = defaultdict(lambda: [0, 0.0, 0, 0.0])
    for side, fills in ((0, paper), (2, backtest)):
        for f in fills:
            total = totals[trading_day(f.timestamp), f.symbol, f.direction.name]
            total[side] += f.quantity
            total[side + 1] += f.quantity * f.fill_price
    return {
        key: FillComparison(
            day=key[0],
            symbol=key[1],
            direction=Direction[key[2]],
            paper_quantity=int(pq),
            paper_price=pv / pq if pq else None,
            backtest_quantity=int(bq),
            backtest_price=bv / bq if bq else None,
        )
        for key, (pq, pv, bq, bv) in totals.items()
    }


# --------------------------------------------------------------------------- formatting


def _day_lines(d: DayComparison) -> list[str]:
    gap = f"   gap {_pct(d.gap_pct)}" if d.gap_pct is not None else ""
    lines = [
        f"{d.day}",
        f"  equity      paper {_money(d.paper_equity)}   backtest {_money(d.backtest_equity)}{gap}",
    ]
    lines += [f"  fill        {f.describe()}" for f in d.fills] or ["  fills       none"]
    return lines


def _side(quantity: int, price: float | None) -> str:
    return f"{quantity} @ {price:,.2f}" if price is not None else "none"


def _money(value: float | None) -> str:
    return f"{value:,.2f}" if value is not None else "-"


def _pct(value: float | None) -> str:
    return f"{value:+.2f}%" if value is not None else "-"
