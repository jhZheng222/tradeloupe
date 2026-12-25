"""撮合引擎与统计：与策略无关，被回测脚本和 live runner 共用。

逻辑与 v0.2 完全一致（未改统计口径），只是从 scripts/backtest.py 搬进来，
好让 run.py 能从同一个引擎算快照。
"""
from __future__ import annotations


from datetime import datetime, timezone

from . import costs


# 可执行筛选：一条策略信号能不能真的变成买单。这是全项目唯一的一份判断 ——
# engine.run 用它决定挂不挂买单，snapshot 用它给页面第 3 步，页面照字段显示。
# 别在别处再写一遍"是否通过"，否则两边口径迟早不一致。
BLOCK_TEXT = {
    "already_in_position": "账户里已经有这笔仓位，同一时刻不重复买",
    "no_stop_distance": "策略没给出止损距离，不知道最坏亏多少，不开仓",
}

# 页面上要如实列出来的规则（有 code，对应 BLOCK_TEXT 里的人话）
SCREEN_RULES = (
    {"code": "already_in_position", "text": "有仓位时不重复买"},
    {"code": "no_stop_distance", "text": "没给止损距离就不开仓"},
)

# 现在没有实现的风控，必须写在页面上，别让读者以为有
SCREEN_LIMITS = "仓位固定全仓 1x 只做多；不按单笔风险 1% 反推仓位；没有日亏 3% 停机。"


def screen(decision, has_position):
    """能不能买：返回 (ok, code, text)。ok=False 且 code 为空表示"这根没出信号"。

    规则只有两条，按顺序判断：已经有仓位 -> 拦；没给止损距离 -> 拦。其余放行。
    """
    if not decision.enter:
        return False, "", ""
    if has_position:
        return False, "already_in_position", BLOCK_TEXT["already_in_position"]
    if not decision.stop_distance:
        return False, "no_stop_distance", BLOCK_TEXT["no_stop_distance"]
    return True, "", ""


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
        ok, block_code, block_text = screen(d, pos is not None)
        if d.enter:
            signals.append({
                "ts": b["ts"], "close": b["close"],
                "upper": d.diag.get("upper"), "atr": d.diag.get("atr"),
                "gap_pct": d.diag.get("gap_pct"), "reason": d.reason,
            })
            if not ok:
                blocks.append({"signal_ts": b["ts"], "code": block_code, "text": block_text})
        if pos is not None and d.trailing_stop is not None:
            pos["stop"] = max(pos["stop"], d.trailing_stop)
        if pos is not None and d.exit:
            pending_sell = {"code": "strategy_exit", "text": d.reason}
        if ok:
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




# ===================== 账户级组合引擎 =====================
# 上面的 run() 是"一个标的、一笔钱、各算各的"。真实账户不是这样：
# 钱只有一份，同一时刻只能持一个仓位，8 个标的抢同一个仓位额度。
# run_portfolio() 就是这件事 —— 合并时间轴、共享现金、单仓位、按顺序抢。
#
# 为什么单独写一个函数而不是给 run() 加参数：两者的"谁有钱"根本不同，
# 混在一起会让"每标的独立账本"和"一个账户"两种口径互相污染。
# 旧 run() 保留，用于单标的明细与逐笔核对。

SLOT_BLOCK_TEXT = ("账户这一刻只能持一个仓位，同一时间有 {n} 个标的出信号，"
                   "先给了排在前面、且有现金的那个")


def _trade_row(pos, exit_ts, exit_px, bars_held, net, reason, reason_text, sell_px_raw):
    proceeds = pos["qty"] * exit_px
    fees = pos["entry_fee"] + costs.fee(proceeds)
    return {
        "symbol": pos["symbol"], "strategy": pos.get("strategy"),
        "entry_ts": pos["entry_ts"], "entry_px": pos["entry_px"],
        "exit_ts": exit_ts, "exit_px": exit_px, "bars": bars_held,
        "gross": pos["qty"] * (sell_px_raw - pos["entry_raw"]),
        "fees": fees,
        "net": net, "reason": reason,
        "reason_text": reason_text,
        "slippage": pos["qty"] * (pos["entry_px"] - pos["entry_raw"])
                    + pos["qty"] * (sell_px_raw - exit_px),
        "upper": pos.get("upper"), "atr": pos.get("atr"),
    }


def run_portfolio(bars_by_symbol, make_strategy, initial=10_000.0, order=None,
                  sizing="equal"):
    """一个账户、一笔现金、多个标的共享 —— 这才是"所有交易在一个账户"。

    sizing="equal"：每个仓位固定 initial/标的数（默认）。一个账户同时持有几个币，
                    各占一份钱，互不挤占。这是"账户里买了 8 个币"的样子。
    sizing="full" ：每次把现金全押一个标的，最多一个仓位。这是"账户里永远只拿一个币"，
                    8 个标的抢一个仓位额度 —— 真实但风险极高，保留作对照。

    make_strategy: 无参可调用，返回一个**新**策略实例。必须每标的给独立实例 ——
                   策略的 prepare() 把"这根属于哪个制度/哪个人的仓"存在自己身上，
                   共用一个实例会互相覆盖（每标的独立跑时暴露不出来）。

    返回 account（账户级）+ by_symbol（归因）+ 过程记录。
    """
    syms = [s for s in (order or list(bars_by_symbol)) if bars_by_symbol.get(s)]
    if not syms:
        raise ValueError("没有可跑的标的")
    full = (sizing == "full")
    budget = initial if full else initial / len(syms)
    max_pos = 1 if full else len(syms)

    strats, caches = {}, {}
    for s in syms:
        strats[s] = make_strategy()
        caches[s] = strats[s].prepare(bars_by_symbol[s])

    index = {s: {b["ts"]: i for i, b in enumerate(bars_by_symbol[s])} for s in syms}
    ts_all = sorted({b["ts"] for s in syms for b in bars_by_symbol[s]})

    cash = initial
    pos = {}                      # sym -> 仓位
    pending_buy, pending_sell = {}, {}   # sym -> 待执行（本拍收盘定、下拍开盘做）
    trades, eq_curve, entries, signals, blocks = [], [], [], [], []
    scanned = scanned_ready = 0

    def close_pos(sym, ts, px, i, reason, reason_text, px_raw):
        nonlocal cash
        p = pos.pop(sym)
        proceeds = p["qty"] * px
        after_fee = proceeds - costs.fee(proceeds)
        cash += after_fee
        # 这笔交易的净盈亏 = 到手现金 - 当初投进去的钱。与其他持仓无关。
        trades.append(_trade_row(p, ts, px, i - p["entry_i"], after_fee - p["cash_before"],
                                 reason, reason_text, px_raw))

    for ts in ts_all:
        here = {s: index[s].get(ts) for s in syms}

        # 1) 先执行上一拍收盘定下的动作（本拍开盘成交）
        for sym in list(pending_sell):
            i = here[sym]
            if i is None or sym not in pos:
                pending_sell.pop(sym, None)
                continue
            b = bars_by_symbol[sym][i]
            ps = pending_sell.pop(sym)
            close_pos(sym, b["ts"], costs.sell_fill(b["open"]), i,
                      ps["code"], ps["text"], b["open"])
        for sym in list(pending_buy):
            i = here[sym]
            if i is None:
                pending_buy.pop(sym, None)
                continue
            # 现金不够半个仓位就不开：硬买只会变成零碎仓，手续费占比失控
            if sym in pos or len(pos) >= max_pos or cash < budget * 0.5:
                blocks.append({"signal_ts": pending_buy[sym]["signal_ts"], "symbol": sym,
                               "code": "slot_taken",
                               "text": SLOT_BLOCK_TEXT.format(n=1)})
                pending_buy.pop(sym, None)
                continue
            pb = pending_buy.pop(sym)
            b = bars_by_symbol[sym][i]
            px = costs.buy_fill(b["open"])
            spend = min(budget, cash)
            qty = spend / (px * (1 + costs.FEE_RATE))
            cash -= spend
            pos[sym] = {"symbol": sym, "strategy": pb["strategy"], "qty": qty,
                        "entry_px": px, "entry_raw": b["open"], "entry_ts": b["ts"],
                        "entry_i": i, "stop": px - pb["stop_distance"],
                        "entry_fee": costs.fee(qty * px), "cash_before": spend,
                        "upper": pb["diag"].get("upper"), "atr": pb["diag"].get("atr")}
            entries.append({"ts": b["ts"], "symbol": sym, "px": px, "qty": qty,
                            "notional": qty * px, "fee": pos[sym]["entry_fee"],
                            "stop": pos[sym]["stop"], "signal_ts": pb.get("signal_ts"),
                            "signal_close": pb.get("signal_close"),
                            "signal_upper": pb.get("signal_upper")})

        # 2) 盘中止损：每个持仓各自查
        for sym in list(pos):
            i = here[sym]
            if i is None:
                continue
            b = bars_by_symbol[sym][i]
            if b["low"] <= pos[sym]["stop"]:
                close_pos(sym, b["ts"], costs.sell_fill(pos[sym]["stop"]), i,
                          "atr_stop", "触发止损", pos[sym]["stop"])

        # 3) 收盘后问策略：每个标的一次，持仓与否各问各的
        wanted = []
        for s in syms:
            i = here[s]
            if i is None:
                continue
            bars = bars_by_symbol[s]
            b = bars[i]
            held = s in pos
            d = strats[s].on_bar(bars, i, held, caches[s])
            scanned += 1
            if d.diag:
                scanned_ready += 1
            ok, block_code, block_text = screen(d, held)
            if d.enter:
                signals.append({"ts": b["ts"], "symbol": s, "close": b["close"],
                                "upper": d.diag.get("upper"), "atr": d.diag.get("atr"),
                                "gap_pct": d.diag.get("gap_pct"), "reason": d.reason})
                if not ok:
                    blocks.append({"signal_ts": b["ts"], "symbol": s,
                                   "code": block_code, "text": block_text})
            if held and d.trailing_stop is not None:
                pos[s]["stop"] = max(pos[s]["stop"], d.trailing_stop)
            if held and d.exit:
                pending_sell[s] = {"code": "strategy_exit", "text": d.reason}
            if ok:
                wanted.append({"symbol": s, "stop_distance": d.stop_distance,
                               "diag": d.diag, "strategy": getattr(strats[s], "name", None),
                               "signal_ts": b["ts"], "signal_close": b["close"],
                               "signal_upper": d.diag.get("upper")})

        # 4) 排单：同一拍多个信号，按 order 顺序拿钱，拿不到的记一笔"仓位满了"
        for w in wanted:
            if w["symbol"] in pos or w["symbol"] in pending_buy:
                continue
            room = (len(pos) + len(pending_buy)) < max_pos and cash >= budget * 0.5
            if not room:
                blocks.append({"signal_ts": w["signal_ts"], "symbol": w["symbol"],
                               "code": "slot_taken",
                               "text": SLOT_BLOCK_TEXT.format(n=len(wanted))})
                continue
            pending_buy[w["symbol"]] = w
            cash -= 0.0            # 钱在下拍开盘才真正扣

        # 5) 记一条账户净值（现金 + 全部持仓按本拍收盘估值）
        eq = cash
        for sym, p in pos.items():
            i = here[sym]
            if i is not None:
                eq += p["qty"] * bars_by_symbol[sym][i]["close"]
        eq_curve.append({"ts": ts, "equity": eq, "in_pos": bool(pos),
                         "symbols": sorted(pos)})

    open_at_end = False
    if pos:
        last_ts = max(bars_by_symbol[s][-1]["ts"] for s in pos)
        for sym in list(pos):
            bars = bars_by_symbol[sym]
            k = len(bars) - 1
            close_pos(sym, bars[k]["ts"], costs.sell_fill(bars[k]["close"]), k,
                      "open_at_end", "样本结束时仍持仓，按收盘价估值", bars[k]["close"])
        open_at_end = True
        for p in reversed(eq_curve):
            if p["ts"] == last_ts:
                p["equity"] = cash
                break

    by_symbol = {}
    for t in trades:
        r = by_symbol.setdefault(t["symbol"], {"trades": 0, "wins": 0, "net": 0.0, "fees": 0.0})
        r["trades"] += 1
        r["wins"] += 1 if t["net"] > 0 else 0
        r["net"] += t["net"]
        r["fees"] += t["fees"]
    for s in syms:
        r = by_symbol.setdefault(s, {"trades": 0, "wins": 0, "net": 0.0, "fees": 0.0})
        r["win_rate"] = (r["wins"] / r["trades"]) if r["trades"] else 0.0
        r["contribution"] = r["net"] / initial

    return {"account": {"initial": initial, "final": cash, "equity": eq_curve,
                        "trades": trades, "open_at_end": open_at_end,
                        "entries": entries, "signals": signals, "blocks": blocks,
                        "scanned": scanned, "scanned_ready": scanned_ready,
                        "symbols": syms, "sizing": sizing, "budget": budget,
                        "max_positions": max_pos},
            "by_symbol": by_symbol}


def portfolio_metrics(res, bars_by_symbol=None):
    """账户级指标。exposure = 有仓位的拍数 / 总拍数，这才是"钱在用"的时间比例。"""
    acc = res["account"]
    eq = [p["equity"] for p in acc["equity"]]
    initial, final = acc["initial"], acc["final"]
    total_ret = final / initial - 1 if initial else 0.0
    peak, max_dd = initial, 0.0
    for v in eq:
        peak = max(peak, v)
        max_dd = min(max_dd, v / peak - 1 if peak else 0.0)
    trades = acc["trades"]
    wins = [t for t in trades if t["net"] > 0]
    losses = [t for t in trades if t["net"] <= 0]
    gp = sum(t["net"] for t in wins)
    gl = -sum(t["net"] for t in losses)
    n_eq = len(eq)
    in_pos = sum(1 for p in acc["equity"] if p["in_pos"])
    days = ((acc["equity"][-1]["ts"] - acc["equity"][0]["ts"]) / 86_400_000.0) if n_eq > 1 else 0.0
    years = days / 365.25 if days else 0.0
    bh = None
    if bars_by_symbol:
        # 等权买入持有：账户级唯一有意义的对照（不是"同时持 8 个"，是"钱平均买 8 个"）
        per = []
        for s, bars in bars_by_symbol.items():
            if len(bars) > 1 and bars[0]["close"]:
                per.append(bars[-1]["close"] / bars[0]["close"] - 1)
        if per:
            bh = sum(per) / len(per)
    return {
        "initial": initial, "final": final, "total_return": total_ret,
        "max_dd": max_dd, "trades": len(trades),
        "win_rate": (len(wins) / len(trades)) if trades else 0.0,
        "profit_factor": (gp / gl) if gl else float("inf"),
        "avg_hold_bars": (sum(t["bars"] for t in trades) / len(trades)) if trades else 0.0,
        "exposure": (in_pos / n_eq) if n_eq else 0.0,
        "buy_hold": bh, "alpha": (total_ret - bh) if bh is not None else None,
        "fees_total": sum(t["fees"] for t in trades), "days": days,
        "open_at_end": acc["open_at_end"],
        "symbols": len(acc["symbols"]),
    }
