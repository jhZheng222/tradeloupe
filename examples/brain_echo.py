#!/usr/bin/env python3
"""一个 25 行的示例大脑：收盘价高于 20 根均线就进，跌破就出。

它演示的是"接进来"这件事 —— 真正的 brain 可以是你的 LLM、你的 agent、
或者任何能读 stdin 写 stdout 的东西。

    python3 run.py --brain-cmd 'python3 examples/brain_echo.py'
"""
import json
import sys

ctx = json.load(sys.stdin)                 # 这一拍的全景（见 docs/大脑接入.md）
out = []
for sym, s in ctx["symbols"].items():
    closes = [b["close"] for b in s["recent_bars"]]
    if len(closes) < 20:
        out.append({"symbol": sym, "reason": "K 线还不够 20 根，再等等"})
        continue
    ma20 = sum(closes[-20:]) / 20
    close = s["close"]
    atr = s["atr14"] or (close * 0.01)
    if s["has_position"]:
        out.append({"symbol": sym, "exit": close < ma20,
                    "reason": "现价 %.4f，20 根均线 %.4f" % (close, ma20)})
    else:
        out.append({"symbol": sym, "enter": close > ma20,
                    "stop_distance": round(atr * 2, 6),
                    "reason": "现价 %.4f 在 20 根均线 %.4f 上方" % (close, ma20),
                    "diag": {"ma20": round(ma20, 6), "atr": atr}})
json.dump({"request_id": ctx["request_id"], "decisions": out}, sys.stdout,
          ensure_ascii=False)
