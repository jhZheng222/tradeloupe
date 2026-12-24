#!/usr/bin/env python3
"""离线回测：策略可插拔，撮合与统计只写一次。

用法：
  python3 scripts/backtest.py --strategy donchian_atr
  python3 scripts/backtest.py --strategy always_flat
  python3 scripts/backtest.py --list
"""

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

from tradeloupe import costs, strategies  # noqa: E402

DEFAULT_DATA_DIR = "/Users/Shared/projects/搞钱搞钱/交易看板-mvp/data/klines"


def _to_ms(ts: int) -> int:
    if ts > 10**15:
        return ts // 1000
    if ts > 10**12:
        return ts
    return ts * 1000


def load_bars(data_dir: str, symbol: str):
    bars = []
    folder = os.path.join(data_dir, symbol)
    if not os.path.isdir(folder):
        raise SystemExit(f"缺少数据目录：{folder}")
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


def run(bars, strat, initial=10_000.0):
    """撮合引擎：与策略无关。策略只回答 enter / exit / 止损，其余都在这里。"""
    cache = strat.prepare(bars)
    cash, pos = initial, None
    pending_buy, pending_sell = None, None
    trades, equity_curve = [], []

    for i, b in enumerate(bars):
        # 1) 执行上一根收盘决定的动作（本根开盘成交）
        if pending_sell and pos:
            px = costs.sell_fill(b["open"])
            proceeds = pos["qty"] * px
            cash = proceeds - costs.fee(proceeds)
            trades.append({
                "entry_ts": pos["entry_ts"], "entry_px": pos["entry_px"],
                "exit_ts": b["ts"], "exit_px": b["open"], "bars": i - pos["entry_i"],
                "gross": pos["qty"] * (b["open"] - pos["entry_raw"]),
                "fees": pos["entry_fee"] + costs.fee(proceeds),
                "net": cash - pos["cash_before"], "reason": pending_sell["code"],
                "reason_text": pending_sell["text"],
                "upper": pos.get("upper"), "atr": pos.get("atr"),
            })
            pos, pending_sell = None, None

        if pending_buy and pos is None:
            px = costs.buy_fill(b["open"])
            qty = cash / (px * (1 + costs.FEE_RATE))
            stop = px - pending_buy["stop_distance"]
            pos = {
                "qty": qty, "entry_px": px, "entry_raw": b["open"], "entry_ts": b["ts"],
                "entry_i": i, "stop": stop, "entry_fee": costs.fee(qty * px),
                "cash_before": cash, "upper": pending_buy["diag"].get("upper"),
                "atr": pending_buy["diag"].get("atr"),
            }
            cash, pending_buy = 0.0, None

        # 2) 盘中止损（按止损价成交是乐观假设，真实市场会滑）
        if pos and b["low"] <= pos["stop"]:
            px = costs.sell_fill(pos["stop"])
            proceeds = pos["qty"] * px
            cash = proceeds - costs.fee(proceeds)
            trades.append({
                "entry_ts": pos["entry_ts"], "entry_px": pos["entry_px"],
                "exit_ts": b["ts"], "exit_px": pos["stop"], "bars": i - pos["entry_i"],
                "gross": pos["qty"] * (pos["stop"] - pos["entry_raw"]),
                "fees": pos["entry_fee"] + costs.fee(proceeds),
                "net": cash - pos["cash_before"], "reason": "atr_stop",
                "reason_text": "触发止损", "upper": pos.get("upper"), "atr": pos.get("atr"),
            })
            pos = None

        # 3) 收盘后问策略
        d = strat.on_bar(bars, i, pos is not None, cache)
        if pos is not None and d.trailing_stop is not None:
            pos["stop"] = max(pos["stop"], d.trailing_stop)
        if pos is not None and d.exit:
            pending_sell = {"code": "strategy_exit", "text": d.reason}
        if pos is None and d.enter and d.stop_distance:
            pending_buy = {"stop_distance": d.stop_distance, "diag": d.diag}

        equity_curve.append({"ts": b["ts"],
                             "equity": cash + (pos["qty"] * b["close"] if pos else 0.0),
                             "in_pos": pos is not None})

    open_at_end = False
    if pos:
        last = bars[-1]
        px = costs.sell_fill(last["close"])
        proceeds = pos["qty"] * px
        cash = proceeds - costs.fee(proceeds)
        trades.append({
            "entry_ts": pos["entry_ts"], "entry_px": pos["entry_px"],
            "exit_ts": last["ts"], "exit_px": last["close"],
            "bars": len(bars) - 1 - pos["entry_i"],
            "gross": pos["qty"] * (last["close"] - pos["entry_raw"]),
            "fees": pos["entry_fee"] + costs.fee(proceeds),
            "net": cash - pos["cash_before"], "reason": "open_at_end",
            "reason_text": "样本结束时仍持仓，按收盘价估值",
            "upper": pos.get("upper"), "atr": pos.get("atr"),
        })
        open_at_end = True
        equity_curve[-1]["equity"] = cash

    return {"trades": trades, "equity": equity_curve, "final": cash,
            "initial": initial, "open_at_end": open_at_end}


def metrics(res, bars):
    eq = [p["equity"] for p in res["equity"]]
    initial, final = res["initial"], res["final"]
    total_ret = final / initial - 1
    peak, max_dd = initial, 0.0
    for v in eq:
        peak = max(peak, v)
        max_dd = min(max_dd, v / peak - 1)

    trades = res["trades"]
    wins = [t for t in trades if t["net"] > 0]
    losses = [t for t in trades if t["net"] <= 0]
    gp = sum(t["net"] for t in wins)
    gl = -sum(t["net"] for t in losses)
    days = (bars[-1]["ts"] - bars[0]["ts"]) / 86400000
    years = days / 365.25
    cagr = (final / initial) ** (1 / years) - 1 if years > 0 else 0.0
    in_pos = sum(t["bars"] for t in trades)
    bh = bars[-1]["close"] / bars[0]["close"] - 1
    return {
        "initial": initial, "final": final, "total_return": total_ret, "cagr": cagr,
        "max_dd": max_dd, "trades": len(trades),
        "win_rate": len(wins) / len(trades) if trades else 0,
        "profit_factor": (gp / gl) if gl else float("inf"),
        "avg_hold_bars": (in_pos / len(trades)) if trades else 0,
        "exposure": in_pos / len(bars) if bars else 0,
        "buy_hold": bh, "alpha": total_ret - bh,
        "fees_total": sum(t["fees"] for t in trades), "days": days,
    }


def yearly(res, bars):
    by_year = {}
    eq = {p["ts"]: p["equity"] for p in res["equity"]}
    years = sorted({datetime.fromtimestamp(b["ts"] / 1000, timezone.utc).year for b in bars})
    for y in years:
        pts = [b for b in bars if datetime.fromtimestamp(b["ts"] / 1000, timezone.utc).year == y]
        if len(pts) < 2:
            continue
        by_year[y] = {"strategy": eq[pts[-1]["ts"]] / eq[pts[0]["ts"]] - 1,
                      "buy_hold": pts[-1]["close"] / pts[0]["close"] - 1}
    return by_year


def fmt_pct(x):
    return f"{x * 100:+.2f}%"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", default=DEFAULT_DATA_DIR)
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
    print(f"成本：手续费 {costs.FEE_RATE*100:.2f}%/边，滑点 {costs.SLIPPAGE_RATE*10000:.0f}bp/边\n")

    header = (f"{'标的':<10}{'区间':<26}{'策略收益':>10}{'买入持有':>10}{'超额':>9}"
              f"{'最大回撤':>10}{'交易':>5}{'胜率':>7}{'盈亏比':>7}{'费用':>10}")
    print(header)

    summary = {}
    for sym in args.symbols:
        bars = load_bars(args.data_dir, sym)
        res = run(bars, strategies.load(args.strategy), args.initial)
        m = metrics(res, bars)
        span = (f"{datetime.fromtimestamp(bars[0]['ts']/1000, timezone.utc):%Y-%m-%d}"
                f"→{datetime.fromtimestamp(bars[-1]['ts']/1000, timezone.utc):%Y-%m-%d}")
        pf = m["profit_factor"] if m["profit_factor"] != float("inf") else 99
        print(f"{sym:<10}{span:<26}{fmt_pct(m['total_return']):>10}{fmt_pct(m['buy_hold']):>10}"
              f"{fmt_pct(m['alpha']):>9}{fmt_pct(m['max_dd']):>10}{m['trades']:>5}"
              f"{m['win_rate']*100:>6.1f}%{pf:>7.2f}{m['fees_total']:>10.0f}")
        summary[sym] = {"metrics": m, "yearly": yearly(res, bars), "bars": len(bars),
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
