#!/usr/bin/env python3
"""生成离线演示页：跑回测 → data/demo.json → 注入 web/template.html → web/index.html。

换策略只改 --strategy，页面与撮合代码都不动。
快照结构由 tradeloupe/snapshot.py 统一定义，live runner 的 /api/state 用的是同一个函数。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import backtest as bt  # noqa: E402
from tradeloupe import policy as policy_mod  # noqa: E402
from tradeloupe import snapshot  # noqa: E402

SYMBOLS = ["BTCUSDT", "ETHUSDT"]
OUT_JSON = os.path.join(ROOT, "data", "demo.json")
TEMPLATE = os.path.join(ROOT, "web", "template.html")
OUT_HTML = os.path.join(ROOT, "web", "index.html")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--strategy", default="regime_portfolio")
    ap.add_argument("--data-dir", default=bt.DEFAULT_DATA_DIR)
    ap.add_argument("--db", default=None, help="改用 SQLite 里的 K 线（live runner 写的那个）")
    ap.add_argument("--symbols", nargs="+", default=SYMBOLS)
    args = ap.parse_args()

    bars_by_symbol = {}
    for sym in args.symbols:
        bars = bt.load_bars(args.data_dir, sym, args.db)
        if bars:
            bars_by_symbol[sym] = bars

    payload = snapshot.build_payload(bars_by_symbol, args.strategy,
                                     generated_at=int(datetime.now(timezone.utc).timestamp() * 1000),
                                     books=["regime_portfolio", "donchian_atr"],
                                     # 离线页和实时页同一个口径：买多少也按风险表算
                                     policy=policy_mod.load(
                                         os.path.join(ROOT, policy_mod.CONFIG_PATH)))

    os.makedirs(os.path.dirname(OUT_JSON), exist_ok=True)
    with open(OUT_JSON, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False)
    blob = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))

    with open(TEMPLATE, encoding="utf-8") as fh:
        html = fh.read().replace("__DATA_JSON__", blob)
    with open(OUT_HTML, "w", encoding="utf-8") as fh:
        fh.write(html)

    print(f"策略 {payload['meta']['slug']}｜demo.json {os.path.getsize(OUT_JSON)/1024:.0f} KB"
          f"｜index.html {os.path.getsize(OUT_HTML)/1024:.0f} KB")
    for sym, s in payload["symbols"].items():
        m = s["metrics"]
        print(f"  {sym}: 收益 {m['total_return']*100:+.2f}% 交易 {m['trades']}")


if __name__ == "__main__":
    main()
