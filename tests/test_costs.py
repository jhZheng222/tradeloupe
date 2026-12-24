"""成本口径的契约测试。

成本是"唯一来源"（`tradeloupe/costs.py`），但之前没有任何测试直接盯着它：
页面 footer、术语表、撮合、回测全都在用这组常量，一旦谁在别处又写一遍数字，
页面就会说出代码里没有的成本。这组测试钉的就是这件事。

不联网、不开浏览器：只断言常量、换算、以及"别处没有第二份常量"。
"""
from __future__ import annotations

import ast
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from tradeloupe import costs  # noqa: E402


class CostConstantTest(unittest.TestCase):
    def test_fee_rate_is_one_per_mille_per_side(self):
        self.assertAlmostEqual(costs.FEE_RATE, 0.001, places=12, msg="手续费变了就要同时改页面文案与本文档")

    def test_slippage_is_two_bp_per_side(self):
        self.assertAlmostEqual(costs.SLIPPAGE_RATE, 0.0002, places=12)

    def test_buy_fill_pays_up(self):
        self.assertAlmostEqual(costs.buy_fill(100.0), 100.0 * (1 + costs.SLIPPAGE_RATE), places=10)

    def test_sell_fill_receives_less(self):
        self.assertAlmostEqual(costs.sell_fill(100.0), 100.0 * (1 - costs.SLIPPAGE_RATE), places=10)

    def test_fee_is_abs_notional(self):
        self.assertAlmostEqual(costs.fee(1000.0), 1.0, places=10)
        self.assertAlmostEqual(costs.fee(-1000.0), 1.0, places=10, msg="卖出金额是负数也要按绝对值收")

    def test_round_trip_on_flat_price_loses_cost_only(self):
        """100 买、100 卖：只该亏两次滑点 + 两次手续费，不该有别的。"""
        px = 100.0
        buy_px = costs.buy_fill(px)
        sell_px = costs.sell_fill(px)
        qty = 1000.0 / buy_px                      # 用 1000 元买
        gross = sell_px * qty - 1000.0             # 价格没动，毛利应为负（滑点造成）
        fees = costs.fee(1000.0) + costs.fee(sell_px * qty)
        net = gross - fees
        # 滑点不是"扣两次"那么算：买入价被抬高、卖出价被压低，
        # 同样的钱买到的数量按 (1+s) 缩水，所以损失是 1 - (1-s)/(1+s) = 2s/(1+s)。
        s, f = costs.SLIPPAGE_RATE, costs.FEE_RATE
        kept = (1 - s) / (1 + s)                    # 卖出拿回的本金比例（价格没动）
        expect = -1000.0 * (1 - kept) - 1000.0 * f - 1000.0 * kept * f
        self.assertAlmostEqual(net, expect, places=9)
        # 顺手钉住"回本要涨多少"：往返成本约 0.24%，涨不到这个数就是亏。
        self.assertAlmostEqual(-expect / 1000.0, 0.00239952, places=8)


class CostDescriptionTest(unittest.TestCase):
    """页面不许自己写死成本数字，只能读 describe()。"""

    def test_describe_matches_constants(self):
        d = costs.describe()
        self.assertEqual(d["fee_rate"], costs.FEE_RATE)
        self.assertEqual(d["slippage_rate"], costs.SLIPPAGE_RATE)

    def test_text_is_human_readable(self):
        d = costs.describe()
        self.assertEqual(d["fee_text"], "0.1%")
        self.assertEqual(d["slippage_text"], "2bp")
        self.assertEqual(d["round_trip_fee_text"], "0.2%")
        self.assertIn("0.1%", d["note"])
        self.assertIn("2bp", d["note"])

    def test_text_follows_constants_if_they_change(self):
        """改常量后描述跟着变 —— 这才是"唯一来源"，而不是又一处硬编码。"""
        old_fee, old_slip = costs.FEE_RATE, costs.SLIPPAGE_RATE
        try:
            costs.FEE_RATE, costs.SLIPPAGE_RATE = 0.002, 0.0005
            d = costs.describe()
            self.assertEqual(d["fee_text"], "0.2%")
            self.assertEqual(d["slippage_text"], "5bp")
            self.assertEqual(d["round_trip_fee_text"], "0.4%")
        finally:
            costs.FEE_RATE, costs.SLIPPAGE_RATE = old_fee, old_slip


class NoSecondCopyOfConstantsTest(unittest.TestCase):
    """扫一遍源码，别处不许再出现 0.001 / 0.0002 这两个数。"""

    ALLOWED = {"tradeloupe/costs.py"}

    def iter_sources(self):
        for base, dirs, files in os.walk(ROOT):
            dirs[:] = [d for d in dirs if d not in {".git", "__pycache__", "data", "web", "docs"}]
            for f in files:
                if f.endswith(".py"):
                    p = os.path.join(base, f)
                    rel = os.path.relpath(p, ROOT)
                    if rel in self.ALLOWED or rel.startswith("tests" + os.sep):
                        continue
                    yield rel, p

    def test_constants_declared_only_in_costs(self):
        offenders = []
        for rel, path in self.iter_sources():
            with open(path, encoding="utf-8") as fh:
                src = fh.read()
            try:
                tree = ast.parse(src)
            except SyntaxError:
                continue
            for node in ast.walk(tree):
                if isinstance(node, ast.Constant) and isinstance(node.value, float):
                    if abs(node.value - 0.001) < 1e-12 or abs(node.value - 0.0002) < 1e-12:
                        offenders.append("%s:%d" % (rel, getattr(node, "lineno", 0)))
        self.assertEqual(offenders, [], "成本常量只能在 costs.py 里出现一次：%s" % offenders)


if __name__ == "__main__":
    unittest.main()
