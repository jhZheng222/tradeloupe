#!/usr/bin/env python3
"""一个长驻大脑（推送式）：不停去问 TradeLoupe「这一拍要我想什么」，想好了交回去。

和 brain_echo.py 的区别：
  brain_echo 是「系统调我」—— 每根 K 线起一个进程，读 stdin 写 stdout，用完就死；
  本文件是「我去问系统」—— 长驻着，适合放你的 LLM / agent（有状态、启动慢、要联网）。

    # 1) 先起系统，开推送式
    python3 run.py --brain-push
    # 2) 再起大脑
    python3 examples/brain_agent.py

它只出判断，不碰钱：说不进就真的不进，说进也要过系统的风控和仓位。
"""
import json
import sys
import time
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8080"


def get(path):
    with urllib.request.urlopen(BASE + path, timeout=5) as r:
        return json.loads(r.read().decode("utf-8"))


def post(path, body):
    req = urllib.request.Request(
        BASE + path, data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:      # 409/400 要能看到原因，别静默失败
        return exc.code, json.loads(exc.read().decode("utf-8") or "{}")


def think(ctx):
    """← 这里换成你的模型。下面是"20 根均线之上就进、跌破就出"。"""
    out = []
    for sym, s in ctx["symbols"].items():
        closes = [b["close"] for b in s["recent_bars"]]
        if len(closes) < 20:
            out.append({"symbol": sym, "reason": "K 线不够 20 根"})
            continue
        ma20 = sum(closes[-20:]) / 20
        atr = s["atr14"] or s["close"] * 0.01
        if s["has_position"]:
            out.append({"symbol": sym, "exit": s["close"] < ma20,
                        "reason": "现价 %.4f / 均线 %.4f" % (s["close"], ma20)})
        else:
            out.append({"symbol": sym, "enter": s["close"] > ma20,
                        "stop_distance": round(atr * 2, 6),
                        "reason": "现价 %.4f 在均线 %.4f 上方" % (s["close"], ma20)})
    return out


print("大脑上线，盯着 %s（Ctrl+C 停）" % BASE)
while True:
    try:
        r = get("/api/brain/context")
    except Exception as exc:
        print("取不到请求（系统没开？）：%s" % exc)
        time.sleep(5)
        continue
    if not r.get("pending"):
        time.sleep(3)                          # 没有新 K 线就歇着，别空转
        continue
    ctx = r["context"]
    decisions = think(ctx)
    code, body = post("/api/brain/decision",
                      {"request_id": ctx["request_id"], "decisions": decisions})
    # 200 ok / 200 duplicate / 200 partial / 200 invalid / 409 / 410 / 404 都会打出来，
    # 不静默失败：交晚了、交重了、交错了，都要看得见。
    print("[%s] %s 条 → %s %s %s" % (
        time.strftime("%H:%M:%S"), len(decisions), code,
        body.get("status") or "",
        body.get("error") or body.get("why") or
        ("被拒 %d 条" % body.get("rejects_n", 0) if body.get("rejects_n") else "")))
