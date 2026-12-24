#!/usr/bin/env python3
"""生成 P0 静态页：跑回测 → 导出 data/demo.json → 注入 web/template.html → web/index.html。"""

import json
import os
import sys
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import backtest as bt  # noqa: E402
from tradeloupe import strategy  # noqa: E402

SYMBOLS = ["BTCUSDT", "ETHUSDT"]
OUT_JSON = os.path.join(ROOT, "data", "demo.json")
TEMPLATE = os.path.join(ROOT, "web", "template.html")
OUT_HTML = os.path.join(ROOT, "web", "index.html")


def gap_free(bars, step_ms=4 * 3600 * 1000):
    return all(bars[i]["ts"] - bars[i - 1]["ts"] == step_ms for i in range(1, len(bars)))


def build_symbol(sym, data_dir):
    bars = bt.load_bars(data_dir, sym)
    res = bt.run(bars, 10_000.0)
    atrs = strategy.atr(bars)

    first_close = bars[0]["close"]
    bench = [[p["ts"], 10_000.0 * bars[i]["close"] / first_close] for i, p in enumerate(res["equity"])]
    equity = [[p["ts"], p["equity"]] for p in res["equity"]]

    peak, dd = 0.0, []
    for ts, v in equity:
        peak = max(peak, v)
        dd.append([ts, v / peak - 1 if peak else 0.0])

    last = bars[-1]
    last_i = len(bars) - 1
    upper = strategy.donchian_high(bars, last_i)
    a = atrs[last_i]
    gap_pct = ((upper - last["close"]) / upper * 100) if upper else None
    has_pos = bool(res["open_at_end"])
    open_trade = next((t for t in reversed(res["trades"]) if t["reason"] == "open_at_end"), None)

    if has_pos and open_trade:
        action = "继续持有，不动"
        action_note = f"止损位会随价格上移，当前未触发；成本 {open_trade['entry_px']:.2f}"
        unreal = last["close"] / open_trade["entry_px"] - 1
        entry_px = open_trade["entry_px"]
    else:
        unreal, entry_px = 0.0, 0.0
        if upper and last["close"] > upper:
            action = "下一根开盘买入"
            action_note = "信号已触发，等待下一根 4h K 线开盘成交"
        else:
            action = "不动手"
            action_note = "没有突破通道上沿，保持空仓；空仓也是一种仓位"

    # 最近一个空仓日
    flat_idx = None
    for i in range(len(bars) - 1, -1, -1):
        if not res["equity"][i]["in_pos"]:
            flat_idx = i
            break
    if flat_idx is not None:
        fb = bars[flat_idx]
        fup = strategy.donchian_high(bars, flat_idx)
        if fup:
            fgap = (fup - fb["close"]) / fup * 100
            empty_day = (f"{datetime.fromtimestamp(fb['ts']/1000, timezone.utc):%Y-%m-%d} 收盘 "
                         f"{fb['close']:,.2f}，前 20 根最高 {fup:,.2f}，还差 {fgap:.2f}% 才突破。"
                         f"<br><span class='note'>没突破就不进场 —— 不猜方向，只等条件成立。</span>")
        else:
            empty_day = "样本前 20 根没有足够数据算通道，所以不动。"
    else:
        empty_day = "样本期内几乎一直持仓，没有典型空仓日。"

    m = bt.metrics(res, bars)
    trades = []
    for t in res["trades"]:
        trades.append({
            "entry_ts": t["entry_ts"], "entry_px": t["entry_px"],
            "exit_ts": t["exit_ts"], "exit_px": t["exit_px"],
            "bars": t["bars"], "gross": t["gross"], "fees": t["fees"],
            "net": t["net"], "reason": t["reason"],
            "upper": t.get("upper"), "atr": t.get("atr"),
        })

    return {
        "metrics": {
            "initial": m["initial"], "final": m["final"], "total_return": m["total_return"],
            "max_dd": m["max_dd"], "trades": m["trades"], "win_rate": m["win_rate"],
            "profit_factor": m["profit_factor"] if m["profit_factor"] != float("inf") else 99,
            "buy_hold": m["buy_hold"], "alpha": m["alpha"],
            "fees_total": m["fees_total"], "days": m["days"], "exposure": m["exposure"],
        },
        "equity": equity, "bench": bench, "drawdown": dd, "trades": trades,
        "last_decision": {
            "bar_ts": last["ts"], "close": last["close"], "upper": upper,
            "atr": a, "gap_pct": gap_pct, "signal": bool(upper and last["close"] > upper),
            "data_ok": gap_free(bars), "risk_pass": True, "risk_note": "",
            "has_position": has_pos, "entry_px": entry_px, "unrealized_pct": unreal,
            "action": action, "action_note": action_note,
        },
        "empty_day": empty_day,
    }


def main():
    data_dir = bt.DEFAULT_DATA_DIR
    symbols = {sym: build_symbol(sym, data_dir) for sym in SYMBOLS}
    sample = symbols[SYMBOLS[0]]
    payload = {
        "meta": {
            "strategy": "Donchian 20 突破 + ATR(14)×2 止损",
            "timeframe": "4h",
            "window": "2025-01-01 → 2026-11-30",
            "generated_at": int(datetime.now(timezone.utc).timestamp() * 1000),
            "symbols": SYMBOLS,
        },
        "symbols": symbols,
    }
    os.makedirs(os.path.dirname(OUT_JSON), exist_ok=True)
    with open(OUT_JSON, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False)
    blob = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))

    with open(TEMPLATE, encoding="utf-8") as fh:
        tpl = fh.read()
    html = tpl.replace("__DATA_JSON__", blob)
    with open(OUT_HTML, "w", encoding="utf-8") as fh:
        fh.write(html)

    print(f"demo.json  {os.path.getsize(OUT_JSON)/1024:.0f} KB")
    print(f"index.html {os.path.getsize(OUT_HTML)/1024:.0f} KB")
    for sym, s in symbols.items():
        m = s["metrics"]
        print(f"  {sym}: 收益 {m['total_return']*100:.2f}% | 交易 {m['trades']} | 最后一根 {sample and ''}"
              f"{datetime.fromtimestamp(s['last_decision']['bar_ts']/1000, timezone.utc):%Y-%m-%d}")


if __name__ == "__main__":
    main()
