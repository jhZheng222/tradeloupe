"""快照：把 K 线 + 策略跑成页面要的 JSON。

页面契约在这里定死（meta / symbols / 每个标的的 metrics、equity、bench、drawdown、
trades、last_decision、empty_day、tape、by_exit）。离线生成的 data/demo.json 和 live runner 的
/api/state 用的是同一个函数，所以两边字段永远一致；live 只多一个顶层 live 字段。

tape（信号带）的派生全部在 tradeloupe/tape.py 里只算一次，这里只负责把策略的
"扫描口径"和"最近一根没触发的样本"装配进去 —— 不在页面里第二次算账。
"""
from __future__ import annotations


from datetime import datetime, timezone

from . import costs, engine, strategies, tape


def _fmt_day(ts):
    return datetime.fromtimestamp(ts / 1000, timezone.utc).strftime("%Y-%m-%d")


def gap_free(bars, step_ms=4 * 3600 * 1000):
    return all(bars[i]["ts"] - bars[i - 1]["ts"] == step_ms for i in range(1, len(bars)))


def build_symbol(bars, strategy_name="donchian_atr", initial=10_000.0, symbol=""):
    strat = strategies.load(strategy_name)
    res = engine.run(bars, strat, initial)
    cache = strat.prepare(bars)

    first_close = bars[0]["close"]
    bench = [[p["ts"], initial * bars[i]["close"] / first_close] for i, p in enumerate(res["equity"])]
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

    # 第 3 步"风控检查"必须由真实的筛选结果驱动：这里调用和 engine.run 同一个 screen()，
    # 不再写死 risk_pass=True。三种状态要分清 —— 没信号（无事可做）/ 通过 / 被拦。
    risk_ok, risk_code, risk_note = engine.screen(decision, has_pos)
    if not decision.enter:
        risk_state = "idle"
    elif risk_ok:
        risk_state = "pass"
    else:
        risk_state = "blocked"

    if has_pos and open_trade:
        action = "继续持有，不动"
        unreal = last["close"] / open_trade["entry_px"] - 1
        entry_px = open_trade["entry_px"]
    else:
        unreal, entry_px = 0.0, 0.0
        # 第 4 步不能和第 3 步打架：只有筛选真的放行才说"下一根开盘买入"，
        # 被拦时说不动手并点明是被风控拦下的（拦截原因在第 3 步）。
        if risk_state == "pass":
            action = "下一根开盘买入"
        elif risk_state == "blocked":
            action = "不动手（被风控拦下）"
        else:
            action = "不动手"

    # 找一个"真空仓、也没打算买"的样本日，用来解释"为什么不动手"；
    # 实在没有（比如天天都在信号里）就退回最近一个空仓日。
    flat_idx, fallback_idx, fallback_decision = None, None, None
    for i in range(len(bars) - 1, 0, -1):
        if res["equity"][i]["in_pos"]:
            continue
        cand = strat.on_bar(bars, i, False, cache)
        if fallback_idx is None:
            fallback_idx, fallback_decision = i, cand
        if not cand.enter:
            flat_idx = i
            break
    if flat_idx is None:
        flat_idx = fallback_idx
    if flat_idx is not None:
        fd = strat.on_bar(bars, flat_idx, False, cache)
        empty_day = (f"{_fmt_day(bars[flat_idx]['ts'])} 收盘 {bars[flat_idx]['close']:,.2f}：{fd.reason}"
                     f"<br><span class='note'>策略在空仓时也要说清为什么不动 —— 不猜方向，只等条件成立。</span>")
    else:
        empty_day = "样本期内几乎一直持仓，没有典型空仓日。"

    # 最近一根"扫描过、但没触发"的空仓 K 线，给信号带当人工检查样本；
    # 跳过最后一根，避免和第 2 层"最近一次决策"重复。
    scan_sample = None
    for i in range(len(bars) - 2, max(0, len(bars) - 600), -1):
        if res["equity"][i]["in_pos"]:
            continue
        cd = strat.on_bar(bars, i, False, cache)
        if cd.diag and not cd.enter:
            scan_sample = {
                "ts": bars[i]["ts"], "close": bars[i]["close"],
                "upper": cd.diag.get("upper"), "gap_pct": cd.diag.get("gap_pct"),
                "reason": cd.reason,
            }
            break

    tape_data = tape.build_tape(res, bars, rule=getattr(strat, "scan_note", "") or strat.rules,
                               initial=initial)
    tape_data["scan_sample"] = scan_sample
    by_exit = tape.build_by_exit(res)

    m = engine.metrics(res, bars)
    trades = [{
        "entry_ts": t["entry_ts"], "entry_px": t["entry_px"],
        "exit_ts": t["exit_ts"], "exit_px": t["exit_px"], "bars": t["bars"],
        "gross": t["gross"], "fees": t["fees"], "slippage": t.get("slippage", 0.0),
        "net": t["net"],
        "reason": t["reason"], "reason_text": t.get("reason_text", ""),
        "upper": t.get("upper"), "atr": t.get("atr"),
    } for t in res["trades"]]

    # 最近 96 根 OHLC，只给页面画"真实数据的迷你图"用；不给就不画，绝不编。
    recent_bars = [{
        "ts": b["ts"], "o": round(b["open"], 2), "h": round(b["high"], 2),
        "l": round(b["low"], 2), "c": round(b["close"], 2),
    } for b in bars[-96:]]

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
            "reason": decision.reason, "diag": decision.diag,
            "exit_line": decision.diag.get("low10"),
            "data_ok": gap_free(bars),
            "risk_state": risk_state, "risk_pass": risk_state == "pass",
            "risk_code": risk_code, "risk_note": risk_note,
            "risk_rules": [dict(r) for r in engine.SCREEN_RULES],
            "risk_limits": engine.SCREEN_LIMITS,
            "has_position": has_pos, "entry_px": entry_px, "unrealized_pct": unreal,
            "action": action,
        },
        "recent_bars": recent_bars,
        "empty_day": empty_day,
        "tape": tape_data,
        "by_exit": by_exit,
    }


def build_payload(bars_by_symbol, strategy_name="donchian_atr", timeframe="4h",
                  window=None, generated_at=None, initial=10_000.0, live=None):
    strat = strategies.load(strategy_name)
    generated_at = generated_at or int(datetime.now(timezone.utc).timestamp() * 1000)
    symbols = {}
    for sym, bars in bars_by_symbol.items():
        if not bars:
            continue
        symbols[sym] = build_symbol(bars, strategy_name, initial, sym)

    if window is None:
        spans = [(b[0]["ts"], b[-1]["ts"]) for b in bars_by_symbol.values() if b]
        window = f"{_fmt_day(min(s[0] for s in spans))} → {_fmt_day(max(s[1] for s in spans))}" if spans else ""

    payload = {
        "meta": {
            "strategy": strat.label, "slug": strat.name, "rules": strat.rules,
            "params": strat.p, "timeframe": timeframe, "window": window,
            "generated_at": generated_at, "symbols": list(symbols.keys()),
            "cost": costs.describe(),
        },
        "symbols": symbols,
    }
    if live is not None:
        payload["live"] = live
    return payload
