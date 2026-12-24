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
