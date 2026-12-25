#!/usr/bin/env python3
"""给 `klines_v2` 回补成交量（volume / quote_volume），**只在副本上写**。

为什么需要它：v1.18 3b 之前，抓 K 线只取开高低收（Binance 的 0–4、6 列），
成交量（第 5 列）和成交额（第 7 列）从来没落过库。3b 之后新写入的 K 线自带量，
但历史那些行是 NULL —— 大脑算不出"量比"，只能说"没有量"。

两条纪律：

1. 只有一个库参数 `--dst`，而且它必须是**副本**：`--dst` 指到生产库
   `data/tradeloupe.db` 直接拒绝 —— 回填永远只写副本，12-31 之后也一样；
2. 脚本不替你建库：先 `cp` 一份再跑。

历史量不是从生产库读出来的，而是按 `open_time` 重新向 Binance 抓同一根 K 线
（`data-api.binance.vision` 的 4h 接口），所以没有 `--src` 这种参数。

用法（先演练，再看结果）：

    cp data/tradeloupe.db /tmp/tl_vol.db
    python3 scripts/backfill_volume.py --dst /tmp/tl_vol.db --symbols BTCUSDT,ETHUSDT
    python3 scripts/backfill_volume.py --dst /tmp/tl_vol.db --dry-run

回填只 UPDATE `volume IS NULL` 的行：已经有量的行一根都不碰（重复跑是幂等的）。
一页最多 1000 根，按 open_time 往后走；跨很多年的老库会跑一会儿，属正常。
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from tradeloupe import datafeed                     # noqa: E402

PROD_DB = os.path.join(ROOT, "data", "tradeloupe.db")


class GuardError(Exception):
    pass


def _real(p):
    return os.path.realpath(os.path.abspath(p))


def check(dst):
    """只挡一件事：不许把回填写到生产库（回填永远只写副本，跟日期无关）。"""
    if not os.path.exists(dst):
        raise GuardError("目标库不存在：%s（先 cp 一份再来，本脚本不替你建库）" % dst)
    if _real(dst) == _real(PROD_DB):
        raise GuardError("--dst 是生产库：回填只在副本上做（回填永远只写副本）")


def missing_symbols(conn, interval="4h"):
    rows = conn.execute(
        "SELECT symbol, COUNT(*) FROM klines_v2"
        " WHERE interval=? AND volume IS NULL GROUP BY symbol ORDER BY symbol",
        (interval,)).fetchall()
    return [(r[0], r[1]) for r in rows]


def backfill(conn, symbol, interval="4h", get_json=None, log=print,
             dry_run=False, page_limit=1000):
    """把一个标的的空 volume 行补上。

    返回 {"updated", "candidates", "fetched", "failed"}：
    - `updated` 是**真正写进库的行数**（`conn.total_changes` 差值），不是 API 给了几行；
      重复跑第二次就是 0 —— 否则"回补了 8682 行"这种数字会一直不变，看着像没生效。
    - `candidates` 是**这一轮精确匹配到本库的行数**（行存在 + `volume IS NULL`），
      不是"API 回了多少行"：API 可能多回一根本库没有的 K 线（边界那根），
      拿它当预计值就会报多。dry-run 时 `updated` = `candidates`（一行没写，
      但数字是真跑一次 UPDATE 再回滚量出来的，不是估的）。
    """
    row = conn.execute(
        "SELECT MIN(open_time), MAX(open_time) FROM klines_v2"
        " WHERE symbol=? AND interval=?", (symbol, interval)).fetchone()
    if not row or row[0] is None:
        return {"updated": 0, "candidates": 0, "fetched": 0, "failed": 0}
    start, end = int(row[0]), int(row[1])
    step = datafeed.INTERVAL_MS.get(interval, datafeed.INTERVAL_MS["4h"])
    updated = candidates = fetched = failed = 0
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
        candidates += len(rows)          # "有量、可能够格"的上限；精确值看 updated
        if rows:
            # dry-run 也要"真跑一遍再回滚"：API 回的行数和本库缺量的行数不是一回事
            # （边界那根本库可能没有），只有让 SQLite 数一遍才准。
            before = conn.total_changes
            if dry_run:
                conn.execute("SAVEPOINT bf_vol")
            conn.executemany(
                "UPDATE klines_v2 SET volume=?, quote_volume=? "
                "WHERE symbol=? AND interval=? AND open_time=? AND volume IS NULL",
                [(v, q, symbol, interval, ts) for v, q, ts in rows])
            if dry_run:
                updated += conn.total_changes - before
                conn.execute("ROLLBACK TO bf_vol")
                conn.execute("RELEASE bf_vol")
            else:
                conn.commit()
                updated += conn.total_changes - before
        last = page[-1]["ts"]
        if last <= cursor:                          # 没往前走就停，防死循环
            break
        cursor = last + step
    return {"updated": updated, "candidates": candidates,
            "fetched": fetched, "failed": failed}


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
            print("这张表还没有 volume 列：先在副本上跑一次新代码（Store 初始化会补列），"
                  "或重新迁移", file=sys.stderr)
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
            log("  %s：抓到 %d 根，有量 %d 根，%s %d 行，失败 %d 页"
                % (sym, got["fetched"], got["candidates"],
                   "预计可补" if args.dry_run else "实际写入", got["updated"],
                   got["failed"]))
        left = missing_symbols(conn, args.interval)
        log("完成：%s %d 行；仍缺量的标的 %d 个%s"
            % ("预计可补" if args.dry_run else "实际写入", total, len(left),
               ("：" + ", ".join(s for s, _ in left)) if left else ""))
        if args.dry_run and left:
            log("（dry-run 一行都没写，所以它们还缺量；去掉 --dry-run 才会真补）")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
