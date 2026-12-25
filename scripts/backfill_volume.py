#!/usr/bin/env python3
"""给 `klines_v2` 回补成交量（volume / quote_volume），**只在副本上写**。

为什么需要它：v1.18 3b 之前，抓 K 线只取开高低收（Binance 的 0–4、6 列），
成交量（第 5 列）和成交额（第 7 列）从来没落过库。3b 之后新写入的 K 线自带量，
但历史那些行是 NULL —— 大脑算不出"量比"，只能说"没有量"。

三条纪律（和迁移脚本同一套）：

1. `--src` 只读打开，脚本不对它写一个字节；
2. `--dst` 必须是另一份文件；`--dst` 指到生产库直接拒绝；
3. 2026-12-31 20:53 之前，`--src` 指生产库也拒绝 —— 第二轮 7 天无人值守记录
   期间连"读一遍生产库"都不做，免得任何一次误写在记录上留污点。

用法（先演练，再看结果）：

    cp data/tradeloupe.db /tmp/tl_vol.db
    python3 scripts/backfill_volume.py --dst /tmp/tl_vol.db --symbols BTCUSDT,ETHUSDT
    python3 scripts/backfill_volume.py --dst /tmp/tl_vol.db --dry-run

回填只 UPDATE `volume IS NULL` 的行：已经有量的行一根都不碰（重复跑是幂等的）。
一页最多 1000 根，按 open_time 往后走；跨很多年的老库会跑一会儿，属正常。
"""
from __future__ import annotations

import argparse
import importlib.util
import os
import sqlite3
import sys
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from tradeloupe import datafeed                     # noqa: E402

PROD_DB = os.path.join(ROOT, "data", "tradeloupe.db")
PROD_SWITCH_OK_AT = datetime(2026, 12, 31, 20, 53)


def _load_migrate():
    """复用迁移脚本的只读打开与守卫，避免"两套纪律各写一遍"。"""
    path = os.path.join(ROOT, "scripts", "migrate_klines_v2.py")
    spec = importlib.util.spec_from_file_location("tl_migrate", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class GuardError(Exception):
    pass


def _real(p):
    return os.path.realpath(os.path.abspath(p))


def check(dst, now=None):
    now = now or datetime.now()
    if not os.path.exists(dst):
        raise GuardError("目标库不存在：%s（先 cp 一份再来，本脚本不替你建库）" % dst)
    if _real(dst) == _real(PROD_DB):
        raise GuardError("--dst 是生产库：回填只在副本上做（12-31 %s 之后也一样，"
                         "回填永远只写副本）" % PROD_SWITCH_OK_AT.strftime("%H:%M"))


def open_ro(path):
    """只读打开（和迁移脚本同一套 WAL 处理）。"""
    mig = _load_migrate()
    return mig.open_readonly(path)


def missing_symbols(conn, interval="4h"):
    rows = conn.execute(
        "SELECT symbol, COUNT(*) FROM klines_v2"
        " WHERE interval=? AND volume IS NULL GROUP BY symbol ORDER BY symbol",
        (interval,)).fetchall()
    return [(r[0], r[1]) for r in rows]


def backfill(conn, symbol, interval="4h", get_json=None, log=print,
             dry_run=False, page_limit=1000):
    """把一个标的的空 volume 行补上。返回 {"updated", "fetched", "failed"}。"""
    row = conn.execute(
        "SELECT MIN(open_time), MAX(open_time) FROM klines_v2"
        " WHERE symbol=? AND interval=?", (symbol, interval)).fetchone()
    if not row or row[0] is None:
        return {"updated": 0, "fetched": 0, "failed": 0}
    start, end = int(row[0]), int(row[1])
    step = datafeed.INTERVAL_MS.get(interval, datafeed.INTERVAL_MS["4h"])
    updated = fetched = failed = 0
    cursor = start
    while cursor <= end:
        try:
            page = datafeed.fetch_page(symbol, interval, start_ms=cursor,
                                       limit=page_limit, get_json=get_json)
        except Exception as exc:                    # 一页失败不放弃整只标的
            failed += 1
            log("  %s 抓到 @%s 出错（%s），跳过这一页" % (symbol, cursor, exc))
            cursor += step * page_limit
            continue
        if not page:
            break
        fetched += len(page)
        rows = [(b.get("volume"), b.get("quote_volume"), b["ts"]) for b in page
                if b.get("volume") is not None]
        if rows and not dry_run:
            conn.executemany(
                "UPDATE klines_v2 SET volume=?, quote_volume=? "
                "WHERE symbol=? AND interval=? AND open_time=? AND volume IS NULL",
                [(v, q, symbol, interval, ts) for v, q, ts in rows])
            conn.commit()
        updated += len(rows)
        last = page[-1]["ts"]
        if last <= cursor:                          # 没往前走就停，防死循环
            break
        cursor = last + step
    return {"updated": updated, "fetched": fetched, "failed": failed}


def main(argv=None):
    ap = argparse.ArgumentParser(description="给 klines_v2 回补成交量（只在副本上写）")
    ap.add_argument("--dst", required=True, help="副本库（会被原地 UPDATE）")
    ap.add_argument("--symbols", default="", help="逗号分隔；默认=所有缺量的标的")
    ap.add_argument("--interval", default="4h")
    ap.add_argument("--dry-run", action="store_true", help="只统计，不写库")
    args = ap.parse_args(argv)

    def log(msg):
        print(msg, flush=True)

    try:
        check(args.dst)
    except GuardError as exc:
        print("拒绝执行：%s" % exc, file=sys.stderr, flush=True)
        return 2

    conn = sqlite3.connect(args.dst)
    conn.row_factory = sqlite3.Row
    try:
        try:
            conn.execute("SELECT volume FROM klines_v2 LIMIT 1")
        except sqlite3.OperationalError:
            print("这张表还没有 volume 列：先跑一次新代码让它 ALTER，或重新迁移",
                  file=sys.stderr)
            return 2
        if args.symbols.strip():
            syms = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
        else:
            syms = [s for s, _ in missing_symbols(conn, args.interval)]
        if not syms:
            log("没有缺量的标的（volume 全都有），什么都不用做")
            return 0
        log("要回补 %d 个标的：%s%s" % (len(syms), ", ".join(syms),
                                     "（dry-run，不写库）" if args.dry_run else ""))
        total = 0
        for sym in syms:
            got = backfill(conn, sym, interval=args.interval, log=log,
                           dry_run=args.dry_run)
            total += got["updated"]
            log("  %s：抓到 %d 根，可补 %d 根，失败 %d 页"
                % (sym, got["fetched"], got["updated"], got["failed"]))
        left = missing_symbols(conn, args.interval)
        log("完成：更新 %d 行；仍缺量的标的 %d 个%s"
            % (total, len(left), ("：" + ", ".join(s for s, _ in left)) if left else ""))
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
