"""v1.18 第 2 步补丁（ZCode 复检 seq428 / leader seq429）：

1. P1 坏价格不许把进程打崩：`_plan_spend` 的两处早退必须回 `{"code","text"}`；
2. P1 排队预占要按**这笔实际风险**算，不能按满额 1% 预算，否则同拍 6 个标的
   前 5 个只用了 50 元额度、第 6 个却被"已用 500"假拦；
3. P2 等额模式（equal）没有风险预算，就不该被组合风险拦；
4. P2 迁移脚本 `--interval` 只许 4h；`klines_v2` 只有 1m 不算切表；
5. 小项 open_risk_cap 的口径要能说清（上限 = 最近净值 × 比例）。
"""
from __future__ import annotations

import importlib.util
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from tradeloupe import engine, policy, snapshot  # noqa: E402
from tradeloupe.strategies.base import Decision  # noqa: E402
from tests.test_v118_step2 import Scripted, mk_bars  # noqa: E402


def _migrate_mod():
    path = os.path.join(ROOT, "scripts", "migrate_klines_v2.py")
    spec = importlib.util.spec_from_file_location("migrate_klines_v2_t", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def mk_pipe(syms, initial=10_000.0, **pol):
    bars = {s: mk_bars([100.0] * 4) for s in syms}
    p = policy.defaults()
    p.update(pol)
    return engine.PortfolioPipeline(bars, lambda: Scripted(enter_at=[0], stop_dist=10.0),
                                    initial=initial, policy=p), bars


class BadPriceTest(unittest.TestCase):
    """P1：坏价格以前回字符串，调用方 block["code"] 直接 TypeError。"""

    def _pipe(self):
        pipe, _bars = mk_pipe(["AAAUSDT"])
        pipe._last_eq = 10_000.0
        return pipe

    def test_zero_nan_negative_prices_return_a_block_dict(self):
        pipe = self._pipe()
        for px in (0.0, -1.0, float("nan"), float("inf")):
            spend, _note, block, stop_dist = pipe._plan_spend("AAAUSDT", px, {"stop_distance": 10.0})
            self.assertEqual(spend, 0.0, px)
            self.assertIsInstance(block, dict, "坏价格必须回 {'code','text'}，不能回字符串（%r）" % px)
            self.assertEqual(block["code"], "too_small")
            self.assertIn("价格", block["text"])

    def test_add_below_stop_returns_a_block_dict(self):
        pipe = self._pipe()
        pipe.pos["AAAUSDT"] = {"symbol": "AAAUSDT", "qty": 1.0, "entry_px": 100.0,
                               "stop": 105.0, "cost": 100.1, "adds": 0}
        spend, _note, block, _sd = pipe._plan_spend(
            "AAAUSDT", 100.0, {"stop_distance": 10.0, "add": True})
        self.assertEqual(spend, 0.0)
        self.assertIsInstance(block, dict)
        self.assertEqual(block["code"], "too_small")
        self.assertIn("止损", block["text"])

    def test_bad_bar_does_not_crash_the_run(self):
        """整条回测链路：进场那根的下根 open=0，只该跳过，不该抛异常。"""
        bars = [{"ts": 1000 + i * 14_400_000, "open": px, "high": px, "low": px, "close": px}
                for i, px in enumerate([100.0, 100.0, 0.0, 0.0])]
        res = engine.run_portfolio({"AAAUSDT": bars},
                                   lambda: Scripted(enter_at=[1], stop_dist=10.0),
                                   initial=10_000.0, policy=policy.defaults())
        self.assertEqual(res["account"]["open"], [])
        self.assertTrue(any(b["code"] == "too_small" for b in res["account"]["blocks"]))


class ReserveIsActualRiskTest(unittest.TestCase):
    """P1：预占要按这笔真会亏的钱，不是按满额预算。"""

    def test_six_orders_all_fit_when_each_risk_is_small(self):
        syms = ["S%dUSDT" % i for i in range(6)]
        pipe, bars = mk_pipe(syms, max_position_pct=1.0)
        pipe.step(bars[syms[0]][0]["ts"])
        self.assertEqual(sorted(pipe.pending_buy), sorted(syms),
                         "单仓上限 1% × 止损 10% → 每单真实风险约 10 元，6 单共 60 元，"
                         "离 500 元上限很远，不该有单被拦")
        reserved = sum(w["risk_reserve"] for w in pipe.pending_buy.values())
        # spend≈100 元 → 100/1.001×10% ≈ 9.99 元/单
        self.assertAlmostEqual(reserved, 6 * 9.99, delta=0.2)
        self.assertLess(reserved, 100.0, "预占是风险额（约 10 元/单），不是满额预算 100 元")

    def test_block_text_separates_held_and_pending(self):
        syms = ["S%dUSDT" % i for i in range(3)]
        pipe, bars = mk_pipe(syms, max_open_risk_pct=0.1)   # 上限 10 元
        pipe.step(bars[syms[0]][0]["ts"])
        blocks = [b for b in pipe.blocks if b["code"] == "open_risk_full"]
        self.assertTrue(blocks)
        text = blocks[0]["text"]
        self.assertIn("持仓风险已用", text)
        self.assertIn("排队中预占", text)
        self.assertIn("上限", text)

    def test_add_reserves_actual_risk_not_the_whole_budget(self):
        pipe, _bars = mk_pipe(["AAAUSDT"])
        pipe.pos["AAAUSDT"] = {"symbol": "AAAUSDT", "qty": 9.0, "entry_px": 100.0,
                               "stop": 95.0, "cost": 900.0, "adds": 0}
        plan = {"stop_distance": 5.0, "add": True}
        reserve = pipe._reserve_for("AAAUSDT", "add", px=100.0, pb=plan)
        # 这单钱被单仓上限压到 2000−900=1100 元 → 风险 ≈ 1100/1.001×5% ≈ 55 元
        self.assertGreater(reserve, 0.0)
        self.assertLess(reserve, 100.0, "锁盈/小仓位的加仓不能按满额 100 元占")


class EqualModeTest(unittest.TestCase):
    """P2：等额模式没有风险预算，就不该被 open_risk_full 拦。"""

    def test_equal_mode_ignores_the_risk_cap(self):
        syms = ["S%dUSDT" % i for i in range(3)]
        pipe, bars = mk_pipe(syms, max_open_risk_pct=0.1)
        pipe.sizing = "equal"
        pipe.step(bars[syms[0]][0]["ts"])
        self.assertEqual(pipe._reserve_block("S0USDT", "buy", px=100.0,
                                             pb={"stop_distance": 10.0}), None)
        self.assertNotIn("open_risk_full", [b["code"] for b in pipe.blocks])

    def test_equal_mode_can_exceed_cap_without_blocks(self):
        syms = ["S%dUSDT" % i for i in range(3)]
        bars = {s: mk_bars([100.0] * 4) for s in syms}
        res = engine.run_portfolio(bars, lambda: Scripted(enter_at=[0], stop_dist=10.0),
                                   initial=10_000.0, sizing="equal",
                                   policy=policy.defaults())
        self.assertEqual(len(res["account"]["open"]), 3)
        self.assertNotIn("open_risk_full", [b["code"] for b in res["account"]["blocks"]])
        # 字段照样给（页面可以看），只是不拦
        self.assertIn("open_risk", res["account"])


class MigrateIntervalTest(unittest.TestCase):
    """P2：老表只有 4h，--interval 乱填会把 4h 数据改名成 1m，账户直接失明。"""

    def test_non_4h_interval_is_rejected(self):
        mig = _migrate_mod()
        with tempfile.TemporaryDirectory() as d:
            src, dst = os.path.join(d, "src.db"), os.path.join(d, "dst.db")
            open(src, "wb").close()
            with self.assertRaises(mig.GuardError):
                mig.migrate(src, dst, interval="1m", now=mig.PROD_SWITCH_OK_AT)
            self.assertFalse(os.path.exists(dst), "被拒之后不许留下半成品库")

    def test_cli_exits_2_on_bad_interval(self):
        mig = _migrate_mod()
        with tempfile.TemporaryDirectory() as d:
            src = os.path.join(d, "src.db")
            open(src, "wb").close()
            code = mig.main(["--src", src, "--dst", os.path.join(d, "dst.db"),
                             "--interval", "1m"])
            self.assertEqual(code, 2)


class CapBasisTest(unittest.TestCase):
    """小项：上限口径要写在数据里，页面照着说，别自相矛盾。"""

    def test_payload_says_where_the_cap_comes_from(self):
        syms = ["S%dUSDT" % i for i in range(3)]
        bars = {s: mk_bars([100.0] * 4) for s in syms}
        payload = snapshot.build_payload(bars, strategy_name="donchian_atr",
                                         sizing="risk", policy=policy.defaults())
        acc = payload["account"]
        self.assertIn("open_risk_cap_note", acc)
        self.assertIn("净值", acc["open_risk_cap_note"])


if __name__ == "__main__":
    unittest.main()
