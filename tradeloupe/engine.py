"""撮合引擎与统计：与策略无关，被回测脚本和 live runner 共用。

逻辑与 v0.2 完全一致（未改统计口径），只是从 scripts/backtest.py 搬进来，
好让 run.py 能从同一个引擎算快照。
"""
from __future__ import annotations


import math
from datetime import datetime, timezone

from . import costs, policy as policy_mod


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
SCREEN_LIMITS = ("只做多、1x、不加杠杆；没有日亏停机；没有按波动率调仓。"
                 "买多少由仓位层按「每笔最多亏多少」算，见 account.policy。")


def _finite(x, default=None):
    """把可选数字收干净：None / 非数字 / NaN / inf 一律当"没给"。

    NaN 最阴的地方是它跟谁比都不大不小（NaN <= 0 是 False），
    直接拿去做除法或比较会把仓位算成 0 或者无穷大。
    """
    if x is None or isinstance(x, bool):
        return default
    try:
        v = float(x)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(v):
        return default
    return v


def screen(decision, has_position, sizing="equal"):
    """能不能买：返回 (ok, code, text)。ok=False 且 code 为空表示"这根没出信号"。

    规则按顺序：已经有仓位 -> 拦。**加仓不在这里判**：加仓只认显式的 d.add，
    由 step() 里的 _plan_add 管（v1.17a 起）。持仓时只说 enter 就是"我还想买"，
    按老口径拦下，绝不偷偷变成加仓。
    没给止损距离 -> equal/full 拦（不知道最坏亏多少就不开仓）；
    risk 模式下放行但只给"单仓上限的一半"，并在成交记录里写明为什么。

    这条分流必须留在这里：页面第 3 步的"通过 / 拦下"读的就是这个函数的返回值。
    """
    if not decision.enter:
        return False, "", ""
    if has_position:
        return False, "already_in_position", BLOCK_TEXT["already_in_position"]
    if not decision.stop_distance and sizing != "risk":
        return False, "no_stop_distance", BLOCK_TEXT["no_stop_distance"]
    return True, "", ""


def run(bars, strat, initial=10_000.0, symbol=None):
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
                # 快照里"浮动盈亏 = 市值 − 成本"要用这两个；缺了它就静悄悄算成 0.00%
                "qty": pos["qty"], "entry_fee": pos["entry_fee"],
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
                "qty": pos["qty"], "entry_fee": pos["entry_fee"],
                "reason_text": "触发止损",
                "slippage": pos["qty"] * (pos["entry_px"] - pos["entry_raw"])
                            + pos["qty"] * (pos["stop"] - costs.sell_fill(pos["stop"])),
                "upper": pos.get("upper"), "atr": pos.get("atr"),
            })
            pos = None

        # 3) 收盘后问策略
        # 单标的这一路也要把真实牌桌递进去（大脑看的是现金与持仓，不是"这一根怎么看"）：
        # 少了这一步，单标的预演时大脑永远以为空仓，平仓判断会被恒拒。
        _live = getattr(getattr(strat, "session", None), "set_live", None)
        if _live is not None:
            sym_name = symbol or getattr(strat, "_sym", None) or "?"
            eq = cash + (pos["qty"] * b["close"] if pos else 0.0)
            _live(cash=cash, equity=eq,
                  positions=({sym_name: pos} if pos else {}),
                  max_positions=1, sizing="full")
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
            "qty": pos["qty"], "entry_fee": pos["entry_fee"],
            "reason_text": "样本结束时仍持仓，按收盘价估值",
            "slippage": pos["qty"] * (pos["entry_px"] - pos["entry_raw"])
                        + pos["qty"] * (last["close"] - costs.sell_fill(last["close"])),
            "upper": pos.get("upper"), "atr": pos.get("atr"),
            # 这笔只是"按收盘估值"，不是成交；但止损价要带上 ——
            # 页面和扫描行靠它说"这根有没有止损线"，丢了就会说成"没给止损线"。
            "stop": pos.get("stop"),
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
# 这两个不是 screen() 的规则，是排单层的结局：BLOCK_TEXT 是"规则允许不允许"，
# 这里是"排上了但没走到成交"。分开存，页面的规则表才不会凭空多出两条。
# 同一个拦截码在成交那一步的说法不同：那里算出来的是"还能开多少钱的仓位"，
# 排单那一步算出来的是"还剩多少风险额度"。两个数不同量纲，不能共用一句模板
# （共用会写出"还能开 12 元的仓位"这种话）。拦截码仍只有一个：open_risk_full。
OPEN_RISK_FULL_ORDER_TEXT = ("持仓风险已用 {held:,.2f} 元、排队中预占 {pending:,.2f} 元"
                             "（上限 {cap:,.2f} 元），这单最多还能开 {room:,.2f} 元的仓位")

PIPELINE_BLOCK_TEXT = {
    "slot_taken": SLOT_BLOCK_TEXT,
    "nothing_to_add": ("说了加仓，可这个标的现在没有仓位 —— 没有仓可加；"
                       "要开新仓请说买（enter）"),
    "too_small": ("按风险算下来这笔只有 {x:,.0f} 元（低于净值的 {y:g}%），"
                  "下下去手续费就吃掉一截，这次不买"),
    "duplicate": "这个标的已经有一张待成交的单，这一拍的同向信号不再重复下单",
    "open_risk_full": ("持仓风险已用 {held:,.2f} 元、排队中预占 {pending:,.2f} 元"
                       "（上限 {cap:,.2f} 元），这一单排不进去"),
    "no_bar": "排了单，但下一拍这个标的没有 K 线，单子作废",
    "pending_at_end": "样本结束时这张单还挂着，等不到下一根开盘，没法成交",
    # v1.20 手动控制
    "paused": ("账户暂停中：这一拍不自动买、也不自动卖，这张上一拍排下的单作废"
               "（恢复交易后要等下一根收盘重新出信号）"),
    "manual_cooldown": "刚手动平过这个标的，冷却期内不自动开仓（下一拍恢复）",
    "manual_close_cancel": "用户手动平仓，这张排队单随之作废",
    "manual_close_stale": ("手动平仓没执行：账本里冻结的数量和现在的持仓对不上"
                           "（这一拍它另有成交），这一条留痕不动钱"),
}


def _trade_row(pos, exit_ts, exit_px, bars_held, net, reason, reason_text, sell_px_raw,
               qty=None, fee=None):
    """一行成交明细。

    `qty`/`fee` 是**冻结值**（手动平仓：用户点下那一刻的数量与费用）。传进来就必须
    成为唯一来源 —— 再拿 `pos["qty"]` 和 `costs.fee(proceeds)` 重算一遍，就会
    「net 用了冻结费、fees 用了重算费」，一笔成交两个口径（ZCode seq622 P2）。
    """
    q = float(pos["qty"] if qty is None else qty)
    proceeds = q * exit_px
    fees = pos["entry_fee"] + (costs.fee(proceeds) if fee is None else float(fee))
    return {
        "symbol": pos["symbol"], "strategy": pos.get("strategy"),
        "signal_id": pos.get("signal_id"),
        "entry_ts": pos["entry_ts"], "entry_px": pos["entry_px"],
        "exit_ts": exit_ts, "exit_px": exit_px, "bars": bars_held,
        "qty": q, "entry_fee": pos["entry_fee"],
        "notional": q * pos["entry_px"],
        "gross": q * (sell_px_raw - pos["entry_raw"]),
        "fees": fees,
        "net": net, "reason": reason,
        "reason_text": reason_text,
        "slippage": q * (pos["entry_px"] - pos["entry_raw"])
                    + q * (sell_px_raw - exit_px),
        # 这个仓位是几笔买进来的（开仓 + 加仓）：账本按笔写，不然唯一键会撞车
        "legs": list(pos.get("legs") or []),
        "upper": pos.get("upper"), "atr": pos.get("atr"),
    }


class PortfolioPipeline:
    """一条链：喂"一拍"进去，吐事件出来。回测和运行共用这一份状态机。

    回测 = 按时间顺序把历史每一拍喂完；运行 = 每 4 小时喂一拍。
    两者**只有喂的速度不同**，状态转移和记账是同一段代码 ——
    这是"回测说的和实盘做的是同一件事"的唯一保证。
    以前 run() 和 build_payload() 是两套代码，于是出现过"页面说 BTC、账本按各标的"。

    每一拍做四件事（顺序不能换）：
      1. 执行上一拍收盘定下的动作（本拍开盘成交）
      2. 查盘中持仓的止损
      3. 收盘后问策略（每个标的一次）
      4. 排下一拍的订单 + 记一条账户净值
    """

    def __init__(self, bars_by_symbol, make_strategy, initial=10_000.0,
                 order=None, sizing=None, policy=None, paused_at=None,
                 manual_close_at=None):
        # 处理顺序**固定按 symbol 排序**：同一批标的、同样的 K 线，换个传入顺序
        # 不能让账本变样（run_id 里没有顺序，两次不同结果会直接对账不平）。
        # 用户改观察池顺序只该改页面显示，不该改"谁先拿到风险额度"。
        syms = sorted(s for s in (order or list(bars_by_symbol)) if bars_by_symbol.get(s))
        if not syms:
            raise ValueError("没有可跑的标的")
        self.bars = bars_by_symbol
        self.syms = syms
        # 不传 policy = 老口径（equal，被现有回测与测试直接依赖）；
        # 传了 policy 就以它的 sizing 为准，run.py 永远走这条。
        self.pol = policy_mod.as_fractions(policy)
        self.sizing = sizing or (self.pol["sizing"] if policy is not None else "equal")
        self.initial = initial
        if self.sizing == "full":
            self.budget = initial
            self.max_positions = 1
        elif self.sizing == "risk":
            self.budget = initial / len(syms)     # 只作展示参考，真实下单看风险预算
            self.max_positions = self.pol["max_positions"] or len(syms)
        else:
            self.budget = initial / len(syms)
            self.max_positions = len(syms)
        # v1.20：这一拍是否处于"暂停"（callable(bar_ts) -> bool）。None = 从没暂停过。
        # 暂停 = 不自动买、不自动卖（含止损），扫描/估值/净值照常 —— 见 docs/v1.20。
        self.paused_at = paused_at
        # v1.20b：用户手动平仓的**已固化成交价**。callable(bar_ts) -> {symbol: {"px":..}}。
        # 价格是点下按钮那一刻记账的，这里照抄、**不再叠一次滑点**（leader seq591 第 3 条）：
        # 每次重放都重新加滑点，同一个动作会一次比一次"卖得便宜"，账本对不上。
        self.manual_close_at = manual_close_at
        # 手动平仓后的冷却：symbol -> 平仓那一拍的下标。下一拍整拍不自动开仓（已拍：冷却 1 拍）。
        self._cooldown_from = {}
        self.pending_add = {}                    # 加仓单：下一拍开盘成交
        self.adds_log = []
        self._last_eq = initial                  # 上一次记账时的净值（不含本拍）
        self._last_expo = 0.0                    # 上一次记账时的持仓市值

        # 每标的必须是独立策略实例：策略把状态（这根属于哪个制度/谁的仓）存在自己身上
        self.strats, self.caches = {}, {}
        for s in syms:
            self.strats[s] = make_strategy()
            self.caches[s] = self.strats[s].prepare(bars_by_symbol[s])
        self.index = {s: {b["ts"]: i for i, b in enumerate(bars_by_symbol[s])} for s in syms}

        self.cash = initial
        self.pos = {}                       # sym -> 仓位
        self.pending_buy, self.pending_sell = {}, {}
        self.trades, self.equity, self.entries = [], [], []
        self.signals, self.blocks = [], []
        # 每个标的"账户视角的最后一拍判断"：页面第 1–4 步与日志事件只许读它。
        # 以前那几处读的是单标的独立回测（各 10,000 的平行宇宙），于是账户里没买
        # 的标的会说"已经有这笔仓位" —— 账户对、日志错，用户一眼就看出来。
        self.last_eval = {}
        # 最近一次 _plan_spend 的金额算式（六项数值 + 瓶颈项）。排单时抄进 last_eval，
        # 页面「这一拍」第 5 段据此念"为什么只买了这么点"，而不是让前端自己再算一遍。
        self._last_spend = None
        self.scanned = self.scanned_ready = 0
        self.seq = 0                        # 事件序号（给信号发身份证用）

    # ---- 内部 ----
    def _close(self, sym, ts, px, i, reason, reason_text, px_raw,
               qty=None, fee=None):
        """平掉一个仓。手动平仓会把**当时冻结的数量与费用**传进来照抄，
        重放时不再拿当前持仓和成本表重算（否则并发/新 bar 下账与页面会打架）。"""
        p = self.pos.pop(sym)
        q = float(p["qty"] if qty is None else qty)
        proceeds = q * px
        after_fee = proceeds - (costs.fee(proceeds) if fee is None else float(fee))
        self.cash += after_fee
        # 这笔的净盈亏 = 到手现金 - 当初投进去的钱，与其他持仓无关
        t = _trade_row(p, ts, px, i - p["entry_i"], after_fee - p["cash_before"],
                       reason, reason_text, px_raw, qty=qty, fee=fee)
        self.trades.append(t)
        return t

    def _bar_index_at(self, sym, ts):
        """该标的最接近 `ts` 的那根 K 线下标（<= ts）。缺这根就往前找最后一根。"""
        i = self.index[sym].get(ts)
        if i is not None:
            return i
        bars = self.bars[sym]
        if not bars or bars[0]["ts"] > ts:
            return None
        lo, hi = 0, len(bars) - 1
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if bars[mid]["ts"] <= ts:
                lo = mid
            else:
                hi = mid - 1
        return lo

    def _mark_eval(self, sym, outcome, code=None, text=None):
        """补/改这个标的最后一拍的结局（第 4 步排单之后才知道的那些）。"""
        ev = self.last_eval.get(sym)
        if not ev:
            return
        ev["outcome"] = outcome
        if code is not None:
            ev["block_code"] = code
        if text is not None:
            ev["block_text"] = text
        if outcome == "pending_buy":
            ev["ok"] = True
            ev["block_code"] = None
            ev["block_text"] = None
        if outcome == "manual_close":
            # 真成交：仓位已经平掉，必须回写成空仓，否则页面「持仓」和账户「空仓」同时出现。
            ev["held"] = False
            ev["exit"] = False
            ev["addable"] = False
        elif outcome in ("manual_close_cancel", "manual_close_stale"):
            # 这两种都是**没平掉**：cancel = 账上本来就没这个仓（按 self.pos 回写），
            # stale = 仓位还在、只是冻结数量对不上。一律置 False 会让持仓凭空消失
            # （ZCode seq637 P2-2）—— 只有真成交才许清仓。
            ev["held"] = sym in self.pos
            ev["addable"] = False

    def _signal(self, **kw):
        self.seq += 1
        kw["id"] = self.seq
        self.signals.append(kw)
        return kw

    # ---- 买多少：全项目只有这一处算金额 ----
    def risk_block(self, equity=None):
        """给大脑看的"系统最多让它亏多少"：数字全来自 policy，不让它自己算。

        为什么要给这段：大脑只知道 `sizing=risk` 时，会把"这个信号很好"当成
        "该重仓"；它不知道每笔只 1%、单仓 20%、组合未平仓风险 5%。
        告诉它边界，它给的判断才不会和风控打架（打起来永远是风控赢，白问一次）。
        """
        pol = self.pol
        eq = self._last_eq if equity is None else equity
        parts = self.open_risk_parts()
        return {
            "sizing": self.sizing,
            "risk_pct": round(pol.get("risk", 0.0) * 100.0, 3),
            "max_position_pct": round(pol.get("max_position", 0.0) * 100.0, 3),
            "max_total_exposure_pct": round(pol.get("max_exposure", 0.0) * 100.0, 3),
            "max_open_risk_pct": round(pol.get("max_open_risk", 0.0) * 100.0, 3),
            "max_positions": self.max_positions,
            "max_adds": pol.get("max_adds"),
            "min_order_pct": round(pol.get("min_order", 0.0) * 100.0, 3),
            "open_risk": round(parts["total"], 2),
            "open_risk_held": round(parts["held"], 2),
            "open_risk_pending": round(parts["pending"], 2),
            "open_risk_cap": round((eq or 0.0) * pol.get("max_open_risk", 0.0), 2),
        }

    def recent_closed(self, n=5):
        """最近 n 笔**真平仓**，**按平仓时间倒序**（最新一笔在最前面）。

        `open_at_end` 是 `finish()` 记的期末伪成交（把那根还没平的多单按收盘价
        强行结算，只为算出期末净值），它不是"我平了仓"，绝不能混进记忆里 ——
        否则大脑会以为自己刚离场，下一拍接着想卖。

        倒序是"最近 5 笔"这个说法的本意：大脑先读到的是刚发生的事，
        而不是五天前那笔。`self.trades` 本身是时间正序（成交发生的顺序）。
        """
        if n is None or int(n) <= 0:
            return []          # `closed[-0:]` 是整个列表 —— 要 0 笔就得直接空手回去
        n = int(n)
        out = []
        closed = [t for t in self.trades if (t.get("reason") or "") != "open_at_end"]
        closed.sort(key=lambda t: t.get("exit_ts") or 0)
        for t in closed[-n:][::-1]:
            out.append({"symbol": t.get("symbol"),
                        "entry_ts": t.get("entry_ts"), "entry_px": t.get("entry_px"),
                        "exit_ts": t.get("exit_ts"), "exit_px": t.get("exit_px"),
                        "net": round(t.get("net") or 0.0, 2),
                        "reason": t.get("reason") or "",
                        "reason_text": t.get("reason_text") or ""})
        return out

    def open_risk_used(self):
        """组合级已用风险：持仓的 risk_amount 之和 **加上** 已排队待成交单的预占。

        为什么要算预占：一拍里 A 排了单、B 也排了单，两张单都要到下一根开盘才成交。
        只看持仓的话，B 排队时看到的额度还是"空的"，两拍之间可以反复排 —— 一成交就击穿上限。
        """
        return self.open_risk_parts()["total"]

    def open_risk_parts(self):
        """组合风险的三个数：持仓已用 / 排队预占 / 合计。文案要分开说，不能混成一个数。"""
        held = 0.0
        for p in self.pos.values():
            held += max(0.0, p["qty"] * (p["entry_px"] - p["stop"]))
        pending = 0.0
        for pb in self.pending_buy.values():
            pending += pb.get("risk_reserve") or 0.0
        for pa in self.pending_add.values():
            pending += pa.get("risk_reserve") or 0.0
        return {"held": held, "pending": pending, "total": held + pending}

    def _reserve_block(self, sym, kind, px=None, pb=None):
        """排单前问一句：这张单要预占的风险还塞得进组合级上限吗？

        排队时就要拦。只看"持仓已用"的话，同一拍排 6 张单、每张都以为额度是空的，
        下一根开盘一成交就击穿上限 —— 用户看到的是"规则说 5%，账上 6%"。
        """
        # 金额算式只能属于"这一单"：先把上一单的旧值抹掉，免得等额/全押这两条
        # 不走 _plan_spend 的路径把别人的 breakdown 挂到自己头上（ZCode 复检 P1）。
        self._last_spend = None
        if self.sizing != "risk":
            # 等额/全押没有组合风险额度要问，但"这一单买多少钱"仍要算出来给页面念，
            # 所以照样过一遍 _plan_spend（它只记算式、不改账；坏价格/坏止损在那里
            # 会返回不给算式的普通拦截，那两条是明确的例外，见 docs）。
            if px is not None and pb is not None:
                self._plan_spend(sym, px, pb)
            return None
        reserve, plan_block = self._reserve_plan(sym, kind, px=px, pb=pb)
        if plan_block:
            # 这单按当前额度本来就下不了（可能被缩到 0、或低于最小下单额）：
            # 直接把计划层的理由报上去，比"预占 0 就放行"诚实。
            # 计划层如果带了金额算式就一起带上去（页面第 5b 段要念"本来能买多少"）。
            return plan_block
        cap_open = self._last_eq * self.pol.get("max_open_risk", 0.05)
        parts = self.open_risk_parts()
        if parts["total"] + reserve <= cap_open + 1e-9:
            return None
        return {"code": "open_risk_full",
                "text": PIPELINE_BLOCK_TEXT["open_risk_full"].format(
                    held=parts["held"], pending=parts["pending"], cap=cap_open)}

    def _reserve_for(self, sym, kind, px=None, pb=None):
        """只要数字（排队时写进 pending 的 risk_reserve）。要一并拿到"下不下得了"用 _reserve_plan。"""
        return self._reserve_plan(sym, kind, px=px, pb=pb)[0]

    def _reserve_plan(self, sym, kind, px=None, pb=None):
        """排队时预占多少风险：按**这笔实际要花的钱**折算，不是按满额预算。

        以前开新仓一律预占"整笔 1% 预算"。单仓上限 1%、止损 10% 时，实际只买 100 元、
        真实风险约 10 元，却占掉 100 元额度 —— 同一拍 6 个标的，前 5 个真实风险
        只有 50 元（上限 500），第 6 个却被"已用 500 元"假拦。
        用户看到的是"规则说 5%，账上 3%"，比不拦更让人不信。

        现在：先按这笔的计划金额算一遍（不看组合额度，免得自己占自己），
        预占 = 数量 ×（买入价 − 止损价） = spend ÷ (1+费率) × 止损距离占比。
        """
        if self.sizing != "risk":
            return 0.0, None
        eq = self._last_eq
        budget = eq * self.pol["risk"]
        px = _finite(px, 0.0) or 0.0
        if pb is None or px <= 0:
            # 拿不到价格/计划（老调用点、测试）：退回保守口径，宁可多占也不少占
            held = self.pos.get(sym)
            if kind == "add" and held:
                used = max(0.0, held["qty"] * (held["entry_px"] - held["stop"]))
                return max(0.0, budget - used), None
            return max(0.0, budget), None
        # use_open_risk=True：按"组合额度还允许的规模"算预占。这一单此刻还没进
        # pending（调用点先问预占、后排队），所以不存在自己占自己的问题；反过来用
        # False 会按满额预算预占，碰上限就报"这一单排不进去"，而它本来缩一缩就能开。
        spend, _note, block, stop_dist = self._plan_spend(sym, px, pb,
                                                          use_open_risk=True)
        if block:
            # 计划层已经给出理由（组合额度用满 / 缩到低于最小单 / 坏价格 …）
            return 0.0, block
        if spend <= 0:
            return 0.0, None              # 这单本身就下不了，不必占额度
        risk = spend / (1 + costs.FEE_RATE) * (max(0.0, stop_dist) / px)
        if kind == "add":
            held = self.pos.get(sym)
            used = (max(0.0, held["qty"] * (held["entry_px"] - held["stop"]))
                    if held else 0.0)
            risk = min(risk, max(0.0, budget - used))
        return min(risk, max(0.0, budget)), None

    def _plan_spend(self, sym, px, pb, use_open_risk=True):
        """这一笔该花多少钱。返回 (spend, note, block, stop_dist)；
        block 非 None（`{"code","text"}`）＝不下单，code 是信号终态用的拦截码；
        stop_dist 是这一步实际采用的止损距离
        （策略没给就按风险预算反推一条，不留裸奔的仓位）。

        spend 是**现金流出**（名义额 + 买入手续费），和 engine 原来的口径一致：
        qty = spend / (px * (1+fee))。

        risk 模式的三条上限，任何一条都可能把单子压小：
        - 单笔风险：能亏的钱 ÷ 止损距离占比 → 名义额；
        - 单仓上限：净值 × max_position（加仓时先扣掉这个标的已经占的市值）；
        - 总敞口上限：净值 × max_exposure − 现有持仓市值（剩下的就是现金缓冲）。
        三个取小，再和现金取小。低于"净值 × min_order"就不下单 ——
        几百块的碎单，手续费和滑点会把这点优势全吃掉。
        """
        # 价格先过一遍有限性检查：equal / full 以前直接返回，0 会 ZeroDivisionError、
        # NaN 会算出 qty=nan 的仓位，坏数据就这么漏进了账本。
        self._last_spend = None
        px = _finite(px, 0.0) or 0.0
        if px <= 0:
            return 0.0, None, {"code": "too_small",
                               "text": "这一拍没有可用价格（收到的价格是空值/坏值），不下单"}, 0.0
        if self.sizing == "full":
            self._last_spend = {"sizing": "full", "want": self.cash, "room_pos": None,
                                "room_total": None, "room_open": None,
                                "room_risk": None, "room_cash": self.cash,
                                "spend": self.cash, "binding": "cash"}
            return self.cash, None, None, (_finite(pb.get("stop_distance"), 0.0) or 0.0)
        if self.sizing == "equal":
            amt = min(self.budget, self.cash)
            self._last_spend = {"sizing": "equal", "want": self.budget, "room_pos": None,
                                "room_total": None, "room_open": None,
                                "room_risk": None, "room_cash": self.cash,
                                "spend": amt,
                                "binding": "cash" if self.cash <= self.budget else "want"}
            return amt, None, None, (_finite(pb.get("stop_distance"), 0.0) or 0.0)

        pol, eq = self.pol, self._last_eq
        cap = eq * pol["max_position"]
        held = self.pos.get(sym)
        if px <= 0:
            # 第三项必须是 {"code","text"}：13d803b 起调用方读 block["code"]，
            # 这里回字符串会直接 TypeError（坏价格不是"没数据"，是"数据坏了"）。
            return 0.0, None, {"code": "too_small",
                               "text": "这一拍没有可用价格（收到的价格是空值/坏值），不下单"}, 0.0
        # 止损距离先过一遍 _finite：NaN/inf 会让下面的比较全部失效（NaN <= 0 是 False），
        # 于是"坏止损"被当成"好止损"拿去算仓位。
        if held and pb.get("add"):
            # 加仓这一笔真正对着的止损是仓位**现在**的止损，不是策略新报的那个距离。
            # 用 px − stop 才能回答"这仓位再买一点，止损打掉总共亏多少"。
            stop_dist = max(0.0, px - _finite(held.get("stop"), 0.0))
        else:
            stop_dist = _finite(pb.get("stop_distance"), 0.0) or 0.0
        implied = 0.0
        if stop_dist <= 0 or stop_dist >= px:
            # 没给（或给了个不合理的）止损线：只给单仓上限的一半，绝不按满额买
            cap *= 0.5
            want = cap
            # 没有策略给的止损线，就自己按风险预算反推一条：
            # 名义额 = 单仓上限一半时，止损距离 = 风险额 / 名义额 × 价格。
            # 这样"没给止损线"也不是裸奔，最多还是亏 risk_pct。
            implied = (px * (eq * pol["risk"]) / want) if want > 0 else 0.0
            note = ("没给止损线：按单仓上限的一半下单（最多 %.0f 元，"
                    "止损自动放在 −%.1f%%）" % (cap, implied / px * 100 if px else 0.0))
            # 关键一步：把反推出来的距离**真的换成** stop_dist。
            # 只算出来不赋值的话，返回的仍是"没给（0）"或者那个荒谬的大数，
            # 止损就变成 px（一开就止损）或者负数（账面风险 99% 净值）。
            stop_dist = implied
        else:
            risk_amt = eq * pol["risk"]
            want = risk_amt * px / stop_dist          # 名义额 = 风险额 ÷ 止损距离占比
            note = "按止损距离定仓：这根止损打到最多亏 %.2f 元" % (want * stop_dist / px)

        held_notional = (held["qty"] * px) if held else 0.0
        room_pos = max(0.0, cap - held_notional)
        room_total = max(0.0, eq * pol["max_exposure"] - self._last_expo)

        # 组合级未平仓风险（v1.18）：所有持仓的止损风险 + 已排队预占 ≤ 净值 × cap。
        # 这里的 room_open 是"这一单还能花多少钱"，与单仓/敞口/现金同一量纲后才能取 min：
        #   room_open_risk = eq×cap − 已用     （元，风险额）
        #   room_open      = room_open_risk ÷ 止损距离占比 = room_open_risk ÷ (stop_dist/px)
        cap_open = eq * pol.get("max_open_risk", 0.05)
        parts = self.open_risk_parts()
        used_open = parts["total"]
        room_open_risk = max(0.0, cap_open - used_open)
        # use_open_risk 决定要不要把"组合未平仓风险额度"也算进这笔能花多少。
        # 排单前的预占也用 True：那一单还没进 pending，不存在自己占自己；
        # 反而只有 True 才能让预占与实际下单规模一致（否则预占按满额算，假拦）。
        room_open = ((room_open_risk / stop_dist * px)
                     if (use_open_risk and stop_dist > 0) else None)

        # 加仓要算"这个标的累计还敢亏多少"，不能把 1% 预算再发一遍：
        # 加完若止损被打到，总亏损 = 总数量 ×（新成本 − 止损），必须仍然 ≤ 净值 × risk_pct。
        # 等价于 qty2 ≤ (eq×risk − qty×(entry−stop)) / (px − stop)；
        # 旧仓已经赚到止损在成本之上时这一项为负，自然放行更多。
        room_risk = None
        used_risk = 0.0
        if held and pb.get("add"):
            stop = held["stop"]
            used_risk = held["qty"] * (held["entry_px"] - stop)
            budget = eq * pol["risk"]
            if px <= stop:                    # 加仓价已在止损线下：加了立刻就得走
                return 0.0, note, {"code": "too_small",
                                   "text": ("加仓价 %.2f 已经在止损 %.2f 下面，"
                                            "这一笔加了就要止损" % (px, stop))}, stop_dist
            room_risk = max(0.0, budget - used_risk) / (px - stop) * px

        spend = min([x for x in (want, room_pos, room_total, room_risk, room_open,
                                 self.cash) if x is not None])
        # 金额算式（v1.19 A）：六项候选值 + 谁把这一单压小，一起记下来。
        # 口径照 `min` 的候选顺序取"第一项达到最小值的" —— 页面上就写这一项是瓶颈。
        # 只记数值，不存算式字符串（拍板：数值 + binding）。
        _cands = (("want", want), ("room_pos", room_pos), ("room_total", room_total),
                  ("room_risk", room_risk), ("room_open", room_open),
                  ("cash", self.cash))
        self._last_spend = {"sizing": self.sizing,
                            "want": round(want, 2),
                            "room_pos": None if room_pos is None else round(room_pos, 2),
                            "room_total": None if room_total is None else round(room_total, 2),
                            "room_risk": None if room_risk is None else round(room_risk, 2),
                            "room_open": None if room_open is None else round(room_open, 2),
                            "room_cash": round(self.cash, 2),
                            "spend": round(spend, 2),
                            "binding": next((k for k, v in _cands if v == spend), "want")}
        floor = eq * pol["min_order"]
        # 被拦单也要能回答"本来能买多少、规则只允许多少"（v1.19 patch）：
        # 六项数值已经在 self._last_spend 里了，原样挂到拦截码上，页面第 5b 段照念。
        def _blocked(code, text):
            return {"code": code, "text": text,
                    "spend_breakdown": dict(self._last_spend) if self._last_spend else None,
                    "wanted": round(want, 2), "allowed": round(spend, 2),
                    "floor": round(floor, 2)}

        if spend <= 0 and floor <= 0:
            # min_order_pct=0 时 floor 也是 0，"0 < 0" 不成立 → 会拿 0 元去排单，
            # 生成一个 qty=0 的空仓位。零金额根本不是一笔订单。
            # 只在 floor 也是 0 时走这条：floor>0 时让下面的分支去说
            # "到了单仓/总敞口上限"，那句才是有用的原因。
            return 0.0, note, _blocked(
                "too_small",
                PIPELINE_BLOCK_TEXT["too_small"].format(
                    x=spend, y=pol["min_order"] * 100)), stop_dist
        if spend < floor:
            if (room_open is not None and room_open <= floor and want >= floor
                    and (room_open <= room_pos or room_open <= room_total
                         or room_risk is None or room_open <= room_risk)):
                # 组合级额度是这一单的瓶颈：说清"已经用掉多少、还剩多少"，
                # 而不是笼统说"太小了"—— 用户会以为是自己参数设小了。
                return 0.0, note, _blocked(
                    "open_risk_full",
                    OPEN_RISK_FULL_ORDER_TEXT.format(
                        held=parts["held"], pending=parts["pending"],
                        cap=cap_open, room=room_open)
                    + "（按预算本来能买 %.2f 元，规则只允许 %.2f 元）" % (want, spend)), stop_dist
            if room_risk is not None and room_risk <= floor and want >= floor:
                text = ("加这笔会让止损总亏超过预算（限额 %.2f 元，这个标的已经用掉 %.2f 元），"
                        "只能加到 %.2f 元的仓位" % (eq * pol["risk"], used_risk, room_risk))
            elif want >= floor and (room_pos <= floor or room_total <= floor):
                text = ("这个标的已经到上限（单仓 %g%% / 总敞口 %g%%，现金至少留 %g%%），"
                        "再买就破规则了" % (pol["max_position"] * 100,
                                          pol["max_exposure"] * 100,
                                          100 - pol["max_exposure"] * 100))
            else:
                text = PIPELINE_BLOCK_TEXT["too_small"].format(
                    x=spend, y=pol["min_order"] * 100)
            # 加仓/单仓/碎单三种拦截都补一句"本来能买多少、只允许多少"，
            # 否则用户只看到"太小了"，以为是参数设小了（其实是被上限压的）。
            text = text + "（按预算本来能买 %.2f 元，规则只允许 %.2f 元）" % (want, spend)
            return 0.0, note, _blocked("too_small", text), stop_dist
        # 走到这里说明 stop_dist 是合法距离（0 < stop_dist < px）；
        # "没给/给了个荒谬距离"那两种都在上面用 implied 换掉了 ——
        # 曾经这里写 stop_dist if stop_dist > 0 else implied，
        # 于是 stop_distance=1000、价 100 时把 1000 当距离带出去，止损变 -899.98。
        return spend, note, None, stop_dist

    def _plan_add(self, sym, d, px_now):
        """能不能给这个仓位加仓。只回答规则，不管钱（钱还是 _plan_spend 算）。

        硬护栏（缺一条都不加）：
        - 这笔正在赚（现价 > 成本）；
        - 止损已经抬到成本价之上（真打到止损也是赚的，不是"摊平"）；
        - 加的次数还没到上限。
        """
        p = self.pos[sym]
        px_now = _finite(px_now, 0.0) or 0.0
        if px_now <= 0:
            return False, "这一拍没有可用价格，不加仓"
        if int(p.get("adds") or 0) >= self.pol["max_adds"]:
            return False, "这个仓位已经加过 %d 次了（上限 %d 次），不再加" % (
                p.get("adds") or 0, self.pol["max_adds"])
        if px_now <= p["entry_px"]:
            return False, ("现在 %.2f 还在成本 %.2f 下面：亏损单不加仓（摊平只会让亏更多）"
                           % (px_now, p["entry_px"]))
        if p["stop"] <= p["entry_px"]:
            # 严格大于：止损正好压在成本上，打掉还要白付一遍手续费，那不叫"在成本之上"
            return False, ("止损还没抬到成本之上（%.2f ≤ %.2f）：先等它真过成本再加"
                           % (p["stop"], p["entry_px"]))
        # 加仓不再要策略另报一个止损距离：这一笔对着的止损就是本仓现在的止损
        # （见 _plan_spend），钱也按它算。新报的止损距离仍会被止损抬升逻辑采用。
        return True, ""

    # ---- 一拍 ----
    def step(self, ts):
        """推进一拍。返回这一拍产生的事件（成交/信号/拦截），供观察者消费。"""
        here = {s: self.index[s].get(ts) for s in self.syms}
        ev = {"ts": ts, "fills": [], "signals": [], "blocks": []}
        paused = bool(self.paused_at and self.paused_at(ts))

        # 0) 暂停（v1.20）：这一拍不自动买、不自动卖（含止损），但扫描/估值/净值照常。
        #    上一拍照样排下的单在这里作废 —— 撤单**必须留一条结局**，否则对应信号永远停在
        #    `new`，"信号数 = 成交 + 没成交"这个自检等式就破了。
        #    注意"暂停只作用于事件之后的拍"这条由 paused_at 的实现保证（见 store.paused_at）：
        #    用户按下暂停时，当前这一拍已经发生的成交不能被一次重算抹掉。
        if paused:
            for sym, ps in list(self.pending_sell.items()):
                self.pending_sell.pop(sym, None)
                blk = {"signal_id": None, "signal_ts": None, "symbol": sym,
                       "code": "paused", "text": PIPELINE_BLOCK_TEXT["paused"]}
                self.blocks.append(blk)
                ev["blocks"].append(blk)
                # 撤掉的卖单也要落到 last_eval：这个标的本拍可能没有 K 线（不重算 last_eval），
                # 不写就会让页面一直念着旧的那条 pending_sell（ZCode seq597 P3）。
                self._mark_eval(sym, "blocked", "paused", PIPELINE_BLOCK_TEXT["paused"])
            for sym, pb in list(self.pending_buy.items()):
                self.pending_buy.pop(sym, None)
                blk = {"signal_id": pb.get("signal_id"), "signal_ts": pb.get("signal_ts"),
                       "symbol": sym, "code": "paused",
                       "text": PIPELINE_BLOCK_TEXT["paused"]}
                self.blocks.append(blk)
                ev["blocks"].append(blk)
                self._mark_eval(sym, "blocked", "paused", PIPELINE_BLOCK_TEXT["paused"])
            for sym, pa in list(self.pending_add.items()):
                self.pending_add.pop(sym, None)
                blk = {"signal_id": pa.get("signal_id"), "signal_ts": pa.get("signal_ts"),
                       "symbol": sym, "code": "paused",
                       "text": PIPELINE_BLOCK_TEXT["paused"]}
                self.blocks.append(blk)
                ev["blocks"].append(blk)
                self._mark_eval(sym, "blocked", "paused", PIPELINE_BLOCK_TEXT["paused"])

        # 1) 执行上一拍收盘定下的动作（本拍开盘成交）
        #    暂停时上面已把三类单清空，这两段自然什么都不做（不用再套一层 if，少一处缩进风险）。
        for sym in list(self.pending_sell):
            i = here[sym]
            if i is None or sym not in self.pos:
                self.pending_sell.pop(sym, None)
                continue
            b = self.bars[sym][i]
            ps = self.pending_sell.pop(sym)
            ev["fills"].append(self._close(sym, b["ts"], costs.sell_fill(b["open"]), i,
                                           ps["code"], ps["text"], b["open"]))
        for sym in list(self.pending_buy):
            i = here[sym]
            if i is None:
                pb0 = self.pending_buy.pop(sym)
                blk = {"signal_id": pb0.get("signal_id"), "signal_ts": pb0["signal_ts"],
                       "symbol": sym, "code": "no_bar",
                       "text": PIPELINE_BLOCK_TEXT["no_bar"]}
                self.blocks.append(blk)
                ev["blocks"].append(blk)
                continue
            # 现金不够半个仓位就不开：硬买只会变成零碎仓，手续费占比失控。
            # risk 模式不看这条 —— 那里是"按风险算出来买多少"，看不看得上由 _plan_spend 判。
            cash_ok = True if self.sizing == "risk" else self.cash >= self.budget * 0.5
            if sym in self.pos or len(self.pos) >= self.max_positions or not cash_ok:
                blk = {"signal_ts": self.pending_buy[sym]["signal_ts"], "symbol": sym,
                       "code": "slot_taken", "text": SLOT_BLOCK_TEXT.format(n=1)}
                self.blocks.append(blk)
                ev["blocks"].append(blk)
                self.pending_buy.pop(sym, None)
                continue
            pb = self.pending_buy.pop(sym)
            b = self.bars[sym][i]
            px = costs.buy_fill(b["open"])
            spend, note, block, stop_dist = self._plan_spend(sym, px, pb)
            if block:
                blk = {"signal_id": pb.get("signal_id"), "signal_ts": pb["signal_ts"],
                       "symbol": sym, "code": block["code"], "text": block["text"]}
                self.blocks.append(blk)
                ev["blocks"].append(blk)
                continue
            qty = spend / (px * (1 + costs.FEE_RATE))
            self.cash -= spend
            self._last_expo += spend        # 同一拍里后面的标的要看到这笔已经占用的敞口
            self.pos[sym] = {"symbol": sym, "strategy": pb["strategy"], "qty": qty,
                             "entry_px": px, "entry_raw": b["open"], "entry_ts": b["ts"],
                             "entry_i": i, "stop": px - (stop_dist or 0.0),
                             "entry_fee": costs.fee(qty * px), "cash_before": spend,
                             "upper": pb["diag"].get("upper"), "atr": pb["diag"].get("atr"),
                             "signal_id": pb.get("signal_id"),
                             # 账本要按"每一笔买入"记账：加仓是另一笔成交，
                             # 把它并进一条聚合行会让 fills 的唯一键撞车（ZCode 实测 P0）
                             # 每条 leg 记住自己那个信号：加仓的成交不能顶着开仓的 signal_id
                             # 记账，否则 signals 里那条加仓信号永远停在 new（leader 实测）
                             "legs": [{"ts": b["ts"], "px": px, "qty": qty,
                                       "fee": costs.fee(qty * px), "add": False,
                                       "signal_id": pb.get("signal_id")}]}
            self.entries.append({"ts": b["ts"], "symbol": sym, "px": px, "qty": qty,
                                 "notional": qty * px, "fee": self.pos[sym]["entry_fee"],
                                 "stop": self.pos[sym]["stop"],
                                 "signal_id": pb.get("signal_id"),
                                 "signal_ts": pb.get("signal_ts"),
                                 "signal_close": pb.get("signal_close"),
                                 "signal_upper": pb.get("signal_upper"),
                                 # sizing_note / risk_amount：页面上写"这笔最多亏 X 元"
                                 "sizing_note": note,
                                 "risk_amount": max(0.0, qty * (px - self.pos[sym]["stop"])),
                                 "locked_profit": max(
                                     0.0, qty * (self.pos[sym]["stop"] - px))})

        # 1.5) 执行上一拍排下的加仓单（同样本拍开盘成交）
        for sym in list(self.pending_add):
            pa = self.pending_add.pop(sym)
            i = here[sym]
            if i is None:
                blk = {"signal_id": pa.get("signal_id"), "signal_ts": pa.get("signal_ts"),
                       "symbol": sym, "code": "no_bar", "text": PIPELINE_BLOCK_TEXT["no_bar"]}
                self.blocks.append(blk)
                ev["blocks"].append(blk)
                continue
            p = self.pos.get(sym)
            if p is None:
                # 这一拍里刚被止损掉了，加仓单自然作废 —— 但**必须留一条结局**：
                # 静默 continue 会让那条加仓信号永远停在 new，
                # "信号数 = 成交 + 没成交" 就对不上（leader 实测 hǐu 出的同族洞）。
                blk = {"signal_id": pa.get("signal_id"), "signal_ts": pa.get("signal_ts"),
                       "symbol": sym, "code": "no_position",
                       "text": "上一拍这个仓位已经被止损掉了，这一笔加仓没有对象"}
                self.blocks.append(blk)
                ev["blocks"].append(blk)
                continue
            b = self.bars[sym][i]
            if b["open"] <= p["stop"]:
                blk = {"signal_id": pa.get("signal_id"), "signal_ts": pa.get("signal_ts"),
                       "symbol": sym, "code": "no_bar",
                       "text": "开盘价 %.2f 已经在止损线 %.2f 下面，这一笔不加仓"
                               % (b["open"], p["stop"])}
                self.blocks.append(blk)
                ev["blocks"].append(blk)
                continue
            px = costs.buy_fill(b["open"])
            spend, note, block, _sd = self._plan_spend(sym, px, pa)
            if block:
                blk = {"signal_id": pa.get("signal_id"), "signal_ts": pa.get("signal_ts"),
                       "symbol": sym, "code": block["code"], "text": block["text"]}
                self.blocks.append(blk)
                ev["blocks"].append(blk)
                continue
            qty = spend / (px * (1 + costs.FEE_RATE))
            # 加权成本：账本里"这个仓位一共投进去多少钱"必须是加过的总和
            total = p["qty"] + qty
            p["entry_px"] = (p["qty"] * p["entry_px"] + qty * px) / total
            p["entry_raw"] = (p["qty"] * p["entry_raw"] + qty * b["open"]) / total
            fee = costs.fee(qty * px)
            p["qty"] = total
            p["entry_fee"] += fee
            p["cash_before"] += spend
            p["adds"] = int(p.get("adds") or 0) + 1
            p.setdefault("legs", []).append({"ts": b["ts"], "px": px, "qty": qty,
                                             "fee": fee, "add": True,
                                             "signal_id": pa.get("signal_id")})
            self.cash -= spend
            self._last_expo += spend
            # 加仓也要能把止损提到"加完仍然赚"的位置：止损价不动，
            # 但若现价离止损更远，说明这笔更安全，不需要改止损。
            ev["fills"].append({"symbol": sym, "ts": b["ts"], "px": px, "qty": qty,
                                "notional": qty * px, "fee": fee, "add": True,
                                "stop": p["stop"], "reason": "add",
                                "reason_text": "加仓（盈利中，止损已在成本之上）",
                                "signal_id": pa.get("signal_id")})
            self.adds_log.append({"ts": b["ts"], "symbol": sym, "px": px, "qty": qty,
                                  "spend": spend, "fee": fee, "adds": p["adds"],
                                  "avg_entry": p["entry_px"], "sizing_note": note})
            self.entries.append({"ts": b["ts"], "symbol": sym, "px": px, "qty": qty,
                                 "notional": qty * px, "fee": fee, "stop": p["stop"],
                                 "add": True, "adds": p["adds"],
                                 "signal_id": pa.get("signal_id"),
                                 "signal_ts": pa.get("signal_ts"),
                                 "sizing_note": note,
                                 "risk_amount": max(0.0, p["qty"] * (p["entry_px"] - p["stop"])),
                                 "locked_profit": max(
                                     0.0, p["qty"] * (p["stop"] - p["entry_px"]))})

        # 2) 盘中止损：每个持仓各自查。**暂停时跳过**（已拍 A：暂停 = 连止损一起停，
        #    页面横幅必须红字说明"暂停期间不执行止损，持仓风险不受保护"）。
        for sym in ([] if paused else list(self.pos)):
            i = here[sym]
            if i is None:
                continue
            b = self.bars[sym][i]
            if b["low"] <= self.pos[sym]["stop"]:
                ev["fills"].append(self._close(sym, b["ts"], costs.sell_fill(self.pos[sym]["stop"]),
                                               i, "atr_stop", "触发止损",
                                               self.pos[sym]["stop"]))

        # 3) 收盘后问策略：每个标的一次，持仓与否各问各的
        # 先把"这一刻的真实牌桌"递给策略（如果它想看牌桌）：
        # 现金、按本拍收盘价算的净值、当前持仓。大脑必须看到真的持仓，
        # 否则它永远以为空仓 —— 说要平仓会被当成"空仓还说平仓"拒掉。
        equity = self.cash
        for sym, p in self.pos.items():
            i = here.get(sym)
            px = self.bars[sym][i]["close"] if i is not None else p["entry_px"]
            equity += p["qty"] * px
        _risk = self.risk_block(equity)
        _recent = self.recent_closed()
        for s in self.syms:
            _live = getattr(getattr(self.strats[s], "session", None), "set_live", None)
            if _live is not None:
                _live(cash=self.cash, equity=equity, positions=self.pos,
                      max_positions=self.max_positions, sizing=self.sizing,
                      risk=_risk, recent_trades=_recent)
        wanted = []
        for s in self.syms:
            i = here[s]
            if i is None:
                continue
            bars = self.bars[s]
            b = bars[i]
            held = s in self.pos
            d = self.strats[s].on_bar(bars, i, held, self.caches[s])
            self.scanned += 1
            if d.diag:
                self.scanned_ready += 1
            ok, block_code, block_text = screen(d, held, self.sizing)
            # 手动平仓后冷却 1 拍：平仓发生在上一拍拍尾，**下一个完整拍不自动开新仓**，
            # 再下一拍恢复（已拍口径）。只拦开仓/加仓，不拦止损与出场 ——
            # 冷却的是"别马上又买回去"，不是"别保护已有仓位"。
            _cd = self._cooldown_from.get(s)
            if _cd is not None and i == _cd + 1 and (d.enter or d.add):
                ok = False
                block_code = "manual_cooldown"
                block_text = PIPELINE_BLOCK_TEXT["manual_cooldown"]
            # 加仓要**显式**说（d.add），不再把"持仓时又喊买"当成加仓：
            # 老口径里持仓时的 enter 只是"我还想买"，同一份判断不能升级后干出不同的事。
            addable = False
            add_text = ""
            # 止损先抬，再判加仓：护栏看的是"此刻的止损"，不是上一拍的。
            # 新止损也要过 _finite —— NaN 跟 max() 比会把止损固定成 NaN。
            if held and d.trailing_stop is not None:
                new_stop = _finite(d.trailing_stop)
                if new_stop is not None and new_stop > 0:
                    self.pos[s]["stop"] = max(self.pos[s]["stop"], new_stop)
            if d.add and held and not d.exit:
                if self.sizing == "risk":
                    addable, add_text = self._plan_add(s, d, b["close"])
                else:
                    add_text = ("这一版只有按风险定仓（sizing=risk）才加仓；"
                                "现在用的是 %s，不拆新仓的钱" % self.sizing)
                ok = False          # 加了仓就不去排"新开仓"的单
            elif d.add and held and d.exit:
                # 一条里既说加又说出：卖出照常排（出场的优先级更高），加仓不执行。
                # 不给它混进 already_in_position —— 那是在说"你已经有了"，说的不是这件事。
                ok = False
                block_code = "add_rejected"
                block_text = ("同一条里既说加仓又说出：先按出场处理，这次不加仓")
            elif d.add and not held:
                # 空仓说"加"没有对象：说清原因，别让它悄悄变成开新仓
                ok = False
                block_code = "nothing_to_add"
                block_text = PIPELINE_BLOCK_TEXT["nothing_to_add"]
            add_bd = None
            if d.enter or d.add:
                sig = self._signal(ts=b["ts"], symbol=s, close=b["close"],
                                   upper=d.diag.get("upper"), atr=d.diag.get("atr"),
                                   gap_pct=d.diag.get("gap_pct"), reason=d.reason,
                                   add=bool(d.add and held), state="new")
                ev["signals"].append(sig)
                if paused:
                    # 暂停：信号照记（页面要看它这一刻在想什么），但一张单都不排。
                    ok, addable = False, False
                    block_code = "paused"
                    block_text = PIPELINE_BLOCK_TEXT["paused"]
                if not addable and not block_code:
                    block_code = "add_rejected"
                    block_text = add_text or "这次不加仓"
                if addable:
                    # 加仓单也要过组合级风险这道门（预占按这一笔实际要亏的钱算）
                    add_plan = {"stop_distance": d.stop_distance, "add": True}
                    blk = self._reserve_block(s, "add", px=b["close"], pb=add_plan)
                    # 加仓这一笔的金额算式（同一组参数算出来的，见 _plan_spend）
                    if self._last_spend:
                        add_bd = dict(self._last_spend)
                    if blk:
                        addable = False
                        block_code, block_text = blk["code"], blk["text"]
                        if blk.get("spend_breakdown"):
                            add_bd = dict(blk["spend_breakdown"])
                if addable:
                    # 加仓单排进下一拍开盘；信号同样落库（成交后由 fills 标 filled）
                    self.pending_add[s] = {"stop_distance": d.stop_distance, "diag": d.diag,
                                           "strategy": getattr(self.strats[s], "name", None),
                                           "signal_id": sig["id"], "signal_ts": b["ts"],
                                           "add": True,
                                           "risk_reserve": self._reserve_for(
                                               s, "add", px=b["close"], pb=add_plan)}
                elif not ok:
                    blk = {"signal_id": sig["id"], "signal_ts": b["ts"], "symbol": s,
                           "code": block_code or "already_in_position",
                           "text": (add_text if (held and add_text) else block_text)}
                    self.blocks.append(blk)
                    ev["blocks"].append(blk)
            if held and d.exit:
                if paused:
                    # 暂停也要给出场一个说法：只把 block_code 留给 enter/add 那条分支，
                    # 纯出场就会变成 outcome=blocked 但 block_code=None —— 页面只能写
                    # "不动手（被风控拦下）"，看不出是"你按了暂停"（ZCode seq597 P2）。
                    block_code = "paused"
                    block_text = PIPELINE_BLOCK_TEXT["paused"]
                    # 这一拍这个标的已经有 paused 结局（刚撤了他的买单/卖单，或 enter/add 那条
                    # 分支记过）就不再记第二条：同一个标的同一拍两条一样的 block 只是噪音。
                    if not any(b_["symbol"] == s and b_["code"] == "paused"
                               for b_ in ev["blocks"]):
                        blk = {"signal_id": None, "signal_ts": b["ts"], "symbol": s,
                               "code": "paused", "text": PIPELINE_BLOCK_TEXT["paused"]}
                        self.blocks.append(blk)
                        ev["blocks"].append(blk)
                else:
                    self.pending_sell[s] = {"code": "strategy_exit", "text": d.reason}
            # 把"这一拍这个标的在账户视角下被怎么判的"记下来（页面/日志的唯一来源）。
            # 第 4 步排单之后还会补真实结局（排上了 / 被别人抢了钱）。
            self.last_eval[s] = {
                "ts": b["ts"], "close": b["close"], "decision": d, "held": held,
                "ok": bool(ok), "addable": bool(addable),
                "block_code": block_code or None,
                "block_text": (add_text if (held and add_text) else block_text) or None,
                # 没有买卖信号的那一拍是 idle，不是 blocked ——
                # screen() 对"这根没出信号"也回 ok=False（code 为空），
                # 混成 blocked 会让页面把"没想买卖"写成"被拦下"。
                # exit 也是一个"账户动作"：这一拍排了卖出单，下一根开盘就卖。
                # 不记它的话 outcome 只能是 idle，页面会写"继续持有，不动"，
                # 而引擎已经排了 pending_sell —— 用户看到的就是"页面说的 ≠ 账户做的"。
                "exit": bool(held and d.exit),
                "outcome": ("blocked" if paused and (d.enter or d.add or (held and d.exit))
                            else ("pending_sell" if (held and d.exit)
                                  else ("pending_add" if addable
                                        else ("blocked" if ((d.enter or d.add) and not ok)
                                              else "idle")))),
            }
            if add_bd:
                # 加仓这一单的钱是怎么算出来的（页面第 5 段念这个）
                self.last_eval[s]["spend_breakdown"] = add_bd
            if ok:
                wanted.append({"symbol": s, "stop_distance": d.stop_distance,
                               "diag": d.diag,
                               "strategy": getattr(self.strats[s], "name", None),
                               "signal_id": sig["id"], "signal_ts": b["ts"],
                               "signal_close": b["close"],
                               "signal_upper": d.diag.get("upper")})

        # 4) 排单：同一拍多个信号，按 order 顺序拿钱，拿不到的记一笔"抢输了"
        for w in wanted:
            if w["symbol"] in self.pos:
                continue           # screen() 已经记过 already_in_position，不重复记
            if w["symbol"] in self.pending_add:
                continue           # 加仓单已经排上了，新开仓单不再重复排
            if w["symbol"] in self.pending_buy:
                # 上一拍已经给这个标的排了单，这一拍又出同向信号 —— 不重复下单，
                # 但必须留一条结局，否则"信号数 == 成交数 + 没成交数"就对不上
                self._mark_eval(w["symbol"], "blocked", "duplicate",
                                PIPELINE_BLOCK_TEXT["duplicate"])
                blk = {"signal_id": w["signal_id"], "signal_ts": w["signal_ts"],
                       "symbol": w["symbol"], "code": "duplicate",
                       "text": PIPELINE_BLOCK_TEXT["duplicate"]}
                self.blocks.append(blk)
                ev["blocks"].append(blk)
                continue
            # risk 模式下"买多少"已经由 _plan_spend 按风险算过，
            # 再拿"现金够半个仓位"卡一道，会把算出来就该买的小单白白拦掉。
            room = ((len(self.pos) + len(self.pending_buy)) < self.max_positions
                    and (self.sizing == "risk" or self.cash >= self.budget * 0.5))
            if not room:
                self._mark_eval(w["symbol"], "blocked", "slot_taken",
                                SLOT_BLOCK_TEXT.format(n=len(wanted)))
                blk = {"signal_id": w["signal_id"], "signal_ts": w["signal_ts"],
                       "symbol": w["symbol"], "code": "slot_taken",
                       "text": SLOT_BLOCK_TEXT.format(n=len(wanted))}
                self.blocks.append(blk)
                ev["blocks"].append(blk)
                continue
            blk = self._reserve_block(w["symbol"], "buy",
                                      px=w.get("signal_close"), pb=w)
            # 这一单的金额算式：上面那次 _reserve_block 内部就是用同一组参数算的，
            # 所以 _last_spend 现在正是"这一单"的六项数值（不是别人的）。
            _bd = dict(self._last_spend) if self._last_spend else None
            if blk:
                self._mark_eval(w["symbol"], "blocked", blk["code"], blk["text"])
                _bd_blk = blk.get("spend_breakdown") or _bd
                if _bd_blk:
                    self.last_eval[w["symbol"]]["spend_breakdown"] = _bd_blk
                blk = dict(blk, signal_id=w["signal_id"], signal_ts=w["signal_ts"],
                           symbol=w["symbol"])
                self.blocks.append(blk)
                ev["blocks"].append(blk)
                continue
            self._mark_eval(w["symbol"], "pending_buy", None, None)
            if _bd:
                self.last_eval[w["symbol"]]["spend_breakdown"] = _bd
            # 排队即预占组合风险：这张单要等下一根开盘才成交，中间那段时间额度不能算空的
            w = dict(w, risk_reserve=self._reserve_for(
                w["symbol"], "buy", px=w.get("signal_close"), pb=w))
            self.pending_buy[w["symbol"]] = w

        # 4.5) 拍尾：执行用户的手动平仓（v1.20b）
        # 为什么必须在拍尾：页面看到的持仓是"上一拍 step 全部跑完"的终态。上一拍排的买单
        # 在本拍拍首成交之后，页面才显示"有仓"，用户此刻点平仓 → 事件挂在**本拍**。
        # 若在拍首执行，那笔买单还没成交、pipeline 里没有仓位，就变成"点了没反应"（leader seq591）。
        closes = (self.manual_close_at(ts) if self.manual_close_at else None) or {}
        for sym in sorted(closes):
            info = closes[sym] or {}
            px = info.get("px")
            if sym not in self.pos or not px:
                # 事件在库里、账户里却没这个仓：不能静默吞掉，但要留一条可审计的结局
                blk = {"signal_id": None, "signal_ts": ts, "symbol": sym,
                       "code": "manual_close_cancel",
                       "text": PIPELINE_BLOCK_TEXT["manual_close_cancel"]}
                self.blocks.append(blk)
                ev["blocks"].append(blk)
                # 只在 blocks 里 = 页面第 4 段看不到为什么没平（ZCode seq622 P2）
                self._mark_eval(sym, "manual_close_cancel", "manual_close_cancel",
                                PIPELINE_BLOCK_TEXT["manual_close_cancel"])
                continue
            i_sym = self._bar_index_at(sym, ts)
            if i_sym is None:
                continue
            # 冻结的数量必须和现在的持仓一致：不一致说明这一拍它另有成交（比如刚成交的
            # pending_add），照冻结数量平会把账做错，所以只留痕、不动钱（ZCode seq606 P2）。
            frozen_qty = info.get("qty")
            if frozen_qty is not None:
                held_qty = float(self.pos[sym]["qty"])
                tol = max(1e-12, abs(held_qty) * 1e-9)
                if abs(float(frozen_qty) - held_qty) > tol:
                    blk = {"signal_id": None, "signal_ts": ts, "symbol": sym,
                           "code": "manual_close_stale",
                           "text": PIPELINE_BLOCK_TEXT["manual_close_stale"]}
                    self.blocks.append(blk)
                    ev["blocks"].append(blk)
                    self._mark_eval(sym, "manual_close_stale", "manual_close_stale",
                                    PIPELINE_BLOCK_TEXT["manual_close_stale"])
                    continue
            ev["fills"].append(self._close(
                sym, ts, float(px), i_sym, "manual_close",
                (info.get("note") or "手动平仓（按你点下那一刻的价格成交）"), float(px),
                qty=info.get("qty"), fee=info.get("fee")))
            self._cooldown_from[sym] = i_sym
            # 同一拍刚排下的单随之作废（否则"你刚平掉，下一拍开盘又替你买回来"）。
            # 撤单要带**原来那张单的 signal_id**，否则那条信号会永远停在 new（账本对不上）。
            for book in (self.pending_buy, self.pending_add, self.pending_sell):
                w = book.pop(sym, None)
                if w is None:
                    continue
                blk = {"signal_id": w.get("signal_id"),
                       "signal_ts": w.get("signal_ts") or ts, "symbol": sym,
                       "code": "manual_close_cancel",
                       "text": PIPELINE_BLOCK_TEXT["manual_close_cancel"]}
                self.blocks.append(blk)
                ev["blocks"].append(blk)
            # 成功平仓是**独立的结局**，不是"被拦下"：页面要能写"已手动平仓"。
            # 撤掉单子的留痕在 blocks 里（带 signal_id），不混进 last_eval 的拦截原因。
            self._mark_eval(sym, "manual_close")

        # 5) 记一条账户净值（现金 + 全部持仓按本拍收盘估值）
        eq = self.cash
        for sym, p in self.pos.items():
            i = here[sym]
            if i is not None:
                eq += p["qty"] * self.bars[sym][i]["close"]
        # 下一拍定仓用的是"上一拍收盘时的净值与持仓市值"，不含本拍价格 ——
        # 用本拍收盘价来定本拍开盘的仓就是拿未来数据算仓位。
        self._last_eq = eq
        self._last_expo = eq - self.cash
        self.equity.append({"ts": ts, "cash": self.cash, "equity": eq,
                            "in_pos": bool(self.pos), "symbols": sorted(self.pos),
                            "sizing": self.sizing})
        return ev

    def finish(self):
        # 末尾还拿着的仓位：账本里必须有它们的"买入"，否则重放现金会凭空多出持仓成本。
        # 但它们没有卖出 —— open_at_end 那笔"按收盘价估值"不是成交，不写进账本。
        # 末尾还挂着的买单：这份数据到这儿就完了，它等不到下一根开盘。
        # 不补这条，signals 里会留一条 state='new'，
        # "filled + rejected + lost_slot + cancelled" 就比信号数少 1。
        # 清之前先记下"排队中预占了多少风险"：页面资金条要写
        # 「未平仓风险 X（持仓 A + 排队 B）/ 上限 Y」，这一拍的 B 清完就没了。
        pending_risk = (sum((pb.get("risk_reserve") or 0.0)
                            for pb in self.pending_buy.values())
                        + sum((pa.get("risk_reserve") or 0.0)
                              for pa in self.pending_add.values()))
        for sym, pb in list(self.pending_buy.items()):
            self.blocks.append({"signal_id": pb.get("signal_id"),
                                "signal_ts": pb.get("signal_ts"), "symbol": sym,
                                "code": "pending_at_end",
                                "text": PIPELINE_BLOCK_TEXT["pending_at_end"]})
        self.pending_buy.clear()
        for sym, pa in list(self.pending_add.items()):
            self.blocks.append({"signal_id": pa.get("signal_id"),
                                "signal_ts": pa.get("signal_ts"), "symbol": sym,
                                "code": "pending_at_end",
                                "text": PIPELINE_BLOCK_TEXT["pending_at_end"]})
        self.pending_add.clear()
        last_eval = {s: dict(e) for s, e in self.last_eval.items()}
        open_positions = [{k: p.get(k) for k in
                           ("symbol", "strategy", "qty", "entry_px", "entry_raw",
                            "entry_ts", "entry_fee", "stop", "signal_id")}
                          for p in self.pos.values()]
        for row, p in zip(open_positions, self.pos.values()):
            # 加过几次、加权成本、这笔"现在最多还亏多少"：页面与账本都用得到
            row["adds"] = int(p.get("adds") or 0)
            # 止损抬到成本之上时 qty*(成本−止损) 是负数 —— 那不是"最多亏 -291 元"，
            # 而是"止损打掉反而锁定盈利"。风险额只认 ≥0，锁盈另外给一个数。
            row["risk_amount"] = max(0.0, p["qty"] * (p["entry_px"] - p["stop"]))
            row["locked_profit"] = max(0.0, p["qty"] * (p["stop"] - p["entry_px"]))
            row["legs"] = list(p.get("legs") or [])
        open_at_end = False
        if self.pos:
            last_ts = max(self.bars[s][-1]["ts"] for s in self.pos)
            for sym in list(self.pos):
                bars = self.bars[sym]
                k = len(bars) - 1
                self._close(sym, bars[k]["ts"], costs.sell_fill(bars[k]["close"]), k,
                            "open_at_end", "样本结束时仍持仓，按收盘价估值",
                            bars[k]["close"])
            open_at_end = True
            for p in reversed(self.equity):
                if p["ts"] == last_ts:
                    # 只改净值（把持仓按收盘价算进去变成最终净值），
                    # **不改 cash** —— cash 是"已落袋的现金"，账本重放要比的正是它。
                    # 把 cash 改成"假设卖掉之后"的钱，等于要求账本里有一笔没发生的卖出。
                    p["equity"] = self.cash
                    # in_pos / symbols **不清**：这一拍确实还拿着仓，抹掉它会让
                    # account.holding 和快照的 in_pos 显示"0 个标的有仓"，
                    # 而 open_at_end=True、open 里明明有仓位，三处互相打架。
                    # "按收盘价估了多少值"由 equity 表达，"此刻还有仓"由这两个字段表达。
                    break

        by_symbol = {}
        for t in self.trades:
            r = by_symbol.setdefault(t["symbol"], {"trades": 0, "wins": 0,
                                                   "net": 0.0, "fees": 0.0})
            r["trades"] += 1
            r["wins"] += 1 if t["net"] > 0 else 0
            r["net"] += t["net"]
            r["fees"] += t["fees"]
        for s in self.syms:
            r = by_symbol.setdefault(s, {"trades": 0, "wins": 0, "net": 0.0, "fees": 0.0})
            r["win_rate"] = (r["wins"] / r["trades"]) if r["trades"] else 0.0
            r["contribution"] = r["net"] / self.initial

        return {"account": {"initial": self.initial, "final": self.cash,
                            "equity": self.equity, "trades": self.trades,
                            "open_at_end": open_at_end, "entries": self.entries,
                            "signals": self.signals, "blocks": self.blocks,
                            "scanned": self.scanned, "scanned_ready": self.scanned_ready,
                            "symbols": self.syms, "sizing": self.sizing,
                            "budget": self.budget, "max_positions": self.max_positions,
                            "adds": self.adds_log,
                            "last_eval": last_eval,
                            # 组合级未平仓风险（v1.18）：页面资金条那一格直接读它，
                            # 不让页面自己把 risk_amount 加一遍 —— 页面不算账。
                            # 含预占：持仓真打到止损要亏的钱 + 排队中单子成交后要亏的钱。
                            # 只报持仓会让用户以为"还有额度"，下一根开盘一成交就超了。
                            "open_risk": (sum(r["risk_amount"] for r in open_positions)
                                          + pending_risk),
                            # 上限按**最近一拍净值** × 比例算：净值涨了上限跟着涨、
                            # 跌了跟着跌，所以页面可能出现 open_risk > cap（估值变动，
                            # 不是下单超限）。页面文案要写「上限按最近净值算」。
                            "open_risk_cap": self._last_eq * self.pol.get("max_open_risk", 0.05),
                            # 拆开给：持仓已用 / 排队预占 / 合计。页面要说清"含预占"，
                            # 不然用户看到 8.71 会以为只有持仓在占额度。
                            "open_risk_held": sum(r["risk_amount"] for r in open_positions),
                            "open_risk_pending": pending_risk,
                            "open_risk_parts": {
                                "held": sum(r["risk_amount"] for r in open_positions),
                                "pending": pending_risk,
                                "total": (sum(r["risk_amount"] for r in open_positions)
                                          + pending_risk)},
                            "open": open_positions},
                "by_symbol": by_symbol}

    def run(self):
        for ts in sorted({b["ts"] for s in self.syms for b in self.bars[s]}):
            self.step(ts)
        return self.finish()


def run_portfolio(bars_by_symbol, make_strategy, initial=10_000.0, order=None,
                  sizing=None, policy=None, paused_at=None, manual_close_at=None):
    """把历史全部拍喂进 Pipeline —— 回测就是"喂得快一点"，没有第二套撮合。

    sizing="equal"：每个仓位固定 initial/标的数（默认）。一个账户同时持有几个币，
                    各占一份钱，互不挤占。这是"账户里买了 8 个币"的样子。
    sizing="full" ：每次把现金全押一个标的，最多一个仓位（真实但风险极高，留作对照）。

    make_strategy: 无参可调用，返回一个**新**策略实例（每标的一个，不能共用）。
    """
    return PortfolioPipeline(bars_by_symbol, make_strategy, initial=initial,
                             order=order, sizing=sizing, policy=policy,
                             paused_at=paused_at,
                             manual_close_at=manual_close_at).run()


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
