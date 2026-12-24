#!/usr/bin/env python3
"""离线回测：策略可插拔，撮合与统计只写一次（引擎在 tradeloupe/engine.py）。

数据来源二选一：
  --data-dir  本地 Binance 月度 K 线 zip（默认仓库内 data/klines，不进 git）
  --db        live runner 写的 SQLite（data/tradeloupe.db）

用法：
  python3 scripts/backtest.py --list
  python3 scripts/backtest.py --strategy donchian_atr
  python3 scripts/backtest.py --strategy donchian_atr --db data/tradeloupe.db
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import os
import sys
import zipfile
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from tradeloupe import costs, engine, strategies, store  # noqa: E402

DEFAULT_DATA_DIR = os.path.join(ROOT, "data", "klines")
DEFAULT_DB = os.path.join(ROOT, "data", "tradeloupe.db")


def _to_ms(ts: int) -> int:
    if ts > 10**15:
        return ts // 1000
    if ts > 10**12:
        return ts
    return ts * 1000


def load_zip_bars(data_dir, symbol):
    bars = []
    folder = os.path.join(data_dir, symbol)
    if not os.path.isdir(folder):
        raise SystemExit(
            f"缺少数据目录：{folder}\n"
            f"两种办法：\n"
            f"  1) 先跑 python3 run.py 让它自动下载，再用 --db data/tradeloupe.db 回测\n"
            f"  2) 自己把 Binance 月度 4h zip 放进 {folder}/"
        )
    for name in sorted(os.listdir(folder)):
        if not name.endswith(".zip"):
            continue
        with zipfile.ZipFile(os.path.join(folder, name)) as zf:
            for inner in zf.namelist():
                if not inner.endswith(".csv"):
                    continue
                with zf.open(inner) as fh:
                    for row in csv.reader(io.TextIOWrapper(fh, encoding="utf-8")):
                        if not row or not row[0].strip().lstrip("-").isdigit():
                            continue
                        bars.append({
                            "ts": _to_ms(int(row[0])),
                            "open": float(row[1]), "high": float(row[2]),
                            "low": float(row[3]), "close": float(row[4]),
                        })
    bars.sort(key=lambda b: b["ts"])
    out = []
    for b in bars:
        if out and out[-1]["ts"] == b["ts"]:
            continue
        out.append(b)
    return out


def load_bars(data_dir, symbol, db_path=None):
    if db_path:
        conn = store.connect(db_path)
        try:
            return store.bars(conn, symbol)
        finally:
            conn.close()
    return load_zip_bars(data_dir, symbol)


def fmt_pct(x):
    return f"{x * 100:+.2f}%"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", default=DEFAULT_DATA_DIR,
                    help="月度 K 线 zip 目录（默认仓库内 data/klines，不进 git）")
    ap.add_argument("--db", default=None, help=f"改成从 SQLite 读（例如 {DEFAULT_DB}）")
    ap.add_argument("--symbols", nargs="+", default=["BTCUSDT", "ETHUSDT"])
    ap.add_argument("--strategy", default="donchian_atr")
    ap.add_argument("--initial", type=float, default=10_000.0)
    ap.add_argument("--json")
    ap.add_argument("--list", action="store_true")
    args = ap.parse_args()

    if args.list:
        for s in strategies.describe_all():
            print(f"{s['name']:<16}{s['label']:<28}{s['rules']}")
        return

    strat = strategies.load(args.strategy)
    print(f"策略：{strat.label}（{strat.name}）")
    print(f"规则：{strat.rules}")
    print(f"参数：{strat.p}")
    print(f"成本：手续费 {costs.FEE_RATE*100:.2f}%/边，滑点 {costs.SLIPPAGE_RATE*10000:.0f}bp/边")
    print(f"数据：{args.db if args.db else args.data_dir}\n")

    header = (f"{'标的':<10}{'区间':<26}{'策略收益':>10}{'买入持有':>10}{'超额':>9}"
              f"{'最大回撤':>10}{'交易':>5}{'胜率':>7}{'盈亏比':>7}{'费用':>10}")
    print(header)

    summary = {}
    for sym in args.symbols:
        bars = load_bars(args.data_dir, sym, args.db)
        if not bars:
            print(f"{sym:<10}（没有数据，跳过）")
            continue
        res = engine.run(bars, strategies.load(args.strategy), args.initial)
        m = engine.metrics(res, bars)
        span = (f"{datetime.fromtimestamp(bars[0]['ts']/1000, timezone.utc):%Y-%m-%d}"
                f"→{datetime.fromtimestamp(bars[-1]['ts']/1000, timezone.utc):%Y-%m-%d}")
        pf = m["profit_factor"] if m["profit_factor"] != float("inf") else 99
        print(f"{sym:<10}{span:<26}{fmt_pct(m['total_return']):>10}{fmt_pct(m['buy_hold']):>10}"
              f"{fmt_pct(m['alpha']):>9}{fmt_pct(m['max_dd']):>10}{m['trades']:>5}"
              f"{m['win_rate']*100:>6.1f}%{pf:>7.2f}{m['fees_total']:>10.0f}")
        summary[sym] = {"metrics": m, "yearly": engine.yearly(res, bars), "bars": len(bars),
                        "span": span, "trades": res["trades"]}

    print("\n分年度（策略 / 买入持有）：")
    for sym, s in summary.items():
        print(f"  {sym}: " + " | ".join(f"{y}: {fmt_pct(v['strategy'])} / {fmt_pct(v['buy_hold'])}"
                                       for y, v in s["yearly"].items()))

    if args.json:
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump(summary, fh, ensure_ascii=False, indent=1)
        print(f"\n已写入 {args.json}")


if __name__ == "__main__":
    main()
