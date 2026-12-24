"""回调买入：大趋势向上时，等一次超卖砸下来、再等它收回前一根高点才动手。只做多。

为什么要有第二个策略（而不是把 Donchian 调参）：
突破策略只在"有趋势并且肯走"的行情里赚钱，震荡市里它必然反复小亏 —— 这不是
参数问题，是 edge 的种类问题。回调买入吃的是相反的东西：上涨中的恐慌抛售。
两种 edge 各自擅长一种市况，才有"制度开关"可切。

关于和参考资料的差异（必须写清楚，别让人以为这是原策略的移植）：
设计参考资料里 Dip Buyer 是 1 小时框架（均线 200 根≈8 天、RSI(14)、48 根时间离场）。
本项目只有 4 小时 K 线，所以这里做的是"同族规则在 4h 上的近似"：
  · 均线 200 根(1h) ≈ 8.3 天 → 4h 上用 50 根
  · RSI(14) 保留 14 根（RSI 的周期是"信息密度"参数，不能按时间等比放大）
  · 时间离场 48 根(1h ≈ 2 天) → 4h 上用 12 根
它不是原策略，回测数字不能拿去和原文对照。
"""
from __future__ import annotations


from .base import Decision, Strategy
from .. import indicators


class DipBuyerATR(Strategy):
    name = "dip_buyer_atr"
    label = "回调买入：均线上方 + 超卖后收回前高"
    rules = ("价格在 50 根均线上方时，若过去 6 根里 RSI 跌破 30、且当根收盘高过前一根最高价，"
             "下一根开盘买入；止损放在这波低点下方（最多 2 倍 ATR，之后不再移动）；"
             "RSI 回到 60 以上、收盘跌破均线、或持仓满 12 根，下一根开盘卖出。")
    scan_note = ("每 4 小时看一眼：现价在不在 50 根均线上方、最近 24 小时有没有超卖过、"
                 "这一根有没有收回到前一根高点之上。三个都成立才买。")
    params = {"trend_ma": 50, "rsi_period": 14, "rsi_entry": 30, "rsi_exit": 60,
              "atr_period": 14, "atr_mult": 2.0, "dip_lookback": 6, "max_bars": 12}

    def prepare(self, bars):
        closes = [b["close"] for b in bars]
        ma = [indicators.sma(closes, i, self.p["trend_ma"]) for i in range(len(bars))]
        return {"ma": ma, "rsi": indicators.rsi(bars, self.p["rsi_period"]),
                "atr": indicators.atr(bars, self.p["atr_period"]), "_pos_since": None}

    def warmup(self):
        return max(self.p["trend_ma"], self.p["rsi_period"], self.p["atr_period"],
                   self.p["dip_lookback"]) + 1

    def _recent_dip(self, bars, rsi, i):
        """过去 dip_lookback 根（不含当根）里最低的 RSI 和最低价。"""
        lo = max(0, i - self.p["dip_lookback"])
        window_rsi = [v for v in rsi[lo:i] if v is not None]
        dip_rsi = min(window_rsi) if window_rsi else None
        dip_low = min(b["low"] for b in bars[lo:i + 1]) if i >= lo else None
        return dip_rsi, dip_low

    def on_bar(self, bars, i, has_position, cache):
        ma, rsi, atr = cache["ma"][i], cache["rsi"][i], cache["atr"][i]
        close = bars[i]["close"]
        if ma is None or rsi is None or atr is None:
            return Decision(reason="指标还没热起来，不做判断")

        if not has_position:
            cache["_pos_since"] = None
            dip_rsi, dip_low = self._recent_dip(bars, cache["rsi"], i)
            prev_high = bars[i - 1]["high"] if i > 0 else None
            diag = {"close": close, "upper": ma, "ref_label": "趋势均线",
                    "ma": ma, "rsi": rsi, "dip_rsi": dip_rsi, "dip_low": dip_low,
                    "prev_high": prev_high, "atr": atr,
                    "gap_pct": (ma - close) / ma * 100}
            if close <= ma:
                return Decision(diag=diag,
                                reason=f"收盘 {close:,.2f} 在 50 根均线 {ma:,.2f} 下方，趋势不稳，不买")
            if dip_rsi is None or dip_rsi >= self.p["rsi_entry"]:
                shown = "—" if dip_rsi is None else f"{dip_rsi:.1f}"
                return Decision(diag=diag,
                                reason=f"趋势在均线上方，但最近 6 根最低 RSI 只有 {shown}，没超卖，不买")
            if rsi <= self.p["rsi_entry"]:
                return Decision(diag=diag,
                                reason=f"最近超卖过（最低 RSI {dip_rsi:.1f}），但这根 RSI {rsi:.1f} 还没回升，等收回")
            if prev_high is None or close <= prev_high:
                return Decision(diag=diag,
                                reason=f"超卖后正在回升（RSI {rsi:.1f}），但收盘 {close:,.2f} 还没站上前根高点 {prev_high:,.2f}")
            stop_distance = min(close - dip_low, self.p["atr_mult"] * atr) if dip_low else self.p["atr_mult"] * atr
            if stop_distance <= 0:
                stop_distance = self.p["atr_mult"] * atr
            return Decision(enter=True, stop_distance=stop_distance, diag=diag,
                            reason=(f"均线上方回调：最近 6 根最低 RSI {dip_rsi:.1f} 已超卖，"
                                    f"这根 RSI 回到 {rsi:.1f}、收盘 {close:,.2f} 站上前根高点 {prev_high:,.2f}，条件成立"))

        if cache.get("_pos_since") is None:
            cache["_pos_since"] = i
        held = i - cache["_pos_since"]
        diag = {"close": close, "upper": ma, "ref_label": "趋势均线",
                "ma": ma, "rsi": rsi, "atr": atr, "held_bars": held,
                "gap_pct": (ma - close) / ma * 100}
        if rsi > self.p["rsi_exit"]:
            return Decision(exit=True, diag=diag,
                            reason=f"RSI {rsi:.1f} 回到 {self.p['rsi_exit']} 以上，超卖修复完成，离场")
        if close < ma:
            return Decision(exit=True, diag=diag,
                            reason=f"收盘 {close:,.2f} 跌破 50 根均线 {ma:,.2f}，趋势假设失效，离场")
        if held >= self.p["max_bars"]:
            return Decision(exit=True, diag=diag,
                            reason=f"已持有 {held} 根，到 {self.p['max_bars']} 根时间上限，离场")
        return Decision(diag=diag,
                        reason=f"持有第 {held} 根，RSI {rsi:.1f}、收盘在均线 {ma:,.2f} 上方，继续持有（止损不移动）")


STRATEGY_CLASS = DipBuyerATR
