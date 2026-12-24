"""成本口径：页面、回测、runner 的唯一来源。"""
from __future__ import annotations


FEE_RATE = 0.001        # 手续费 0.1% / 边
SLIPPAGE_RATE = 0.0002  # 滑点 2bp / 边


def buy_fill(price: float) -> float:
    """买入成交价：价格上滑 + 手续费在数量上体现（这里只调整价格，费用单独记账）。"""
    return price * (1 + SLIPPAGE_RATE)


def sell_fill(price: float) -> float:
    return price * (1 - SLIPPAGE_RATE)


def fee(notional: float) -> float:
    return abs(notional) * FEE_RATE


def _fmt_pct(r: float) -> str:
    return ("%.4f" % (r * 100)).rstrip("0").rstrip(".") + "%"


def _fmt_bp(r: float) -> str:
    return ("%.2f" % (r * 10_000)).rstrip("0").rstrip(".") + "bp"


def describe() -> dict:
    """成本的人话描述，页面只能读这里、不许自己写死数字。

    页面上一旦出现"手续费 0.1%"这种字面量，改常量就会让页面立刻说谎 ——
    这是 v0.7 修过的同一类口径债，所以在源头生成、由 payload 下发。
    """
    return {
        "fee_rate": FEE_RATE,
        "slippage_rate": SLIPPAGE_RATE,
        "fee_text": _fmt_pct(FEE_RATE),
        "slippage_text": _fmt_bp(SLIPPAGE_RATE),
        "round_trip_fee_text": _fmt_pct(2 * FEE_RATE),
        "note": "手续费 %s / 边、滑点 %s / 边" % (_fmt_pct(FEE_RATE), _fmt_bp(SLIPPAGE_RATE)),
    }
