"""SQLite persistence — an append-only, per-run event store."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Sequence
from datetime import UTC, datetime
from types import TracebackType
from typing import Any

from trading.bus.event_bus import EventBus
from trading.events.types import (
    ApprovedOrderEvent,
    CashFlowEvent,
    FillEvent,
    MarketDataEvent,
    OrderCancelledEvent,
    OrderEvent,
    PortfolioUpdateEvent,
    RiskVetoEvent,
    SignalEvent,
    TargetEvent,
)
from trading.persistence.schema import SCHEMA_VERSION, connect

__all__ = ["SCHEMA_VERSION", "SQLiteWriter"]

_ORDER_COLUMNS = (
    "run_id, order_id, symbol, timestamp, order_type, direction, quantity, price, "
    "limit_price, stop_price, time_in_force, reduce_only, tag"
)


class SQLiteWriter:
    """Persists every event of a run, tagged with ``run_id``, to SQLite.

    Each run gets one row in ``runs`` (config and final report as JSON) plus
    one row per event in the per-type tables, and one ``positions`` row per
    symbol per bar. Everything is written in a single transaction: committed
    on a clean exit and rolled back on an exception, so a crashed run leaves
    no partial data behind.

    Older databases are migrated in place (see :mod:`trading.persistence.schema`).

    Use as a context manager::

        with SQLiteWriter("trading.db", run_id) as db:
            db.start_run(symbols=["AAPL"], strategy="rsi", config={...})
            db.register(bus)
            ...
            db.finish_run(report.to_dict())

    Args:
        db_path: Database file, or ``":memory:"``.
        run_id:  Identifier stamped on every row.
        clock:   Current time (UTC) for the run's start and finish times.

    Raises:
        DataError: if the file is not SQLite or holds an incompatible schema.
    """

    def __init__(
        self, db_path: str, run_id: str, *, clock: Callable[[], datetime] | None = None
    ) -> None:
        self.run_id = run_id
        self._clock = clock or (lambda: datetime.now(UTC))
        self._conn = connect(db_path)

    # ------------------------------------------------------------------
    # Lifecycle

    def __enter__(self) -> SQLiteWriter:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if exc_type is None:
            self._conn.commit()
        else:
            self._conn.rollback()
        self._conn.close()

    def close(self) -> None:
        """Commit and close (for use without ``with``)."""
        self._conn.commit()
        self._conn.close()

    def commit(self) -> None:
        """Commit what has been written so far (long-running paper sessions)."""
        self._conn.commit()

    def start_run(
        self,
        *,
        symbols: Sequence[str],
        strategy: str,
        config: dict[str, Any],
        kind: str = "backtest",
        resumed_from: str | None = None,
    ) -> None:
        self._conn.execute(
            "INSERT INTO runs (run_id, started_at, symbols, strategy, config_json, kind, "
            "resumed_from) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                self.run_id,
                self._now(),
                ",".join(symbols),
                strategy,
                json.dumps(config, sort_keys=True),
                kind,
                resumed_from,
            ),
        )

    def record_warmup(self, bars: Iterable[MarketDataEvent]) -> None:
        """Store the bars a paper session warmed up on, so it can be replayed exactly."""
        self._conn.executemany(
            "INSERT INTO warmup_bars VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [(self.run_id, *_bar_row(b)) for b in bars],
        )

    def finish_run(self, report: dict[str, Any]) -> None:
        self._conn.execute(
            "UPDATE runs SET finished_at = ?, report_json = ? WHERE run_id = ?",
            (self._now(), json.dumps(report, sort_keys=True), self.run_id),
        )

    # ------------------------------------------------------------------
    # Event handlers

    def register(self, bus: EventBus) -> None:
        bus.subscribe(MarketDataEvent, self._on_market_data)
        bus.subscribe(SignalEvent, self._on_signal)
        bus.subscribe(OrderEvent, self._on_order)
        bus.subscribe(ApprovedOrderEvent, self._on_approved_order)
        bus.subscribe(RiskVetoEvent, self._on_risk_veto)
        bus.subscribe(OrderCancelledEvent, self._on_cancelled)
        bus.subscribe(FillEvent, self._on_fill)
        bus.subscribe(CashFlowEvent, self._on_cash_flow)
        bus.subscribe(PortfolioUpdateEvent, self._on_portfolio_update)
        bus.subscribe(TargetEvent, self._on_target)

    def _now(self) -> str:
        return self._clock().astimezone(UTC).isoformat(timespec="seconds")

    def _insert(self, table: str, *values: object) -> None:
        placeholders = ",".join("?" * (len(values) + 1))
        self._conn.execute(f"INSERT INTO {table} VALUES ({placeholders})", (self.run_id, *values))

    def _on_market_data(self, e: MarketDataEvent) -> None:
        self._insert("market_data", *_bar_row(e))

    def _on_signal(self, e: SignalEvent) -> None:
        self._insert("signals", e.symbol, e.timestamp.isoformat(), e.direction.name, e.strength)

    def _write_order(self, table: str, e: OrderEvent) -> None:
        self._conn.execute(
            f"INSERT INTO {table} ({_ORDER_COLUMNS}) VALUES ({','.join('?' * 13)})",
            (
                self.run_id,
                e.order_id,
                e.symbol,
                e.timestamp.isoformat(),
                e.order_type.name,
                e.direction.name,
                e.quantity,
                e.price,
                e.limit_price,
                e.stop_price,
                e.time_in_force.name,
                int(e.reduce_only),
                e.tag,
            ),
        )

    def _on_order(self, e: OrderEvent) -> None:
        self._write_order("orders", e)

    def _on_approved_order(self, e: ApprovedOrderEvent) -> None:
        self._write_order("approved_orders", e)

    def _on_risk_veto(self, e: RiskVetoEvent) -> None:
        self._insert("risk_vetos", e.order_id, e.symbol, e.timestamp.isoformat(), e.reason)

    def _on_cancelled(self, e: OrderCancelledEvent) -> None:
        self._insert(
            "cancellations",
            e.order_id,
            e.symbol,
            e.timestamp.isoformat(),
            e.unfilled_quantity,
            e.reason,
        )

    def _on_fill(self, e: FillEvent) -> None:
        self._insert(
            "fills",
            e.fill_id,
            e.order_id,
            e.symbol,
            e.timestamp.isoformat(),
            e.direction.name,
            e.quantity,
            e.fill_price,
            e.commission,
        )

    def _on_cash_flow(self, e: CashFlowEvent) -> None:
        self._insert("cash_flows", e.timestamp.isoformat(), e.kind, e.symbol, e.amount)

    def _on_portfolio_update(self, e: PortfolioUpdateEvent) -> None:
        ts = e.timestamp.isoformat()
        self._insert(
            "portfolio_updates",
            ts,
            e.cash,
            e.equity,
            e.realized_pnl,
            e.unrealized_pnl,
            round(e.gross_exposure, 6),
            round(e.net_exposure, 6),
        )
        self._conn.executemany(
            "INSERT INTO positions VALUES (?,?,?,?,?,?,?,?)",
            [
                (
                    self.run_id,
                    ts,
                    p.symbol,
                    p.quantity,
                    p.avg_cost,
                    p.mark,
                    p.realized_pnl,
                    p.unrealized_pnl,
                )
                for p in e.positions
            ],
        )

    def _on_target(self, e: TargetEvent) -> None:
        self._insert("targets", e.symbol, e.timestamp.isoformat(), e.target)


def _bar_row(e: MarketDataEvent) -> tuple[object, ...]:
    return (e.symbol, e.timestamp.isoformat(), e.open, e.high, e.low, e.close, e.volume)
