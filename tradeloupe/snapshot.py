"""快照：把 K 线 + 策略跑成页面要的 JSON。

页面契约在这里定死（meta / symbols / 每个标的的 metrics、equity、bench、drawdown、
trades、last_decision、empty_day、tape、by_exit）。离线生成的 data/demo.json 和 live runner 的
/api/state 用的是同一个函数，所以两边字段永远一致；live 只多一个顶层 live 字段。

tape（信号带）的派生全部在 tradeloupe/tape.py 里只算一次，这里只负责把策略的
"扫描口径"和"最近一根没触发的样本"装配进去 —— 不在页面里第二次算账。
"""
from __future__ import annotations


from datetime import datetime, timezone

from . import costs, engine, regime, strategies, tape


def _fmt_day(ts):
    return datetime.fromtimestamp(ts / 1000, timezone.utc).strftime("%Y-%m-%d")


# 曲线抽点目标：4335 根 → 约 720 点。1400px 宽的画布上肉眼无损，
# 体积从单标的 442KB 降到约 74KB。曲线只用来画线，账本数字一律来自 metrics。
CURVE_POINTS = 720


def _downsample(points, target=CURVE_POINTS):
    """等距抽点，首尾必留。

    首点决定曲线起点、末点必须等于账本终值 —— 否则页面上的曲线末端会和
    "最终净值"这个数字打架，那正是本项目最不允许的"两处说法不一样"。
    """
    n = len(points)
    if n <= target or target <= 2:
        return [[p[0], p[1]] for p in points]
    step = max(1, (n - 1) // (target - 1))
    out = [[p[0], p[1]] for p in points[::step]]
    if out[-1][0] != points[-1][0]:
        out.append([points[-1][0], points[-1][1]])
    return out


def gap_free(bars, step_ms=4 * 3600 * 1000):
    return all(bars[i]["ts"] - bars[i - 1]["ts"] == step_ms for i in range(1, len(bars)))


def build_symbol(bars, strategy_name="donchian_atr", initial=10_000.0, symbol="", res=None):
    strat = strategies.load(strategy_name)
    if res is None:                 # 允许复用外部已经算过的回测结果，避免同一份数据跑两遍
        res = engine.run(bars, strat, initial)
    cache = strat.prepare(bars)

    first_close = bars[0]["close"]
    full_bench = [[p["ts"], initial * bars[i]["close"] / first_close] for i, p in enumerate(res["equity"])]
    full_equity = [[p["ts"], p["equity"]] for p in res["equity"]]

    peak, full_dd = 0.0, []
    for ts, v in full_equity:
        peak = max(peak, v)
        full_dd.append([ts, v / peak - 1 if peak else 0.0])

    # 三条曲线都是给画线用的：抽点后上传，首尾必留（末点要等于 metrics.final）
    equity = _downsample(full_equity)
    bench = _downsample(full_bench)
    dd = _downsample(full_dd)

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
        empty_day = (f"{_fmt_day(bars[flat_idx]['ts'])} 这根没动手：{fd.reason}"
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


def build_books(bars_by_symbol, names, initial=10_000.0, regime_by_symbol=None,
                runs=None, main_name=None):
    """每个策略一行账本。只给页面"谁在用、谁停用、各自什么成绩"，不重复给曲线。

    口径纪律：这里的数字**来自同一份 engine.run 结果**，和 symbols 里同策略同标的的
    metrics 必须一致（tests/test_books.py 会钉住这一条）。页面不许拿两处数字相加。
    """
    books = {}
    for name in names:
        strat = strategies.load(name)
        rows, finals, wins, trades_all, dd_worst = {}, 0.0, 0, 0, 0.0
        for sym, bars in bars_by_symbol.items():
            if not bars:
                continue
            res = (runs or {}).get((name, sym))
            if res is None:
                res = engine.run(bars, strat, initial)
            m = engine.metrics(res, bars)
            allowed_now = (name in regime.REGIME_ALLOWED.get(
                ((regime_by_symbol or {}).get(sym) or {}).get("state"), ()))
            rows[sym] = {
                "total_return": m["total_return"], "trades": m["trades"],
                "win_rate": m["win_rate"], "max_dd": m["max_dd"],
                "has_position": bool(res["open_at_end"]),
                # 每个标的自己的制度决定它此刻让不让这个策略上场
                "regime": ((regime_by_symbol or {}).get(sym) or {}).get("state"),
                "active": allowed_now,
            }
            finals += m["final"]
            trades_all += m["trades"]
            wins += int(round(m["win_rate"] * m["trades"]))
            dd_worst = min(dd_worst, m["max_dd"])
        n = len(rows)
        # 卡片上的单一 active 只作兜底（页面按当前标的取 symbols[sym].active）
        any_active = any(r["active"] for r in rows.values()) if rows else False
        books[name] = {
            "slug": name, "label": strat.label, "rules": strat.rules, "params": strat.p,
            # role: main = 当前在跑的调度层；control = 留作对照、按制度永远不上场
            "role": "main" if name == main_name else "control",
            "active": any_active,
            "ledger": {
                "initial_total": initial * n, "final_total": finals,
                "net_return": (finals / (initial * n) - 1) if n else 0.0,
                "trades": trades_all, "win_rate": (wins / trades_all) if trades_all else 0.0,
                "max_dd": dd_worst, "open_positions": sum(1 for r in rows.values() if r["has_position"]),
            },
            "symbols": rows,
        }
    return books


def build_account(bars_by_symbol, strategy_name="regime_portfolio", initial=10_000.0,
                  sizing="equal", order=None, ledger=None):
    """账户级：一个账户、一笔现金、多标的共享。这是页面默认要展示的那本账。

    与 build_symbol 的关系：账户是"我到底赚了多少"，标的是"钱是从哪来的"。
    两本账都算，但**只有账户那本是真实可花的钱** —— 8 个标的同时各算 10,000
    是 8 个平行宇宙，不是一个人能拿出的钱。
    """
    bars = {s: b for s, b in bars_by_symbol.items() if b}
    if not bars:
        return None
    res = engine.run_portfolio(bars, lambda: strategies.load(strategy_name),
                               initial=initial, order=order, sizing=sizing)
    m = engine.portfolio_metrics(res, bars)
    acc = res["account"]
    eq = _downsample([[p["ts"], p["equity"]] for p in acc["equity"]])
    # 最后一拍手里拿了什么（页面要显示"现在账户里有什么"）
    last = acc["equity"][-1] if acc["equity"] else {}
    by_symbol = {}
    for sym, r in res["by_symbol"].items():
        by_symbol[sym] = {
            "trades": r["trades"], "win_rate": r.get("win_rate", 0.0),
            "net": r["net"], "contribution": r.get("contribution", 0.0),
            "fees": r["fees"],
        }
    # 落库要的东西：成交明细、信号、拦截、末拍快照。
    # 塞进调用方给的 dict 而不是放进返回值 —— 页面不需要 211 条信号的明细，
    # 但库需要，而它们必须是同一次计算出来的那一份。
    if ledger is not None:
        ledger["trades"] = acc["trades"]
        ledger["signals"] = acc["signals"]
        ledger["blocks"] = acc["blocks"]
        ledger["snap"] = last
        ledger["open"] = acc.get("open") or []
        ledger["initial"] = acc["initial"]
        ledger["final"] = acc["final"]

    return {
        "initial": m["initial"], "final": m["final"],
        "total_return": m["total_return"], "max_dd": m["max_dd"],
        "trades": m["trades"], "win_rate": m["win_rate"],
        # 没有亏损交易时盈亏比是"无穷大"，那不是合法 JSON —— 浏览器 JSON.parse 会
        # 直接失败、整页空白。和单标的那里同一个口径：无穷大记 99。
        "profit_factor": (m["profit_factor"]
                          if m["profit_factor"] != float("inf") else 99),
        "exposure": m["exposure"],
        "fees_total": m["fees_total"], "avg_hold_bars": m["avg_hold_bars"],
        "buy_hold": m["buy_hold"], "alpha": m["alpha"],
        "sizing": acc["sizing"], "budget": acc["budget"],
        "max_positions": acc["max_positions"],
        "open_at_end": m["open_at_end"],
        "equity": eq,
        "holding": last.get("symbols") or [],
        "cash": round(last.get("cash") or 0.0, 2),
        "last_ts": last.get("ts"),
        "by_symbol": by_symbol,
        "blocks": len(acc["blocks"]), "signals": len(acc["signals"]),
        "scanned": acc["scanned"],
    }


def jsonable(obj):
    """把任何非有限浮点换成 None —— 保证 payload 一定是合法 JSON。

    单个字段写 float("inf") 是个很好犯的错（盈亏比、收益率、夏普都会碰上 0 分母），
    而 JSON 标准里没有 Infinity：浏览器 JSON.parse 一失败，整页就没有数据了。
    在出账这一层统一兜住，比在几十个字段上各写一遍 if 更可靠。
    """
    if isinstance(obj, float):
        if obj != obj or obj in (float("inf"), float("-inf")):
            return None
        return obj
    if isinstance(obj, dict):
        return {k: jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [jsonable(v) for v in obj]
    return obj


def build_payload(bars_by_symbol, strategy_name="donchian_atr", timeframe="4h",
                  window=None, generated_at=None, initial=10_000.0, live=None,
                  books=None, regime_symbol="BTCUSDT", sizing="equal",
                  with_account=True, ledger=None):
    strat = strategies.load(strategy_name)
    generated_at = generated_at or int(datetime.now(timezone.utc).timestamp() * 1000)
    needed = [strategy_name] + [n for n in (books or []) if n != strategy_name]
    # 账户这本先算，单标的明细后算 —— 顺序是有讲究的：
    # 接外部大脑时，判断只能在"账户视角"里问一次（大脑看的是整张牌桌：谁有仓、还剩多少钱）。
    # 以前先跑单标的明细，那里是"各 10,000 全仓"的平行宇宙，大脑按那个视角回的判断
    # 会被账户那本原样重用 —— 于是它永远以为空仓，说要平仓还会被当成"空仓说平仓"拒掉。
    # 现在账户先跑，判断落进 session；单标的明细只读不重问。
    accounts = {}
    if with_account:
        for name in needed:
            one = build_account(bars_by_symbol, name, initial, sizing=sizing,
                                order=list(bars_by_symbol),
                                ledger=ledger if name == strategy_name else None)
            if one:
                accounts[name] = one
    runs = {}
    for name in needed:
        strat_name = strategies.load(name)
        for sym, bars in bars_by_symbol.items():
            if bars:
                runs[(name, sym)] = engine.run(bars, strat_name, initial, symbol=sym)
    symbols = {}
    for sym, bars in bars_by_symbol.items():
        if not bars:
            continue
        symbols[sym] = build_symbol(bars, strategy_name, initial, sym, runs.get((strategy_name, sym)))

    # 制度开关：每个标的按它自己的已收盘日线判，一天只变一次。
    # 之前这里只算 BTC 一份、页面也只显示 BTC，但账本实际是按标的自己跑的 ——
    # 页面说的和账本做的必须是同一件事，所以按标的各算一份。
    states = {}
    for sym, bars in bars_by_symbol.items():
        states[sym] = regime.evaluate(bars) if bars else {
            "state": "unknown", "text": regime.REGIME_TEXT["unknown"],
            "note": regime.REGIME_NOTE["unknown"], "allowed": [], "numbers": {}}
    reg = {"source": "per_symbol", "by_symbol": states,
           "state": states.get(regime_symbol, {}).get("state")
                    or (next(iter(states.values()))["state"] if states else "unknown")}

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
        "regime": reg,
        "symbols": symbols,
    }
    if with_account:
        # 每个策略都按"同一个账户"跑一遍，才谈得上对比（上面已经算完）。
        # 之前 books 里那本对照账是"8 个标的各 10,000"，和自己主账户不是一个口径 ——
        # 两个数字并排放着，读者会以为在比同一件事。
        if accounts.get(strategy_name):
            payload["account"] = accounts[strategy_name]
            payload["accounts"] = accounts
    if books:
        payload["books"] = build_books(bars_by_symbol, books, initial, states,
                                       runs=runs, main_name=strategy_name)
    if live is not None:
        payload["live"] = live
    return payload
