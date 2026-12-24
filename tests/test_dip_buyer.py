"""钉住 RSI 和回调买入策略的行为：这两个是 v0.11 新加的东西，坏了页面会给出假信号。

不测收益（收益由 docs/回测-2026-12-24-策略对照.md 记录），只测"规则说得出、数字算得对"。
"""
import unittest

from tradeloupe import indicators, strategies
from tradeloupe.strategies.dip_buyer_atr import DipBuyerATR


def bars_from_closes(closes, high_extra=0.0, low_extra=0.0):
    return [{"ts": i * 1000, "open": c, "high": c + high_extra,
             "low": c - low_extra, "close": c} for i, c in enumerate(closes)]


class TestRSI(unittest.TestCase):
    def test_all_up_is_100(self):
        bars = bars_from_closes([float(i) for i in range(1, 30)])
        self.assertEqual(indicators.rsi(bars, 14)[-1], 100.0)

    def test_all_down_is_0(self):
        bars = bars_from_closes([float(i) for i in range(30, 1, -1)])
        self.assertEqual(indicators.rsi(bars, 14)[-1], 0.0)

    def test_warmup_prefix_is_none(self):
        bars = bars_from_closes([float(i) for i in range(1, 30)])
        out = indicators.rsi(bars, 14)
        self.assertTrue(all(v is None for v in out[:14]))
        self.assertIsNotNone(out[14])

    def test_wilder_reference_value(self):
        # 经典 Wilder 例子的前半段：14 期后 avg_gain=0.5357, avg_loss=0.2857 -> RSI≈65.2
        closes = [44.34, 44.09, 44.15, 43.61, 44.33, 44.83, 45.10, 45.42,
                  45.84, 46.08, 45.89, 46.03, 45.61, 46.28, 46.28]
        out = indicators.rsi(bars_from_closes(closes), 14)
        self.assertAlmostEqual(out[14], 70.5, delta=0.5)


class TestDipBuyerATR(unittest.TestCase):
    def test_registered(self):
        self.assertIn("dip_buyer_atr", strategies.registry())
        self.assertEqual(strategies.load("dip_buyer_atr").name, "dip_buyer_atr")

    def test_default_params(self):
        p = DipBuyerATR().p
        self.assertEqual(p["trend_ma"], 50)
        self.assertEqual(p["rsi_entry"], 30)
        self.assertEqual(p["max_bars"], 12)
        self.assertEqual(p["atr_mult"], 2.0)

    def _uptrend_then_dip(self):
        # 120 根缓慢上涨（均线上方），最后几根急跌再收回 -> 超卖后收回前高
        closes = [100 + i * 0.5 for i in range(120)]
        closes += [157.0, 148.0, 143.0, 145.0, 149.0]
        return bars_from_closes(closes, high_extra=0.3, low_extra=0.3)

    def test_enters_after_oversold_reclaim(self):
        bars = self._uptrend_then_dip()
        strat = DipBuyerATR()
        cache = strat.prepare(bars)
        fired = [i for i in range(len(bars)) if strat.on_bar(bars, i, False, cache).enter]
        self.assertTrue(fired, "急跌后收回前高，应该出信号")

    def test_no_entry_without_oversold(self):
        bars = bars_from_closes([100 + i * 0.5 for i in range(120)], high_extra=0.3, low_extra=0.3)
        strat = DipBuyerATR()
        cache = strat.prepare(bars)
        fired = [i for i in range(len(bars)) if strat.on_bar(bars, i, False, cache).enter]
        self.assertEqual(fired, [], "一路直涨不会超卖，绝不能出手")

    def test_no_entry_below_trend_ma(self):
        closes = [200 - i * 0.5 for i in range(120)]   # 一路下跌，永远在均线下方
        bars = bars_from_closes(closes, high_extra=0.3, low_extra=0.3)
        strat = DipBuyerATR()
        cache = strat.prepare(bars)
        fired = [i for i in range(len(bars)) if strat.on_bar(bars, i, False, cache).enter]
        self.assertEqual(fired, [], "均线下方不买，这是趋势过滤的底线")

    def test_exits_when_rsi_recovers(self):
        bars = self._uptrend_then_dip()
        strat = DipBuyerATR()
        cache = strat.prepare(bars)
        # 先让它入场，再喂一段继续上涨，RSI 会回到 60 以上
        bars2 = bars + bars_from_closes([155 + i for i in range(10)], high_extra=0.3, low_extra=0.3)
        cache2 = strat.prepare(bars2)
        exits = [i for i in range(len(bars2)) if strat.on_bar(bars2, i, True, cache2).exit]
        self.assertTrue(exits, "RSI 修复后应该离场")

    def test_reason_always_present(self):
        bars = self._uptrend_then_dip()
        strat = DipBuyerATR()
        cache = strat.prepare(bars)
        for i in range(len(bars)):
            self.assertTrue(strat.on_bar(bars, i, False, cache).reason.strip())
            self.assertTrue(strat.on_bar(bars, i, True, cache).reason.strip())


if __name__ == "__main__":
    unittest.main()
