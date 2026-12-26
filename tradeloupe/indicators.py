"""通用指标：所有策略共用，避免每个策略各写一遍。"""
from __future__ import annotations



def true_ranges(bars):
    out = []
    for i, b in enumerate(bars):
        if i == 0:
            out.append(b["high"] - b["low"])
            continue
        prev_close = bars[i - 1]["close"]
        out.append(max(b["high"] - b["low"], abs(b["high"] - prev_close), abs(b["low"] - prev_close)))
    return out


def atr(bars, period=14):
    """Wilder 平滑。前 period 根用简单均值，其余递推；不足 period 返回 None。"""
    trs = true_ranges(bars)
    out = [None] * len(bars)
    if len(bars) < period:
        return out
    out[period - 1] = sum(trs[:period]) / period
    for i in range(period, len(bars)):
        out[i] = (out[i - 1] * (period - 1) + trs[i]) / period
    return out


def rsi(bars, period=14):
    """Wilder RSI。与前 period 根内不足时返回 None；全程无跌时给 100。"""
    n = len(bars)
    out = [None] * n
    if n <= period:
        return out
    gains, losses = [], []
    for i in range(1, n):
        change = bars[i]["close"] - bars[i - 1]["close"]
        gains.append(max(change, 0.0))
        losses.append(max(-change, 0.0))
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    out[period] = 100.0 if avg_loss == 0 else 100 - 100 / (1 + avg_gain / avg_loss)
    for i in range(period + 1, n):
        avg_gain = (avg_gain * (period - 1) + gains[i - 1]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i - 1]) / period
        out[i] = 100.0 if avg_loss == 0 else 100 - 100 / (1 + avg_gain / avg_loss)
    return out


def donchian_high(bars, i, n):
    if i < n:
        return None
    return max(b["high"] for b in bars[i - n:i])


def donchian_low(bars, i, n):
    if i < n:
        return None
    return min(b["low"] for b in bars[i - n:i])


def sma(values, i, n):
    window = [v for v in values[max(0, i - n + 1):i + 1] if v is not None]
    return sum(window) / len(window) if window else None


# ---------------------------------------------------------------- 周期推断（v1.21）
# 以前"一天几根"是写死的 6（4h 专属）。决策周期可配以后，凡是按"天/7 天/30 天"
# 折算根数的地方（regime 的日聚合、context 的回看窗口、大脑的 warmup）都必须跟着走。
# 这里不要求调用方传配置：**从 K 线自己的间隔推**，推不出来才退回 4h 的 6。
BARS_PER_DAY_FALLBACK = 6      # 4h × 6 = 24h


def bar_ms(bars):
    """相邻两根的间隔（毫秒）。取最近几根的中位数，容忍末尾缺根。"""
    if not bars or len(bars) < 2:
        return None
    gaps = [bars[i]["ts"] - bars[i - 1]["ts"]
            for i in range(max(1, len(bars) - 6), len(bars))]
    gaps = sorted(g for g in gaps if g and g > 0)
    if not gaps:
        return None
    return gaps[len(gaps) // 2]


def bars_per_day(bars):
    """一天几根：由 K 线间隔推，认不出来就退回 6（4h）。"""
    ms = bar_ms(bars)
    if not ms:
        return BARS_PER_DAY_FALLBACK
    return max(1, int(round(86_400_000.0 / ms)))
