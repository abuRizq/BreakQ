"""SQLite persistence for signals, trades, paper positions and engine state."""
from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timezone

from breakq.domain.models import Position, Signal, Trade

_SCHEMA = """
CREATE TABLE IF NOT EXISTS signals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    symbol TEXT NOT NULL,
    timeframe TEXT NOT NULL,
    strategy TEXT NOT NULL,
    direction TEXT NOT NULL,
    entry REAL, stop REAL, targets TEXT, atr REAL,
    score REAL, grade TEXT, components TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_signals_key ON signals(symbol, strategy, direction, ts);
CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol TEXT, strategy TEXT, direction TEXT,
    entry_ts TEXT, exit_ts TEXT,
    entry_price REAL, exit_price REAL, qty REAL,
    pnl REAL, fees REAL, r_multiple REAL, reason TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS positions (
    symbol TEXT PRIMARY KEY,
    data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    client_order_id TEXT,
    exchange_order_id TEXT,
    symbol TEXT, side TEXT, type TEXT, role TEXT, status TEXT,
    qty REAL, executed_qty REAL, avg_price REAL, stop_price REAL,
    reduce_only INTEGER, close_position INTEGER,
    signal_id TEXT, mode TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_orders_cid ON orders(client_order_id);
CREATE TABLE IF NOT EXISTS kv (
    key TEXT PRIMARY KEY,
    value TEXT
);
"""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class SignalStore:
    def __init__(self, path: str):
        directory = os.path.dirname(path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        self.conn = sqlite3.connect(path)
        self.conn.executescript(_SCHEMA)
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    # -- signals ----------------------------------------------------------
    def insert_signal(self, sig: Signal) -> None:
        d = sig.to_dict()
        self.conn.execute(
            "INSERT INTO signals (ts, symbol, timeframe, strategy, direction, entry, stop,"
            " targets, atr, score, grade, components, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                d["ts"], d["symbol"], d["timeframe"], d["strategy"], d["direction"],
                d["entry"], d["stop"], json.dumps(d["targets"]), d["atr"],
                d["score"], d["grade"], json.dumps(d["components"]), _now_iso(),
            ),
        )
        self.conn.commit()

    def has_recent_signal(self, symbol: str, strategy: str, direction: str, since_iso: str) -> bool:
        cur = self.conn.execute(
            "SELECT 1 FROM signals WHERE symbol=? AND strategy=? AND direction=? AND ts>=? LIMIT 1",
            (symbol, strategy, direction, since_iso),
        )
        return cur.fetchone() is not None

    # -- trades -----------------------------------------------------------
    def insert_trade(self, trade: Trade) -> None:
        d = trade.to_dict()
        self.conn.execute(
            "INSERT INTO trades (symbol, strategy, direction, entry_ts, exit_ts, entry_price,"
            " exit_price, qty, pnl, fees, r_multiple, reason, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                d["symbol"], d["strategy"], d["direction"], d["entry_ts"], d["exit_ts"],
                d["entry_price"], d["exit_price"], d["qty"], d["pnl"], d["fees"],
                d["r_multiple"], d["reason"], _now_iso(),
            ),
        )
        self.conn.commit()

    # -- paper positions / state ------------------------------------------
    def save_positions(self, positions: list[Position]) -> None:
        self.conn.execute("DELETE FROM positions")
        for pos in positions:
            self.conn.execute(
                "INSERT INTO positions (symbol, data) VALUES (?, ?)",
                (pos.symbol, json.dumps(pos.to_dict())),
            )
        self.conn.commit()

    def load_positions(self) -> list[Position]:
        cur = self.conn.execute("SELECT data FROM positions")
        return [Position.from_dict(json.loads(row[0])) for row in cur.fetchall()]

    # -- live order audit trail ------------------------------------------
    def record_order(self, report, *, role: str = "", signal_id: str = "",
                     mode: str = "live") -> None:
        """Append-only audit record of a placed/updated live order.  This is the
        forensic trail for a real-capital account — every order the engine sent,
        with its venue id and resolved status, recoverable after any crash."""
        self.conn.execute(
            "INSERT INTO orders (client_order_id, exchange_order_id, symbol, side,"
            " type, role, status, qty, executed_qty, avg_price, stop_price,"
            " reduce_only, close_position, signal_id, mode, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                report.client_order_id, report.exchange_order_id, report.symbol,
                report.side.value, report.type.value,
                getattr(report.role, "value", role), report.status.value,
                report.orig_qty, report.executed_qty, report.avg_price,
                report.stop_price, int(report.reduce_only),
                int(report.close_position), signal_id, mode, _now_iso(),
            ),
        )
        self.conn.commit()

    def recent_orders(self, limit: int = 50) -> list[dict]:
        cur = self.conn.execute(
            "SELECT client_order_id, symbol, side, type, role, status, qty,"
            " avg_price, signal_id, mode, created_at FROM orders"
            " ORDER BY id DESC LIMIT ?", (limit,),
        )
        cols = [c[0] for c in cur.description]
        return [dict(zip(cols, row)) for row in cur.fetchall()]

    def kv_set(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO kv (key, value) VALUES (?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, str(value)),
        )
        self.conn.commit()

    def kv_get(self, key: str, default: str | None = None) -> str | None:
        cur = self.conn.execute("SELECT value FROM kv WHERE key=?", (key,))
        row = cur.fetchone()
        return row[0] if row else default
