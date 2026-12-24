"""SQLite 存储：K 线、心跳、逐笔记录。

只有三张表，都用"主键 + INSERT OR IGNORE"防重复，所以重启、重复拉数据都不会重复记账。
"""
from __future__ import annotations


import os
import sqlite3
import threading

SCHEMA = """
CREATE TABLE IF NOT EXISTS klines (
  symbol     TEXT    NOT NULL,
  open_time  INTEGER NOT NULL,
  open       REAL    NOT NULL,
  high       REAL    NOT NULL,
  low        REAL    NOT NULL,
  close      REAL    NOT NULL,
  close_time INTEGER NOT NULL,
  PRIMARY KEY (symbol, open_time)
);

CREATE TABLE IF NOT EXISTS meta (
  key   TEXT PRIMARY KEY,
  value TEXT
);

CREATE TABLE IF NOT EXISTS trades (
  symbol      TEXT    NOT NULL,
  entry_ts    INTEGER NOT NULL,
  exit_ts     INTEGER NOT NULL,
  entry_px    REAL    NOT NULL,
  exit_px     REAL    NOT NULL,
  bars        INTEGER NOT NULL,
  gross       REAL    NOT NULL,
  fees        REAL    NOT NULL,
  net         REAL    NOT NULL,
  reason      TEXT,
  reason_text TEXT,
  PRIMARY KEY (symbol, entry_ts, exit_ts)
);
"""


def connect(path):
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript(SCHEMA)
    conn.commit()
    return conn


def upsert_klines(conn, symbol, bars):
    """写 K 线，已存在的不覆盖、不报错。返回真正新写入的条数。"""
    if not bars:
        return 0
    before = conn.total_changes
    conn.executemany(
        "INSERT OR IGNORE INTO klines(symbol, open_time, open, high, low, close, close_time)"
        " VALUES (?,?,?,?,?,?,?)",
        [(symbol, b["ts"], b["open"], b["high"], b["low"], b["close"], b["close_ts"]) for b in bars],
    )
    conn.commit()
    return conn.total_changes - before


def bars(conn, symbol):
    """按时间正序取回，结构直接喂给撮合引擎。"""
    rows = conn.execute(
        "SELECT open_time, open, high, low, close, close_time FROM klines"
        " WHERE symbol=? ORDER BY open_time", (symbol,)
    ).fetchall()
    return [{"ts": r["open_time"], "open": r["open"], "high": r["high"],
             "low": r["low"], "close": r["close"], "close_ts": r["close_time"]} for r in rows]


def last_open_time(conn, symbol):
    row = conn.execute("SELECT MAX(open_time) AS t FROM klines WHERE symbol=?", (symbol,)).fetchone()
    return row["t"] if row and row["t"] is not None else None


def count_bars(conn, symbol=None):
    if symbol:
        return conn.execute("SELECT COUNT(*) AS c FROM klines WHERE symbol=?", (symbol,)).fetchone()["c"]
    return conn.execute("SELECT COUNT(*) AS c FROM klines").fetchone()["c"]


def record_trades(conn, symbol, trades):
    """逐笔记录，主键 (symbol, entry_ts, exit_ts) 保证重启不重复。"""
    if not trades:
        return 0
    before = conn.total_changes
    conn.executemany(
        "INSERT OR IGNORE INTO trades(symbol, entry_ts, exit_ts, entry_px, exit_px, bars,"
        " gross, fees, net, reason, reason_text) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        [(symbol, t["entry_ts"], t["exit_ts"], t["entry_px"], t["exit_px"], t["bars"],
          t["gross"], t["fees"], t["net"], t["reason"], t.get("reason_text", "")) for t in trades],
    )
    conn.commit()
    return conn.total_changes - before


def count_trades(conn, symbol=None):
    if symbol:
        return conn.execute("SELECT COUNT(*) AS c FROM trades WHERE symbol=?", (symbol,)).fetchone()["c"]
    return conn.execute("SELECT COUNT(*) AS c FROM trades").fetchone()["c"]


def set_meta(conn, key, value):
    conn.execute("INSERT INTO meta(key, value) VALUES (?, ?)"
                 " ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))
    conn.commit()


def get_meta(conn, key, default=None):
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


class Store:
    """把上面的函数包成对象，给 datafeed / runner / 下载线程 用。

    一把锁保护所有写操作：主循环和"补历史行情"的线程会同时写同一个 SQLite 连接，
    不加锁会出现 database is locked 或者半截事务（WAL 允许多读单写，但不允许多写）。
    """

    def __init__(self, path):
        self.path = path
        self.conn = connect(path)
        self.lock = threading.RLock()

    # 读
    def bars(self, symbol):
        with self.lock:
            return bars(self.conn, symbol)

    def last_open_time(self, symbol):
        with self.lock:
            return last_open_time(self.conn, symbol)

    def count_bars(self, symbol=None):
        with self.lock:
            return count_bars(self.conn, symbol)

    def count_trades(self, symbol=None):
        with self.lock:
            return count_trades(self.conn, symbol)

    def get_meta(self, key, default=None):
        with self.lock:
            return get_meta(self.conn, key, default)

    # 写
    def upsert_klines(self, symbol, rows):
        with self.lock:
            return upsert_klines(self.conn, symbol, rows)

    def record_trades(self, symbol, trades):
        with self.lock:
            return record_trades(self.conn, symbol, trades)

    def set_meta(self, key, value):
        with self.lock:
            return set_meta(self.conn, key, value)

    def close(self):
        try:
            with self.lock:
                self.conn.close()
        except Exception:
            pass
