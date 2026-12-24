"""Donchian 20 突破 + ATR(14)×2 吊灯止损，跌破 10 根低点离场。只做多。"""
from __future__ import annotations


from .base import Decision, Strategy
from .. import indicators


class DonchianATR(Strategy):
    name = "donchian_atr"
    label = "Donchian 20 突破 + ATR×2 止损"
    rules = "收盘冲出前 20 根最高价就买；止损跟着最高价上移（2 倍 ATR）；跌破前 10 根最低价就卖。"
    scan_note = "每 4 小时比较一次前 20 根最高价（收盘价冲过才算），只做多、2 个标的各看各的，不预测方向。"
    params = {"entry": 20, "exit": 10, "atr_period": 14, "atr_mult": 2.0}

    def prepare(self, bars):
        return {"atr": indicators.atr(bars, self.p["atr_period"])}

    def warmup(self):
        return max(self.p["entry"], self.p["exit"], self.p["atr_period"]) + 1

    def on_bar(self, bars, i, has_position, cache):
        a = cache["atr"][i]
        close = bars[i]["close"]
        if a is None:
            return Decision(reason="指标还没热起来，不做判断")

        if not has_position:
            upper = indicators.donchian_high(bars, i, self.p["entry"])
            if upper is None:
                return Decision(reason="历史不足 20 根，算不出通道上沿")
            gap = (upper - close) / upper * 100
            diag = {"close": close, "upper": upper, "atr": a, "gap_pct": gap}
            if close > upper:
                return Decision(enter=True, stop_distance=self.p["atr_mult"] * a, diag=diag,
                                reason=f"收盘 {close:,.2f} 突破前 20 根最高 {upper:,.2f}，条件成立")
            return Decision(diag=diag,
                            reason=f"收盘 {close:,.2f}，前 20 根最高 {upper:,.2f}，还差 {gap:.2f}% 没突破")

        low = indicators.donchian_low(bars, i, self.p["exit"])
        trailing = close - self.p["atr_mult"] * a
        if low is not None and close < low:
            return Decision(exit=True, trailing_stop=trailing,
                            diag={"close": close, "low10": low, "atr": a},
                            reason=f"收盘 {close:,.2f} 跌破前 10 根最低 {low:,.2f}，离场")
        return Decision(trailing_stop=trailing, diag={"close": close, "low10": low, "atr": a},
                        reason=f"仍在通道内，止损抬到 {trailing:,.2f}")


STRATEGY_CLASS = DonchianATR
