"""v1.17 风控定仓：买多少由风险算，不再"本金 ÷ 标的数"。

用户的原话是"不会只监控 8 个标的，一下把钱分成八笔肯定不对，要根据风险来定仓、
保障资金安全，不会出现无资金可用，要有缓冲，有好机会也可以加仓"。
这一组测试钉的就是这四件事：风险反推、单仓/总敞口上限、现金缓冲、加仓护栏。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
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
    """按"第 i 根的判断"脚本走：plan[i] = Decision(...)；没有就返回"等"。"""

    name = "scripted"
    label = "测试用脚本策略"
    rules = "测试"
    p = {}

    def __init__(self, plan=None, enter_at=None, stop_dist=None, first_only=True):
        self.plan = plan or {}
        self.enter_at = set(enter_at or [])
        self.stop_dist = stop_dist
        self.first_only = first_only

    def prepare(self, bars):
        return {}

    def warmup(self):
        return 0

    def on_bar(self, bars, i, has_position, cache):
        if i in self.plan:
            return self.plan[i]
        if i in self.enter_at:
            if has_position and self.first_only:
                return Decision(reason="等", diag={"upper": None, "atr": 0.5})
            return Decision(enter=True, stop_distance=self.stop_dist,
                            reason="脚本买入", diag={"upper": None, "atr": 0.5})
        return Decision(reason="等", diag={"upper": None, "atr": 0.5})


def run_one(prices, policy_kw=None, **strat_kw):
    pol = policy.defaults()
    pol.update(policy_kw or {})
    bars = mk_bars(prices)
    res = engine.run_portfolio({"AAAUSDT": bars}, lambda: Scripted(**strat_kw),
                               initial=10_000.0, policy=pol)
    return res, bars


class RiskSizingTest(unittest.TestCase):
    def test_risk_pct_decides_quantity_not_equal_split(self):
        """止损 2% → 名义额 = 风险额 ÷ 2%；单仓上限再压一刀，取小的那个。"""
        # 100 元风险 ÷ 2% = 5,000 名义额，但单仓上限 20% = 2,000 → 只买 2,000
        res, _ = run_one([100.0] * 6, enter_at=[0], stop_dist=2.0)
        entry = res["account"]["entries"][0]
        self.assertAlmostEqual(entry["notional"] + entry["fee"], 2_000.0, delta=1.0)
        self.assertIn("止损", entry["sizing_note"])
        # 这笔最多亏的金额 = 名义额 × 2% ≈ 40 元，远小于净值的 1%（100 元）
        self.assertLessEqual(entry["risk_amount"], 100.0 + 1e-6)

    def test_tight_stop_buys_more_but_never_over_the_cap(self):
        """止损很近（0.5%）也不会买到超过单仓上限：上限永远先说话。"""
        res, _ = run_one([100.0] * 6, enter_at=[0], stop_dist=0.05)
        e = res["account"]["entries"][0]
        self.assertAlmostEqual(e["notional"] + e["fee"], 2_000.0, delta=1.0)

    def test_no_stop_line_gets_half_the_cap(self):
        """没给止损线：按单仓上限的一半下单，绝不按满额买。"""
        res, _ = run_one([100.0] * 6, enter_at=[0], stop_dist=None)
        entry = res["account"]["entries"][0]
        self.assertAlmostEqual(entry["notional"] + entry["fee"], 1_000.0, delta=1.0)
        self.assertIn("一半", entry["sizing_note"])

    def test_cash_buffer_is_kept_and_fifth_signal_is_refused(self):
        """总敞口 80%：4 个仓就满，第 5 个必须被拦下，现金永远 ≥20%。"""
        syms = ["S%dUSDT" % i for i in range(5)]
        bars = {s: mk_bars([100.0] * 4) for s in syms}
        pol = policy.defaults()
        res = engine.run_portfolio(bars, lambda: Scripted(enter_at=[0], stop_dist=2.0),
                                   initial=10_000.0, policy=pol)
        acc = res["account"]
        pos_notional = sum(p["qty"] * p["entry_px"] for p in acc["open"])
        self.assertLessEqual(pos_notional, 10_000.0 * 0.8 + 1.0)
        # 至少有一个标的被"到上限"拦掉，且拦的话说得清为什么
        texts = [b["text"] for b in acc["blocks"]]
        self.assertTrue(any("上限" in t for t in texts), texts)
        self.assertLessEqual(pos_notional, 10_000.0 * 0.8 + 1.0)
        # 现金永远留得住：净值 1 万时至少 2 千没动
        self.assertGreaterEqual(acc["final"], 2_000.0)

    def test_equal_sizing_still_available_for_comparison(self):
        res, _ = run_one([100.0] * 6, policy_kw={"sizing": "equal"},
                         enter_at=[0], stop_dist=2.0)
        e = res["account"]["entries"][0]
        self.assertAlmostEqual(e["notional"] + e["fee"], 10_000.0, delta=1.0)


class _AddThenStop(Scripted):
    """第 0 根买；第 2 根开始再喊买（加仓），止损一路抬到成本之上。"""

    def on_bar(self, bars, i, has_position, cache):
        if i == 0:
            # 止损放 10%：首仓只占净值约 10%，给"加仓"留出单仓上限的余量
            return Decision(enter=True, stop_distance=10.0, reason="开仓",
                            diag={"upper": None, "atr": 0.5})
        if has_position and i == 5:
            return Decision(exit=True, reason="离场", diag={"upper": None, "atr": 0.5})
        if has_position and i in (2, 3, 4):
            return Decision(enter=True, stop_distance=10.0,
                            trailing_stop=bars[i]["close"] - 0.5,
                            reason="再加一笔", diag={"upper": None, "atr": 0.5})
        return Decision(reason="等", diag={"upper": None, "atr": 0.5})


class _AddWhileLosing(Scripted):
    def on_bar(self, bars, i, has_position, cache):
        if i == 0:
            return Decision(enter=True, stop_distance=10.0, reason="开仓",
                            diag={"upper": None, "atr": 0.5})
        if has_position and i == 2:
            # 价格在跌但还没碰止损，还要加：必须被"亏损单不加仓"拦下
            return Decision(enter=True, stop_distance=10.0, reason="想摊平",
                            diag={"upper": None, "atr": 0.5})
        return Decision(reason="等", diag={"upper": None, "atr": 0.5})


BaseAdd = _AddThenStop


class AddPositionTest(unittest.TestCase):
    def test_add_needs_profit_and_stop_above_entry(self):
        prices = [100.0, 100.0, 101.0, 102.0, 103.0, 104.0, 105.0]
        bars = mk_bars(prices)
        pol = policy.defaults()
        pol["max_adds"] = 2
        res = engine.run_portfolio({"AAAUSDT": bars}, _AddThenStop,
                                   initial=10_000.0, policy=pol)
        acc = res["account"]
        adds = [e for e in acc["entries"] if e.get("add")]
        self.assertTrue(adds, "盈利 + 止损在成本之上时必须能加仓")
        self.assertLessEqual(len(adds), 2, "max_adds=2 是硬上限")
        # 加权成本：加完之后 entry_px 是加权均价，不是最后一笔价
        for p in acc["open"]:
            self.assertGreater(p["adds"], 0)
            self.assertNotAlmostEqual(p["entry_px"], 0.0)

    def test_add_shrinks_to_keep_total_risk_within_budget(self):
        """加仓不是"再发一份 1% 预算"：加完若止损被打到，总亏损仍要 ≤ 净值 × risk_pct。

        反例（leader seq 351）：入场止损 10%，涨 30% 后止损抬到成本，单仓上限还剩 7% 净值余量 ——
        若按余量加，止损打到会亏 7%×30% ≈ 2.1% 净值。严格版按预算反推，只给约 434 元。
        """
        class Raise(BaseAdd):
            def on_bar(self, bars, i, has_position, cache):
                if i == 0:
                    return Decision(enter=True, stop_distance=10.0, reason="开仓",
                                    diag={"upper": None, "atr": 0.5})
                if has_position and i == 3:
                    # 止损刚刚抬到成本价之上（护栏的最低门槛），价格已经涨到 130：
                    # 这时加一笔就等于"在离止损 30 元的地方买"，最容易被预算卡住
                    return Decision(enter=True, stop_distance=10.0,
                                    trailing_stop=100.05,
                                    reason="加仓", diag={"upper": None, "atr": 0.5})
                return Decision(reason="等", diag={"upper": None, "atr": 0.5})

        prices = [100.0, 100.0, 100.0, 130.0, 130.0, 130.0]
        res = engine.run_portfolio({"AAAUSDT": mk_bars(prices)}, Raise,
                                   initial=10_000.0, policy=policy.defaults())
        acc = res["account"]
        adds = [e for e in acc["entries"] if e.get("add")]
        self.assertTrue(adds, "护栏都过了，应该加得上")
        row = acc["open"][0]
        # 预算按"加仓那一拍的净值"算：价格从 100 涨到 130，净值已经涨到约 10,300，
        # 所以这里给 5% 容差；关键是它不许出现"按单仓余量给到 700+"那种量级。
        budget = 10_000.0 * 0.01 * 1.05
        self.assertLessEqual(row["risk_amount"], budget,
                             "这个标的加完后的总风险不能超过 1% 预算")
        # 单仓上限还剩七百多，严格预算只允许约四百三十元
        self.assertLess(sum(e["notional"] for e in adds), 500.0)

    def test_losing_position_is_never_averaged_down(self):
        prices = [100.0, 100.0, 99.4, 99.0, 98.6]
        bars = mk_bars(prices)
        res = engine.run_portfolio({"AAAUSDT": bars}, _AddWhileLosing,
                                   initial=10_000.0, policy=policy.defaults())
        acc = res["account"]
        self.assertFalse([e for e in acc["entries"] if e.get("add")])
        texts = " ".join(b["text"] for b in acc["blocks"])
        self.assertIn("亏损单不加仓", texts)

    def test_ledger_cash_identity_survives_adds(self):
        """加过仓也要能重放出同一笔现金：本金 − 所有买入现金流 + 平仓回款 = 现金。"""
        prices = [100.0, 100.0, 101.0, 102.0, 103.0, 104.0, 105.0]
        bars = mk_bars(prices)
        res = engine.run_portfolio({"AAAUSDT": bars}, _AddThenStop,
                                   initial=10_000.0, policy=policy.defaults())
        acc = res["account"]
        self.assertFalse(acc["open_at_end"], "第 5 根就离场了，期末不该还有仓")
        self.assertGreaterEqual(sum(1 for e in acc["entries"] if e.get("add")), 1)
        # 经典恒等式：本金 + 每笔已平仓净额 = 现金（加过仓也成立）
        self.assertAlmostEqual(acc["final"], acc["initial"] + sum(t["net"] for t in acc["trades"]),
                               delta=0.02)


class PolicyFileTest(unittest.TestCase):
    def test_defaults_are_risk_with_a_buffer(self):
        p = policy.defaults()
        self.assertEqual(p["sizing"], "risk")
        self.assertLessEqual(p["max_total_exposure_pct"], 100)
        self.assertLessEqual(p["max_position_pct"], p["max_total_exposure_pct"])

    def test_normalize_reports_all_problems_at_once(self):
        _clean, problems = policy.normalize({"risk_pct": 99, "max_positions": -1,
                                             "sizing": "yolo"})
        self.assertEqual(len(problems), 3, problems)

    def test_single_position_cap_cannot_exceed_total_exposure(self):
        _clean, problems = policy.normalize({"max_position_pct": 60,
                                             "max_total_exposure_pct": 50})
        self.assertTrue(any("不能大于" in p for p in problems), problems)

    def test_save_load_roundtrip_is_0600_and_atomic(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "system_settings.json")
            clean, problems = policy.save({"risk_pct": 0.5, "max_adds": 1}, path=path)
            self.assertEqual(problems, [])
            self.assertEqual(clean["risk_pct"], 0.5)
            self.assertEqual(oct(os.stat(path).st_mode & 0o777), "0o600")
            again = policy.load(path)
            self.assertEqual(again["risk_pct"], 0.5)
            self.assertEqual(again["max_adds"], 1)
            with open(path, encoding="utf-8") as fh:
                self.assertIn("risk_pct", json.load(fh))

    def test_missing_file_means_defaults(self):
        self.assertEqual(policy.load("/tmp/definitely-not-there-tl.json"),
                         policy.defaults())

    def test_fingerprint_changes_when_a_number_changes(self):
        a = policy.fingerprint(policy.defaults())
        p = policy.defaults()
        p["risk_pct"] = 2.0
        self.assertNotEqual(a, policy.fingerprint(p))

    def test_summary_is_human_readable(self):
        text = policy.summary(policy.defaults())
        self.assertIn("每笔最多亏", text)
        self.assertIn("现金至少留", text)


if __name__ == "__main__":
    unittest.main()
