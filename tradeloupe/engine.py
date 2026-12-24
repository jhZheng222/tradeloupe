"""撮合引擎与统计：与策略无关，被回测脚本和 live runner 共用。

逻辑与 v0.2 完全一致（未改统计口径），只是从 scripts/backtest.py 搬进来，
好让 run.py 能从同一个引擎算快照。
"""
from __future__ import annotations


from datetime import datetime, timezone

from . import costs


def run(bars, strat, initial=10_000.0):
    """撮合引擎：与策略无关。策略只回答 enter / exit / 止损，其余都在这里。

    除了 trades，还会额外收集三份"给人看的过程记录"：signals（策略说可以买的根）、
    blocks（出了信号但没买，及原因）、entries（真正成交的买入）。它们只用于页面的
    信号带，不参与任何撮合或统计，所以加进返回值不会改变回测数字。
    """
    cache = strat.prepare(bars)
    cash, pos = initial, None
    pending_buy, pending_sell = None, None
    trades, equity_curve = [], []
    entries, signals, blocks = [], [], []
    scanned, scanned_ready = 0, 0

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
                "slippage": pos["qty"] * (pos["entry_px"] - pos["entry_raw"])
                            + pos["qty"] * (b["open"] - costs.sell_fill(b["open"])),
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
            entries.append({
                "ts": b["ts"], "px": px, "qty": qty, "notional": qty * px,
                "fee": pos["entry_fee"], "stop": stop,
                "signal_ts": pending_buy.get("signal_ts"),
                "signal_close": pending_buy.get("signal_close"),
                "signal_upper": pending_buy.get("signal_upper"),
            })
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
                "reason_text": "触发止损",
                "slippage": pos["qty"] * (pos["entry_px"] - pos["entry_raw"])
                            + pos["qty"] * (pos["stop"] - costs.sell_fill(pos["stop"])),
                "upper": pos.get("upper"), "atr": pos.get("atr"),
            })
            pos = None

        # 3) 收盘后问策略
        d = strat.on_bar(bars, i, pos is not None, cache)
        scanned += 1            # 每根收盘都问过策略，就算扫了一次（含最前面的预热期）
        if d.diag:
            scanned_ready += 1  # 其中指标已经热起来、真有数字可比的那部分
        if d.enter:
            signals.append({
                "ts": b["ts"], "close": b["close"],
                "upper": d.diag.get("upper"), "atr": d.diag.get("atr"),
                "gap_pct": d.diag.get("gap_pct"), "reason": d.reason,
            })
            if pos is not None:
                blocks.append({"signal_ts": b["ts"], "code": "already_in_position",
                               "text": "账户里已经有这笔仓位，同一时刻不重复买"})
            elif not d.stop_distance:
                blocks.append({"signal_ts": b["ts"], "code": "no_stop_distance",
                               "text": "策略没给出止损距离，不知道最坏亏多少，不开仓"})
        if pos is not None and d.trailing_stop is not None:
            pos["stop"] = max(pos["stop"], d.trailing_stop)
        if pos is not None and d.exit:
            pending_sell = {"code": "strategy_exit", "text": d.reason}
        if pos is None and d.enter and d.stop_distance:
            pending_buy = {"stop_distance": d.stop_distance, "diag": d.diag,
                           "signal_ts": b["ts"], "signal_close": b["close"],
                           "signal_upper": d.diag.get("upper")}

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
            "slippage": pos["qty"] * (pos["entry_px"] - pos["entry_raw"])
                        + pos["qty"] * (last["close"] - costs.sell_fill(last["close"])),
            "upper": pos.get("upper"), "atr": pos.get("atr"),
        })
        open_at_end = True
        equity_curve[-1]["equity"] = cash

    return {"trades": trades, "equity": equity_curve, "final": cash,
            "initial": initial, "open_at_end": open_at_end,
            "entries": entries, "signals": signals, "blocks": blocks,
            "scanned": scanned, "scanned_ready": scanned_ready}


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


