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
