"""Resuming a paper session where the previous one stopped.

A paper session trades a virtual account inside the Alpaca paper account,
so a restarted trader cannot read its state from the broker alone: the cash
is virtual. It rebuilds the state from two sources:

- the run store, for where the previous session started (its virtual cash
  and any positions it carried over itself), the interest and borrow fees
  it accrued, the targets its order manager
  was working towards and the stop-loss levels it placed;
- the broker, for every share the previous session's orders traded,
  including fills the store never saw (the trader crashed, or a resting
  stop filled while it was down).

The rebuilt positions must match the paper account's before anything is
touched. Orders the previous session left open (its resting exits, or
anything in flight when it crashed) are then cancelled and their fills
counted: the new session places its own.
"""

from __future__ import annotations

import json
import logging
import math
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Protocol

from trading.errors import TradingError
from trading.events.types import CARRIED, Direction
from trading.live.alpaca import BrokerOrder, BrokerPosition, parse_time
from trading.persistence.schema import connect
from trading.portfolio.position import Position

log = logging.getLogger(__name__)

CANCEL_TIMEOUT = 30.0  # seconds to wait for the previous session's orders to cancel
_SUBMIT_MARGIN = timedelta(minutes=1)  # clock skew between this machine and the broker


class SessionBroker(Protocol):
    """The broker operations resuming needs (implemented by :class:`AlpacaClient`)."""

    def get_positions(self) -> list[BrokerPosition]: ...

    def list_open_orders(self, symbols: Sequence[str]) -> list[BrokerOrder]: ...

    def list_orders(self, symbols: Sequence[str], *, after: datetime) -> list[BrokerOrder]: ...

    def get_order(self, order_id: str) -> BrokerOrder: ...

    def cancel_order(self, order_id: str) -> bool: ...


@dataclass(frozen=True)
class PreviousSession:
    """What the run store knows about the session being resumed."""

    run_id: str
    started_at: datetime
    starting_cash: float
    cash_flows: float  # interest and borrow fees it paid or received
    carried: tuple[tuple[str, int, float], ...]  # (symbol, signed shares, price) it carried over
    protective: frozenset[str]  # IDs of its protective (reduce-only) orders
    targets: Mapping[str, tuple[int, datetime]]  # live target per symbol, and when it was set
    stops: Mapping[str, tuple[int, float]]  # last stop-loss per symbol: (side, stop price)
    seen_until: datetime | None  # the last bar it processed

    @property
    def prefix(self) -> str:
        """Start of the client order ID of every order it placed."""
        return f"{self.run_id}-"


@dataclass(frozen=True)
class ResumedState:
    """The previous session's virtual account, reconciled with the broker."""

    previous: PreviousSession
    cash: float
    positions: Mapping[str, Position]  # open positions only
    targets: Mapping[str, int]  # targets still being worked towards
    stops: Mapping[str, float]  # stop-loss level of each open position, where one was placed

    @property
    def cost(self) -> float:
        """What the open positions cost: cash plus this is the equity at cost."""
        return math.fsum(p.quantity * p.avg_cost for p in self.positions.values())

    def describe(self) -> str:
        held = ", ".join(
            f"{s} {p.quantity:+d} @ {p.avg_cost:.2f}" for s, p in sorted(self.positions.items())
        )
        return f"cash {self.cash:,.2f}; positions: {held or 'none'}"


def find_previous_session(db_path: str, symbols: Sequence[str]) -> PreviousSession | None:
    """The latest paper session (not a dry run) in *db_path* that traded exactly *symbols*."""
    if not Path(db_path).exists():
        return None
    conn = connect(db_path)
    try:
        rows = conn.execute(
            "SELECT run_id, started_at, symbols, config_json FROM runs WHERE kind = 'paper' "
            "ORDER BY started_at DESC, rowid DESC"
        ).fetchall()
        wanted = set(symbols)
        for run_id, started_at, run_symbols, config_json in rows:
            if set(run_symbols.split(",")) == wanted:
                return _load(conn, run_id, parse_time(started_at), json.loads(config_json))
        return None
    finally:
        conn.close()


def reconcile(
    broker: SessionBroker,
    previous: PreviousSession,
    symbols: Sequence[str],
    *,
    bar: timedelta,
    sleep: Callable[[float], None],
    timeout: float = CANCEL_TIMEOUT,
) -> ResumedState:
    """Rebuild *previous*'s account from the broker and take over from it.

    Raises:
        TradingError: if the paper account holds orders the previous session
            did not place, or positions its fills do not account for. Nothing
            has been changed at the broker when it does.
    """
    open_orders = broker.list_open_orders(symbols)
    foreign = sorted(
        {o.symbol for o in open_orders if not o.client_order_id.startswith(previous.prefix)}
    )
    if foreign:
        raise TradingError(
            f"the paper account has open orders in {', '.join(foreign)} that session "
            f"{previous.run_id} did not place; cancel them first"
        )
    state = _rebuild(broker, previous, symbols, bar)
    _check_positions(broker, state, symbols)
    if open_orders:
        log.info(
            "Cancelling %d order(s) left open by session %s; this session places its own",
            len(open_orders),
            previous.run_id,
        )
        _cancel_and_wait(broker, open_orders, sleep, timeout)
        state = _rebuild(broker, previous, symbols, bar)  # count fills that came in meanwhile
        _check_positions(broker, state, symbols)
    return state


# --------------------------------------------------------------------------- run store


def _load(
    conn: sqlite3.Connection, run_id: str, started_at: datetime, config: Mapping[str, object]
) -> PreviousSession:
    portfolio = config.get("portfolio")
    if not isinstance(portfolio, Mapping) or not isinstance(
        portfolio.get("starting_cash"), int | float
    ):
        raise TradingError(f"run {run_id} has no portfolio.starting_cash; it cannot be resumed")
    carried = tuple(
        (symbol, quantity * Direction[direction].sign, price)
        for symbol, direction, quantity, price in conn.execute(
            "SELECT symbol, direction, quantity, fill_price FROM fills "
            "WHERE run_id = ? AND order_id = ? ORDER BY rowid",
            (run_id, CARRIED),
        )
    )
    protective = frozenset(
        order_id
        for (order_id,) in conn.execute(
            "SELECT order_id FROM approved_orders WHERE run_id = ? AND reduce_only = 1", (run_id,)
        )
    )
    targets: dict[str, tuple[int, datetime]] = {}
    for symbol, timestamp, target in conn.execute(
        "SELECT symbol, timestamp, target FROM targets WHERE run_id = ? ORDER BY rowid", (run_id,)
    ):
        if target is None:
            targets.pop(symbol, None)
        else:
            targets[symbol] = (int(target), parse_time(timestamp))
    stops = {
        symbol: (Direction[direction].sign, float(price))
        for symbol, direction, price in conn.execute(
            "SELECT symbol, direction, stop_price FROM approved_orders WHERE run_id = ? "
            "AND reduce_only = 1 AND order_type = 'STOP' ORDER BY rowid",
            (run_id,),
        )
    }
    (cash_flows,) = conn.execute(
        "SELECT TOTAL(amount) FROM cash_flows WHERE run_id = ?", (run_id,)
    ).fetchone()
    (seen,) = conn.execute(
        "SELECT MAX(t) FROM (SELECT MAX(timestamp) AS t FROM portfolio_updates WHERE run_id = ? "
        "UNION ALL SELECT MAX(timestamp) FROM signals WHERE run_id = ?)",
        (run_id, run_id),
    ).fetchone()
    return PreviousSession(
        run_id=run_id,
        started_at=started_at,
        starting_cash=float(portfolio["starting_cash"]),
        cash_flows=float(cash_flows),
        carried=carried,
        protective=protective,
        targets=targets,
        stops=stops,
        seen_until=parse_time(seen) if seen else None,
    )


# --------------------------------------------------------------------------- broker


def _rebuild(
    broker: SessionBroker, previous: PreviousSession, symbols: Sequence[str], bar: timedelta
) -> ResumedState:
    positions: dict[str, Position] = {}
    cash = previous.starting_cash + previous.cash_flows
    for symbol, quantity, price in previous.carried:
        positions.setdefault(symbol, Position()).apply(quantity, price)
        cash -= quantity * price

    # (time, symbol, signed shares, average price, protective) of every order that traded
    executions: list[tuple[datetime, str, int, float, bool]] = []
    for order in broker.list_orders(symbols, after=previous.started_at - _SUBMIT_MARGIN):
        if not order.client_order_id.startswith(previous.prefix):
            continue
        order_id = order.client_order_id.removeprefix(previous.prefix)
        protective = order_id in previous.protective  # the legs of an OCO exit are too
        for part in (order, *order.legs):
            if part.filled_quantity <= 0 or not part.filled_avg_price:
                continue
            sign = 1 if part.side == "buy" else -1
            when = part.filled_at or part.submitted_at or previous.started_at
            executions.append(
                (when, part.symbol or order.symbol, sign * part.filled_quantity,
                 part.filled_avg_price, protective)
            )  # fmt: skip

    # One order per symbol trades at a time, so ordering by time replays them as they happened.
    ended: set[str] = set()
    for when, symbol, quantity, price, protective in sorted(executions, key=lambda e: e[0]):
        positions.setdefault(symbol, Position()).apply(quantity, price)
        cash -= quantity * price
        target = previous.targets.get(symbol)
        # A protective exit after the bar that set the target ends it, as it would have live.
        if protective and target is not None and when >= target[1] + bar:
            ended.add(symbol)

    held = {s: p for s, p in positions.items() if p.quantity}
    stops = {}
    for symbol, pos in held.items():
        side_and_price = previous.stops.get(symbol)
        if side_and_price is not None and side_and_price[0] == -_sign(pos.quantity):
            stops[symbol] = side_and_price[1]
    return ResumedState(
        previous=previous,
        cash=cash,
        positions=held,
        targets={s: t for s, (t, _) in previous.targets.items() if s not in ended},
        stops=stops,
    )


def _check_positions(broker: SessionBroker, state: ResumedState, symbols: Sequence[str]) -> None:
    held = {p.symbol: p.quantity for p in broker.get_positions() if p.symbol in symbols}
    expected = {s: p.quantity for s, p in state.positions.items()}
    wrong = sorted(s for s in held.keys() | expected.keys() if held.get(s, 0) != expected.get(s, 0))
    if wrong:
        listed = ", ".join(
            f"{s} {held.get(s, 0):+d} where it accounts for {expected.get(s, 0):+d}" for s in wrong
        )
        raise TradingError(
            f"cannot resume session {state.previous.run_id}: the paper account holds {listed}. "
            "Was the account traded outside the trader? Flatten these symbols and start a new "
            "session without --resume."
        )


def _cancel_and_wait(
    broker: SessionBroker,
    orders: Sequence[BrokerOrder],
    sleep: Callable[[float], None],
    timeout: float,
) -> None:
    for order in orders:
        broker.cancel_order(order.id)  # the legs of an OCO order go with it
    pending = [part.id for order in orders for part in (order, *order.legs)]
    for attempt in range(max(1, math.ceil(timeout))):
        pending = [order_id for order_id in pending if not broker.get_order(order_id).terminal]
        if not pending:
            return
        if attempt + 1 < max(1, math.ceil(timeout)):
            sleep(1.0)
    raise TradingError(
        f"orders {', '.join(pending)} did not cancel within {timeout:.0f} s; "
        "check the Alpaca dashboard and try again"
    )


def _sign(quantity: int) -> int:
    return (quantity > 0) - (quantity < 0)
