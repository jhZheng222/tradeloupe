"""规则手册（v1.19 C）：只读页 /api/rules 的全部内容都在这里生成。

为什么单独一个模块：这本手册要给用户看的东西——红线、节奏、成本、参数区间、
判断器说明——**全部是代码里已有的常量**。页面照读、不另写一份，否则迟早出现
"文档写 20%、引擎按 15% 买"这种自相矛盾（policy.py 开头那段注释就是为这个）。

不做的事：不做规则引擎、不在页面里编辑内置策略。内置策略的规则是代码，本页只解释；
外部大脑的判断规则归大脑自己，本页只说"给它什么、要它回什么、怎么校验"。
"""
from __future__ import annotations

import re

from . import costs
from . import policy as policy_mod

# 系统红线：不可改、写死、并解释为什么（页面上按这三列念）
REDLINES = (
    ("只做多、1x 现货", "不下空单、不用杠杆",
     "paper 教学项目。杠杆会把「看不懂为什么亏」变成必然"),
    ("下一根开盘成交", "信号在收盘产生，成交价 = 下一根开盘价 ± 滑点",
     "用收盘价成交等于拿未来数据，回测和实盘都不可复现"),
    ("成本只有一处", "手续费 %.1f%%/边 + 滑点 %g bp/边，唯一来源 costs.py"
     % (costs.FEE_RATE * 100, costs.SLIPPAGE_RATE * 10000),
     "两处各算一次，账迟早对不上；日志说 1,250、账本记 1,247 时用户只信一次"),
    ("paper only", "不发真实订单、不带 API key",
     "接测试网真下单是另一个决定，不是这一版的默认"),
    ("亏损单不加仓", "只在盈利、且止损已抬到成本之上时才加",
     "摊平是最常见的爆仓方式"),
    ("决策与止损只在收盘那一刻", "每根决策周期（默认 15m，可配 30m/1h/4h）收盘产生信号、"
     "收盘判止损；上下文周期只喂大脑，永不触发决策",
     "盘中触发要 tick 级数据与另一套撮合，且「收盘决定、开盘成交」这套口径才可复现"),
)

# 节奏这一段全部按实例的 interval 走（v1.21）：文案里出现写死的「4 小时」，
# 换周期以后页面就在撒谎。`{iv}` 由 _pacing_rows 填。
PACING = (
    ("决策", "每根 {iv} K 线收盘", "只有这根 K 线收盘才会产生买卖信号、才会判止损"),
    ("上下文", "1h / 15m 最近若干根", "只喂给大脑看，永不触发决策或止损"),
    ("心跳", "每 60 秒（--poll）", "心跳只做三件事：拉行情、看有没有新收盘、刷新页面数字"),
    ("成交", "下一根 {iv} 开盘价 ± 滑点",
     "所以「排上了」到「真成交」之间最多等一根 {iv}"),
)

PARAM_TEXT = {
    "sizing": ("定仓方式", "risk 按风险反推 / equal 等额分仓 / full 单标的全押（对照用）"),
}


def _rng(lo, hi, is_int):
    if is_int:
        return "%d ~ %d" % (int(lo), int(hi))
    lo_txt = ("%g" % lo)
    hi_txt = ("%g" % hi)
    return "%s%% ~ %s%%" % (lo_txt, hi_txt)


def params_view(policy):
    """参数表：当前值 / 默认 / 合法范围 / 一句话影响 / 改了换不换账本。

    全部由 policy.RANGES + policy.DEFAULTS + LEDGER_KEYS 生成，不另写一份数字。
    """
    p = dict(policy_mod.defaults())
    p.update(policy or {})
    rows = [{
        "key": "sizing", "label": PARAM_TEXT["sizing"][0], "now": p.get("sizing"),
        "default": policy_mod.DEFAULTS["sizing"], "range": " / ".join(policy_mod.SIZING_TEXT),
        "effect": policy_mod.SIZING_TEXT.get(p.get("sizing"), PARAM_TEXT["sizing"][1]),
        "options": [{"value": k, "text": v} for k, v in policy_mod.SIZING_TEXT.items()],
        "ledger": "sizing" in policy_mod.LEDGER_KEYS,
    }]
    for key, (lo, hi, label) in policy_mod.RANGES.items():
        is_int = key in ("max_positions", "max_adds", "max_symbols")
        rows.append({
            "key": key, "label": label, "now": p.get(key),
            "default": policy_mod.DEFAULTS.get(key),
            "range": _rng(lo, hi, is_int),
            "effect": label + ("（0 = 跟随观察池）" if key == "max_positions" else ""),
            "ledger": key in policy_mod.LEDGER_KEYS,
        })
    return rows


def tf_note(text, interval="4h"):
    """策略把「每 4 小时」写死在类属性里（它们不知道自己被哪个周期驱动），
    在这唯一出口按本实例的周期改写一次 —— 而不是去改三个策略的文案。"""
    text = text or ""
    if not interval or interval == "4h" or not text:
        return text
    out = (text.replace("每 4 小时", "每根 %s" % interval)
               .replace("4 小时 K 线", "%s K 线" % interval)
               .replace("4h 上", "%s 上" % interval))
    # 中英混排：15m 后面紧跟汉字时补一个空格（"每根 15m比较" → "每根 15m 比较"）
    return re.sub(r"(%s)(?=[\u4e00-\u9fff])" % re.escape(interval), r"\1 ", out)


def strategy_view(strat, interval="4h"):
    """内置策略：只念它自己声明的 label / rules / scan_note / 参数。

    `strat` 可能是 slug 字符串（run.py 里 self.strategy 就是字符串：策略名 或 "brain"），
    也可能是策略实例。两种都收，认不出来就说认不出来，不编一条假规则。
    """
    if strat is None:
        return None
    if isinstance(strat, str):
        if strat == "brain":
            return {"label": "外部大脑（--brain-cmd / LLM）", "slug": "brain",
                    "rules": "判断规则归大脑：它自己决定买不买、止损放哪。"
                             "本系统只负责给它什么、要它回什么、怎么校验（见下一段）。",
                    "note": "内置策略的代码此刻没在用；这一拍谁在判断看页面顶栏。",
                    "params": {}, "editable": False}
        try:
            from . import strategies as strategies_mod
            strat = strategies_mod.load(strat)
        except Exception:
            return {"label": str(strat), "slug": str(strat), "rules": "",
                    "note": "这个策略名的规则读不出来（可能是旧 slug）。", "params": {},
                    "editable": False}
    return {
        "label": getattr(strat, "label", None) or getattr(strat, "name", ""),
        "slug": getattr(strat, "name", None),
        "rules": getattr(strat, "rules", "") or "",
        "note": tf_note(getattr(strat, "scan_note", ""), interval),
        "params": dict(getattr(strat, "p", None) or getattr(strat, "params", {}) or {}),
        "editable": False,
    }


def _pacing_rows(poll_seconds=None, interval="4h"):
    """节奏那一段：心跳间隔不能写死 60 秒、决策周期也不能写死 4h —— 跑的是什么就说什么。"""
    rows = []
    iv = interval or "4h"
    for what, when, note in PACING:
        if what == "心跳" and poll_seconds:
            when = "每 %d 秒（--poll）" % int(poll_seconds)
        rows.append({"what": what, "when": when.format(iv=iv), "note": note.format(iv=iv)})
    return rows


def rules_view(policy=None, strat=None, poll_seconds=None, interval="4h"):
    """GET /api/rules：整本手册一次给全（几 KB，页面只在打开时拉一次）。"""
    p = dict(policy_mod.defaults())
    p.update(policy or {})
    fingerprints = policy_mod.fingerprint(p)
    return {
        "summary": policy_mod.summary(p),
        "redlines": [{"title": t, "concretely": c, "why": w} for t, c, w in REDLINES],
        "pacing": _pacing_rows(poll_seconds, interval),
        "interval": interval,
        "cost": dict(costs.describe(), **{
            # describe() 本身就是一份人话描述（含 note / 各率文字），原样带出去，
            # 页面直接念 —— 手册里不许再手写"0.1%"这类字面量。
            "fee_rate_per_side": costs.FEE_RATE,
            "slippage_rate_per_side": costs.SLIPPAGE_RATE,
            "round_trip_text": "一买一卖合计 " + costs.describe()["round_trip_fee_text"] + " 手续费（另加两边滑点）",
            "source": "tradeloupe/costs.py（唯一来源：引擎、回测、页面都读它）",
        }),
        "params": params_view(p),
        "strategy": strategy_view(strat, interval),
        "brain": {
            "rule_owner": "外部大脑（判断规则归它，不归本页）",
            "we_give": "一份紧凑上下文（账户 / 持仓 / 每个标的的 %s 摘要），"
                       "请求按拍缓存，同一拍不重复问" % "/".join(
                           [interval] + [t for t in ("1h", "15m") if t != interval]),
            "we_want": "每个标的一条 enter + stop_distance + reason（JSON）",
            "we_check": "缺字段 / 止损方向错 / stop 距离为 0 一律判不合法，照实记在"
                        "「这一拍」的第 3 段，不静默改数",
        },
        "fingerprint": fingerprints,
        "note": "本页只读：内置策略的规则是代码，不在页面里编辑。"
                "参数在「设置」里改；账本型参数一改就是另一本账（旧账保留）。",
    }
