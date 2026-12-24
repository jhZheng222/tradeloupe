#!/usr/bin/env python3
"""离线回测：Donchian 20 + ATR(14)x2，只做多现货 1x，扣手续费与滑点。

只依赖标准库，读本地 Binance 月度 K 线 zip（data.binance.vision 格式）。

用法：
  python3 scripts/backtest.py
  python3 scripts/backtest.py --symbols BTCUSDT ETHUSDT --json out.json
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

from tradeloupe import costs, strategy  # noqa: E402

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
                            "open": float(row[1]),
                            "high": float(row[2]),
                            "low": float(row[3]),
                            "close": float(row[4]),
                        })
    bars.sort(key=lambda b: b["ts"])
    dedup = []
    for b in bars:
        if dedup and dedup[-1]["ts"] == b["ts"]:
            continue
        dedup.append(b)
    return dedup


def run(bars, initial=10_000.0):
    atrs = strategy.atr(bars)
    cash = initial
    pos = None
    pending_buy = False
    pending_sell_reason = None
    trades = []
    equity_curve = []
    max_equity = initial

    for i, b in enumerate(bars):
        # 1) 先处理挂单（上一根收盘决定的动作，在本根开盘执行）
        if pending_sell_reason and pos:
            px = costs.sell_fill(b["open"])
            proceeds = pos["qty"] * px
            fee = costs.fee(proceeds)
            cash = proceeds - fee
            gross = pos["qty"] * (b["open"] - pos["entry_raw"])
            trades.append({
                "entry_ts": pos["entry_ts"], "entry_px": pos["entry_px"],
                "exit_ts": b["ts"], "exit_px": b["open"],
                "bars": i - pos["entry_i"], "gross": gross,
                "fees": pos["entry_fee"] + fee,
                "net": cash - pos["cash_before"],
                "reason": pending_sell_reason,
            })
            pos = None
            pending_sell_reason = None

        if pending_buy and pos is None:
            px = costs.buy_fill(b["open"])
            qty = cash / (px * (1 + costs.FEE_RATE))
            notional = qty * px
            fee = costs.fee(notional)
            stop = px - strategy.ATR_MULT * (atrs[i - 1] or atrs[max(0, i - 1)] or 0)
            pos = {
                "qty": qty, "entry_px": px, "entry_raw": b["open"],
                "entry_ts": b["ts"], "entry_i": i, "stop": stop,
                "entry_fee": fee, "cash_before": cash,
                "upper": strategy.donchian_high(bars, i - 1), "atr": atrs[i - 1],
            }
            cash = 0.0
            pending_buy = False

        # 2) 盘中止损
        if pos:
            if b["low"] <= pos["stop"]:
                px = costs.sell_fill(pos["stop"])
                proceeds = pos["qty"] * px
                fee = costs.fee(proceeds)
                cash = proceeds - fee
                gross = pos["qty"] * (pos["stop"] - pos["entry_raw"])
                trades.append({
                    "entry_ts": pos["entry_ts"], "entry_px": pos["entry_px"],
                    "exit_ts": b["ts"], "exit_px": pos["stop"],
                    "bars": i - pos["entry_i"], "gross": gross,
                    "fees": pos["entry_fee"] + fee,
                    "net": cash - pos["cash_before"],
                    "reason": "atr_stop",
                    "entry_i": pos["entry_i"],
                    "upper": pos.get("upper"), "atr": pos.get("atr"),
                })
                pos = None
            else:
                a = atrs[i]
                if a:
                    pos["stop"] = max(pos["stop"], b["close"] - strategy.ATR_MULT * a)

        # 3) 收盘后决策
        equity = cash + (pos["qty"] * b["close"] if pos else 0.0)
        equity_curve.append({"ts": b["ts"], "equity": equity, "in_pos": pos is not None})
        max_equity = max(max_equity, equity)

        if pos:
            low = strategy.donchian_low(bars, i)
            if low is not None and b["close"] < low:
                pending_sell_reason = "donchian_exit"
        elif atrs[i]:
            hit, _ = strategy.entry_signal(bars, i, atrs)
            if hit:
                pending_buy = True

    # 收尾：仍持仓按最后收盘估值
    open_pos = None
    if pos:
        last = bars[-1]
        px = costs.sell_fill(last["close"])
        proceeds = pos["qty"] * px
        fee = costs.fee(proceeds)
        cash = proceeds - fee
        gross = pos["qty"] * (last["close"] - pos["entry_raw"])
        trades.append({
            "entry_ts": pos["entry_ts"], "entry_px": pos["entry_px"],
            "exit_ts": last["ts"], "exit_px": last["close"],
            "bars": len(bars) - 1 - pos["entry_i"], "gross": gross,
            "fees": pos["entry_fee"] + fee,
            "net": cash - pos["cash_before"],
            "reason": "open_at_end",
            "entry_i": pos["entry_i"],
            "upper": pos.get("upper"), "atr": pos.get("atr"),
        })
        open_pos = True
        equity_curve[-1]["equity"] = cash

    return {"trades": trades, "equity": equity_curve, "final": cash, "initial": initial,
            "open_at_end": bool(open_pos)}


def metrics(res, bars):
    eq = [p["equity"] for p in res["equity"]]
    final = res["final"]
    initial = res["initial"]
    total_ret = final / initial - 1

    peak = initial
    max_dd = 0.0
    for v in eq:
        peak = max(peak, v)
        max_dd = min(max_dd, v / peak - 1)

    trades = [t for t in res["trades"] if t["reason"] != "open_at_end" or True]
    wins = [t for t in trades if t["net"] > 0]
    losses = [t for t in trades if t["net"] <= 0]
    gp = sum(t["net"] for t in wins)
    gl = -sum(t["net"] for t in losses)

    days = (bars[-1]["ts"] - bars[0]["ts"]) / 86400000
    years = days / 365.25
    cagr = (final / initial) ** (1 / years) - 1 if years > 0 else 0.0

    in_pos = sum(t["bars"] for t in trades)
    exposure = in_pos / len(bars) if bars else 0.0
    bh = bars[-1]["close"] / bars[0]["close"] - 1

    fees_total = sum(t["fees"] for t in trades)
    return {
        "initial": initial, "final": final, "total_return": total_ret, "cagr": cagr,
        "max_dd": max_dd, "trades": len(trades), "win_rate": len(wins) / len(trades) if trades else 0,
        "profit_factor": (gp / gl) if gl else float("inf"),
        "avg_hold_bars": (in_pos / len(trades)) if trades else 0,
        "exposure": exposure, "buy_hold": bh, "alpha": total_ret - bh,
        "fees_total": fees_total, "days": days,
    }


def yearly(res, bars):
    by_year = {}
    eq = {p["ts"]: p["equity"] for p in res["equity"]}
    years = sorted({datetime.fromtimestamp(b["ts"] / 1000, timezone.utc).year for b in bars})
    for y in years:
        pts = [b for b in bars if datetime.fromtimestamp(b["ts"] / 1000, timezone.utc).year == y]
        if len(pts) < 2:
            continue
        start_eq = eq[pts[0]["ts"]]
        end_eq = eq[pts[-1]["ts"]]
        by_year[y] = {
            "strategy": end_eq / start_eq - 1,
            "buy_hold": pts[-1]["close"] / pts[0]["close"] - 1,
        }
    return by_year


def fmt_pct(x):
    return f"{x * 100:+.2f}%"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", default=DEFAULT_DATA_DIR)
    ap.add_argument("--symbols", nargs="+", default=["BTCUSDT", "ETHUSDT"])
    ap.add_argument("--initial", type=float, default=10_000.0)
    ap.add_argument("--json")
    args = ap.parse_args()

    summary = {}
    print(f"策略：Donchian {strategy.DONCHIAN_ENTRY} 突破 + ATR({strategy.ATR_PERIOD})x{strategy.ATR_MULT} 止损"
          f" / 跌破 {strategy.DONCHIAN_EXIT} 根低点离场｜只做多、现货 1x、全仓")
    print(f"成本：手续费 {costs.FEE_RATE*100:.2f}%/边，滑点 {costs.SLIPPAGE_RATE*10000:.0f}bp/边\n")

    header = f"{'标的':<10}{'区间':<26}{'策略收益':>10}{'买入持有':>10}{'超额':>9}{'最大回撤':>10}{'交易':>5}{'胜率':>7}{'盈亏比':>7}{'费用':>10}"
    print(header)
    print("-" * len(header.encode("gbk", errors="ignore")))

    for sym in args.symbols:
        bars = load_bars(args.data_dir, sym)
        res = run(bars, args.initial)
        m = metrics(res, bars)
        span = (f"{datetime.fromtimestamp(bars[0]['ts']/1000, timezone.utc):%Y-%m-%d}"
                f"→{datetime.fromtimestamp(bars[-1]['ts']/1000, timezone.utc):%Y-%m-%d}")
        print(f"{sym:<10}{span:<26}{fmt_pct(m['total_return']):>10}{fmt_pct(m['buy_hold']):>10}"
              f"{fmt_pct(m['alpha']):>9}{fmt_pct(m['max_dd']):>10}{m['trades']:>5}"
              f"{m['win_rate']*100:>6.1f}%{(m['profit_factor'] if m['profit_factor']!=float('inf') else 99):>7.2f}"
              f"{m['fees_total']:>10.0f}")
        summary[sym] = {"metrics": m, "yearly": yearly(res, bars), "bars": len(bars),
                        "span": span, "trades": res["trades"]}

    print("\n分年度（策略 / 买入持有）：")
    for sym, s in summary.items():
        parts = [f"{y}: {fmt_pct(v['strategy'])} / {fmt_pct(v['buy_hold'])}" for y, v in s["yearly"].items()]
        print(f"  {sym}: " + " | ".join(parts))

    if args.json:
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump(summary, fh, ensure_ascii=False, indent=1)
        print(f"\n已写入 {args.json}")


if __name__ == "__main__":
    main()
