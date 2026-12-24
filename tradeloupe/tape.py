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
