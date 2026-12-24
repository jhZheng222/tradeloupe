"""策略：Donchian 20 突破进场 + ATR(14)x2 吊灯止损 / 10 根低点离场。只做多、现货、1x。

规则必须能一句话说清（新手友好原则）：
  收盘价突破前 20 根最高价 → 下一根开盘买入；
  止损 = 最高价回撤 2 倍 ATR（只上移不下移）；
  收盘跌破前 10 根最低价 → 下一根开盘卖出。
"""

DONCHIAN_ENTRY = 20
DONCHIAN_EXIT = 10
ATR_PERIOD = 14
ATR_MULT = 2.0


def true_ranges(bars):
    out = []
    for i, b in enumerate(bars):
        if i == 0:
            out.append(b["high"] - b["low"])
            continue
        prev_close = bars[i - 1]["close"]
        out.append(max(b["high"] - b["low"], abs(b["high"] - prev_close), abs(b["low"] - prev_close)))
    return out


def atr(bars, period: int = ATR_PERIOD):
    """Wilder 平滑。前 period 根用简单均值，其余递推。返回与 bars 等长的列表，前 period-1 为 None。"""
    trs = true_ranges(bars)
    out = [None] * len(bars)
    if len(bars) < period:
        return out
    first = sum(trs[:period]) / period
    out[period - 1] = first
    for i in range(period, len(bars)):
        out[i] = (out[i - 1] * (period - 1) + trs[i]) / period
    return out


def donchian_high(bars, i: int, n: int = DONCHIAN_ENTRY):
    if i < n:
        return None
    return max(b["high"] for b in bars[i - n:i])


def donchian_low(bars, i: int, n: int = DONCHIAN_EXIT):
    if i < n:
        return None
    return min(b["low"] for b in bars[i - n:i])


def entry_signal(bars, i: int, atrs):
    """第 i 根收盘后是否触发做多信号。返回 (触发, 诊断信息)。"""
    upper = donchian_high(bars, i)
    a = atrs[i]
    diag = {"close": bars[i]["close"], "upper": upper, "atr": a}
    if upper is None or a is None:
        return False, diag
    diag["gap_pct"] = (upper - bars[i]["close"]) / upper * 100
    return bars[i]["close"] > upper, diag
