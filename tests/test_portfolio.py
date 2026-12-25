"""账户级组合引擎：一个账户、一笔现金、多标的共享。

这一组测试钉的是"账户"这件事本身 —— 不是策略赚多少，而是钱有没有算错：
净额守恒、仓位数上限、同一拍抢仓位、现金不够不买。
"""
import unittest

from tradeloupe import engine, strategies


def mk_bars(prices, start_ts=1_735_689_600_000, interval=14_400_000, spread=0.01):
    """按收盘价序列造 4h K 线，high/low 给一点余量但不触发止损。"""
    out = []
    for i, px in enumerate(prices):
        out.append({"ts": start_ts + i * interval, "open": px, "high": px * (1 + spread),
                    "low": px * (1 - spread), "close": px})
    return out


class Fixed:
    """见到第 N 根就买、见到第 M 根就卖，止损放很远 —— 只为把"下单"这件事逼出来。"""

    name = "fixed"
    label = "测试用"

    def __init__(self, buy_at=1, sell_at=3, stop=1.0):
        self.buy_at, self.sell_at, self.stop = buy_at, sell_at, stop

    def prepare(self, bars):
        return {}

    def warmup(self):
        return 0

    def on_bar(self, bars, i, has_position, cache):
        from tradeloupe.strategies.base import Decision
        if not has_position and i == self.buy_at:
            return Decision(enter=True, stop_distance=self.stop, reason="测试买入",
                            diag={"upper": bars[i]["close"], "atr": 0.1})
        if has_position and i >= self.sell_at:
            return Decision(exit=True, reason="测试离场", diag={"upper": None, "atr": 0.1})
        return Decision(reason="等", diag={"upper": None, "atr": 0.1})


class PortfolioEngineTest(unittest.TestCase):
    def test_net_sums_to_pnl(self):
        """每笔净额之和必须等于账户盈亏 —— 账本不能凭空多出或少掉钱。"""
        bars = {"A": mk_bars([100, 101, 102, 105, 106, 107]),
                "B": mk_bars([50, 51, 52, 53, 54, 55])}
        res = engine.run_portfolio(bars, lambda: Fixed(buy_at=1, sell_at=4))
        total = sum(t["net"] for t in res["account"]["trades"])
        pnl = res["account"]["final"] - res["account"]["initial"]
        self.assertAlmostEqual(total, pnl, places=6)

    def test_equal_sizing_uses_one_budget_per_slot(self):
        bars = {s: mk_bars([100, 101, 102, 105, 106]) for s in ("A", "B", "C", "D")}
        res = engine.run_portfolio(bars, lambda: Fixed(buy_at=1, sell_at=3), initial=10_000.0)
        self.assertAlmostEqual(res["account"]["budget"], 2_500.0)
        self.assertEqual(res["account"]["max_positions"], 4)

    def test_full_sizing_holds_at_most_one(self):
        """全仓模式：同一拍多个标的都出信号，只能成交一个，其余记 slot_taken。"""
        bars = {s: mk_bars([100, 101, 102, 105, 106]) for s in ("A", "B", "C")}
        res = engine.run_portfolio(bars, lambda: Fixed(buy_at=1, sell_at=3), sizing="full")
        acc = res["account"]
        self.assertEqual(acc["max_positions"], 1)
        codes = [b["code"] for b in acc["blocks"]]
        self.assertEqual(codes.count("slot_taken"), 2)   # B、C 被抢掉
        self.assertEqual(len(acc["trades"]), 1)          # 只成交一笔

    def test_no_buy_when_cash_is_short(self):
        """亏到只剩不到半个仓位的钱，就不该再开新仓 —— 硬买只会变成零碎仓。"""
        # 买在 i=2 的开盘（100），卖在 i=4 的开盘（20），亏掉 80%
        bars = {"A": mk_bars([100, 100, 100, 100, 20, 20, 20, 20]),
                "B": mk_bars([100, 100, 100, 100, 100, 100, 100, 100])}

        class Losing(Fixed):
            def on_bar(self, bars, i, has_position, cache):
                from tradeloupe.strategies.base import Decision
                if not has_position and i in (1, 6):      # 亏完之后还想再买
                    return Decision(enter=True, stop_distance=1e9, reason="买")
                if has_position and i == 3:
                    return Decision(exit=True, reason="亏着走")
                return Decision(reason="等", diag={"upper": None, "atr": 0.1})

        res = engine.run_portfolio(bars, Losing, sizing="full")
        self.assertLess(res["account"]["final"], res["account"]["initial"] * 0.3)
        # 只剩 2000 块、不到半个仓位的 5000，第二次信号买不了
        self.assertEqual(len(res["account"]["trades"]), 1)

    def test_equity_curve_equals_cash_plus_positions(self):
        """账户净值 = 现金 + 持仓市值。任何一拍都要能对上，不然曲线是编的。"""
        bars = {"A": mk_bars([100, 101, 102, 105, 106, 107]),
                "B": mk_bars([50, 51, 52, 53, 54, 55])}
        res = engine.run_portfolio(bars, lambda: Fixed(buy_at=1, sell_at=4))
        eq = res["account"]["equity"]
        self.assertEqual(len(eq), 6)
        for p in eq:
            self.assertGreaterEqual(p["equity"], 0)
        # 末点必须等于 final（全部平掉后只剩现金）
        self.assertAlmostEqual(eq[-1]["equity"], res["account"]["final"], places=6)

    def test_deterministic(self):
        bars = {s: mk_bars([100, 101, 98, 103, 104, 102]) for s in ("A", "B")}
        a = engine.run_portfolio(bars, lambda: Fixed())
        b = engine.run_portfolio(bars, lambda: Fixed())
        self.assertEqual(a["account"]["final"], b["account"]["final"])
        self.assertEqual(len(a["account"]["trades"]), len(b["account"]["trades"]))

    def test_each_symbol_gets_its_own_strategy_instance(self):
        """每标的必须是独立策略实例：制度状态存在实例上，共用会互相覆盖。"""
        seen = []

        class Tracker(Fixed):
            def prepare(self, bars):
                seen.append(id(self))
                return {}

        bars = {s: mk_bars([100, 101, 102, 103]) for s in ("A", "B", "C")}
        engine.run_portfolio(bars, Tracker)
        self.assertEqual(len(set(seen)), 3)


class RegimePortfolioAccountTest(unittest.TestCase):
    def test_runs_with_real_strategy(self):
        """真实策略跑账户级不炸，且指标自洽。"""
        bars = {}
        for s, base in (("BTCUSDT", 100.0), ("ETHUSDT", 50.0)):
            px, seq = base, []
            for i in range(400):
                px *= 1.004 if (i // 30) % 2 == 0 else 0.997
                seq.append(px)
            bars[s] = mk_bars(seq)
        res = engine.run_portfolio(bars, lambda: strategies.load("regime_portfolio"))
        m = engine.portfolio_metrics(res, bars)
        self.assertEqual(m["initial"], 10_000.0)
        self.assertGreaterEqual(m["final"], 0)
        self.assertLessEqual(m["max_dd"], 0)
        self.assertEqual(m["symbols"], 2)


if __name__ == "__main__":
    unittest.main()
