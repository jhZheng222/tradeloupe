"""信号带：把"扫描 → 能不能买 → 已买入 → 已平仓/仍持仓"摊成一条时间线。

为什么单独一个文件：
页面要展示的是"过程"，不是"结果"。逐笔交易表只有成交过的来回，答不出
"那天跌成那样，你为什么不动手"。信号带把每一轮（一次信号 + 它后面的成交）
单独摆出来，被拦下的信号也留着 —— 否定证据同样是证据。

三条硬规矩（和别处一致）：
1. 只做派生，不参与撮合。数据全部来自 engine.run() 的返回值，改这里不会改任何数字。
2. 成本与净额直接用引擎算好的数（引擎内部走 costs.py），这里不做第二次计算。
3. 买入那一刻没有盈亏。买入行只有成交价、数量、手续费成本；正负号只出现在
   平仓净额（已落袋）和未平仓的浮动盈亏（标明未卖出）上。
"""
from __future__ import annotations


# 体积保护：漏斗按全量算，但清单只留最近这么多轮（历史太长时页面会卡）。
MAX_ROUNDS = 400

# 出场原因的短标签。只认识这两种；别的策略用了新原因就落进"其他"，不猜。
EXIT_LABELS = {
    "atr_stop": "触发止损",
    "strategy_exit": "策略离场",
}

# 每类出场用一句人话解释"它到底在什么情况下卖"。和 scan_note 同性质：写的是规则，不是结论。
EXIT_NOTES = {
    "atr_stop": "价格碰到止损线就卖，不问后面会不会反弹",
    "strategy_exit": "跌破前 10 根最低价才卖，是策略主动离场",
    "other": "策略给了新的出场原因，这里还没给它写人话",
}


def _money(v):
    return f"{v:,.2f}" if v >= 0 else f"-{abs(v):,.2f}"


def build_by_exit(res):
    """钱从哪来、主要亏在哪类出场：只按"已落袋"的交易聚合。

    open_at_end（样本结束时仍持仓、按收盘价估出来的那笔）不是已落袋，单独放在
    open_at_end 里，绝不混进分组、也不进合计 —— 否则"净额"里会混进一个从没卖出的数。
    """
    trades = res.get("trades") or []
    closed = [t for t in trades if t.get("reason") != "open_at_end"]
    open_trade = next((t for t in trades if t.get("reason") == "open_at_end"), None)

    groups = {}
    for t in closed:
        code = t.get("reason") or "unknown"
        key = code if code in EXIT_LABELS else "other"
        g = groups.get(key)
        if g is None:
            g = groups[key] = {
                "reason": key, "label": EXIT_LABELS.get(key, "其他"),
                "note": EXIT_NOTES.get(key, EXIT_NOTES["other"]),
                "count": 0, "wins": 0, "losses": 0,
                "net_total": 0.0, "fees": 0.0, "slippage": 0.0,
                "sample_reason": t.get("reason_text") or "",
            }
        g["count"] += 1
        if t["net"] > 0:
            g["wins"] += 1
        else:
            g["losses"] += 1
        g["net_total"] += t["net"]
        g["fees"] += t["fees"]
        g["slippage"] += t.get("slippage", 0.0)

    ordered = []
    for g in groups.values():
        g["cost_total"] = g["fees"] + g["slippage"]
        g["avg_net"] = g["net_total"] / g["count"] if g["count"] else 0.0
        ordered.append(g)
    ordered.sort(key=lambda g: g["net_total"])          # 从亏得最多排到亏得最少

    fees_total = sum(g["fees"] for g in ordered)
    slip_total = sum(g["slippage"] for g in ordered)
    net_total = sum(g["net_total"] for g in ordered)
    count = sum(g["count"] for g in ordered)
    wins = sum(g["wins"] for g in ordered)
    losses = sum(g["losses"] for g in ordered)

    if ordered:
        worst, best = ordered[0], ordered[-1]
        head = (f"已落袋{'亏得最多' if worst['net_total'] < 0 else '最差'}的是「{worst['label']}」："
                f"{worst['count']} 笔合计 {_money(worst['net_total'])}")
        if best["reason"] != worst["reason"]:
            tail = (f"{'最赚钱' if best['net_total'] >= 0 else '亏得最少'}的是「{best['label']}」："
                    f"{best['count']} 笔合计 {_money(best['net_total'])}")
            head = head + "；" + tail
        cost = fees_total + slip_total
        if net_total < 0 and cost > 0:
            verdict = (head + f"。手续费+滑点合计 {_money(cost)}，占已落袋亏损的 "
                       f"{cost / -net_total * 100:.0f}%；其余来自买卖价差本身，不是成本造成的。")
        else:
            verdict = (head + f"。手续费+滑点合计 {_money(cost)}，是从净额里已经扣掉的钱，"
                       "不等于亏损的原因。")
    else:
        verdict = "这段时间没有任何一笔落袋，所以没有可归集的出场原因。"

    open_block = None
    if open_trade is not None:
        open_block = {
            "count": 1, "reason": "open_at_end", "label": "样本结束时仍持仓",
            "net_if_sold": open_trade["net"],
            "note": "没真的卖出，也没扣将来卖出的手续费，不算落袋。",
        }

    return {
        "groups": ordered,
        "total": {"count": count, "wins": wins, "losses": losses,
                  "net_total": net_total, "fees": fees_total,
                  "slippage": slip_total, "cost_total": fees_total + slip_total},
        "open_at_end": open_block,
        "verdict": verdict,
    }


def _entry_by_signal(entries, signal_ts):
    for e in entries:
        if e.get("signal_ts") == signal_ts:
            return e
    return None


def build_tape(res, bars, rule="", initial=None):
    """返回 symbols.<SYM>.tape：四行一轮的清单 + 全量漏斗。"""
    entries = res.get("entries") or []
    signals = res.get("signals") or []
    blocks = res.get("blocks") or []
    trades = res.get("trades") or []
    last_close = bars[-1]["close"] if bars else None

    block_by_signal = {b["signal_ts"]: b for b in blocks}
    trade_by_entry = {t["entry_ts"]: t for t in trades}

    rounds = []
    for sig in signals:
        r = {
            "signal": {
                "ts": sig["ts"], "close": sig["close"], "upper": sig.get("upper"),
                "atr": sig.get("atr"), "gap_pct": sig.get("gap_pct"),
                "reason": sig.get("reason", ""),
            },
            "judge": None, "entry": None, "exit": None, "open": None,
        }

        blocked = block_by_signal.get(sig["ts"])
        if blocked:
            r["judge"] = {"code": blocked["code"], "text": blocked["text"]}
            rounds.append(r)
            continue

        e = _entry_by_signal(entries, sig["ts"])
        if e is None:
            r["judge"] = {"code": "unfilled",
                          "text": "信号出现在最后一根 K 线，没有下一根可以开盘成交"}
            rounds.append(r)
            continue

        r["judge"] = {"code": "accepted", "text": "可买（空仓、止损距离有值）→ 下一根开盘执行"}
        r["entry"] = {
            "ts": e["ts"], "px": e["px"], "qty": e["qty"],
            "notional": e["notional"], "fee": e["fee"], "stop": e.get("stop"),
            "risk_amount": e.get("risk_amount"), "add": bool(e.get("add")),
        }

        t = trade_by_entry.get(e["ts"])
        if t is None:
            rounds.append(r)          # 反常情况：买入没配上平仓，原样露出，不猜
            continue

        if t.get("reason") == "open_at_end":
            # 样本结束时仍持仓：按最新收盘估值，绝不是"已平仓"，也不扣将来的卖出费用
            r["open"] = {
                "ts": t["exit_ts"], "px": last_close, "bars": t["bars"],
                "unreal_amount": e["qty"] * (last_close - e["px"]),
                "unreal_pct": (last_close / e["px"] - 1) if e["px"] else 0.0,
            }
        else:
            slip = t.get("slippage", 0.0)
            r["exit"] = {
                "ts": t["exit_ts"], "px": t["exit_px"], "bars": t["bars"],
                "gross": t["gross"], "fees": t["fees"], "slippage": slip,
                "cost_total": t["fees"] + slip,
                "net": t["net"], "reason": t.get("reason", ""),
                "reason_text": t.get("reason_text", ""),
            }
        rounds.append(r)

    closed = [r for r in rounds if r["exit"]]
    still_open = [r for r in rounds if r["open"]]
    bought = [r for r in rounds if r["entry"]]
    blocked_rounds = [r for r in rounds
                      if r["judge"] and r["judge"]["code"] in ("already_in_position", "no_stop_distance")]
    unfilled = [r for r in rounds if r["judge"] and r["judge"]["code"] == "unfilled"]
    wins = sum(1 for r in closed if r["exit"]["net"] > 0)
    losses = len(closed) - wins

    def _count(code):
        return sum(1 for r in blocked_rounds if r["judge"]["code"] == code)

    funnel = {
        "scanned": res.get("scanned", 0),
        "scanned_ready": res.get("scanned_ready", 0),
        "signals": len(rounds),
        # 通过风控的买入信号数。这一格必须由后端算：页面不许做减法，
        # 否则"可交易筛选"这个器官到底筛出了多少个，前端口径会和后端漂。
        "passed": len(rounds) - len(blocked_rounds),
        "bought": len(bought),
        "blocked": len(blocked_rounds),
        "blocked_detail": {
            "already_in_position": _count("already_in_position"),
            "no_stop_distance": _count("no_stop_distance"),
        },
        "unfilled": len(unfilled),
        "closed": len(closed),
        "still_open": len(still_open),
        "wins": wins,
        "losses": losses,
        "net_total": sum(r["exit"]["net"] for r in closed),
        "fees_total": sum(r["exit"]["fees"] for r in closed),
        "slippage_total": sum(r["exit"].get("slippage", 0.0) for r in closed),
        "opened_at": rounds[0]["signal"]["ts"] if rounds else None,
    }

    shown = rounds[-MAX_ROUNDS:]
    return {
        "rule": rule,
        "funnel": funnel,
        "rounds": shown,
        "truncated": len(rounds) - len(shown),
        "scan_sample": None,      # 由 snapshot 补（需要策略缓存）
    }
