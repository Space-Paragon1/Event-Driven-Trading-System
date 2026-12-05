"""SQLite schema, versioning and migrations shared by every writer."""

from __future__ import annotations

import sqlite3

from trading.errors import DataError

# A new table needs no new version: every version creates the tables it
# knows, and older ones leave the others alone. Bump it to change a table.
SCHEMA_VERSION = 4

_TABLES = """
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    symbols TEXT NOT NULL,
    strategy TEXT NOT NULL,
    config_json TEXT NOT NULL,
    report_json TEXT,
    kind TEXT NOT NULL DEFAULT 'backtest',
    resumed_from TEXT
);
CREATE TABLE IF NOT EXISTS market_data (
    run_id TEXT NOT NULL, symbol TEXT, timestamp TEXT,
    open REAL, high REAL, low REAL, close REAL, volume INTEGER
);
CREATE TABLE IF NOT EXISTS warmup_bars (
    run_id TEXT NOT NULL, symbol TEXT, timestamp TEXT,
    open REAL, high REAL, low REAL, close REAL, volume INTEGER
);
CREATE TABLE IF NOT EXISTS signals (
    run_id TEXT NOT NULL, symbol TEXT, timestamp TEXT, direction TEXT, strength REAL
);
CREATE TABLE IF NOT EXISTS orders (
    run_id TEXT NOT NULL, order_id TEXT, symbol TEXT, timestamp TEXT,
    order_type TEXT, direction TEXT, quantity INTEGER, price REAL,
    limit_price REAL, stop_price REAL, time_in_force TEXT, reduce_only INTEGER, tag TEXT
);
CREATE TABLE IF NOT EXISTS approved_orders (
    run_id TEXT NOT NULL, order_id TEXT, symbol TEXT, timestamp TEXT,
    order_type TEXT, direction TEXT, quantity INTEGER, price REAL,
    limit_price REAL, stop_price REAL, time_in_force TEXT, reduce_only INTEGER, tag TEXT
);
CREATE TABLE IF NOT EXISTS risk_vetos (
    run_id TEXT NOT NULL, order_id TEXT, symbol TEXT, timestamp TEXT, reason TEXT
);
CREATE TABLE IF NOT EXISTS cancellations (
    run_id TEXT NOT NULL, order_id TEXT, symbol TEXT, timestamp TEXT,
    unfilled_quantity INTEGER, reason TEXT
);
CREATE TABLE IF NOT EXISTS fills (
    run_id TEXT NOT NULL, fill_id TEXT, order_id TEXT, symbol TEXT, timestamp TEXT,
    direction TEXT, quantity INTEGER, fill_price REAL, commission REAL
);
CREATE TABLE IF NOT EXISTS cash_flows (
    run_id TEXT NOT NULL, timestamp TEXT, kind TEXT, symbol TEXT, amount REAL
);
CREATE TABLE IF NOT EXISTS portfolio_updates (
    run_id TEXT NOT NULL, timestamp TEXT, cash REAL, equity REAL,
    realized_pnl REAL, unrealized_pnl REAL, gross_exposure REAL, net_exposure REAL
);
CREATE TABLE IF NOT EXISTS positions (
    run_id TEXT NOT NULL, timestamp TEXT, symbol TEXT, quantity INTEGER, avg_cost REAL,
    mark REAL, realized_pnl REAL, unrealized_pnl REAL
);
CREATE TABLE IF NOT EXISTS targets (
    run_id TEXT NOT NULL, symbol TEXT, timestamp TEXT, target INTEGER
);
CREATE TABLE IF NOT EXISTS sweeps (
    sweep_id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    kind TEXT NOT NULL,
    metric TEXT NOT NULL,
    config_json TEXT NOT NULL,
    grid_json TEXT NOT NULL,
    summary_json TEXT
);
CREATE TABLE IF NOT EXISTS sweep_results (
    sweep_id TEXT NOT NULL, fold INTEGER, phase TEXT, params_json TEXT NOT NULL,
    report_json TEXT, error TEXT
);
"""

_INDEXES = """
CREATE INDEX IF NOT EXISTS idx_market_data_run ON market_data(run_id);
CREATE INDEX IF NOT EXISTS idx_warmup_bars_run ON warmup_bars(run_id);
CREATE INDEX IF NOT EXISTS idx_signals_run ON signals(run_id);
CREATE INDEX IF NOT EXISTS idx_orders_run ON orders(run_id);
CREATE INDEX IF NOT EXISTS idx_approved_orders_run ON approved_orders(run_id);
CREATE INDEX IF NOT EXISTS idx_risk_vetos_run ON risk_vetos(run_id);
CREATE INDEX IF NOT EXISTS idx_cancellations_run ON cancellations(run_id);
CREATE INDEX IF NOT EXISTS idx_fills_run ON fills(run_id);
CREATE INDEX IF NOT EXISTS idx_cash_flows_run ON cash_flows(run_id);
CREATE INDEX IF NOT EXISTS idx_portfolio_updates_run ON portfolio_updates(run_id);
CREATE INDEX IF NOT EXISTS idx_positions_run ON positions(run_id);
CREATE INDEX IF NOT EXISTS idx_targets_run ON targets(run_id);
CREATE INDEX IF NOT EXISTS idx_sweep_results_sweep ON sweep_results(sweep_id);
"""

# v2 (0.2.x): single-symbol runs and per-symbol portfolio rows.
_MIGRATE_2_TO_3 = """
ALTER TABLE runs RENAME COLUMN symbol TO symbols;
ALTER TABLE runs ADD COLUMN kind TEXT NOT NULL DEFAULT 'backtest';
ALTER TABLE orders ADD COLUMN limit_price REAL;
ALTER TABLE orders ADD COLUMN stop_price REAL;
ALTER TABLE orders ADD COLUMN time_in_force TEXT;
ALTER TABLE orders ADD COLUMN reduce_only INTEGER;
ALTER TABLE orders ADD COLUMN tag TEXT;
ALTER TABLE approved_orders ADD COLUMN limit_price REAL;
ALTER TABLE approved_orders ADD COLUMN stop_price REAL;
ALTER TABLE approved_orders ADD COLUMN time_in_force TEXT;
ALTER TABLE approved_orders ADD COLUMN reduce_only INTEGER;
ALTER TABLE approved_orders ADD COLUMN tag TEXT;
ALTER TABLE portfolio_updates RENAME TO _portfolio_updates_v2;
CREATE TABLE portfolio_updates (
    run_id TEXT NOT NULL, timestamp TEXT, cash REAL, equity REAL,
    realized_pnl REAL, unrealized_pnl REAL, gross_exposure REAL, net_exposure REAL
);
CREATE TABLE positions (
    run_id TEXT NOT NULL, timestamp TEXT, symbol TEXT, quantity INTEGER, avg_cost REAL,
    mark REAL, realized_pnl REAL, unrealized_pnl REAL
);
INSERT INTO portfolio_updates
    SELECT run_id, timestamp, cash, equity, realized_pnl, unrealized_pnl,
           ABS(equity - cash), equity - cash
    FROM _portfolio_updates_v2;
INSERT INTO positions
    SELECT run_id, timestamp, symbol, position, avg_cost,
           CASE WHEN position != 0 THEN avg_cost + unrealized_pnl / position END,
           realized_pnl, unrealized_pnl
    FROM _portfolio_updates_v2;
DROP TABLE _portfolio_updates_v2;
DROP INDEX IF EXISTS idx_portfolio_updates_run;
"""

# v3 (0.3.x): paper sessions could not be resumed. The targets table is
# created with the others after migrating.
_MIGRATE_3_TO_4 = """
ALTER TABLE runs ADD COLUMN resumed_from TEXT;
"""

_MIGRATIONS = {2: _MIGRATE_2_TO_3, 3: _MIGRATE_3_TO_4}


def connect(db_path: str) -> sqlite3.Connection:
    """Open *db_path*, creating or migrating the schema to :data:`SCHEMA_VERSION`.

    Raises:
        DataError: if the file is not a SQLite database, or holds a schema
            this version cannot read or migrate.
    """
    conn = sqlite3.connect(db_path)
    try:
        _init_schema(conn, db_path)
    except sqlite3.DatabaseError as exc:
        conn.close()
        raise DataError(f"{db_path} is not a usable SQLite database: {exc}") from exc
    except BaseException:
        conn.close()
        raise
    return conn


def _init_schema(conn: sqlite3.Connection, db_path: str) -> None:
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    has_tables = (
        conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' LIMIT 1").fetchone()
        is not None
    )
    if (version == 0 and has_tables) or version > SCHEMA_VERSION:
        raise DataError(
            f"{db_path} uses an incompatible schema (version {version}, expected "
            f"{SCHEMA_VERSION}). Delete it or choose a different persistence.db_path."
        )
    try:
        while has_tables and version < SCHEMA_VERSION:
            migration = _MIGRATIONS.get(version)
            if migration is None:  # pragma: no cover - no such released version
                raise DataError(f"{db_path}: no migration from schema version {version}")
            conn.executescript(f"BEGIN;\n{migration}\nCOMMIT;")
            version += 1
    except sqlite3.Error:
        conn.rollback()
        raise
    conn.executescript(_TABLES + _INDEXES)
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    conn.commit()
