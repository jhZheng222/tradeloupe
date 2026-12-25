"""SQLite 存储：K 线、心跳、逐笔记录、账本、账户快照。

五张表，全部用"主键/唯一键 + INSERT OR IGNORE"防重复 —— 重启、重复拉数据、
重复算一遍，都不会重复记账。这是"进程可以随时死，账本不会花"的前提。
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

-- 账本：一笔成交一行，append-only，永不更新。可以由它重放整个账户。
CREATE TABLE IF NOT EXISTS fills (
  id        INTEGER PRIMARY KEY AUTOINCREMENT,
  ts        INTEGER NOT NULL,
  symbol    TEXT    NOT NULL,
  strategy  TEXT,
  signal_id INTEGER,
  side      TEXT    NOT NULL,
  px        REAL    NOT NULL,
  qty       REAL    NOT NULL,
  fee       REAL    NOT NULL,
  reason    TEXT,
  UNIQUE(ts, symbol, side)
);

-- 账户快照：每拍一条（现金 + 持仓市值）。用来回答"账户是哪一刻停的、停在哪"
CREATE TABLE IF NOT EXISTS account_snap (
  ts      INTEGER PRIMARY KEY,
  cash    REAL    NOT NULL,
  equity  REAL    NOT NULL,
  in_pos  INTEGER NOT NULL,
  symbols TEXT,
  sizing  TEXT
);

-- 信号：有身份、有结局。signals = fills + blocks 是这套流程的自检等式
CREATE TABLE IF NOT EXISTS signals (
  id        INTEGER PRIMARY KEY,
  ts        INTEGER NOT NULL,
  symbol    TEXT    NOT NULL,
  strategy  TEXT,
  action    TEXT,
  reason    TEXT,
  state     TEXT,
  code      TEXT,
  text      TEXT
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


_REJECTED = ("already_in_position", "no_stop_distance", "unfilled")


def append_ledger(conn, trades, snap, signals=None, blocks=None, strategy=None):
    """把 Pipeline 算出的成交、信号、净值落库。重复调用不会重复记账。

    fills 是 append-only 的（一笔成交两行：买入、卖出），
    signals 允许改 state —— 它就是状态机本身，信号从 new 走到 filled/lost_slot。
    返回本次真正新写入的行数。
    """
    before = conn.total_changes
    # 1) 账户快照：一次重算的末拍一行（主键是末拍 ts，所以数据没变时不会新增）
    if snap:
        conn.execute(
            "INSERT OR IGNORE INTO account_snap(ts, cash, equity, in_pos, symbols, sizing)"
            " VALUES (?,?,?,?,?,?)",
            (snap["ts"], snap.get("cash") or 0.0, snap["equity"],
             1 if snap.get("in_pos") else 0, ",".join(snap.get("symbols") or []),
             snap.get("sizing")),
        )
    # 2) 信号先全部落成 new（有 id 才不会被覆盖）
    if signals:
        conn.executemany(
            "INSERT OR IGNORE INTO signals(id, ts, symbol, strategy, action, reason, state)"
            " VALUES (?,?,?,?,?,?,?)",
            [(g["id"], g["ts"], g["symbol"], strategy or g.get("strategy"), "enter",
              g.get("reason"), "new") for g in signals],
        )
    # 3) 没成交的记结局
    per_sig = {}
    for b in (blocks or []):
        sid = b.get("signal_id")
        if sid is None:
            continue
        state = "rejected" if b.get("code") in _REJECTED else "lost_slot"
        per_sig[sid] = (state, b.get("code"), b.get("text"))
    if per_sig:
        conn.executemany("UPDATE signals SET state=?, code=?, text=? WHERE id=?",
                         [(v[0], v[1], v[2], k) for k, v in per_sig.items()])
    # 4) 成交的记 filled
    done = sorted({t["signal_id"] for t in (trades or []) if t.get("signal_id") is not None})
    if done:
        conn.executemany("UPDATE signals SET state='filled' WHERE id=? AND state='new'"
                         " OR id=? AND state='new'", [(i, i) for i in done])
    # 5) 账本：一笔成交两行
    rows = []
    for t in (trades or []):
        qty = t.get("qty")
        if qty is None:
            continue
        rows.append((t["entry_ts"], t["symbol"], t.get("strategy"), t.get("signal_id"), "buy",
                     t["entry_px"], qty, t["entry_fee"], "entry"))
        rows.append((t["exit_ts"], t["symbol"], t.get("strategy"), t.get("signal_id"), "sell",
                     t["exit_px"], qty, t["fees"] - t["entry_fee"], t.get("reason")))
    if rows:
        conn.executemany(
            "INSERT OR IGNORE INTO fills(ts, symbol, strategy, signal_id, side, px, qty, fee, reason)"
            " VALUES (?,?,?,?,?,?,?,?,?)", rows)
    conn.commit()
    return conn.total_changes - before


def ledger_summary(conn):
    """账本现状：多少行、最后一拍在哪、账户停在哪。启动时用它报"从哪接上"。"""
    f = conn.execute("SELECT COUNT(*) AS n, MIN(ts) AS a, MAX(ts) AS b FROM fills").fetchone()
    a = conn.execute("SELECT * FROM account_snap ORDER BY ts DESC LIMIT 1").fetchone()
    s = conn.execute("SELECT state, COUNT(*) AS n FROM signals GROUP BY state").fetchall()
    return {
        "fills": f["n"], "first_fill_ts": f["a"], "last_fill_ts": f["b"],
        "last_snap_ts": a["ts"] if a else None,
        "last_cash": a["cash"] if a else None,
        "last_equity": a["equity"] if a else None,
        "signals": {r["state"]: r["n"] for r in s},
    }


def reconcile(conn, initial, final_cash, snap=None):
    """库里的账 vs 这一次重算出来的账，逐项对。

    这是第 4 步"观察者对账"的实现：不靠"我觉得一样"，靠把 fills 重放一遍
    再把现金加回去，跟 Pipeline 算出来的现金比到分。
    """
    out = {"ok": True, "items": [], "diff": []}
    rows = conn.execute("SELECT side, px, qty, fee FROM fills").fetchall()
    cash = initial
    for r in rows:
        gross = r["px"] * r["qty"]
        cash += (-gross - r["fee"]) if r["side"] == "buy" else (gross - r["fee"])
    out["items"].append(("重放 fills 的现金", round(cash, 6)))
    out["items"].append(("Pipeline 的现金", round(final_cash, 6)))
    if abs(cash - final_cash) > 0.01:
        out["ok"] = False
        out["diff"].append("现金差 %.6f（fills 重放 vs Pipeline）" % (cash - final_cash))

    if snap:
        last = conn.execute("SELECT ts, equity FROM account_snap ORDER BY ts DESC LIMIT 1").fetchone()
        if last and last["ts"] == snap["ts"]:
            d = last["equity"] - snap["equity"]
            out["items"].append(("库里末拍净值", round(last["equity"], 6)))
            if abs(d) > 0.01:
                out["ok"] = False
                out["diff"].append("末拍净值差 %.6f（库 vs 重算）" % d)
        elif last:
            out["diff"].append("库里末拍 ts=%s，重算末拍 ts=%s，不是最后一拍已挪走"
                               % (last["ts"], snap["ts"]))
    return out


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

    # 账本
    def append_ledger(self, trades, snap, signals=None, blocks=None, strategy=None):
        with self.lock:
            return append_ledger(self.conn, trades, snap, signals, blocks, strategy)

    def ledger_summary(self):
        with self.lock:
            return ledger_summary(self.conn)

    def reconcile(self, initial, final_cash, snap=None):
        with self.lock:
            return reconcile(self.conn, initial, final_cash, snap)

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
