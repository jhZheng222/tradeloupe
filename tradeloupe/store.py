"""SQLite 存储：K 线、心跳、逐笔记录、账本、账户快照。

五张表，全部用"主键/唯一键 + INSERT OR IGNORE"防重复 —— 重启、重复拉数据、
重复算一遍，都不会重复记账。这是"进程可以随时死，账本不会花"的前提。
"""
from __future__ import annotations


import json
import os
import sqlite3
import threading
import time

# klines_v2 故意**不**写进 SCHEMA。
# 它在不在，就是"用哪张表"的开关；要是每次启动都 CREATE IF NOT EXISTS 一下，
# 生产库某次重启就会凭空多一张空表 —— "迁移只在副本上做"这条纪律就成了靠人自觉。
# 建它只有一条路：scripts/migrate_klines_v2.py。
# 参数留痕（v1.19 D）：谁在什么时候把哪几项从多少改成多少。
# 和 klines_v2 同一个理由**不写进 SCHEMA**：SCHEMA 每次 connect 都跑，
# 生产库一重启就会凭空多一张表 —— "12-31 前只在副本库建"就成了靠人自觉。
# 建表只有一条路：ensure_settings_history()，由 policyapi.history_allowed 把关。
SETTINGS_HISTORY_SCHEMA = """
CREATE TABLE IF NOT EXISTS settings_history (
  id       INTEGER PRIMARY KEY AUTOINCREMENT,
  ts       INTEGER NOT NULL,
  actor    TEXT    NOT NULL DEFAULT 'local',
  changed  TEXT    NOT NULL,
  ledger   INTEGER NOT NULL DEFAULT 0,
  before   TEXT,
  after    TEXT
);
"""

KLINE_V2_SCHEMA = """
CREATE TABLE IF NOT EXISTS klines_v2 (
  symbol     TEXT    NOT NULL,
  interval   TEXT    NOT NULL,
  open_time  INTEGER NOT NULL,
  open       REAL    NOT NULL,
  high       REAL    NOT NULL,
  low        REAL    NOT NULL,
  close      REAL    NOT NULL,
  close_time INTEGER NOT NULL,
  -- 成交量（v1.18 3b 加）：老数据回填前是 NULL，不是 0 —— "没有量"和"零成交"是两件事。
  volume       REAL,
  quote_volume REAL,
  PRIMARY KEY (symbol, interval, open_time)
);
"""

# v2 表是"已经建好并灌了数据"的表，加列只能 ALTER；老库/老副本不会有这两列。
V2_EXTRA_COLUMNS = (("volume", "REAL"), ("quote_volume", "REAL"))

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
-- run_id 是"这一本账属于哪套配置"（策略/仓位/起点/标的清单）。
-- 换配置就换一本账：旧 fills 不参与新账的重放，否则 reconcile 会永久亮红而且自愈不了。
CREATE TABLE IF NOT EXISTS fills (
  id        INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id    TEXT    NOT NULL,
  ts        INTEGER NOT NULL,
  symbol    TEXT    NOT NULL,
  strategy  TEXT,
  signal_id INTEGER,
  side      TEXT    NOT NULL,
  px        REAL    NOT NULL,
  qty       REAL    NOT NULL,
  fee       REAL    NOT NULL,
  reason    TEXT,
  UNIQUE(run_id, ts, symbol, side)
);

-- 大脑决策：按 (bar_ts, symbol) 一行。pipeline 每拍都把历史从头重算，
-- 如果每次都去问外部 AI，一次重启就是 8×4338 次调用 —— 也不可能得到一致的账。
-- 所以判断是 append-only 的事件源：同一根 K 线只问一次，之后重算多少遍读到的都一样。
CREATE TABLE IF NOT EXISTS brain_decisions (
  run_id        TEXT    NOT NULL,
  bar_ts        INTEGER NOT NULL,
  symbol        TEXT    NOT NULL,
  enter         INTEGER NOT NULL DEFAULT 0,
  exit          INTEGER NOT NULL DEFAULT 0,
  stop_distance REAL,
  trailing_stop REAL,
  reason        TEXT,
  diag          TEXT,
  request_id    TEXT,
  created_at    INTEGER,
  PRIMARY KEY (run_id, bar_ts, symbol)
);

-- 账户快照：每拍一条（现金 + 持仓市值）。用来回答"账户是哪一刻停的、停在哪"
CREATE TABLE IF NOT EXISTS account_snap (
  run_id  TEXT    NOT NULL DEFAULT '',
  ts      INTEGER NOT NULL,
  cash    REAL    NOT NULL,
  equity  REAL    NOT NULL,
  in_pos  INTEGER NOT NULL,
  symbols TEXT,
  sizing  TEXT,
  PRIMARY KEY (run_id, ts)
);


-- 信号：有身份、有结局。signals = fills + blocks 是这套流程的自检等式
CREATE TABLE IF NOT EXISTS signals (
  run_id    TEXT    NOT NULL DEFAULT '',
  id        INTEGER NOT NULL,
  ts        INTEGER NOT NULL,
  symbol    TEXT    NOT NULL,
  strategy  TEXT,
  action    TEXT,
  reason    TEXT,
  state     TEXT,
  code      TEXT,
  text      TEXT,
  PRIMARY KEY (run_id, id)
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
    _migrate(conn)
    conn.commit()
    return conn


def _migrate(conn):
    """把早期版本的账本表升到带 run_id 的结构。

    早期 fills 的唯一键是 (ts,symbol,side)，没有 run_id —— 换配置后新旧两本账会互相
    撞键、也会被一起重放。这里直接重建这三张表：账本本来就是"能从 K 线重算出来"的
    东西，重建的代价是一轮重算，留着坏账的代价是永久亮红。
    """
    def cols(t):
        return {r[1] for r in conn.execute("PRAGMA table_info(%s)" % t)}

    for t, need in (("fills", "run_id"), ("account_snap", "run_id"), ("signals", "run_id")):
        have = cols(t)
        if have and need not in have:
            conn.execute("DROP TABLE %s" % t)
    conn.executescript(SCHEMA)


DEFAULT_INTERVAL = "4h"          # 决策周期：老表里的数据全是它


def has_table(conn, name):
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def ensure_settings_history(conn):
    """按需建 settings_history（只在副本库调用；生产库一行不动）。"""
    conn.executescript(SETTINGS_HISTORY_SCHEMA)
    conn.commit()


# ---------------------------------------------------------------- 手动动作（v1.20）
# 第四个事件源：K 线、大脑判断、策略参数之外的"人做的事"。append-only、按 run_id 存。
# **不进 SCHEMA**，只在真的要写第一条时才建表（沿用 settings_history 的先例：
# 8080 第二轮 7 天记录判完之前，那本库的结构一个字节都不能变）。
MANUAL_SCHEMA = """
CREATE TABLE IF NOT EXISTS manual_events (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id     TEXT    NOT NULL,
  ts         INTEGER NOT NULL,
  bar_ts     INTEGER NOT NULL,
  kind       TEXT    NOT NULL,
  symbol     TEXT,
  px         REAL,
  qty        REAL,
  fee        REAL,
  basis      TEXT,
  note       TEXT,
  actor      TEXT    NOT NULL DEFAULT 'local',
  created_at INTEGER NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_manual
  ON manual_events(run_id, ts, kind, IFNULL(symbol,''));
"""


def ensure_manual_events(conn):
    """按需建 manual_events（只在真要写手动事件时调用）。"""
    conn.executescript(MANUAL_SCHEMA)
    conn.commit()


def add_manual_event(conn, run_id, kind, ts, bar_ts, symbol=None, px=None, qty=None,
                     fee=None, basis=None, note=None, actor="local"):
    """落一条手动动作。返回这一行的 id。

    幂等有两层：
    - 通用键 `(run_id, ts, kind, IFNULL(symbol,''))`（唯一索引，同一个时间点不写两条）；
    - `close` 另按 **`(run_id, bar_ts, symbol)`** 判（leader seq591 小项）：同一拍对同一个标的
      连点两次，ts 不同但语义是同一笔平仓，必须回那次的结果，不能平两遍。
    """
    ensure_manual_events(conn)
    if kind == "close" and symbol:
        row = conn.execute(
            "SELECT id FROM manual_events WHERE run_id=? AND kind='close'"
            " AND bar_ts=? AND symbol=? ORDER BY ts LIMIT 1",
            (run_id, int(bar_ts), symbol)).fetchone()
        if row is not None:
            return row["id"]
    cur = conn.execute(
        "INSERT OR IGNORE INTO manual_events"
        "(run_id, ts, bar_ts, kind, symbol, px, qty, fee, basis, note, actor, created_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (run_id, int(ts), int(bar_ts), kind, symbol, px, qty, fee, basis,
         (note or "")[:200], actor, int(ts)))
    conn.commit()
    if cur.rowcount:
        return cur.lastrowid
    row = conn.execute(
        "SELECT id FROM manual_events WHERE run_id=? AND ts=? AND kind=?"
        " AND IFNULL(symbol,'')=?", (run_id, int(ts), kind, symbol or "")).fetchone()
    return row["id"] if row else None


def manual_events(conn, run_id, limit=20):
    """这本账最近的手动动作（老库没有这张表就回空列表，不抛）。"""
    if not has_table(conn, "manual_events"):
        return []
    rows = conn.execute(
        "SELECT * FROM manual_events WHERE run_id=? ORDER BY ts DESC, id DESC LIMIT ?",
        (run_id, int(limit))).fetchall()
    return [{"id": r["id"], "ts": r["ts"], "bar_ts": r["bar_ts"], "kind": r["kind"],
             "symbol": r["symbol"], "px": r["px"], "qty": r["qty"], "fee": r["fee"],
             "basis": r["basis"], "note": r["note"], "actor": r["actor"]}
            for r in rows]


def manual_timeline(conn, run_id):
    """[(bar_ts, kind)] 按时间正序 —— 重放要按拍判断"这一拍是否暂停"。"""
    if not has_table(conn, "manual_events"):
        return []
    rows = conn.execute(
        "SELECT bar_ts, kind FROM manual_events WHERE run_id=?"
        " AND kind IN ('pause','resume') ORDER BY ts, id", (run_id,)).fetchall()
    return [(r["bar_ts"], r["kind"]) for r in rows]


def paused_at(conn, run_id, bar_ts):
    """这一拍是否处于暂停（v1.20 规则：只认 bar_ts **严格小于**本拍的最后一条事件）。

    严格小于 = 暂停只作用于"事件之后"的拍：用户在已收盘拍 B 之后按暂停，
    step(B) 里已经发生的成交不能被一次重算抹掉。
    """
    if not has_table(conn, "manual_events"):
        return False
    row = conn.execute(
        "SELECT kind FROM manual_events WHERE run_id=? AND kind IN ('pause','resume')"
        " AND bar_ts < ? ORDER BY ts DESC, id DESC LIMIT 1",
        (run_id, int(bar_ts))).fetchone()
    return bool(row) and row["kind"] == "pause"


def manual_closes(conn, run_id):
    """手动平仓事件，按 `bar_ts` 分组给引擎重放：{bar_ts: {symbol: {"px", "ts", "note"}}}。

    `px` 是点下按钮那一刻冻结的成交价，重放**照抄**（不再叠滑点，leader seq591 第 3 条）。
    表不存在就回空 —— 老库第一次用之前不该因为"没有这张表"就报错。
    """
    if not has_table(conn, "manual_events"):
        return {}
    out = {}
    for row in conn.execute(
            "SELECT bar_ts, symbol, px, qty, fee, note, ts FROM manual_events"
            " WHERE run_id = ? AND kind = 'close' AND symbol IS NOT NULL"
            " ORDER BY ts, id", (run_id,)):
        bar_ts = row["bar_ts"]
        if bar_ts is None or row["px"] is None:
            continue
        out.setdefault(bar_ts, {})[row["symbol"]] = {
            "px": float(row["px"]), "ts": row["ts"], "note": row["note"],
            # 数量与费用也一起交出去：重放照抄冻结值，别再拿当前持仓/成本表重算
            "qty": (None if row["qty"] is None else float(row["qty"])),
            "fee": (None if row["fee"] is None else float(row["fee"]))}
    return out


def manual_close_result(conn, run_id, bar_ts, symbol):
    """同一 (run_id, bar_ts, symbol) 已经平过 → 回那次的结果（幂等，leader seq591 小项）。"""
    if not has_table(conn, "manual_events"):
        return None
    row = conn.execute(
        "SELECT ts, px, qty, fee, note FROM manual_events"
        " WHERE run_id = ? AND kind = 'close' AND bar_ts = ? AND symbol = ?"
        " ORDER BY ts LIMIT 1", (run_id, bar_ts, symbol)).fetchone()
    if row is None:
        return None
    return {"ts": row["ts"], "px": row["px"], "qty": row["qty"],
            "fee": row["fee"], "note": row["note"]}


def manual_gate(conn, run_id):
    """当前自动交易开关：**直接查最近一条 pause/resume**，不从 20 条窗口里挑。

    b 批加进 `close` 之后，一天里平几次仓就会把较早的 `pause` 挤出"最近 20 条"，
    那时按窗口挑会把"暂停中"读成"在跑"（ZCode seq597 P2/P3）。这里只认 kind 过滤 + 1 条，
    窗口多小都不影响结论。
    """
    if not has_table(conn, "manual_events"):
        return {"kind": None, "ts": None, "bar_ts": None}
    row = conn.execute(
        "SELECT kind, ts, bar_ts FROM manual_events WHERE run_id = ?"
        " AND kind IN ('pause', 'resume') ORDER BY ts DESC, id DESC LIMIT 1",
        (run_id,)).fetchone()
    if row is None:
        return {"kind": None, "ts": None, "bar_ts": None}
    return {"kind": row["kind"], "ts": row["ts"], "bar_ts": row["bar_ts"]}


def manual_state(conn, run_id):
    """页面要用的一份状态：是否暂停、从哪条事件起、最近的动作清单。"""
    events = manual_events(conn, run_id, limit=20)
    gate = manual_gate(conn, run_id)
    paused = gate["kind"] == "pause"
    return {"paused": paused, "since": gate["ts"], "since_bar_ts": gate["bar_ts"],
            "events": events}



def record_settings_change(conn, before, after, changed, ledger_keys, ts, actor="local"):
    """写一条参数留痕。只在副本库调用（policyapi.history_allowed 决定）。"""
    import json as _json
    ensure_settings_history(conn)
    conn.execute(
        "INSERT INTO settings_history (ts, actor, changed, ledger, before, after)"
        " VALUES (?,?,?,?,?,?)",
        (int(ts), actor, _json.dumps(changed, ensure_ascii=False, sort_keys=True),
         1 if ledger_keys else 0,
         _json.dumps(before, ensure_ascii=False, sort_keys=True),
         _json.dumps(after, ensure_ascii=False, sort_keys=True)))
    conn.commit()


def settings_history(conn, limit=20):
    """最近几次参数改动（副本库才有这张表；没有就返回空列表，不抛）。"""
    import json as _json
    if not has_table(conn, "settings_history"):
        return []
    rows = conn.execute(
        "SELECT ts, actor, changed, ledger FROM settings_history ORDER BY id DESC LIMIT ?",
        (max(1, min(200, int(limit))),)).fetchall()
    out = []
    for r in rows:
        try:
            changed = _json.loads(r["changed"])
        except (TypeError, ValueError):
            changed = {}
        out.append({"ts": r["ts"], "actor": r["actor"], "changed": changed,
                    "ledger": bool(r["ledger"])})
    return out


def kline_table(conn, interval=None):
    """用哪张 K 线表：`klines_v2` 里**这个周期已经有数据**就用它，否则用老 `klines`。

    为什么不是"表存在就用"：迁移脚本会在副本上建表、灌完才切换，但万一有人在
    生产库上跑了个只建表没灌数据的脚本，表存在就等于"账户历史全没了"。加一句
    `LIMIT 1` 的成本是一次索引探测，换来的是"空表永远不会把有数据的表顶掉"。

    v1.21：判据从"有 4h"改成"有本实例这个周期的数据"。
    15m 实例的 v2 里只有 15m（没有 4h），按老判据会退回老表，然后
    `upsert_klines(..., "15m")` 直接 ValueError —— 老表只能存 4h。
    传 None 就是老行为（只看 4h），给不认识周期的调用方留一条退路。

    **非 4h 的周期只可能在 v2 里**：一个刚换到 15m 的空实例，v2 还一行都没有，
    这时候按"有 15m 数据才用 v2"去判，第一根 15m 永远写不进去（要写 v2 才选 v2，
    要选 v2 就得先有数据）。所以非 4h 一律走 v2 —— 老表本来就存不下它。
    """
    if has_table(conn, "klines_v2"):
        if interval and interval != DEFAULT_INTERVAL:
            return "klines_v2"
        keys = (DEFAULT_INTERVAL,) if not interval else (interval, DEFAULT_INTERVAL)
        for iv in keys:
            # 有本周期数据 → 这就是那本能算账的表；没有则退回"有 4h"的老判据，
            # 免得"只灌了 15m 的半成品"把 4h 实例的判断带偏。
            if conn.execute("SELECT 1 FROM klines_v2 WHERE interval=? LIMIT 1",
                            (iv,)).fetchone() is not None:
                return "klines_v2"
    return "klines"


def ensure_v2_volume_columns(conn):
    """老 v2 表补 volume / quote_volume 两列（幂等）。

    为什么不在建表时一次到位就完事：v2 表是用户已经迁好、正在用的表，
    `CREATE TABLE IF NOT EXISTS` 对已存在的表什么也不做 —— 不 ALTER 的话，
    新代码写 10 列会直接报 "no such column: volume"。
    """
    if not has_table(conn, "klines_v2"):
        return False
    cols = {r[1] for r in conn.execute("PRAGMA table_info(klines_v2)").fetchall()}
    added = False
    for name, typ in V2_EXTRA_COLUMNS:
        if name not in cols:
            conn.execute("ALTER TABLE klines_v2 ADD COLUMN %s %s" % (name, typ))
            added = True
    if added:
        conn.commit()
    return added


def upsert_klines(conn, symbol, bars, interval=DEFAULT_INTERVAL):
    """写 K 线，已存在的不覆盖、不报错。返回真正新写入的条数。

    返回值就是"这根是不是新的"：WS 收盘帧和 REST 回补都走这里，
    `inserted == 0` 表示这根已经在库里 —— 上层据此决定**不**要再决策一次。
    """
    if not bars:
        return 0
    table = kline_table(conn, interval)
    before = conn.total_changes
    if table == "klines_v2":
        ensure_v2_volume_columns(conn)      # 老副本没有量列：先补列再写（幂等）
        conn.executemany(
            "INSERT OR IGNORE INTO klines_v2"
            "(symbol, interval, open_time, open, high, low, close, close_time,"
            " volume, quote_volume)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            [(symbol, interval, b["ts"], b["open"], b["high"], b["low"], b["close"],
              b["close_ts"], b.get("volume"), b.get("quote_volume")) for b in bars],
        )
    else:
        # 老表只存 4h；把别的周期写进去会污染回测样本（同一标的两种节奏混在一起）
        if interval != DEFAULT_INTERVAL:
            raise ValueError("老表 klines 只能存 4h，%s 需要先迁移到 klines_v2" % interval)
        conn.executemany(
            "INSERT OR IGNORE INTO klines(symbol, open_time, open, high, low, close, close_time)"
            " VALUES (?,?,?,?,?,?,?)",
            [(symbol, b["ts"], b["open"], b["high"], b["low"], b["close"], b["close_ts"])
             for b in bars],
        )
    conn.commit()
    return conn.total_changes - before


def bars(conn, symbol, interval=DEFAULT_INTERVAL, schema=None):
    """按时间正序取回，结构直接喂给撮合引擎。

    **纯读**：不改 schema、不 commit（老实现在这里调 ensure_v2_volume_columns，
    在 `mode=ro` 副本上直接 "attempt to write a readonly database"，
    在有未提交事务的连接上还会把别人的事务一起提交掉）。

    `schema`：可选 (表名, 是否有量列)，由 `Store` 缓存后传进来，
    省掉每次读都探测一遍表/列（24 标的三周期一拍是 72 次）。
    老 v2 表没有量列时按 NULL 读回，和"老表没有量"同一口径；
    补列是写路径的事（`ensure_v2_volume_columns` 在 Store 初始化 / upsert 里做）。
    """
    table, has_vol = schema if schema else (kline_table(conn, interval), None)
    if table == "klines_v2":
        if has_vol is None:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(klines_v2)").fetchall()}
            has_vol = "volume" in cols and "quote_volume" in cols
        vol_sel = "volume, quote_volume" if has_vol else "NULL AS volume, NULL AS quote_volume"
        rows = conn.execute(
            "SELECT open_time, open, high, low, close, close_time, " + vol_sel +
            " FROM klines_v2 WHERE symbol=? AND interval=? ORDER BY open_time",
            (symbol, interval)
        ).fetchall()
        return [{"ts": r["open_time"], "open": r["open"], "high": r["high"],
                 "low": r["low"], "close": r["close"], "close_ts": r["close_time"],
                 "volume": r["volume"], "quote_volume": r["quote_volume"]} for r in rows]
    else:
        if interval != DEFAULT_INTERVAL:
            return []
        rows = conn.execute(
            "SELECT open_time, open, high, low, close, close_time FROM klines"
            " WHERE symbol=? ORDER BY open_time", (symbol,)
        ).fetchall()
    # 老表没有量列：显式给 None，读的人不用 hasattr/键判断
    return [{"ts": r["open_time"], "open": r["open"], "high": r["high"],
             "low": r["low"], "close": r["close"], "close_ts": r["close_time"],
             "volume": None, "quote_volume": None} for r in rows]


def last_open_time(conn, symbol, interval=DEFAULT_INTERVAL):
    if kline_table(conn, interval) == "klines_v2":
        row = conn.execute(
            "SELECT MAX(open_time) AS t FROM klines_v2 WHERE symbol=? AND interval=?",
            (symbol, interval)).fetchone()
    else:
        if interval != DEFAULT_INTERVAL:
            return None
        row = conn.execute(
            "SELECT MAX(open_time) AS t FROM klines WHERE symbol=?", (symbol,)).fetchone()
    return row["t"] if row and row["t"] is not None else None


def count_bars(conn, symbol=None, interval=None):
    """数一数库里有多少根（不传 interval 就数全表，含所有周期）。"""
    # 按周期判表：不传就是老判据（只看 v2 有没有 4h），15m-only 的 v2 会被判成老表，
    # 数出来永远是 0（ZCode seq637 P3）。
    table = kline_table(conn, interval)
    where, args = [], []
    if symbol:
        where.append("symbol=?")
        args.append(symbol)
    if interval and table == "klines_v2":
        where.append("interval=?")
        args.append(interval)
    sql = "SELECT COUNT(*) AS c FROM %s" % table
    if where:
        sql += " WHERE " + " AND ".join(where)
    return conn.execute(sql, args).fetchone()["c"]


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


_REJECTED = ("already_in_position", "no_stop_distance",
             "nothing_to_add", "add_rejected",
             "manual_cooldown")   # 规则不允许（manual_cooldown：刚手动平过，冷却期不自动开仓）
_LOST = ("slot_taken", "too_small", "open_risk_full")   # 允许，但仓位/现金/组合风险没抢到
_CANCELLED = ("unfilled", "no_bar", "duplicate", "pending_at_end",
              "no_position",       # 加仓单排到下一拍，仓位已经没了
              "paused",            # v1.20：账户暂停，这张单这一拍不执行（下一拍撤掉）
              "manual_close_cancel",   # v1.20：用户手动平仓，这张排队单随之作废
              "manual_close_stale")    # v1.20b：冻结数量与当前持仓对不上，这条不动钱

# 拦截码 → 信号终态。写死成一张表，未知码直接 ValueError：
# 不给"想不起来归哪边就默认 lost_slot"的后门，新码必须显式选边。
_BLOCK_STATE = {}
for _c in _REJECTED:
    _BLOCK_STATE[_c] = "rejected"
for _c in _LOST:
    _BLOCK_STATE[_c] = "lost_slot"
for _c in _CANCELLED:
    _BLOCK_STATE[_c] = "cancelled"


def _append_buy_legs(rows, run_id, item, reason):
    """把一次买入写成 fill 行：有 legs 就**一笔一行**，没有才退回聚合行。

    为什么必须按笔：fills 的唯一键是 (run_id, ts, symbol, side)。一个仓位加过仓之后，
    聚合行（首笔 entry_ts + 加权总量）会撞上第一笔买入那一行的键，
    INSERT OR IGNORE 把新行整条丢掉 —— 账本里永远只有第一笔的量，
    重放出来的现金跟 Pipeline 差出正好一笔加仓（ZCode 实测 P0），
    而且后面平仓也一直被那行旧 buy 卡住。
    """
    legs = item.get("legs") or []
    if legs:
        for leg in legs:
            # 每条 leg 用自己的 signal_id（加仓那笔属于加仓信号）；
            # 老数据/没标 id 的 leg 才退回整笔的 signal_id。
            rows.append((run_id, leg["ts"], item["symbol"], item.get("strategy"),
                         leg.get("signal_id") or item.get("signal_id"), "buy",
                         leg["px"], leg["qty"], leg.get("fee") or 0.0, reason))
        return
    rows.append((run_id, item["entry_ts"], item["symbol"], item.get("strategy"),
                 item.get("signal_id"), "buy", item["entry_px"], item["qty"],
                 item.get("entry_fee") or 0.0, reason))


def append_ledger(conn, trades, snap, signals=None, blocks=None, strategy=None,
                  run_id="", open_positions=None):
    """把 Pipeline 算出的成交、信号、净值落库。重复调用不会重复记账。

    fills 是 append-only 的（一笔成交两行：买入、卖出）。
    signals 的结局**按本次完整重算的结果覆盖写**，而不是"只能从 new 往前走"：
    上一拍末尾还挂着（pending_at_end → cancelled）的信号，下一根 K 线到来后
    真的成交了，必须能从 cancelled 改成 filled。整段写库一个事务，出错回滚。
    返回本次真正新写入的行数（fills + signals + 新快照；重复写同一份结果是 0，
    不能用 total_changes —— 它把 UPDATE 和 UPSERT 覆盖也算成"新增"）。
    """
    def _count(table):
        return conn.execute("SELECT COUNT(*) FROM %s WHERE run_id=?" % table,
                            (run_id,)).fetchone()[0]
    fills_before, signals_before = _count("fills"), _count("signals")
    snaps_before = conn.execute("SELECT COUNT(*) FROM account_snap WHERE run_id=?",
                                (run_id,)).fetchone()[0]
    try:
        # 1) 账户快照：一次重算的末拍一行。同一个 (run_id, ts) 再算一遍要覆盖 ——
        #    这只描述"账户此刻长什么样"，不是成交记录，覆盖不会让历史失真。
        if snap:
            conn.execute(
                "INSERT INTO account_snap(run_id, ts, cash, equity, in_pos, symbols, sizing)"
                " VALUES (?,?,?,?,?,?,?)"
                " ON CONFLICT(run_id, ts) DO UPDATE SET cash=excluded.cash,"
                " equity=excluded.equity, in_pos=excluded.in_pos,"
                " symbols=excluded.symbols, sizing=excluded.sizing",
                (run_id, snap["ts"], snap.get("cash") or 0.0, snap["equity"],
                 1 if snap.get("in_pos") else 0, ",".join(snap.get("symbols") or []),
                 snap.get("sizing")),
            )
        # 2) 信号先全部落成 new（有 id 才不会被覆盖）
        if signals:
            conn.executemany(
                "INSERT OR IGNORE INTO signals(run_id, id, ts, symbol, strategy, action,"
                " reason, state) VALUES (?,?,?,?,?,?,?,?)",
                [(run_id, g["id"], g["ts"], g["symbol"], strategy or g.get("strategy"), "enter",
                  g.get("reason"), "new") for g in signals],
            )
        # 3) 没成交的记结局（未知拦截码在查表时直接炸，不静默归到 lost_slot）
        per_sig = {}
        for b in (blocks or []):
            sid = b.get("signal_id")
            if sid is None:
                continue
            code = b.get("code")
            if code not in _BLOCK_STATE:
                raise ValueError("未知拦截码 %r：必须在 _REJECTED/_LOST/_CANCELLED 里选一边"
                                 % (code,))
            per_sig[sid] = (_BLOCK_STATE[code], code, b.get("text"))
        # 4) 成交的记 filled —— 不限制原 state，允许 cancelled/new 改判为 filled
        # 成交信号的 id 不只来自 trades 那一行：加仓是同一笔成交里的另一条 leg，
        # 它的信号只出现在 legs 上。只收 trades 的 signal_id，加仓那条会永远停在 new。
        _done_ids = set()
        for _t in (trades or []):
            if _t.get("signal_id") is not None:
                _done_ids.add(_t["signal_id"])
            for _leg in (_t.get("legs") or []):
                if _leg.get("signal_id") is not None:
                    _done_ids.add(_leg["signal_id"])
        for _p in (open_positions or []):
            for _leg in (_p.get("legs") or []):
                if _leg.get("signal_id") is not None:
                    _done_ids.add(_leg["signal_id"])
        done = sorted(_done_ids)
        both = sorted(set(done) & set(per_sig))
        if both:
            raise ValueError("信号 %s 同时既有成交又有拦截，本次结果自相矛盾" % (both,))
        if per_sig:
            conn.executemany("UPDATE signals SET state=?, code=?, text=?"
                             " WHERE run_id=? AND id=?",
                             [(v[0], v[1], v[2], run_id, k) for k, v in per_sig.items()])
        if done:
            conn.executemany("UPDATE signals SET state='filled', code=NULL, text=NULL"
                             " WHERE run_id=? AND id=?",
                             [(run_id, i) for i in done])
        # 5) 账本：一笔成交两行
        # open_at_end 是"样本末尾还拿着，按收盘价估个值"，它**不是一笔卖出**。
        # 写进账本就等于伪造成交：每跨一根新 K 线就多一条同仓位的卖单，旧的那条还留着，
        # 重放出来的现金会一路虚高（实测第 2 根就差 10,171）。未平仓只由 holdings 快照表达。
        rows = []
        for t in (trades or []):
            qty = t.get("qty")
            if qty is None or t.get("reason") == "open_at_end":
                continue
            _append_buy_legs(rows, run_id, t, "entry")
            rows.append((run_id, t["exit_ts"], t["symbol"], t.get("strategy"),
                         t.get("signal_id"), "sell", t["exit_px"], qty,
                         t["fees"] - t["entry_fee"], t.get("reason")))
        # 末尾还拿着的仓位只记"买入"这条腿。少了它，重放出来的现金会比真实现金多出
        # 一笔持仓成本；多记一条"卖出"，又会凭空造出一笔没发生的平仓。
        for p in (open_positions or []):
            if p.get("qty") is None:
                continue
            _append_buy_legs(rows, run_id, p, "entry")
        if rows:
            conn.executemany(
                "INSERT OR IGNORE INTO fills(run_id, ts, symbol, strategy, signal_id, side,"
                " px, qty, fee, reason) VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return ((_count("fills") - fills_before) + (_count("signals") - signals_before)
            + (conn.execute("SELECT COUNT(*) FROM account_snap WHERE run_id=?",
                            (run_id,)).fetchone()[0] - snaps_before))


def ledger_summary(conn, run_id=""):
    """账本现状：多少行、最后一拍在哪、账户停在哪。启动时用它报"从哪接上"。"""
    f = conn.execute("SELECT COUNT(*) AS n, MIN(ts) AS a, MAX(ts) AS b FROM fills"
                     " WHERE run_id=?", (run_id,)).fetchone()
    a = conn.execute("SELECT * FROM account_snap WHERE run_id=? ORDER BY ts DESC LIMIT 1",
                     (run_id,)).fetchone()
    s = conn.execute("SELECT state, COUNT(*) AS n FROM signals WHERE run_id=?"
                     " GROUP BY state", (run_id,)).fetchall()
    return {
        "fills": f["n"], "first_fill_ts": f["a"], "last_fill_ts": f["b"],
        "last_snap_ts": a["ts"] if a else None,
        "last_cash": a["cash"] if a else None,
        "last_equity": a["equity"] if a else None,
        "signals": {r["state"]: r["n"] for r in s},
    }


def reconcile(conn, initial, final_cash, snap=None, run_id=""):
    """库里的账 vs 这一次重算出来的账，逐项对。

    这是第 4 步"观察者对账"的实现：不靠"我觉得一样"，靠把 fills 重放一遍
    再把现金加回去，跟 Pipeline 算出来的现金比到分。
    """
    out = {"ok": True, "items": [], "diff": []}
    rows = conn.execute("SELECT side, px, qty, fee FROM fills WHERE run_id=? ORDER BY ts, id",
                        (run_id,)).fetchall()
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
        last = conn.execute("SELECT ts, equity FROM account_snap WHERE run_id=?"
                            " ORDER BY ts DESC LIMIT 1", (run_id,)).fetchone()
        if last and last["ts"] == snap["ts"]:
            d = last["equity"] - snap["equity"]
            out["items"].append(("库里末拍净值", round(last["equity"], 6)))
            if abs(d) > 0.01:
                out["ok"] = False
                out["diff"].append("末拍净值差 %.6f（库 vs 重算）" % d)
        elif last:
            # 末拍对不上就是没对上 —— 只写 diff 不置红会让页面显示"一致 ✓"。
            out["ok"] = False
            out["diff"].append("库里末拍 ts=%s，重算末拍 ts=%s，不是最后一拍已挪走"
                               % (last["ts"], snap["ts"]))
        else:
            out["ok"] = False
            out["diff"].append("库里没有这个 run 的账户快照（重算末拍 ts=%s）" % snap["ts"])
    return out


def put_brain_decisions(conn, run_id, rows):
    """按 (bar_ts, symbol) 记脑子的判断。同一格重复写就覆盖（重问一次不该产生两条）。"""
    if not rows:
        return 0
    before = conn.total_changes
    conn.executemany(
        "INSERT INTO brain_decisions(run_id, bar_ts, symbol, enter, exit, stop_distance,"
        " trailing_stop, reason, diag, request_id, created_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?)"
        " ON CONFLICT(run_id, bar_ts, symbol) DO UPDATE SET"
        " enter=excluded.enter, exit=excluded.exit,"
        " stop_distance=excluded.stop_distance, trailing_stop=excluded.trailing_stop,"
        " reason=excluded.reason, diag=excluded.diag, request_id=excluded.request_id",
        [(run_id, r["bar_ts"], r["symbol"], 1 if r.get("enter") else 0,
          1 if r.get("exit") else 0, r.get("stop_distance"), r.get("trailing_stop"),
          r.get("reason"),
          json.dumps(r.get("diag") or {}, ensure_ascii=False, separators=(",", ":")),
          r.get("request_id"),
          r.get("created_at") or int(time.time() * 1000)) for r in rows])
    conn.commit()
    return conn.total_changes - before


def brain_decision_map(conn, run_id):
    """一次读全这本 run 的判断：{(bar_ts, symbol): row}。rebuild 时按拍取，不走 DB。"""
    out = {}
    for r in conn.execute("SELECT * FROM brain_decisions WHERE run_id=?", (run_id,)):
        diag = _loads(r["diag"]) if r["diag"] else {}
        if isinstance(diag, dict) and diag.get("__tl_reject__"):
            # 被拒的条目也落库（重放能看到拒因），但它不是决策 —— 绝不能变成下单依据。
            # 记号是 brain.REJECT_KEY 这个保留键，不是普通的 "rejected"：
            # 大脑自己的 diag 里带个 rejected 字段是合法诊断，那种行必须照常重放。
            continue
        out[(r["bar_ts"], r["symbol"])] = {
            "bar_ts": r["bar_ts"], "symbol": r["symbol"],
            "enter": bool(r["enter"]), "exit": bool(r["exit"]),
            # 加仓记号在落库时藏在 diag 的保留键里（页面不该看到它），
            # 重放时把它提上来，免得"加仓"被读成"不动手"。
            "add": bool(diag.get("__tl_add__")),
            "stop_distance": r["stop_distance"], "trailing_stop": r["trailing_stop"],
            "reason": r["reason"] or "", "diag": diag,
            "request_id": r["request_id"]}
    return out


def brain_decision_at(conn, run_id, bar_ts):
    """这一拍在这本 run 里有没有**可用**的判断。找到一条合法行就返回。

    为什么单独一个函数：跑批每 60 秒心跳都要问一次"这一拍是不是启动前就问过了"，
    以前为了这个布尔值把整张 `brain_decisions` 读成字典（几千行 × 每条 diag 解 JSON）。

    被拒的条目也会落库（重放要看拒因），但那不是决策 —— 和 `brain_decision_map`
    同一个口径跳过，免得"被拒的一拍"被页面说成"沿用启动前已落库的判断"。

    **不设 LIMIT**：一拍最多 `max_symbols` 行（policy 上限 50），以前写 `LIMIT 32`，
    观察池 50 个标的时前 32 条全是 rejected、第 33 条才是合法判断，就会误判"没有判断"
    （ZCode patch6 复检 P3）。只读这一拍的行，量级是几十，找不到就停。
    """
    cur = conn.execute(
        "SELECT diag FROM brain_decisions WHERE run_id=? AND bar_ts=?",
        (run_id, int(bar_ts)))
    for r in cur:
        diag = _loads(r["diag"]) if r["diag"] else {}
        if isinstance(diag, dict) and diag.get("__tl_reject__"):
            continue
        return True
    return False


def _loads(raw):
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return {}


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
        self._schema = None
        # v1.21：按周期分开的 (表名, 是否有量列) 缓存（见 kline_schema）
        self._schema_by_interval = {}
        # 显式迁移路径：可写 Store 建起来时就把老 v2 表的量列补齐（幂等）。
        # 放在这里而不是 `bars()` 里，是因为读 API 不能改 schema/提交事务。
        ensure_v2_volume_columns(self.conn)

    def ensure_kline_v2(self):
        """按需建 `klines_v2`（只建表，不动任何一行数据）。

        为什么要它：非 4h 周期只可能存在 v2 里（老 `klines` 只能存 4h），而
        `SCHEMA` 明确不建 v2 —— 于是一个全新的 15m 实例根本无处可写，
        `upsert_klines(..., "15m")` 直接 ValueError（ZCode seq637 P0-2）。
        调用方负责生产库保护（`policyapi.history_allowed`）。
        """
        with self.lock:
            self.conn.executescript(KLINE_V2_SCHEMA)
            self.conn.commit()
            ensure_v2_volume_columns(self.conn)
        self.invalidate_schema()

    def invalidate_schema(self):
        """扔掉 (表名, 是否有量列) 的缓存。

        什么时候要它：**进程运行中外部把库切到了 klines_v2**（12-31 后手动切那一步）。
        没有新 K 线写进来时 `upsert_klines` 不会跑，读路径会一直用旧缓存 ——
        表现为"库里明明有量，页面/大脑还是 NULL"。切完库调一次它，或直接重启进程。
        """
        with self.lock:
            self._schema = None
            self._schema_by_interval = {}

    def kline_schema(self, interval=None):
        """(表名, 是否有量列)，按周期各缓存一份。

        表/列在一次进程生命周期里只会单向切换；唯一的例外是"运行中外部切表"——
        那种情况要调 `invalidate_schema()`。

        v1.21：缓存改成按周期分开。`self._schema` 仍是"老表 4h"那一份（测试和
        老调用方按它取），别的周期进 `self._schema_by_interval`。
        """
        with self.lock:
            key = interval or DEFAULT_INTERVAL
            if key == DEFAULT_INTERVAL and self._schema is not None:
                self._schema_by_interval[key] = self._schema
                return self._schema
            hit = self._schema_by_interval.get(key)
            if hit is not None:
                return hit
            table = kline_table(self.conn, key)
            has_vol = False
            if table == "klines_v2":
                cols = {r[1] for r in
                        self.conn.execute("PRAGMA table_info(klines_v2)").fetchall()}
                has_vol = "volume" in cols and "quote_volume" in cols
            self._schema_by_interval[key] = (table, has_vol)
            if key == DEFAULT_INTERVAL:
                self._schema = (table, has_vol)
            return self._schema_by_interval[key]

    # 读
    def bars(self, symbol, interval=DEFAULT_INTERVAL):
        with self.lock:
            return bars(self.conn, symbol, interval, schema=self.kline_schema(interval))

    def last_open_time(self, symbol, interval=DEFAULT_INTERVAL):
        with self.lock:
            return last_open_time(self.conn, symbol, interval)

    def count_bars(self, symbol=None, interval=None):
        with self.lock:
            return count_bars(self.conn, symbol, interval)

    def kline_table(self, interval=None):
        """用哪张表。`interval` 传本实例周期：不传就是老判据（只看 v2 有没有 4h），
        15m-only 的 v2 会被误判成"还没迁"。"""
        with self.lock:
            return kline_table(self.conn, interval)

    def count_trades(self, symbol=None):
        with self.lock:
            return count_trades(self.conn, symbol)

    # 账本
    def append_ledger(self, trades, snap, signals=None, blocks=None, strategy=None,
                      run_id="", open_positions=None):
        with self.lock:
            return append_ledger(self.conn, trades, snap, signals, blocks, strategy,
                                 run_id, open_positions)

    def ledger_summary(self, run_id=""):
        with self.lock:
            return ledger_summary(self.conn, run_id)

    def reconcile(self, initial, cash, snap=None, run_id=""):
        with self.lock:
            return reconcile(self.conn, initial, cash, snap, run_id)

    def ledger_runs(self):
        """库里有几本账（换过几次配置）。用来在页面上说清"这是哪一本"。"""
        with self.lock:
            return [r["run_id"] for r in self.conn.execute(
                "SELECT DISTINCT run_id FROM fills ORDER BY run_id")]

    def get_meta(self, key, default=None):
        with self.lock:
            return get_meta(self.conn, key, default)

    # 写
    def put_brain_decisions(self, run_id, rows):
        with self.lock:
            return put_brain_decisions(self.conn, run_id, rows)

    def brain_decisions(self, run_id):
        with self.lock:
            return brain_decision_map(self.conn, run_id)

    def brain_decision_at(self, run_id, bar_ts):
        """这一拍有没有落库的判断（一条就返回 True，不读全表）。"""
        with self.lock:
            return brain_decision_at(self.conn, run_id, bar_ts)

    def upsert_klines(self, symbol, rows, interval=DEFAULT_INTERVAL):
        with self.lock:
            # 第一次往空 v2 表写数据会改变"用哪张表"的判断 —— 写完就作废缓存
            try:
                return upsert_klines(self.conn, symbol, rows, interval)
            finally:
                # 第一次往空 v2 表写数据会改变"用哪张表"的判断 —— 写完就把这一档作废
                self._schema = None
                self._schema_by_interval.pop(interval, None)

    def record_trades(self, symbol, trades):
        with self.lock:
            return record_trades(self.conn, symbol, trades)

    def set_meta(self, key, value):
        with self.lock:
            return set_meta(self.conn, key, value)

    # ---- 手动动作（v1.20）：读老库时这些方法必须"表不在也不抛"
    def add_manual_event(self, run_id, kind, ts, bar_ts, **kw):
        with self.lock:
            return add_manual_event(self.conn, run_id, kind, ts, bar_ts, **kw)

    def manual_events(self, run_id, limit=20):
        with self.lock:
            return manual_events(self.conn, run_id, limit)

    def manual_timeline(self, run_id):
        with self.lock:
            return manual_timeline(self.conn, run_id)

    def paused_at(self, run_id, bar_ts):
        with self.lock:
            return paused_at(self.conn, run_id, bar_ts)

    def manual_state(self, run_id):
        with self.lock:
            return manual_state(self.conn, run_id)

    def manual_gate(self, run_id):
        with self.lock:
            return manual_gate(self.conn, run_id)

    def manual_closes(self, run_id):
        with self.lock:
            return manual_closes(self.conn, run_id)

    def manual_close_result(self, run_id, bar_ts, symbol):
        with self.lock:
            return manual_close_result(self.conn, run_id, bar_ts, symbol)

    def close(self):
        try:
            with self.lock:
                self.conn.close()
        except Exception:
            pass
