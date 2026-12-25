"""v0.7 风控检查说真话：共享筛选函数、risk 字段由数据决定、页面文案不再承诺没实现的规则。

不联网、不跑浏览器：策略用假的替身，只测"判断与文案"这一层。
"""
from __future__ import annotations

import os
import re
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from tradeloupe import engine, snapshot, strategies      # noqa: E402
from tradeloupe.strategies.base import Decision, Strategy  # noqa: E402

H = 4 * 3600 * 1000
T0 = 1735689600000


def bars(n=80, px=100.0):
    out = []
    for i in range(n):
        p = px * (1 + (0.01 if i % 5 else -0.008))
        out.append({"ts": T0 + i * H, "open": p, "high": p * 1.01, "low": p * 0.99,
                    "close": p, "close_ts": T0 + i * H + H - 1})
        px = p
    return out


class ScreenTest(unittest.TestCase):
    """可执行筛选：三种情形 + 它就是 engine 和 snapshot 共用的那一份。"""

    def test_blocks_when_already_in_position(self):
        ok, code, text = engine.screen(Decision(enter=True, stop_distance=50.0), True)
        self.assertFalse(ok)
        self.assertEqual(code, "already_in_position")
        self.assertEqual(text, engine.BLOCK_TEXT["already_in_position"])
        self.assertIn("不重复买", text)

    def test_blocks_when_no_stop_distance(self):
        ok, code, text = engine.screen(Decision(enter=True, stop_distance=None), False)
        self.assertFalse(ok)
        self.assertEqual(code, "no_stop_distance")
        self.assertEqual(text, engine.BLOCK_TEXT["no_stop_distance"])
        self.assertIn("止损距离", text)

    def test_passes_when_flat_with_stop(self):
        ok, code, text = engine.screen(Decision(enter=True, stop_distance=50.0), False)
        self.assertTrue(ok)
        self.assertEqual((code, text), ("", ""))

    def test_no_signal_is_not_a_block(self):
        ok, code, text = engine.screen(Decision(enter=False), False)
        self.assertFalse(ok)
        self.assertEqual((code, text), ("", ""), "没出信号不算被拦，别在页面上说拦截")

    def test_rules_match_block_text(self):
        """页面上列的规则码必须和真正会拦的码一一对应，不能多也不能少。"""
        codes = [r["code"] for r in engine.SCREEN_RULES]
        self.assertEqual(sorted(codes), sorted(engine.BLOCK_TEXT.keys()))


class _AlwaysEnterNoStop(Strategy):
    name = "fake_enter_no_stop"
    label = "假策略（永远想买、不给止损）"
    rules = "永远出信号但不给止损距离"

    def on_bar(self, b, i, has_position, cache):
        return Decision(enter=True, reason="假策略：就想买")


class _EnterOnlyAtEnd(Strategy):
    """只在最后一根出信号：前面一直空仓，所以最后一根是真·可以买的状态。"""
    name = "fake_enter_at_end"
    label = "假策略（最后一根才想买）"
    rules = "只在最后一根出信号并给止损距离"

    def on_bar(self, b, i, has_position, cache):
        last = (i == len(b) - 1)
        return Decision(enter=last, stop_distance=3.0 if last else None,
                        reason="假策略：最后一根才想买")


class _NeverEnter(Strategy):
    name = "fake_flat"
    label = "假策略（永不出信号）"
    rules = "永远不出信号"

    def on_bar(self, b, i, has_position, cache):
        return Decision(enter=False, reason="假策略：不动")


class LastDecisionRiskTest(unittest.TestCase):
    """last_decision 的 risk 三态必须是算出来的，不能恒 True。"""

    def _snapshot_with(self, strat):
        """把 build_symbol 里的 strategies.load 换掉，其余走真实代码路径。"""
        orig = strategies.load
        strategies.load = lambda name: strat
        try:
            return snapshot.build_symbol(bars(), strat.name, 10_000.0, "FAKE")
        finally:
            strategies.load = orig

    def test_blocked_when_signal_has_no_stop(self):
        d = self._snapshot_with(_AlwaysEnterNoStop())["last_decision"]
        self.assertEqual(d["risk_state"], "blocked")
        self.assertFalse(d["risk_pass"], "被拦的时候 risk_pass 必须是 false")
        self.assertEqual(d["risk_code"], "no_stop_distance")
        self.assertIn("止损距离", d["risk_note"])

    def test_idle_when_no_signal(self):
        d = self._snapshot_with(_NeverEnter())["last_decision"]
        self.assertEqual(d["risk_state"], "idle")
        self.assertFalse(d["risk_pass"])
        self.assertEqual(d["risk_code"], "", "没出信号不该给拦截码")
        self.assertEqual(d["risk_note"], "")

    def test_pass_when_signal_and_flat_with_stop(self):
        """三种状态都要能出现，"通过"不是写死的 True，是被算出来的。"""
        d = self._snapshot_with(_EnterOnlyAtEnd())["last_decision"]
        self.assertEqual(d["risk_state"], "pass")
        self.assertTrue(d["risk_pass"])
        self.assertEqual(d["risk_code"], "")
        self.assertEqual(d["risk_note"], "")

    def test_risk_fields_carry_rules_and_limits(self):
        d = self._snapshot_with(_NeverEnter())["last_decision"]
        self.assertEqual([r["code"] for r in d["risk_rules"]],
                         [r["code"] for r in engine.SCREEN_RULES])
        # v1.17：定仓不再是"固定全仓"，这句话必须跟着改，否则页面在撒谎
        self.assertIn("1x", d["risk_limits"])
        self.assertIn("日亏", d["risk_limits"])
        self.assertIn("每笔最多亏多少", d["risk_limits"])

    def test_blocked_action_does_not_say_buy(self):
        """第 3 步说"拦截"、第 4 步就不能说"下一根开盘买入"，否则自相矛盾。"""
        d = self._snapshot_with(_AlwaysEnterNoStop())["last_decision"]
        self.assertEqual(d["risk_state"], "blocked")
        self.assertNotIn("下一根开盘买入", d["action"])
        self.assertIn("不动手", d["action"])
        self.assertIn("风控", d["action"])

    def test_pass_action_says_buy_next_open(self):
        d = self._snapshot_with(_EnterOnlyAtEnd())["last_decision"]
        self.assertEqual(d["risk_state"], "pass")
        self.assertEqual(d["action"], "下一根开盘买入")

    def test_idle_action_says_no_move(self):
        d = self._snapshot_with(_NeverEnter())["last_decision"]
        self.assertEqual(d["risk_state"], "idle")
        self.assertEqual(d["action"], "不动手")


class TemplateHonestyTest(unittest.TestCase):
    """页面第 3 步不许再写没实现的规则，且结论必须来自字段。"""

    def setUp(self):
        with open(os.path.join(ROOT, "web", "template.html"), encoding="utf-8") as fh:
            self.html = fh.read()
        m = re.search(r'第 3 步.*?</div></div>', self.html, re.S)
        self.assertIsNotNone(m, "模板里找不到第 3 步")
        self.step = m.group(0)

    def test_old_promises_are_gone(self):
        for bad in ("单笔风险 ≤1%", "总仓位 ≤100%", "日亏 ≥3% 停机", "三项都在限内"):
            self.assertNotIn(bad, self.step, "第 3 步还在承诺没实现的规则：" + bad)

    def test_driven_by_fields(self):
        self.assertIn("d.risk_state", self.step, "结论必须看字段，不能写死")
        self.assertIn("d.risk_rules", self.step)
        self.assertIn("d.risk_limits", self.step)

    def test_says_what_is_not_there(self):
        self.assertIn("无事可做", self.step, "没信号时要说清'风控无事可做'，不许说通过")

    def test_version_tag(self):
        self.assertIn("v1.17", self.html)
        self.assertIn("cancelled: '订单没成立'", self.html, "页面账本行不能漏显示 cancelled 状态")
        self.assertNotIn("v0.10 · 会自己动的运行台", self.html)
        self.assertNotIn("v0.7 · 风控检查说真话", self.html)
        self.assertNotIn("v0.6 · 页面自选多标的", self.html)


if __name__ == "__main__":
    unittest.main()
