#!/usr/bin/env python3
"""从 data/run.log 里读心跳，算"连续跑了多久、中间断过没有"。

7 天无人值守不能靠嘴说，只能靠日志。这个脚本只读日志，不改任何东西：

    python3 scripts/uptime_report.py            # 默认读 data/run.log
    python3 scripts/uptime_report.py --log /path/to/run.log --interval 60
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_LOG = os.path.join(ROOT, "data", "run.log")
LINE = re.compile(r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\] 第 (\d+) 次心跳")


def parse(log_path):
    beats = []
    with open(log_path, encoding="utf-8", errors="replace") as fh:
        for raw in fh:
            m = LINE.match(raw.strip())
            if m:
                beats.append(datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S"))
    return beats


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--log", default=DEFAULT_LOG)
    ap.add_argument("--interval", type=int, default=60, help="心跳间隔秒数（run.py --poll）")
    ap.add_argument("--require-days", type=float, default=7.0)
    args = ap.parse_args()

    if not os.path.exists(args.log):
        print(f"没有日志：{args.log}\n先在项目目录运行 python3 run.py（建议 nohup 放后台）")
        return 1

    beats = parse(args.log)
    if not beats:
        print(f"{args.log} 里还没有心跳记录。")
        return 1

    first, last = beats[0], beats[-1]
    span_h = (last - first).total_seconds() / 3600
    tolerance = args.interval * 3          # 允许漏 2 拍（休眠、短暂卡顿）
    gaps = [(a, b) for a, b in zip(beats, beats[1:])
            if (b - a).total_seconds() > tolerance]

    print(f"日志：{args.log}")
    print(f"心跳数：{len(beats)}")
    print(f"首拍：{first:%Y-%m-%d %H:%M:%S}")
    print(f"末拍：{last:%Y-%m-%d %H:%M:%S}")
    print(f"时间跨度：{span_h:.1f} 小时（{span_h/24:.2f} 天），要求 ≥{args.require_days:g} 天")
    print(f"断档（间隔 > {tolerance} 秒）：{len(gaps)} 处")
    for a, b in gaps[:10]:
        print(f"  - {a:%Y-%m-%d %H:%M:%S} → {b:%Y-%m-%d %H:%M:%S}"
              f"（{(b - a).total_seconds()/3600:.1f} 小时）")

    ok = span_h >= args.require_days * 24 and not gaps
    print()
    print("结论：" + ("达标（跨度够、无断档）" if ok else "未达标 —— 按规矩记为「未验证」，不提前声称通过"))
    return 0 if ok else 2


if __name__ == "__main__":
    sys.exit(main())
