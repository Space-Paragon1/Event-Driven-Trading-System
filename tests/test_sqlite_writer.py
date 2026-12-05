"""Tests for SQLiteWriter."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from tests.factories import approved, bar, fill, order, publish_all, signal, snapshot, ts
from trading.bus.event_bus import EventBus
from trading.errors import DataError
from trading.events.types import Direction, OrderCancelledEvent, RiskVetoEvent, TargetEvent
from trading.persistence import schema
from trading.persistence.sqlite_writer import SCHEMA_VERSION, SQLiteWriter

TABLES = (
    "runs", "market_data", "signals", "orders", "approved_orders",
    "risk_vetos", "cancellations", "fills", "portfolio_updates", "positions", "targets",
)  # fmt: skip


def _count(path: Path, table: str, run_id: str | None = None) -> int:
    with closing(sqlite3.connect(path)) as conn:
        if run_id is None:
            return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
        sql = f"SELECT COUNT(*) FROM {table} WHERE run_id = ?"
        return int(conn.execute(sql, (run_id,)).fetchone()[0])


def _write_run(path: Path, run_id: str) -> None:
    bus = EventBus()
    with SQLiteWriter(str(path), run_id) as db:
        db.start_run(symbols=["AAPL"], strategy="test", config={"k": 1})
        db.register(bus)
        publish_all(
            bus,
            bar(150.0),
            signal(Direction.BUY),
            order(),
            approved(),
            RiskVetoEvent(symbol="AAPL", timestamp=ts(), order_id="O2", reason="limit"),
            OrderCancelledEvent(
                symbol="AAPL", timestamp=ts(), order_id="O3", unfilled_quantity=5, reason="x"
            ),
            fill(Direction.BUY),
            snapshot(100_000.0),
            TargetEvent(symbol="AAPL", timestamp=ts(), target=100),
        )
        db.finish_run({"total_return_pct": 1.5})


def test_schema_is_created_and_versioned(tmp_path: Path) -> None:
    path = tmp_path / "t.db"
    SQLiteWriter(str(path), "r1").close()
    with closing(sqlite3.connect(path)) as conn:
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        version = conn.execute("PRAGMA user_version").fetchone()[0]
    assert set(TABLES) <= names
    assert version == SCHEMA_VERSION


def test_every_event_type_is_persisted_with_run_id(tmp_path: Path) -> None:
    path = tmp_path / "t.db"
    _write_run(path, "run-a")
    for table in TABLES:
        assert _count(path, table, "run-a") == 1, table


def test_runs_are_kept_separate(tmp_path: Path) -> None:
    path = tmp_path / "t.db"
    _write_run(path, "run-a")
    _write_run(path, "run-b")
    assert _count(path, "fills") == 2
    assert _count(path, "fills", "run-b") == 1


def test_run_row_has_config_and_report(tmp_path: Path) -> None:
    path = tmp_path / "t.db"
    _write_run(path, "run-a")
    with closing(sqlite3.connect(path)) as conn:
        cfg, rep, finished = conn.execute(
            "SELECT config_json, report_json, finished_at FROM runs WHERE run_id = 'run-a'"
        ).fetchone()
    assert json.loads(cfg) == {"k": 1}
    assert json.loads(rep) == {"total_return_pct": 1.5}
    assert finished is not None


def test_exception_rolls_back_the_run(tmp_path: Path) -> None:
    path = tmp_path / "t.db"

    def crashing_run() -> None:
        bus = EventBus()
        with SQLiteWriter(str(path), "boom") as db:
            db.start_run(symbols=["AAPL"], strategy="test", config={})
            db.register(bus)
            publish_all(bus, bar(1.0))
            raise RuntimeError("crash mid-run")

    with pytest.raises(RuntimeError, match="crash mid-run"):
        crashing_run()
    assert _count(path, "runs") == 0
    assert _count(path, "market_data") == 0


def test_incompatible_legacy_schema_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "legacy.db"
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE fills (fill_id TEXT)")
        conn.commit()
    with pytest.raises(DataError, match="incompatible schema"):
        SQLiteWriter(str(path), "r1")


def test_non_database_file_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "not-a-db.db"
    path.write_bytes(b"this is not sqlite" * 100)
    with pytest.raises(DataError, match="not a usable SQLite database"):
        SQLiteWriter(str(path), "r1")


def test_run_row_records_symbols_and_kind(tmp_path: Path) -> None:
    path = tmp_path / "t.db"
    with SQLiteWriter(str(path), "r") as db:
        db.start_run(symbols=["KO", "PEP"], strategy="pairs", config={}, kind="paper")
        db.commit()
    with closing(sqlite3.connect(path)) as conn:
        row = conn.execute("SELECT symbols, kind FROM runs").fetchone()
    assert row == ("KO,PEP", "paper")


def test_order_details_are_stored(tmp_path: Path) -> None:
    from trading.events.types import OrderType, TimeInForce

    path = tmp_path / "t.db"
    bus = EventBus()
    with SQLiteWriter(str(path), "r") as db:
        db.register(bus)
        publish_all(bus, approved(Direction.SELL, order_type=OrderType.STOP, stop_price=95.0,
                                  tif=TimeInForce.GTC, reduce_only=True))  # fmt: skip
    with closing(sqlite3.connect(path)) as conn:
        row = conn.execute(
            "SELECT order_type, stop_price, time_in_force, reduce_only, tag FROM approved_orders"
        ).fetchone()
    assert row == ("STOP", 95.0, "GTC", 1, "signal")


def test_snapshot_writes_one_position_row_per_symbol(tmp_path: Path) -> None:
    path = tmp_path / "t.db"
    bus = EventBus()
    with SQLiteWriter(str(path), "r") as db:
        db.register(bus)
        publish_all(bus, snapshot(100_000.0, position=10, mark=50.0))
    with closing(sqlite3.connect(path)) as conn:
        sql = "SELECT gross_exposure, net_exposure FROM portfolio_updates"
        gross, net = conn.execute(sql).fetchone()
        rows = conn.execute("SELECT symbol, quantity, mark FROM positions").fetchall()
    assert (gross, net) == (500.0, 500.0)
    assert rows == [("AAPL", 10, 50.0)]


V2_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    symbol TEXT NOT NULL,
    strategy TEXT NOT NULL,
    config_json TEXT NOT NULL,
    report_json TEXT
);
CREATE TABLE IF NOT EXISTS market_data (
    run_id TEXT NOT NULL, symbol TEXT, timestamp TEXT,
    open REAL, high REAL, low REAL, close REAL, volume INTEGER
);
CREATE TABLE IF NOT EXISTS signals (
    run_id TEXT NOT NULL, symbol TEXT, timestamp TEXT, direction TEXT, strength REAL
);
CREATE TABLE IF NOT EXISTS orders (
    run_id TEXT NOT NULL, order_id TEXT, symbol TEXT, timestamp TEXT,
    order_type TEXT, direction TEXT, quantity INTEGER, price REAL
);
CREATE TABLE IF NOT EXISTS approved_orders (
    run_id TEXT NOT NULL, order_id TEXT, symbol TEXT, timestamp TEXT,
    order_type TEXT, direction TEXT, quantity INTEGER, price REAL
);
CREATE TABLE IF NOT EXISTS risk_vetos (
    run_id TEXT NOT NULL, order_id TEXT, symbol TEXT, timestamp TEXT, reason TEXT
);
CREATE TABLE IF NOT EXISTS fills (
    run_id TEXT NOT NULL, fill_id TEXT, order_id TEXT, symbol TEXT, timestamp TEXT,
    direction TEXT, quantity INTEGER, fill_price REAL, commission REAL
);
CREATE TABLE IF NOT EXISTS portfolio_updates (
    run_id TEXT NOT NULL, symbol TEXT, timestamp TEXT,
    position INTEGER, avg_cost REAL, realized_pnl REAL, unrealized_pnl REAL,
    cash REAL, equity REAL
);
CREATE INDEX IF NOT EXISTS idx_market_data_run ON market_data(run_id);
CREATE INDEX IF NOT EXISTS idx_signals_run ON signals(run_id);
CREATE INDEX IF NOT EXISTS idx_orders_run ON orders(run_id);
CREATE INDEX IF NOT EXISTS idx_approved_orders_run ON approved_orders(run_id);
CREATE INDEX IF NOT EXISTS idx_risk_vetos_run ON risk_vetos(run_id);
CREATE INDEX IF NOT EXISTS idx_fills_run ON fills(run_id);
CREATE INDEX IF NOT EXISTS idx_portfolio_updates_run ON portfolio_updates(run_id);
"""


def test_v2_database_is_migrated_in_place(tmp_path: Path) -> None:
    """A trading.db written by 0.2.x keeps its runs and gains the new tables."""
    path = tmp_path / "v2.db"
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript(V2_SCHEMA)
        conn.execute("PRAGMA user_version = 2")
        conn.execute(
            "INSERT INTO runs VALUES ('old', '2024-01-01', '2024-01-01', 'AAPL', 'rsi', '{}', '{}')"
        )
        conn.execute(
            "INSERT INTO portfolio_updates VALUES "
            "('old', 'AAPL', '2024-01-02', 100, 150.0, 0.0, 500.0, 85000.0, 100500.0)"
        )
        conn.execute(
            "INSERT INTO orders VALUES "
            "('old', 'O1', 'AAPL', '2024-01-02', 'MARKET', 'BUY', 100, 1.0)"
        )
        conn.commit()

    _write_run(path, "new")

    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        runs = conn.execute("SELECT run_id, symbols, kind FROM runs ORDER BY run_id").fetchall()
        assert runs == [("new", "AAPL", "backtest"), ("old", "AAPL", "backtest")]
        pu = conn.execute(
            "SELECT equity, gross_exposure, net_exposure FROM portfolio_updates WHERE run_id='old'"
        ).fetchone()
        assert pu == (100500.0, 15500.0, 15500.0)
        pos = conn.execute(
            "SELECT symbol, quantity, mark FROM positions WHERE run_id='old'"
        ).fetchone()
        assert pos == ("AAPL", 100, pytest.approx(155.0))
        old_order = conn.execute("SELECT tag FROM orders WHERE run_id='old'").fetchone()
        assert old_order == (None,)
    assert _count(path, "fills", "new") == 1


def test_v3_database_gains_session_links_and_targets(tmp_path: Path) -> None:
    """A trading.db written by 0.3.x: runs can now record the session they resumed."""
    path = tmp_path / "v3.db"
    v3_tables = schema._TABLES.replace(",\n    resumed_from TEXT", "")
    v3_tables = (
        v3_tables[: v3_tables.index("CREATE TABLE IF NOT EXISTS targets")]
        + v3_tables[v3_tables.index("CREATE TABLE IF NOT EXISTS sweeps") :]
    )
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript(v3_tables)
        conn.execute("PRAGMA user_version = 3")
        conn.execute(
            "INSERT INTO runs (run_id, started_at, symbols, strategy, config_json, kind) "
            "VALUES ('old', '2024-01-01', 'AAPL', 'rsi', '{}', 'paper')"
        )
        conn.commit()

    with SQLiteWriter(str(path), "new") as db:
        db.start_run(symbols=["AAPL"], strategy="rsi", config={}, kind="paper", resumed_from="old")

    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        rows = conn.execute("SELECT run_id, resumed_from FROM runs ORDER BY run_id").fetchall()
        assert rows == [("new", "old"), ("old", None)]
    assert _count(path, "targets") == 0
