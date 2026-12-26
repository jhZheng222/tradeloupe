"""大脑上下文 v2：把系统**已经算过**的东西整理成一张大脑能直接用的牌桌。

为什么要这一层（用户 12-25 seq449/451）：
原来给大脑的只有"最近 48 根裸 K 线 + ATR"，等于让它看 8 天、没有量、没有均线、
没有多周期、没有账户约束、也没有自己上一拍说过什么。一个真要做判断的 AI 大脑
在这些数据上只能编 —— 编出来的理由最危险，因为它看着很专业。

三条纪律（和项目其他部分一致）：

1. **只用已收盘的 K 线，且只到 as_of 那一根**。上下文里任何一个数字都不许包含未来。
2. **数字由系统算，不让大脑各算一套**。MA/通道/RSI/ATR 全部走 `indicators.py`
   —— 和回测、和页面用的是同一份代码。大脑自己算一遍必然和系统对不上。
3. **体积有硬顶**。24 个标的全量喂进去会到几百 KB，模型直接截断或超时。
   超了先裁最近 K 线（48→24），再裁摘要，并且**如实标 ctx_truncated**。

字段命名一律英文（机器读），含义与单位见 docs/大脑接口-可插拔-brain-v1.md。
"""
from __future__ import annotations

import json

from . import indicators, regime

CONTEXT_VERSION = 2

# 上下文周期：只给"看方向"用。1m 永不进这里 —— 一分钟一根的噪音对 4h 决策没有信息，
# 只会把上下文撑大、把模型带偏。
CONTEXT_TFS = ("1h", "15m")

# 最近裸 K 线给几根：**按根数**不按天。体积是硬约束（24 标的 × 每根 5 个数字），
# 48 根 4h / 48 根 15m 体积一样；15m 下 48 根 = 12 小时，够看当下形态，
# "8 天趋势"由上面的 d7/d30 涨跌和均线字段给，不靠多塞裸 K 线。
RECENT_BARS = 48
RECENT_BARS_MIN = 24          # 裁到这一档：仍够看 20 根通道
SIZE_TARGET = 150_000         # 24 标的的目标体积（字节）
SIZE_CAP = 200_000            # 硬顶：超过就必须裁

# v1.21：回看窗口按"天"算，根数从数据自己的间隔推（4h=6、15m=96、1h=24）。
# 以前写死 6/42/180 是 4h 专属：15m 下 "d1" 会变成 1.5 小时、d30 只有 1.9 天，
# 字段名还叫 return_pct.d30 —— 读的人以为在看 30 天，其实是两天不到。
RET_DAYS = {"d1": 1, "d7": 7, "d30": 30}
RET_BARS = {"d1": 6, "d7": 42, "d30": 180}     # 4h 下的根数（老调用方/测试仍在用）
RANGE_BARS = 180                               # 30 天高低点（4h 根数）

NULL_REASON = "历史不够"


def _num(v, n=6):
    """统一的数字出口：NaN/inf 一律 None（JSON 里 NaN 不是合法数字）。"""
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if f != f or f in (float("inf"), float("-inf")):
        return None
    return round(f, n)


def _pct(a, b):
    """a 相对 b 的百分比（b 为 0/None 时给 None，不编 0）。"""
    if a is None or b in (None, 0):
        return None
    return _num((a / b - 1.0) * 100.0, 4)


def _enough(i, n):
    return i + 1 >= n


def ma(bars, i, n):
    if not _enough(i, n):
        return None
    return sum(b["close"] for b in bars[i - n + 1:i + 1]) / n


def lookback_bars(bars):
    """(RET_BARS 实际用的根数, 30 天高低点根数)。按 K 线间隔推，推不出就是 4h 老口径。"""
    bpd = indicators.bars_per_day(bars)
    if bpd == 6:                                # 4h：原样返回，老行为一个字不改
        return dict(RET_BARS), RANGE_BARS
    ret = {k: max(1, days * bpd) for k, days in RET_DAYS.items()}
    return ret, max(1, 30 * bpd)


def long_summary(bars, i):
    """一个标的在 as_of 这一根上的长窗口摘要（全部只用 <= i 的数据）。"""
    b = bars[i]
    ret_bars, range_bars = lookback_bars(bars)
    close = b["close"]
    atr_series = indicators.atr(bars, 14)
    a = atr_series[i] if i < len(atr_series) else None
    rsi_series = indicators.rsi(bars, 14)
    r = rsi_series[i] if i < len(rsi_series) else None
    out = {
        "close": _num(close, 8),
        "atr14": _num(a, 8),
        "atr_pct": _num(a / close * 100.0, 4) if (a is not None and close) else None,
        "rsi14": _num(r, 2),
        "trend": {},
        "channel": {},
        "return_pct": {},
        "range_30d": {},
        "volume": {},
    }
    for n in (20, 60, 120, 200):
        m = ma(bars, i, n)
        out["trend"]["ma%d" % n] = _num(m, 8)
        out["trend"]["ma%d_pct" % n] = _pct(close, m)
    for n in (20, 60):
        hi = indicators.donchian_high(bars, i, n)
        lo = indicators.donchian_low(bars, i, n)
        out["channel"]["high%d" % n] = _num(hi, 8)
        out["channel"]["low%d" % n] = _num(lo, 8)
        out["channel"]["to_high%d_pct" % n] = _pct(close, hi)
    for key, back in ret_bars.items():
        # 边界必须是 `i >= back`：i 是"当前这一根的索引"，回看 back 根要落在
        # bars[i-back] 上，所以前面至少得有 back+1 根。写成 `_enough(i, back)`
        # （= i+1 >= back）时 i=5、back=6 也会过，于是 `bars[-1]` 被当成
        # "6 根之前"——整份列表的最后一根，未来数据就这么漏进来的。
        if i >= back:
            out["return_pct"][key] = _pct(close, bars[i - back]["close"])
        else:
            out["return_pct"][key] = None
    if _enough(i, range_bars):
        win = bars[i - range_bars + 1:i + 1]
        hi30 = max(x["high"] for x in win)
        lo30 = min(x["low"] for x in win)
        out["range_30d"] = {"high": _num(hi30, 8), "low": _num(lo30, 8),
                            "from_high_pct": _pct(close, hi30),
                            "from_low_pct": _pct(close, lo30)}
    else:
        out["range_30d"] = {"high": None, "low": None,
                            "from_high_pct": None, "from_low_pct": None}
    vols = [x.get("volume") for x in bars[max(0, i - 19):i + 1]]
    have = [v for v in vols if v is not None]
    if not have:
        # 没有量数据（老表迁过来还没回填）：如实说没有，不给 0，也不给"猜一个"
        out["volume"] = {"available": False, "last": None, "ma20": None, "ratio": None}
    else:
        last = vols[-1]
        m20 = sum(have) / len(have) if have else None
        out["volume"] = {"available": last is not None, "last": _num(last, 4),
                         "ma20": _num(m20, 4),
                         "ratio": _num(last / m20, 4) if (last is not None and m20) else None,
                         "bars_with_volume": len(have)}
    try:
        reg = regime.evaluate(bars[:i + 1])
        out["regime"] = {"state": reg.get("state"), "text": reg.get("text")}
    except Exception:                       # 制度判不出来不影响别的字段
        out["regime"] = {"state": "unknown", "text": regime.REGIME_TEXT["unknown"]}
    return out


def tf_summary(bars, level=2):
    """一个上下文周期（1h/15m）的紧凑摘要。`level` 越大裁得越狠（体积超限时降级）。"""
    if not bars:
        return None
    i = len(bars) - 1
    b = bars[i]
    close = b["close"]
    out = {"close": _num(close, 8), "bars": len(bars)}
    if level < 2:
        out["ma20"] = _num(ma(bars, i, 20), 8)
        out["ma20_pct"] = _pct(close, ma(bars, i, 20))
        atr_series = indicators.atr(bars, 14)
        a = atr_series[i] if i < len(atr_series) else None
        out["atr_pct"] = _num(a / close * 100.0, 4) if (a is not None and close) else None
        if i >= 20:
            # 20 根**间隔**：从 i-20 到 i 是 20 根；写成 i-19 只有 19 根，名字对不上数
            out["chg20_pct"] = _pct(close, bars[i - 20]["close"])
        else:
            out["chg20_pct"] = None
    if level < 3:
        m20 = ma(bars, i, 20)
        out["where"] = ("均线上方" if (m20 and close > m20)
                        else ("均线下方" if m20 else "均线未成形"))
    return out


def pack(ctx, cap=SIZE_CAP):
    """体积控制：先裁最近 K 线，再裁摘要，最后如实标 `ctx_truncated`。

    为什么是"裁 recent_bars 再裁摘要"而不是反过来：趋势/通道/量比这些摘要字段
    是系统算出来的结论，删掉之后大脑就真的瞎了；而 48 根裸 K 线里最近 24 根
    已经足够看"现在在哪儿"。所以先砍原始数据的尾巴，再降级摘要。
    """
    ctx["ctx_bytes"] = len(_dump(ctx))
    ctx["ctx_truncated"] = None
    if ctx["ctx_bytes"] <= cap:
        return ctx

    # 第 1 档：最近 K 线 48 → 24
    for sym, blk in ctx["symbols"].items():
        rb = blk.get("recent_bars") or []
        if len(rb) > RECENT_BARS_MIN:
            blk["recent_bars"] = rb[-RECENT_BARS_MIN:]
    ctx["ctx_truncated"] = "recent_bars"
    ctx["ctx_bytes"] = len(_dump(ctx))
    if ctx["ctx_bytes"] <= cap:
        return ctx

    # 第 2 档：上下文周期摘要降到最低档（只留最后收盘 + 均线位置）
    for sym, blk in ctx["symbols"].items():
        for tf, one in (blk.get("context") or {}).items():
            if not isinstance(one, dict):
                continue
            for key in ("ma20", "ma20_pct", "atr_pct", "chg20_pct"):
                one.pop(key, None)
            one.setdefault("where", "均线未成形")
    ctx["ctx_truncated"] = "context_tfs"
    ctx["ctx_bytes"] = len(_dump(ctx))
    if ctx["ctx_bytes"] <= cap:
        return ctx

    # 第 3 档：整块长窗口摘要拿掉（只留价格/ATR/持仓/最近 K 线），最坏情况也要能跑
    for sym, blk in ctx["symbols"].items():
        for key in ("trend", "channel", "return_pct", "range_30d", "volume", "context"):
            blk.pop(key, None)
    ctx["ctx_truncated"] = "summaries"
    ctx["ctx_bytes"] = len(_dump(ctx))
    return ctx


def _dump(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), default=str)


def size_kb(n):
    return round(n / 1024.0, 1)
