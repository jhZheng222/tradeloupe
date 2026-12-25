#!/usr/bin/env python3
"""把老 `klines`（只有 4h）迁移成 `klines_v2`（带 interval），**只在副本上做**。

设计稿：`docs/v2-多周期与连续扫描.md` 第 2.2 节。三条硬约束不是注释，是脚本要挡住的错误：

1. `--src` 全程只读打开（`file:...?mode=ro`），脚本不对它执行任何写语句；
2. 拒绝 `--src == --dst`（按 realpath 比，符号链接/相对路径都算）；
3. 2026-12-31 20:53（第二轮 7 天无人值守记录判完之前）拒绝 `--src` 指向生产库
   `data/tradeloupe.db`。

用法：

    python3 scripts/migrate_klines_v2.py --src data/tradeloupe.db --dst /tmp/tl_mig.db

跑完 `--dst` 就是一份"老表原样 + klines_v2 已灌满"的副本。切不切生产库由人决定：
把这份副本换成 `data/tradeloupe.db`（或对生产库再跑一次，12-31 之后）。代码侧
`store.kline_table()` 看到 `klines_v2` 里有数据就会自动改用它，老表全程不动。
"""
from __future__ import annotations

import argparse
import os
import shutil
import sqlite3
import sys
from datetime import datetime
from urllib.parse import quote

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROD_DB = os.path.join(ROOT, "data", "tradeloupe.db")
# 第二轮 7 天无人值守记录判完的时刻，之前不许碰生产库 schema。
PROD_SWITCH_OK_AT = datetime(2026, 12, 31, 20, 53)
SAMPLE_PER_SYMBOL = 20


class GuardError(Exception):
    """用法被纪律挡住（不是环境问题）。"""


def _real(path):
    return os.path.realpath(os.path.abspath(path))


def check_guards(src, dst, now=None):
    """三条硬约束。任何一条不满足都抛 GuardError，一条都不靠"记得别这么干"。"""
    if not os.path.exists(src):
        raise GuardError("源库不存在：%s" % src)
    if _real(src) == _real(dst):
        raise GuardError("--src 与 --dst 是同一个文件；迁移必须在副本上做")
    now = now or datetime.now()
    if _real(src) == _real(PROD_DB) and now < PROD_SWITCH_OK_AT:
        raise GuardError(
            "拒绝在生产库上迁移：%s。第二轮 7 天无人值守记录要留到 %s，"
            "在那之前只在副本上演练（--dst 指到 /tmp 下）"
            % (PROD_DB, PROD_SWITCH_OK_AT.strftime("%Y-%m-%d %H:%M")))
    # 不看 dst 存不存在：副本还没建的时候把 --dst 指到生产库，正好是最危险的那一刻
    # （脚本会一路写下去，把半截数据落进生产库）。路径相同就该拒绝。
    if _real(dst) == _real(PROD_DB):
        raise GuardError("--dst 是生产库：迁移只写副本，不往生产库上落半截数据")


def open_readonly(path):
    """只读连接：SQLite 层面就不给写权限，不靠"我小心一点"。

    一个实务细节：WAL 模式的库在没有 `-shm` 时**打不开只读连接**（读连接也要写 shm），
    会报 "unable to open database file"。这时分两种：
    - `-wal` 不存在或为空 → 数据全在主文件里，用 `immutable=1` 读，读到的就是全部；
    - `-wal` 里还有没合并的数据 → 拒绝，别读半截。正确做法是先拷一份（本脚本就是干这个的）。
    """
    real = _real(path)
    uri = "file:%s?mode=ro" % quote(real)
    try:
        conn = sqlite3.connect(uri, uri=True)
        conn.execute("SELECT 1").fetchone()
    except sqlite3.OperationalError:
        wal = real + "-wal"
        if os.path.exists(wal) and os.path.getsize(wal) > 0:
            raise GuardError(
                "源库是 WAL 且 %s 里还有没合并的数据，只读打不开也读不全。"
                "先把源库拷一份再迁（迁移本来就只在副本上做）" % os.path.basename(wal))
        conn = sqlite3.connect(uri + "&immutable=1", uri=True)
        conn.execute("SELECT 1").fetchone()
    conn.row_factory = sqlite3.Row
    return conn


def _create_v2(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS klines_v2 (
          symbol     TEXT    NOT NULL,
          interval   TEXT    NOT NULL,
          open_time  INTEGER NOT NULL,
          open       REAL    NOT NULL,
          high       REAL    NOT NULL,
          low        REAL    NOT NULL,
          close      REAL    NOT NULL,
          close_time INTEGER NOT NULL,
          volume       REAL,
          quote_volume REAL,
          PRIMARY KEY (symbol, interval, open_time)
        )""")
    # 目标库要是已经有一张 v1.18 之前建的 8 列 klines_v2（没有量列），
    # `CREATE TABLE IF NOT EXISTS` 什么也不做，下面那条 10 列 INSERT 会报
    # "no such column: volume" —— 迁到一半死掉。所以这里补齐列（幂等）。
    cols = {r[1] for r in conn.execute("PRAGMA table_info(klines_v2)").fetchall()}
    for name, typ in (("volume", "REAL"), ("quote_volume", "REAL")):
        if name not in cols:
            conn.execute("ALTER TABLE klines_v2 ADD COLUMN %s %s" % (name, typ))
    conn.commit()


def _per_symbol_counts(conn, table, interval=None):
    if interval:
        rows = conn.execute("SELECT symbol, COUNT(*) AS c FROM %s WHERE interval=?"
                            " GROUP BY symbol" % table, (interval,)).fetchall()
    else:
        rows = conn.execute("SELECT symbol, COUNT(*) AS c FROM %s GROUP BY symbol"
                            % table).fetchall()
    return {r[0]: r[1] for r in rows}


def _sample(conn, table, symbol, interval=None, limit=SAMPLE_PER_SYMBOL):
    if interval:
        sql = ("SELECT open_time, open, high, low, close, close_time FROM %s"
               " WHERE symbol=? AND interval=?" % table)
        args = (symbol, interval)
    else:
        sql = ("SELECT open_time, open, high, low, close, close_time FROM %s"
               " WHERE symbol=?" % table)
        args = (symbol,)
    # 头尾各取一半，比"随便 20 行"更容易撞出停牌段/缺口处的字段错位
    total = conn.execute("SELECT COUNT(*) AS c FROM (%s)" % sql, args).fetchone()[0]
    head = conn.execute(sql + " ORDER BY open_time LIMIT ?",
                        args + (limit // 2,)).fetchall()
    tail = conn.execute(sql + " ORDER BY open_time DESC LIMIT ?",
                        args + (limit - limit // 2,)).fetchall()
    # 用下标取，不依赖调用方给没给 row_factory（测试/别的脚本都会传裸连接）
    return total, [tuple(r)[:6] for r in head + tail]


def validate(dst_conn, interval="4h", log=print):
    """校验：integrity_check + 总行数 + **每标** 行数与抽样。

    只比总数会漏掉"A 少一千、B 多一千"这种错位 —— 那正是迁移最容易出的错。
    """
    ok = dst_conn.execute("PRAGMA integrity_check").fetchone()[0]
    if ok != "ok":
        raise GuardError("integrity_check 不是 ok：%s" % ok)

    old_total = dst_conn.execute("SELECT COUNT(*) FROM klines").fetchone()[0]
    new_total = dst_conn.execute(
        "SELECT COUNT(*) FROM klines_v2 WHERE interval=?", (interval,)).fetchone()[0]
    if old_total != new_total:
        raise GuardError("总行数不一致：klines=%d klines_v2(%s)=%d"
                         % (old_total, interval, new_total))

    old_map = _per_symbol_counts(dst_conn, "klines")
    new_map = _per_symbol_counts(dst_conn, "klines_v2", interval)
    if old_map != new_map:
        diff = {s: (old_map.get(s), new_map.get(s))
                for s in set(old_map) | set(new_map)
                if old_map.get(s) != new_map.get(s)}
        raise GuardError("按标的分行数不一致（标的: 老/新）：%s" % diff)

    for sym in sorted(old_map):
        _, a = _sample(dst_conn, "klines", sym)
        b_total, b = _sample(dst_conn, "klines_v2", sym, interval)
        if a != b:
            raise GuardError("%s 抽样字段不一致（%d 行）" % (sym, b_total))

    log("校验通过：%d 个标的、%d 行（interval=%s）、integrity_check ok"
        % (len(old_map), new_total, interval))
    return {"symbols": len(old_map), "rows": new_total, "interval": interval}


def migrate(src, dst, interval="4h", now=None, force=False, log=print):
    """把 src 的 4h K 线搬进 dst 的 klines_v2。返回统计 dict。"""
    if interval != "4h":
        # 老表 klines 的主键只有 (symbol, open_time)，里面装的就是 4h。
        # 允许 --interval 1m 的后果是：4h 数据被改名成 1m，迁完之后
        # bars("4h") 一行都读不到 —— 账户直接失明。参数留着只为显式说清"这是 4h"。
        raise GuardError("老表 klines 里只有 4h 数据，--interval 只能是 4h（收到 %r）"
                         % (interval,))
    check_guards(src, dst, now=now)
    if os.path.exists(dst):
        if not force:
            raise GuardError("--dst 已存在：%s（确认要覆盖就加 --force）" % dst)
        os.remove(dst)

    log("备份 %s -> %s（源库只读）" % (_real(src), _real(dst)))
    src_conn = open_readonly(src)
    try:
        dst_conn = sqlite3.connect(dst)
        dst_conn.row_factory = sqlite3.Row
        src_conn.backup(dst_conn)
    finally:
        src_conn.close()

    try:
        _create_v2(dst_conn)
        # 老表没有成交量：显式写 NULL（不是 0），回填脚本按"volume IS NULL"补。
        dst_conn.execute(
            "INSERT OR IGNORE INTO klines_v2"
            "(symbol, interval, open_time, open, high, low, close, close_time,"
            " volume, quote_volume)"
            " SELECT symbol, ?, open_time, open, high, low, close, close_time, NULL, NULL"
            " FROM klines", (interval,))
        dst_conn.commit()
        stats = validate(dst_conn, interval=interval, log=log)
    except Exception:
        dst_conn.close()
        # 半截副本比没有副本更危险：它会让人以为"迁完了"
        try:
            os.remove(dst)
        except OSError:
            pass
        raise
    dst_conn.close()
    log("完成。老表 klines 在副本里原样保留；代码看到 klines_v2 有数据就会改用它。")
    return stats


def main(argv=None):
    ap = argparse.ArgumentParser(description="klines -> klines_v2 迁移（只在副本上做）")
    ap.add_argument("--src", required=True, help="源库（只读打开）")
    ap.add_argument("--dst", required=True, help="目标副本（会被创建/覆盖）")
    ap.add_argument("--interval", default="4h", help="老数据记成哪个周期（默认 4h）")
    ap.add_argument("--force", action="store_true", help="--dst 已存在时覆盖它")
    args = ap.parse_args(argv)

    def log(msg):
        print(msg, flush=True)

    try:
        stats = migrate(args.src, args.dst, interval=args.interval,
                        force=args.force, log=log)
    except GuardError as exc:
        print("拒绝执行：%s" % exc, file=sys.stderr, flush=True)
        return 2
    log("统计：%s" % stats)
    return 0


if __name__ == "__main__":
    sys.exit(main())
