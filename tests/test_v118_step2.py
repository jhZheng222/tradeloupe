"""v1.18 第 2 步：组合级未平仓风险（open risk）+ 账本型/展示型参数分开。

用户在第 340 条说"不会出现无资金可用""要有缓冲"，第 386 条之后 leader 拍板：
所有持仓的止损风险合计不得超过净值的一个上限（默认 5%，可调到 20%）。

这一组测试钉四件事：
1. 改观察池上限（max_symbols）**不该**换账本；改 risk_pct / max_open_risk_pct 必须换；
2. 同一拍里多个信号按顺序**串行扣减**组合风险额度，排队中的单也预占；
3. 5 个 1% 的仓位就把 5% 额度用满，第 6 个必须被拦下，且拦的理由是"组合风险到顶"；
4. 止损抬到成本之上的仓位 risk=0，不占额度。
"""
from __future__ import annotations

import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from tradeloupe import engine, policy  # noqa: E402
from tradeloupe.strategies.base import Decision  # noqa: E402

TS0 = 1_735_689_600_000
INT = 14_400_000


def mk_bars(prices, start_ts=TS0):
    return [{"ts": start_ts + i * INT, "open": px, "high": px * 1.002,
             "low": px * 0.998, "close": px} for i, px in enumerate(prices)]


class Scripted:
    """第 i 根按脚本走；enter_at 里的根一律说"买"。"""

    name = "scripted"
    label = "测试用脚本策略"
    rules = "测试"
    p = {}

    def __init__(self, enter_at=None, stop_dist=None):
        self.enter_at = set(enter_at or [])
        self.stop_dist = stop_dist

    def prepare(self, bars):
        return {}

    def warmup(self):
        return 0

    def on_bar(self, bars, i, has_position, cache):
        if has_position:
            return Decision(reason="等", diag={"upper": None, "atr": 0.5})
        if i in self.enter_at:
            return Decision(enter=True, stop_distance=self.stop_dist,
                            reason="脚本买入", diag={"upper": None, "atr": 0.5})
        return Decision(reason="等", diag={"upper": None, "atr": 0.5})


class PolicyFingerprintTest(unittest.TestCase):
    def test_watchlist_cap_does_not_change_the_ledger(self):
        """改"最多看几个"只是看得多少，不该把账户切成新的一本。"""
        a = policy.defaults()
        b = dict(a, max_symbols=a["max_symbols"] + 10)
        self.assertEqual(policy.fingerprint(a), policy.fingerprint(b))

    def test_money_rules_change_the_ledger(self):
        base = policy.defaults()
        for k, v in (("risk_pct", 2.0), ("max_position_pct", 30.0),
                     ("max_total_exposure_pct", 70.0), ("max_open_risk_pct", 8.0),
                     ("max_positions", 2), ("max_adds", 1),
                     ("min_order_pct", 1.0), ("sizing", "equal")):
            with self.subTest(key=k):
                self.assertNotEqual(policy.fingerprint(base),
                                    policy.fingerprint(dict(base, **{k: v})))

    def test_open_risk_has_a_range_and_a_plain_language_summary(self):
        self.assertIn("max_open_risk_pct", policy.RANGES)
        lo, hi, text = policy.RANGES["max_open_risk_pct"]
        self.assertLess(lo, hi)
        self.assertIn("风险", text)
        self.assertIn("全部仓位合计最多亏", policy.summary(policy.defaults()))

    def test_open_risk_turns_into_a_fraction(self):
        pol = policy.as_fractions(dict(policy.defaults(), max_open_risk_pct=7.5))
        self.assertAlmostEqual(pol["max_open_risk"], 0.075)


class OpenRiskTest(unittest.TestCase):
    def test_five_one_percent_positions_use_the_whole_five_percent(self):
        """5% 组合风险上限 + 每笔 1%：第 6 个信号必须被拦，理由是组合风险到顶。"""
        syms = ["S%dUSDT" % i for i in range(6)]
        bars = {s: mk_bars([100.0] * 4) for s in syms}
        pol = policy.defaults()          # risk 1% / 单仓 20% / 总敞口 80% / 组合风险 5%
        res = engine.run_portfolio(bars, lambda: Scripted(enter_at=[0], stop_dist=10.0),
                                   initial=10_000.0, policy=pol)
        acc = res["account"]
        self.assertEqual(len(acc["open"]), 5, "5 个 1% 刚好用满 5%")
        codes = [b["code"] for b in acc["blocks"]]
        self.assertIn("open_risk_full", codes)
        # 拦的理由要说钱：已经用掉多少、上限多少、还剩多少
        text = [b["text"] for b in acc["blocks"] if b["code"] == "open_risk_full"][0]
        self.assertIn("风险", text)
        # 账上带出的组合风险要 ≤ 上限（这里 5% × 1 万 = 500）
        self.assertLessEqual(acc["open_risk"], acc["open_risk_cap"] + 1e-6)
        self.assertAlmostEqual(acc["open_risk_cap"], 500.0, delta=1.0)
        # 每个仓位自己的风险额加总 = 账户的"持仓已用"那一格（页面不用自己加）
        self.assertAlmostEqual(
            acc["open_risk_held"], sum(p["risk_amount"] for p in acc["open"]), delta=1e-6)
        # open_risk 是"含预占"的合计：持仓 + 排队
        self.assertAlmostEqual(acc["open_risk"],
                               acc["open_risk_held"] + acc["open_risk_pending"], delta=1e-6)

    def test_same_beat_orders_are_deducted_one_after_another(self):
        """同一拍 6 个信号：额度必须按顺序一个个扣，不能每个都拿"下单前的空额度"判。"""
        syms = ["S%dUSDT" % i for i in range(6)]
        bars = {s: mk_bars([100.0] * 4) for s in syms}
        pipe = engine.PortfolioPipeline(
            bars, lambda: Scripted(enter_at=[0], stop_dist=10.0),
            initial=10_000.0, policy=policy.defaults())
        ts = bars[syms[0]][0]["ts"]
        pipe.step(ts)
        # 一拍之后、成交之前：5 张单已排队，每张预占 100 元风险
        self.assertEqual(len(pipe.pending_buy), 5, sorted(pipe.pending_buy))
        reserved = sum(w.get("risk_reserve") or 0.0 for w in pipe.pending_buy.values())
        self.assertAlmostEqual(reserved, 500.0, delta=1.0)
        self.assertAlmostEqual(pipe.open_risk_used(), reserved, delta=1e-6)

    def test_locked_profit_position_reserves_nothing(self):
        """止损已经抬到成本之上的仓位：打到止损也是赚，不占组合风险额度。"""
        class Raise(Scripted):
            def on_bar(self, bars, i, has_position, cache):
                if i == 0 and not has_position:
                    return Decision(enter=True, stop_distance=10.0, reason="开仓",
                                    diag={"upper": None, "atr": 0.5})
                if has_position:
                    # 价格一路往上走：先把止损抬到成本之上，加一笔，
                    # 等加仓把加权成本抬上去后再把止损抬到加权成本之上
                    stop = 100.2 if i == 1 else (101.0 if i >= 3 else None)
                    return Decision(add=(i == 2), trailing_stop=stop, reason="抬止损",
                                    diag={"upper": None, "atr": 0.5})
                return Decision(reason="等", diag={"upper": None, "atr": 0.5})

        res = engine.run_portfolio({"AAAUSDT": mk_bars([100.0, 100.5, 101.0, 101.5, 102.0, 102.5])},
                                   Raise, initial=10_000.0, policy=policy.defaults())
        pos = res["account"]["open"][0]
        self.assertEqual(pos["risk_amount"], 0.0)
        self.assertGreater(pos["locked_profit"], 0.0)
        self.assertAlmostEqual(res["account"]["open_risk"], 0.0, delta=1e-6)

    def test_equal_sizing_reserves_nothing(self):
        """等额分仓是回测对照口径，没有风险预算，自然也不该有组合风险额度。"""
        syms = ["S%dUSDT" % i for i in range(3)]
        bars = {s: mk_bars([100.0] * 4) for s in syms}
        res = engine.run_portfolio(bars, lambda: Scripted(enter_at=[0], stop_dist=10.0),
                                   initial=10_000.0, sizing="equal",
                                   policy=policy.defaults())
        self.assertEqual(len(res["account"]["open"]), 3)
        self.assertNotIn("open_risk_full", [b["code"] for b in res["account"]["blocks"]])


class AccountPayloadTest(unittest.TestCase):
    def test_page_reads_open_risk_from_the_ledger(self):
        """页面资金条那一格读账户给的数，不自己把 risk_amount 加一遍。"""
        from tradeloupe import snapshot
        syms = ["S%dUSDT" % i for i in range(4)]
        bars = {s: mk_bars([100.0] * 4) for s in syms}
        acc = snapshot.build_account(bars, strategy_name="donchian_atr", sizing="risk",
                                     policy=policy.defaults())
        self.assertIn("open_risk", acc)
        self.assertIn("open_risk_cap", acc)
        self.assertAlmostEqual(acc["open_risk_cap"], 500.0, delta=1.0)
        self.assertAlmostEqual(
            acc["open_risk"], sum(r["risk_amount"] for r in acc["open_positions"]),
            delta=0.05)


if __name__ == "__main__":
    unittest.main()
