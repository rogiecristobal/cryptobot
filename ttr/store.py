"""
The TTR worker's own SQLite state, data/ttr_state.db. Nothing here is shared
with the existing bot's data/trades.db.

Tables:
  kv      small settings and markers: paused, last processed candle per coin.
  trades  one row per entry the worker attempted.

Trade status:
  pending  -> entry order being placed / not yet seen as a position
  open     -> position on Bitunix with the worker's SL
  closing  -> the worker asked Bitunix to close it (position may still exist)
  settling -> position is gone; waiting for Bitunix's position history (P&L)
  closed   -> final, P&L recorded
  failed   -> the entry never filled
"""
import json
import os
import pathlib
import sqlite3
import threading
import time
from typing import List, Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (
    key TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    client_id TEXT UNIQUE NOT NULL,     -- ttr<SYMBOL><signal candle open time, s>
    symbol TEXT NOT NULL,
    direction INTEGER NOT NULL,         -- 1 long, -1 short
    status TEXT NOT NULL,
    candle_time INTEGER NOT NULL,       -- signal candle open time (ms)
    signal_close REAL, atr REAL,
    risk_dist REAL NOT NULL,            -- signal close -> stop
    stop REAL NOT NULL,
    equity REAL, risk_amount REAL,
    qty REAL, leverage INTEGER, margin_mode TEXT,
    entry_price REAL, entry_time INTEGER,
    order_id TEXT, position_id TEXT,
    protected INTEGER DEFAULT 0,        -- SL confirmed on Bitunix
    exit_price REAL, exit_time INTEGER, exit_reason TEXT,
    fees REAL, funding REAL, pnl REAL, r_mult REAL,
    note TEXT,
    created_at REAL, updated_at REAL
);
"""

ACTIVE = ("pending", "open", "closing")   # may hold a Bitunix position


class Store:
    def __init__(self, path: str):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.path = path
        self.lock = threading.Lock()
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    # ---------- kv ----------

    def get(self, key: str, default=None):
        with self.lock:
            row = self.conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set(self, key: str, value):
        with self.lock:
            self.conn.execute("INSERT INTO kv(key, value) VALUES(?, ?) "
                              "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                              (key, json.dumps(value)))
            self.conn.commit()

    # ---------- trades ----------

    def insert_trade(self, **fields) -> int:
        now = time.time()
        fields.update(created_at=now, updated_at=now)
        keys = list(fields)
        with self.lock:
            cur = self.conn.execute(
                f"INSERT INTO trades ({','.join(keys)}) VALUES ({','.join('?' for _ in keys)})",
                [fields[k] for k in keys])
            self.conn.commit()
            return cur.lastrowid

    def update_trade(self, trade_id: int, **fields):
        fields["updated_at"] = time.time()
        sets = ", ".join(f"{k}=?" for k in fields)
        with self.lock:
            self.conn.execute(f"UPDATE trades SET {sets} WHERE id=?", list(fields.values()) + [trade_id])
            self.conn.commit()

    def _query(self, sql: str, args=()) -> List[dict]:
        with self.lock:
            cur = self.conn.execute(sql, args)
            cols = [c[0] for c in cur.description]
            return [dict(zip(cols, r)) for r in cur.fetchall()]

    def trade(self, trade_id: int) -> Optional[dict]:
        rows = self._query("SELECT * FROM trades WHERE id=?", (trade_id,))
        return rows[0] if rows else None

    def trade_by_client_id(self, client_id: str) -> Optional[dict]:
        rows = self._query("SELECT * FROM trades WHERE client_id=?", (client_id,))
        return rows[0] if rows else None

    def active_trades(self) -> List[dict]:
        return self._query("SELECT * FROM trades WHERE status IN ('pending','open','closing') ORDER BY id")

    def active_trade(self, symbol: str) -> Optional[dict]:
        rows = self._query("SELECT * FROM trades WHERE symbol=? AND status IN ('pending','open','closing') "
                           "ORDER BY id DESC LIMIT 1", (symbol,))
        return rows[0] if rows else None

    def settling_trades(self) -> List[dict]:
        return self._query("SELECT * FROM trades WHERE status='settling' ORDER BY id")

    def closed_trades(self, limit: Optional[int] = None) -> List[dict]:
        sql = "SELECT * FROM trades WHERE status='closed' ORDER BY exit_time DESC, id DESC"
        if limit:
            sql += f" LIMIT {int(limit)}"
        return self._query(sql)

    def totals(self) -> dict:
        rows = self._query("SELECT pnl FROM trades WHERE status='closed' AND pnl IS NOT NULL")
        wins = sum(1 for r in rows if r["pnl"] > 0)
        return {"trades": len(rows), "wins": wins, "pnl": sum(r["pnl"] for r in rows)}

    def close(self):
        with self.lock:
            self.conn.close()


def live_owned_symbols(path: str) -> List[str]:
    """
    Symbols where the worker has a trade that may hold a Bitunix position.
    Read-only; used by the existing bot's reconcile() so it does not adopt the
    worker's positions as orphans. [] if the file doesn't exist.
    """
    if not os.path.isfile(path):
        return []
    conn = sqlite3.connect(pathlib.Path(path).resolve().as_uri() + "?mode=ro", uri=True)
    try:
        rows = conn.execute("SELECT DISTINCT symbol FROM trades "
                            "WHERE status IN ('pending','open','closing')").fetchall()
        return [r[0] for r in rows]
    finally:
        conn.close()
