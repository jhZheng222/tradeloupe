"""快照：把 K 线 + 策略跑成页面要的 JSON。

页面契约在这里定死（meta / symbols / 每个标的的 metrics、equity、bench、drawdown、
trades、last_decision、empty_day、tape、by_exit）。离线生成的 data/demo.json 和 live runner 的
/api/state 用的是同一个函数，所以两边字段永远一致；live 只多一个顶层 live 字段。

tape（信号带）的派生全部在 tradeloupe/tape.py 里只算一次，这里只负责把策略的
"扫描口径"和"最近一根没触发的样本"装配进去 —— 不在页面里第二次算账。
"""
from __future__ import annotations


from datetime import datetime, timezone

from . import costs, engine, policy as policy_mod, regime, rules as rules_mod, strategies, tape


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


def build_symbol(bars, strategy_name="donchian_atr", initial=10_000.0, symbol="", res=None,
                 sizing=None, live_eval=None, timeframe="4h"):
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
    # 这里必须跟账户那本账用同一个 sizing：equal 下"持仓再喊买"被拦，
    # risk 下"想加仓要给 add"，拿错口径会出现"焦点卡说能买、账户说不买"。
    risk_ok, risk_code, risk_note = engine.screen(decision, has_pos, sizing)
    if not decision.enter:
        risk_state = "idle"
    elif risk_ok:
        risk_state = "pass"
    else:
        risk_state = "blocked"

    if has_pos and open_trade:
        action = "继续持有，不动"
        entry_px = open_trade["entry_px"]
        # 和账户那本账同一个式子：市值 − 成本（含买入费），不是 close/entry − 1。
        # 两个口径只要差一点点，页面同屏就会看到 2.77% 与 2.76% 两个数。
        _qty = open_trade.get("qty") or 0.0
        _cost = _qty * entry_px + (open_trade.get("entry_fee") or costs.fee(_qty * entry_px))
        unreal = ((_qty * last["close"] - _cost) / _cost) if _cost else 0.0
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

    tape_data = tape.build_tape(res, bars,
                               rule=(rules_mod.tf_note(getattr(strat, "scan_note", ""), timeframe)
                                     or strat.rules),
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

    last_decision = {
        "bar_ts": last["ts"], "close": last["close"],
        "upper": decision.diag.get("upper"), "atr": decision.diag.get("atr"),
        "gap_pct": decision.diag.get("gap_pct"), "signal": decision.enter,
        "reason": decision.reason, "diag": decision.diag,
        "exit_line": decision.diag.get("low10"),
        # 换成大脑/外部命令时 diag 里没有 low10，但仓位本身有 stop
        # （入场时用大脑给的 stop_distance 定下的价）。两处都读不到才算真没线，
        # 否则页面「止损线」和持仓表会自相矛盾。
        "stop": (open_trade.get("stop") if open_trade else None),
        "data_ok": gap_free(bars),
        "risk_state": risk_state, "risk_pass": risk_state == "pass",
        "risk_code": risk_code, "risk_note": risk_note,
        "risk_rules": [dict(r) for r in engine.SCREEN_RULES],
        "risk_limits": engine.SCREEN_LIMITS,
        "has_position": has_pos, "entry_px": entry_px, "unrealized_pct": unreal,
        "action": action,
    }
    if live_eval:
        # 账户视角说了算：页面第 1–4 步和日志事件都读这里。
        # 单标的那本账（各 10,000 的平行宇宙）只留 metrics/equity/trades/tape ——
        # 它的"持仓"是它自己的，不代表账户里真有，拿它写"已经有这笔仓位"就是谎话。
        last_decision.update({
            "bar_ts": live_eval.get("bar_ts"),
            "close": live_eval.get("close"),
            "signal": live_eval.get("signal"),
            "add": live_eval.get("add"),
            "reason": live_eval.get("reason") or decision.reason,
            "upper": live_eval.get("upper"),
            "atr": live_eval.get("atr"),
            "gap_pct": live_eval.get("gap_pct"),
            "risk_state": live_eval.get("risk_state"),
            "risk_pass": live_eval.get("risk_state") == "pass",
            "risk_code": live_eval.get("risk_code"),
            "risk_note": live_eval.get("risk_note"),
            "has_position": live_eval.get("has_position"),
            "entry_px": live_eval.get("entry_px") if live_eval.get("has_position")
                        else 0.0,
            "unrealized_pct": (live_eval.get("unrealized_pct")
                               if live_eval.get("has_position") else 0.0),
            "stop": live_eval.get("stop"),
            "action": live_eval.get("action"),
            "exit": live_eval.get("exit"),
            # 出场线：账户里这个仓的止损才是页面上该看的那条线；
            # 单标的回测的 low10 只属于它自己的平行宇宙，别拿来冒充账户的出口。
            "exit_line": (live_eval.get("stop")
                          if live_eval.get("has_position") else
                          (live_eval.get("upper")
                           or last_decision.get("exit_line"))),
            # 金额算式（v1.19 A）：页面第 5b 段念的就是这几项，页面不自己算。
            "spend_breakdown": live_eval.get("spend_breakdown"),
            "source": "account",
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
        "last_decision": last_decision,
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


def _pnl_position(p, bars, close, last_i, ts_index):
    """一笔还拿着的仓位，按"最新一根收盘"估成页面上能读的一行。

    口径与账本一致：cost = 买入名义额 + 买入手续费（**实际花掉的钱**），
    浮动盈亏 = 市值 − 成本，所以**买入费已经扣掉了**（不预扣将来卖出的费用，页面要写明）。
    以前写 (close − entry_px) × qty 漏了买入费，导致
    「本金 + 已落袋 + 浮动 ≠ 净值」，差的正好是几笔买入费 —— 这是账对不上的根。
    """
    qty = p.get("qty") or 0.0
    entry_px = p.get("entry_px") or 0.0
    notional = qty * entry_px
    entry_fee = p.get("entry_fee")
    if entry_fee is None:
        entry_fee = costs.fee(notional)
    cost = notional + entry_fee
    market_value = qty * close
    amount = market_value - cost        # 含买入费：卖了才付的那部分不在这里扣
    entry_i = ts_index.get(p.get("entry_ts"))
    bars_held = (last_i - entry_i) if (entry_i is not None and last_i is not None) else None
    return {
        "symbol": p.get("symbol"), "qty": qty, "entry_px": entry_px,
        "entry_ts": p.get("entry_ts"), "stop": p.get("stop"), "close": close,
        "market_value": market_value, "cost": cost,
        "unrealized_amount": amount,
        "unrealized_pct": (amount / cost) if cost else 0.0,
        "bars_held": bars_held,
        "signal_id": p.get("signal_id"),
    }


def _pnl_closed(t):
    """一笔真正平掉的交易：给"最近平仓"表和活动日志用。

    只认"真的卖出过"的成交 —— open_at_end 是"期末仍持仓，按收盘价估值"，
    它没有卖单、没有到账，把它算进"已落袋"会让刚开 7 仓的账户显示"胜率 100%"。
    """
    qty = t.get("qty") or 0.0
    exit_px = t.get("exit_px") or 0.0
    notional = qty * (t.get("entry_px") or 0.0)
    entry_fee = t.get("entry_fee")
    if entry_fee is None:
        entry_fee = costs.fee(notional)
    proceeds = qty * exit_px
    exit_fee = t.get("fees", 0.0) - entry_fee
    basis = notional + entry_fee
    return {
        "symbol": t.get("symbol"),
        "entry_ts": t.get("entry_ts"), "exit_ts": t.get("exit_ts"),
        "entry_px": t.get("entry_px"), "exit_px": exit_px,
        "qty": qty, "net": t.get("net", 0.0),
        "net_pct": (t.get("net", 0.0) / basis) if basis else 0.0,
        "fees": t.get("fees", 0.0), "entry_fee": entry_fee, "exit_fee": exit_fee,
        "proceeds": proceeds, "bars": t.get("bars"),
        "reason": t.get("reason"), "reason_text": t.get("reason_text", ""),
    }


def eval_rows(acc, open_rows):
    """把引擎给的 last_eval（带 Decision 对象）翻成页面能直接读的纯数据。

    这是"账户视角的最后一拍"的**唯一**出口：页面的第 1–4 步与 run.py 的
    signal/pass/block 日志事件都读它，所以"账户里有没有这个仓"只由账户持仓行说话，
    单标的回测的持仓状态一律不进这里。引擎只给 Decision 对象，纯数据在这里成形。
    """
    pos_by_sym = {r.get("symbol"): r for r in (open_rows or [])}
    last_eval = {}
    for sym, e in ((acc or {}).get("last_eval") or {}).items():
        d = e.get("decision")
        held = bool(e.get("held"))
        has_sig = bool(getattr(d, "enter", False) or getattr(d, "add", False))
        # 出场是账户动作，不是"没想买卖"：这一拍已经排了 pending_sell，
        # 下一根开盘就卖。写成 idle/「继续持有，不动」就是骗人。
        exit_sig = bool(e.get("exit", getattr(d, "exit", False))) and held
        diag = getattr(d, "diag", None) or {}
        row = pos_by_sym.get(sym)
        outcome = e.get("outcome") or "idle"
        if outcome == "blocked":
            state = "blocked"
        elif outcome in ("manual_close_stale", "manual_close_cancel"):
            # 用户点了平仓但账本没执行（数量对不上 / 这会儿没这个仓）：
            # 这是"被拦下"的一种，必须让页面第 4 段说出原因（ZCode seq622 P2）
            state = "blocked"
        elif outcome == "manual_close":
            # 手动平仓是用户自己按下的动作，不是"被风控拦下"，也不是策略出场
            state = "pass"
        elif exit_sig:
            # 出场是规则允许的动作（没有任何风控拦它），risk_state 只能是 pass
            state = "pass"
        elif not has_sig:
            # 没想买卖的那一拍是 idle：screen() 对这种拍也回 ok=False（code 为空），
            # 混成 blocked 就会让页面把"没想动手"写成"被拦下"。
            state = "idle"
        elif e.get("ok") or e.get("addable"):
            state = "pass"
        else:
            state = "blocked"
        if outcome == "manual_close":
            action = "已按你的指令手动平仓"
        elif outcome == "manual_close_stale":
            action = "手动平仓没执行（账本数量对不上）"
        elif outcome == "manual_close_cancel":
            action = "手动平仓没执行（这会儿没有这个仓）"
        elif outcome == "pending_sell" or (exit_sig and outcome not in
                                        ("pending_buy", "pending_add")):
            action = "下一根开盘卖出"
        elif outcome == "pending_buy":
            action = "下一根开盘买入"
        elif outcome == "pending_add":
            action = "下一根开盘加仓"
        elif state == "blocked":
            action = "不动手（被风控拦下）"
        elif held:
            action = "继续持有，不动"
        else:
            action = "不动手"
        last_eval[sym] = {
            "bar_ts": e.get("ts"), "close": e.get("close"),
            "signal": has_sig, "add": bool(getattr(d, "add", False)),
            "exit": exit_sig,
            "has_position": held, "outcome": outcome,
            "risk_state": state,
            "risk_code": None if state == "pass" else e.get("block_code"),
            "risk_note": None if state == "pass" else e.get("block_text"),
            "reason": getattr(d, "reason", ""),
            "upper": diag.get("upper"), "atr": diag.get("atr"),
            "gap_pct": diag.get("gap_pct"),
            # 止损线：持仓看账户这一行；空仓时看策略这一拍想把线放哪
            "stop": (row.get("stop") if row else getattr(d, "trailing_stop", None)),
            "entry_px": (row.get("entry_px") if row else None),
            "unrealized_pct": (row.get("unrealized_pct") if row else 0.0),
            "action": action,
            # 金额算式（v1.19 A）：引擎排单时记的六项数值 + 瓶颈项，页面只念不算。
            # 没有排单的那一拍就是 None —— 页面写"这一拍没排单，所以没有金额算式"。
            "spend_breakdown": e.get("spend_breakdown"),
        }
    return last_eval


def build_account(bars_by_symbol, strategy_name="regime_portfolio", initial=10_000.0,
                  sizing=None, order=None, ledger=None, policy=None, paused_at=None,
                  manual_close_at=None):
    """账户级：一个账户、一笔现金、多标的共享。这是页面默认要展示的那本账。

    与 build_symbol 的关系：账户是"我到底赚了多少"，标的是"钱是从哪来的"。
    两本账都算，但**只有账户那本是真实可花的钱** —— 8 个标的同时各算 10,000
    是 8 个平行宇宙，不是一个人能拿出的钱。
    """
    bars = {s: b for s, b in bars_by_symbol.items() if b}
    if not bars:
        return None
    res = engine.run_portfolio(bars, lambda: strategies.load(strategy_name),
                               initial=initial, order=order, sizing=sizing,
                               policy=policy, paused_at=paused_at,
                               manual_close_at=manual_close_at)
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

    # 账户这本账的三块钱：可用现金、持仓市值、已落袋盈亏。
    # 全部从 acc 这一份算出来 —— 页面不许自己再算一遍，否则两处数字迟早打架。
    last_close, last_idx, ts_idx = {}, {}, {}
    for s_, b_ in bars.items():
        last_close[s_] = b_[-1]["close"]
        last_idx[s_] = len(b_) - 1
        ts_idx[s_] = {x["ts"]: k for k, x in enumerate(b_)}
    open_rows = []
    positions_value = 0.0
    positions_cost = 0.0
    unrealized_pnl = 0.0
    for p in (acc.get("open") or []):
        sym = p.get("symbol")
        close = last_close.get(sym)
        if close is None:                      # 这个标的没有 K 线了（被移出清单）
            close = p.get("entry_px") or 0.0
        row = _pnl_position(p, bars, close, last_idx.get(sym), ts_idx.get(sym) or {})
        positions_value += row["market_value"]
        positions_cost += row["cost"]
        unrealized_pnl += row["unrealized_amount"]
        open_rows.append({k: (round(v, 2) if k in ("market_value", "cost",
                                                   "unrealized_amount") else v)
                          for k, v in row.items()})
    for row, p_ in zip(open_rows, (acc.get("open") or [])):
        row["adds"] = int(p_.get("adds") or 0)
    for row in open_rows:                      # 权重得等总市值算完才知道
        row["weight_pct"] = (row["market_value"] / positions_value) if positions_value else 0.0
        # "这笔最多还亏多少"：止损打到时的亏损。止损被抬到成本之上时这个式子是负数，
        # 那不是"最多亏 -291 元"（页面会照直印出来），而是"止损打掉反而锁住了盈利"：
        # 风险额只认 ≥0，锁住的利润单独给一个数，页面按它换话术。
        # 口径与账户级 open_risk 一致：qty ×（买入价 − 止损价），**不含买入费**。
        # 用 cost/qty 会把这笔的买入费算进"最多还亏多少"，于是持仓表那一行
        # 和资金条"未平仓风险 X / 上限 Y"加起来对不上（同一页两个数打架）。
        risk = (row.get("qty") * ((row.get("entry_px") or 0.0) - (row.get("stop") or 0.0))
                if row.get("qty") else 0.0)
        row["risk_amount"] = round(max(0.0, risk), 2)
        row["locked_profit"] = round(max(0.0, -risk), 2)
    last_eval = eval_rows(acc, open_rows)
    unreal_pct = (unrealized_pnl / positions_cost) if positions_cost else 0.0
    cash_now = last.get("cash") or 0.0
    # 净值（此刻）= 现金 + 持仓按最新收盘估值。和 final 差的就是"真卖掉才付"的
    # 卖出费+滑点，这个差必须在页面上说清楚（否则用户会以为账做错了）。
    equity = cash_now + positions_value
    for row in open_rows:                      # 占净值多少，要等净值算完
        row["risk_pct_equity"] = (round(row["risk_amount"] / equity * 100, 2)
                                  if equity else None)

    # 已落袋：只算真的卖出过的，排除 open_at_end 那种"期末按收盘估值"的伪成交
    closed = [t for t in acc["trades"] if t.get("reason") != "open_at_end"]
    realized_pnl = sum(t["net"] for t in closed)
    realized_wins = sum(1 for t in closed if t["net"] > 0)
    realized_losses = len(closed) - realized_wins
    realized_fees = sum(t.get("fees", 0.0) for t in closed)
    recent_trades = [_pnl_closed(t) for t in
                     sorted(closed, key=lambda t: t.get("exit_ts") or 0, reverse=True)[:20]]
    # 最近一笔买入：日志要写"花掉多少钱、止损在哪"，成交可能在同一拍就被止损掉，
    # 所以不能从"当前持仓"里找，得从成交记录里取。
    def _entry_row(e):
        notional = e.get("notional") or (e.get("qty", 0.0) * e.get("px", 0.0))
        fee = e.get("fee")
        if fee is None:
            fee = costs.fee(notional)
        return {"symbol": e.get("symbol"), "ts": e.get("ts"),
                "entry_px": e.get("px"), "qty": e.get("qty"),
                "notional": notional, "fee": fee,
                "spend": notional + fee, "stop": e.get("stop"),
                # 信号编号：页面第 6 段要说清"这一笔是哪个信号成的"
                "signal_id": e.get("signal_id")}
    # 最近 20 笔买入（新→旧）。日志要写"这一笔花了多少"，一拍里可能有两个标的
    # 同时成交，只留"最后一笔"会让另一条日志退化成没有数字的占位话。
    recent_entries = [_entry_row(e) for e in
                      sorted(acc.get("entries") or [],
                             key=lambda x: x.get("ts") or 0, reverse=True)[:20]]
    last_entry = recent_entries[0] if recent_entries else None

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
        # 风控参数原样给页面（百分数），页面直接显示，不自己算
        "policy": policy_mod.summary(policy) if policy is not None else None,
        "policy_raw": dict(policy) if policy is not None else None,
        # 现金缓冲：净值的百分之几还是现金。risk 模式下这就是"永远有钱"那条线
        "cash_buffer_pct": round((cash_now / equity * 100), 2) if equity else None,
        # 组合级未平仓风险（v1.18 第 2 步）：全部持仓真打到止损合计亏多少 / 上限多少。
        # 页面资金条那一格直接读这两个数，不自己把 risk_amount 加一遍 —— 页面不算账。
        "open_risk": round(acc.get("open_risk") or 0.0, 2),
        "open_risk_cap": round(acc.get("open_risk_cap") or 0.0, 2),
        # 含预占：持仓已用 + 排队中预占（下一根开盘才成交的单）。页面照着这三个数说。
        "open_risk_held": round(acc.get("open_risk_held") or 0.0, 2),
        "open_risk_pending": round(acc.get("open_risk_pending") or 0.0, 2),
        "open_risk_parts": {
            "held": round(acc.get("open_risk_held") or 0.0, 2),
            "pending": round(acc.get("open_risk_pending") or 0.0, 2),
            "total": round(acc.get("open_risk") or 0.0, 2)},
        # 上限是"最近一拍净值 × 比例"，净值涨跌会让上限跟着动。
        # 所以页面上出现 open_risk > open_risk_cap 时，是估值变了，不是下单超限；
        # 页面文案照这句说，别自己编。
        "open_risk_cap_note": "上限按最近一拍净值算，净值跌了上限会跟着变小",
        "adds": len(acc.get("adds") or []),
        "open_at_end": m["open_at_end"],
        "equity": eq,
        "holding": last.get("symbols") or [],
        "cash": round(last.get("cash") or 0.0, 2),
        "last_ts": last.get("ts"),
        "by_symbol": by_symbol,
        "blocks": len(acc["blocks"]), "signals": len(acc["signals"]),
        "scanned": acc["scanned"],
        # ---- 交易损益：把"钱去哪了"拆成五块，页面照这五块显示 ----
        # cash（可用）+ positions_value（持仓市值） = equity_now（此刻净值）。
        # 注意：`equity` 这个键早就被"净值曲线"占着（[[ts, 值], ...]），
        # 同一份 JSON 里不能再叫一次，否则曲线变成一个小数、整页画不出来。
        "equity_now": round(equity, 2),
        "positions_value": round(positions_value, 2),
        "unrealized_pnl": round(unrealized_pnl, 2),
        "unrealized_pct": unreal_pct,
        "open_positions": open_rows,
        "realized_pnl": round(realized_pnl, 2),
        "realized_count": len(closed),
        "realized_wins": realized_wins,
        "realized_losses": realized_losses,
        "realized_win_rate": (realized_wins / len(closed)) if closed else 0.0,
        "realized_fees": round(realized_fees, 2),
        "recent_trades": recent_trades,
        "recent_entries": recent_entries,
        "last_entry": last_entry,
        "last_eval": last_eval,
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
                  books=None, regime_symbol="BTCUSDT", sizing=None,
                  with_account=True, ledger=None, policy=None, paused_at=None,
                  manual_close_at=None):
    strat = strategies.load(strategy_name)
    # 定仓口径必须从 policy 里捞出来，不能等调用方传：
    # run.py 只传 policy（sizing 写在 policy 里），漏传就成了 None → screen() 按 equal 判，
    # 于是账户在按风险定仓、焦点卡却在用"等额分仓"的口径说"没给止损距离就不开仓"。
    eff_sizing = sizing or (policy or {}).get("sizing") or "equal"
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
            one = build_account(bars_by_symbol, name, initial, sizing=eff_sizing,
                                order=list(bars_by_symbol),
                                ledger=ledger if name == strategy_name else None,
                                policy=policy,
                                # v1.20：暂停只作用于账户那本；单标的明细是"各 10,000 的
                                # 平行宇宙"，不受手动开关影响（它本来就不代表能花的钱）。
                                paused_at=paused_at,
                                manual_close_at=manual_close_at)
            if one:
                accounts[name] = one
    runs = {}
    for name in needed:
        strat_name = strategies.load(name)
        for sym, bars in bars_by_symbol.items():
            if bars:
                runs[(name, sym)] = engine.run(bars, strat_name, initial, symbol=sym)
    # 账户视角的最后一拍：页面的"第 1–4 步"和日志事件只认它。
    # 单标的回测只提供曲线与成交明细，它的持仓状态不许再冒充账户持仓。
    eval_by_sym = ((accounts.get(strategy_name) or {}).get("last_eval") or {})
    symbols = {}
    for sym, bars in bars_by_symbol.items():
        if not bars:
            continue
        symbols[sym] = build_symbol(bars, strategy_name, initial, sym,
                                    runs.get((strategy_name, sym)), sizing=eff_sizing,
                                    live_eval=eval_by_sym.get(sym), timeframe=timeframe)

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
