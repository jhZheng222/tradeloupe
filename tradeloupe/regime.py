"""制度开关：每天按"这个标的自己的"已收盘日线判一次市况，决定哪个策略"该上场"。

为什么要有这个东西：
v0.11 的结论是两种 edge 各自只擅长一种市况 —— 突破吃趋势延续、回调吃上涨中的恐慌。
如果两个都一直开着，震荡市里突破策略必然被反复止损（v0.11 实测 BTC −39.49%、82 笔、
26.8% 胜率全是这么来的）。制度开关干的事就是"让不擅长的那一方休息"。

三条纪律：
1. **只用已收盘的日线**。4h 数据按 UTC 日聚合，根数不足 6 根的日子一律不算（那是正在走的）。
2. **纯函数**：同样的 bars 进来，出去的结果必须一模一样，不读时钟、不读数据库。
3. **判据全部可复算**：每个状态都带着当时的数字，页面要能解释"今天为什么是 range"。

它不预测方向。"trend_up" 只是"收盘在 50 日均线上方且均线在抬"这一句事实的代号，
不代表我们相信明天还涨。
"""
from __future__ import annotations

from . import indicators

# 四种市况。字符串本身进 payload 和页面，别改（改了老页面会读不懂）。
REGIMES = ("trend_up", "range", "trend_down", "high_vol")

REGIME_TEXT = {
    "trend_up": "趋势向上",
    "range": "横盘震荡",
    "trend_down": "趋势向下",
    "high_vol": "极端波动",
    "unknown": "数据不够，先不定",
}

REGIME_NOTE = {
    "trend_up": "收盘在 50 日均线上方，且均线在抬 —— 允许开新仓。",
    "range": "收盘贴着 50 日均线、均线没方向 —— 允许开新仓，回调策略在这种场地里更容易等到超卖。",
    "trend_down": "收盘在 50 日均线下方，且均线在下 —— 只做多的系统在这里没有优势，暂停开新仓。",
    "high_vol": "日线 ATR 涨到最近 120 天中位数的 1.5 倍以上 —— 波动太大，止损会被噪音打掉，暂停开新仓。",
    "unknown": "日线还不够 56 根（50 日均线 + 5 天斜率），算不出制度，先按「都休息」处理。",
}

# 每个制度允许谁开新仓。空元组 = 都只观察、不开新仓（已有仓位照策略自己的规则平）。
#
# 为什么 trend_up 和 range 都是同一个策略：因为现在**只有一个策略通过了验证**
# （dip_buyer_atr，v0.11 零成本两段为正；v0.13 加闸门后 ETH 2025 +9.68% / 2026 +13.36%）。
# donchian_atr 在 v0.11 已被证伪（96 组参数 2026 年 0 组正收益、零成本 PF 0.74），
# 所以它不进任何 allowed —— 它的身份是"对照组"，页面照实显示"已停用"。
#
# 四种制度现在只起两个作用：① 描述今天是什么场地；② 决定"能不能开新仓"。
# 等第二个 edge 也通过验证，再按"谁擅长哪种场地"细分 —— 现在细分就是编造。
REGIME_ALLOWED = {
    "trend_up": ("dip_buyer_atr",),
    "range": ("dip_buyer_atr",),
    "trend_down": (),
    "high_vol": (),
    "unknown": (),
}

BARS_PER_DAY = 6          # 4h × 6 = 24h（推不出间隔时的兜底）
VOL_THRESHOLD = 1.5       # 日线 ATR > 最近 120 天中位数的 1.5 倍 = 极端波动（相对口径，跨标的通用）
SLOPE_LOOKBACK = 5        # 均线斜率看 5 天


def daily_bars(bars, bars_per_day=None):
    """K 线按 UTC 日聚合成日线，只返回走完的日（根数够且不是正在走的那天）。

    `bars_per_day` 不传就**从 K 线间隔推**（v1.21：决策周期可配，15m 下一天是 96 根）。
    以前写死 6 的时候，15m 数据里只走了 10 根（2.5 小时）的半截日也会被当成整天，
    制度会按一个假的一天判 —— 那比"判不出来"更糟。

    返回每项：{ts(该日 00:00 UTC 毫秒), open, high, low, close, n(根数)}
    """
    if not bars_per_day:
        bars_per_day = indicators.bars_per_day(bars)
    days, order = {}, []
    for b in bars:
        day = b["ts"] // 86_400_000
        cur = days.get(day)
        if cur is None:
            days[day] = {"ts": day * 86_400_000, "open": b["open"], "high": b["high"],
                         "low": b["low"], "close": b["close"], "n": 1}
            order.append(day)
        else:
            cur["high"] = max(cur["high"], b["high"])
            cur["low"] = min(cur["low"], b["low"])
            cur["close"] = b["close"]
            cur["n"] += 1
    return [days[d] for d in sorted(order) if days[d]["n"] >= bars_per_day]


def evaluate(bars, **kw):
    """判当前制度。bars 是 4h K 线（升序）。数据不够时返回 unknown，不抛异常。"""
    return classify(daily_bars(bars), **kw)


def classify(daily, ma=50, atr_period=14, vol_threshold=VOL_THRESHOLD,
             slope_lookback=SLOPE_LOOKBACK):
    """对已聚合好的日线判制度（回测要逐日复用这一步，所以和 evaluate 拆开）。

    返回 {state, text, note, allowed, numbers}
    numbers 里的每个数字都是判据本身，页面直接展示，不在前端二次计算。
    """
    need = ma + slope_lookback
    if len(daily) < need:
        return {"state": "unknown", "text": REGIME_TEXT["unknown"], "note": REGIME_NOTE["unknown"],
                "allowed": list(REGIME_ALLOWED["unknown"]),
                "numbers": {"days": len(daily), "need_days": need}}

    closes = [d["close"] for d in daily]
    close = closes[-1]
    ma_now = sum(closes[-ma:]) / ma
    ma_prev = sum(closes[-ma - slope_lookback:-slope_lookback]) / ma
    slope_pct = (ma_now / ma_prev - 1) * 100 if ma_prev else 0.0
    atr_series = indicators.atr(daily, atr_period)
    atr_val = atr_series[-1]
    # 相对波动：跟自己最近 60 天比，不用绝对值 —— 绝对阈值会让 ETH（日 ATR 中位 5.15%）
    # 常年落在 high_vol，制度开关等于失效（实测 91% 的日子都是 high_vol）。
    # 基准取"最近 120 天、且不含最近 5 天"的 ATR 中位数：
    # 用 60 天窗会被持续的高波动自己抬高（实测连续放大 50 天后 multiple 只剩 1.2，永远触发不了），
    # 排除最近 5 天也能避免"今天刚放大"就把自己的基准抬走。
    recent = [v for v in atr_series[-120:] if v]
    base_window = recent[:-5] if len(recent) > 12 else recent
    atr_base = sorted(base_window)[len(base_window) // 2] if base_window else None
    vol_multiple = (atr_val / atr_base) if (atr_val and atr_base) else 0.0

    if vol_multiple > vol_threshold:
        state = "high_vol"
    elif close > ma_now and slope_pct > 0:
        state = "trend_up"
    elif close < ma_now and slope_pct < 0:
        state = "trend_down"
    else:
        state = "range"

    return {
        "state": state,
        "text": REGIME_TEXT[state],
        "note": REGIME_NOTE[state],
        "allowed": list(REGIME_ALLOWED[state]),
        "numbers": {
            "close": round(close, 2),
            "ma50": round(ma_now, 2),
            "ma_slope_pct": round(slope_pct, 3),
            "atr14": round(atr_val, 2) if atr_val else None,
            "atr_base60": round(atr_base, 2) if atr_base else None,
            "vol_multiple": round(vol_multiple, 3),
            "vol_threshold": vol_threshold,
            "days": len(daily),
            "last_day": daily[-1]["ts"],
            "as_of_close": round(close, 2),
        },
    }


def describe():
    """给页面/文档用的一份说明，避免两处写不一样。"""
    return {
        "regimes": [{"state": s, "text": REGIME_TEXT[s], "note": REGIME_NOTE[s],
                     "allowed": list(REGIME_ALLOWED[s])} for s in REGIMES],
        "vol_threshold": VOL_THRESHOLD,
        "bars_per_day": BARS_PER_DAY,
        "ma": 50,
    }
