"""v1.18 第 4 步：资金条的"未平仓风险（含预占）"与"这一拍大脑往返"只读查看器。

页面不算账 —— 这一组测试钉三件服务端事实，页面只是照念：
1. 账户把组合风险拆成 持仓 / 排队预占 / 合计 三个数（prepending 不能丢）；
2. 快照 payload 里带这三个数 + 一句"上限按最近净值算"的口径说明；
3. 模板里确实有那一格和那个查看器（模板被改坏了要能发现）。
"""
from __future__ import annotations

import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from tradeloupe import engine, policy, snapshot  # noqa: E402
from tests.test_v118_step2 import Scripted, mk_bars  # noqa: E402

TEMPLATE = os.path.join(ROOT, "web", "template.html")


class RiskPartsTest(unittest.TestCase):
    def test_pending_orders_are_counted_in_open_risk(self):
        """排队中的单也是"将来要亏的钱"：只报持仓会让用户以为还有整份额度。"""
        syms = ["S%dUSDT" % i for i in range(3)]
        bars = {s: mk_bars([100.0] * 4) for s in syms}
        pipe = engine.PortfolioPipeline(
            bars, lambda: Scripted(enter_at=[0], stop_dist=10.0),
            initial=10_000.0, policy=policy.defaults())
        pipe.step(bars[syms[0]][0]["ts"])
        self.assertEqual(len(pipe.pending_buy), 3)
        acc = pipe.finish()["account"]
        self.assertGreater(acc["open_risk_pending"], 0.0)
        self.assertEqual(acc["open_risk_held"], 0.0)
        self.assertAlmostEqual(acc["open_risk"], acc["open_risk_pending"], delta=1e-6)
        self.assertAlmostEqual(acc["open_risk_parts"]["total"], acc["open_risk"], delta=1e-6)

    def test_filled_position_shows_in_held(self):
        bars = {"AAAUSDT": mk_bars([100.0] * 4)}
        res = engine.run_portfolio(bars, lambda: Scripted(enter_at=[0], stop_dist=10.0),
                                   initial=10_000.0, policy=policy.defaults())
        acc = res["account"]
        self.assertEqual(len(acc["open"]), 1)
        self.assertGreater(acc["open_risk_held"], 0.0)
        self.assertAlmostEqual(acc["open_risk_parts"]["held"], acc["open_risk_held"],
                               delta=1e-6)


class PayloadPartsTest(unittest.TestCase):
    def test_account_payload_has_parts_and_note(self):
        bars = {s: mk_bars([100.0] * 4) for s in ("AAAUSDT", "BBBUSDT")}
        acc = snapshot.build_payload(bars, strategy_name="donchian_atr",
                                     sizing="risk", policy=policy.defaults())["account"]
        for k in ("open_risk", "open_risk_cap", "open_risk_held",
                  "open_risk_pending", "open_risk_parts", "open_risk_cap_note"):
            self.assertIn(k, acc)
        self.assertEqual(set(acc["open_risk_parts"]), {"held", "pending", "total"})


class TemplateHasViewerTest(unittest.TestCase):
    """模板是字符串拼接的，改坏了不会报错 —— 只能钉关键标记。"""

    @classmethod
    def setUpClass(cls):
        with open(TEMPLATE, encoding="utf-8") as fh:
            cls.html = fh.read()

    def test_money_bar_has_the_risk_cell(self):
        self.assertIn('id="topRisk"', self.html)
        self.assertIn('id="topRiskNote"', self.html)
        # 资金条 7 格：净值 + 5 个数字 + 胜负
        self.assertIn("repeat(5,minmax(0,1fr))", self.html)

    def test_beat_viewer_exists_and_says_readonly(self):
        self.assertIn('id="beatBtn"', self.html)
        self.assertIn('id="beatModal"', self.html)
        self.assertIn("function renderBeat()", self.html)
        self.assertIn("只读 · 不改账户、不下单", self.html)
        # 四段 + 组合风险算式，缺一段就等于"看不全"
        for mark in ("这一拍看的是什么", "判断从哪来", "问了大脑什么",
                     "大脑回了什么", "每个标的被判成什么", "组合风险算式"):
            self.assertIn(mark, self.html)

    def test_builtin_brain_is_not_shown_as_a_failed_ask(self):
        # disabled 的占位块要走"内置策略"分支，不能说成"标的 — 个 · 请求号 —"
        self.assertIn("b0.enabled !== false", self.html)


if __name__ == "__main__":
    unittest.main()
