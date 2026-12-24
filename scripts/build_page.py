#!/usr/bin/env python3
"""生成 P0 静态页：跑回测 → data/demo.json → 注入 web/template.html → web/index.html。

换策略只改 --strategy，页面与撮合代码都不动。
"""

import argparse
import json
import os
import sys
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import backtest as bt  # noqa: E402
from tradeloupe import strategies  # noqa: E402

SYMBOLS = ["BTCUSDT", "ETHUSDT"]
OUT_JSON = os.path.join(ROOT, "data", "demo.json")
TEMPLATE = os.path.join(ROOT, "web", "template.html")
OUT_HTML = os.path.join(ROOT, "web", "index.html")


def gap_free(bars, step_ms=4 * 3600 * 1000):
    return all(bars[i]["ts"] - bars[i - 1]["ts"] == step_ms for i in range(1, len(bars)))


def build_symbol(sym, data_dir, strategy_name):
    bars = bt.load_bars(data_dir, sym)
    strat = strategies.load(strategy_name)
    res = bt.run(bars, strat, 10_000.0)
    cache = strat.prepare(bars)

    first_close = bars[0]["close"]
    bench = [[p["ts"], 10_000.0 * bars[i]["close"] / first_close] for i, p in enumerate(res["equity"])]
    equity = [[p["ts"], p["equity"]] for p in res["equity"]]

    peak, dd = 0.0, []
    for ts, v in equity:
        peak = max(peak, v)
        dd.append([ts, v / peak - 1 if peak else 0.0])

    last_i = len(bars) - 1
    last = bars[last_i]
    has_pos = bool(res["open_at_end"])
    decision = strat.on_bar(bars, last_i, has_pos, cache)
    open_trade = next((t for t in reversed(res["trades"]) if t["reason"] == "open_at_end"), None)

    if has_pos and open_trade:
        action = "继续持有，不动"
        unreal = last["close"] / open_trade["entry_px"] - 1
        entry_px = open_trade["entry_px"]
    else:
        unreal, entry_px = 0.0, 0.0
        action = "下一根开盘买入" if decision.enter else "不动手"

    flat_idx = None
    for i in range(len(bars) - 1, -1, -1):
        if not res["equity"][i]["in_pos"]:
            flat_idx = i
            break
    if flat_idx is not None:
        fd = strat.on_bar(bars, flat_idx, False, cache)
        empty_day = (f"{datetime.fromtimestamp(bars[flat_idx]['ts']/1000, timezone.utc):%Y-%m-%d} "
                     f"收盘 {bars[flat_idx]['close']:,.2f}：{fd.reason}"
                     f"<br><span class='note'>策略在空仓时也要说清为什么不动 —— 不猜方向，只等条件成立。</span>")
    else:
        empty_day = "样本期内几乎一直持仓，没有典型空仓日。"

    m = bt.metrics(res, bars)
    trades = [{
        "entry_ts": t["entry_ts"], "entry_px": t["entry_px"],
        "exit_ts": t["exit_ts"], "exit_px": t["exit_px"], "bars": t["bars"],
        "gross": t["gross"], "fees": t["fees"], "net": t["net"],
        "reason": t["reason"], "reason_text": t.get("reason_text", ""),
        "upper": t.get("upper"), "atr": t.get("atr"),
    } for t in res["trades"]]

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
            "bar_ts": last["ts"], "close": last["close"],
            "upper": decision.diag.get("upper"), "atr": decision.diag.get("atr"),
            "gap_pct": decision.diag.get("gap_pct"), "signal": decision.enter,
            "reason": decision.reason,
            "data_ok": gap_free(bars), "risk_pass": True, "risk_note": "",
            "has_position": has_pos, "entry_px": entry_px, "unrealized_pct": unreal,
            "action": action,
        },
        "empty_day": empty_day,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--strategy", default="donchian_atr")
    ap.add_argument("--data-dir", default=bt.DEFAULT_DATA_DIR)
    args = ap.parse_args()

    strat = strategies.load(args.strategy)
    symbols = {sym: build_symbol(sym, args.data_dir, args.strategy) for sym in SYMBOLS}

    payload = {
        "meta": {
            "strategy": strat.label, "slug": strat.name, "rules": strat.rules,
            "params": strat.p, "timeframe": "4h",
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
        html = fh.read().replace("__DATA_JSON__", blob)
    with open(OUT_HTML, "w", encoding="utf-8") as fh:
        fh.write(html)

    print(f"策略 {strat.name}｜demo.json {os.path.getsize(OUT_JSON)/1024:.0f} KB"
          f"｜index.html {os.path.getsize(OUT_HTML)/1024:.0f} KB")
    for sym, s in symbols.items():
        m = s["metrics"]
        print(f"  {sym}: 收益 {m['total_return']*100:+.2f}% 交易 {m['trades']}")


if __name__ == "__main__":
    main()
