"""v1.17d：页面的"最近一拍"只准说账户视角的真话。

用户 2026-12-25 的截图（18085）：左边持仓表只有 ETH/SOL/BNB/LINK，右边日志却写
"拦截 LTC 被拦下：账户里已经有这笔仓位"。账户没这笔仓，这句话就是假的。

根子在于：`symbols[sym].last_decision`（页面第 1–4 步 + run.py 的 signal/pass/block
日志事件都读它）来自 **单标的独立回测** —— 每个标的各 10,000 的平行宇宙。接了大脑
之后，那本账的持仓状态和真实账户必然分叉，于是日志自相矛盾。

修法（leader 定的口径）：`PortfolioPipeline` 把每个标的"账户视角的最后一拍"记进
`last_eval`，`build_symbol(..., live_eval=)` 用它覆盖 `last_decision` 里所有
"有没有仓 / 为什么不动手"的字段；单标的回测的数字（metrics/equity/trades/tape）
原样保留，它只是"这个标的自己单跑一遍长什么样"的基线。
"""
from __future__ import annotations

import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import run as runmod                                          # noqa: E402
from tradeloupe import engine, policy, snapshot               # noqa: E402
from tradeloupe.strategies.base import Decision               # noqa: E402


def mk_bars(prices, t0=0, step=4 * 3600 * 1000):
    return [{"ts": t0 + i * step, "open": p, "high": p * 1.01,
             "low": p * 0.99, "close": p, "volume": 1.0} for i, p in enumerate(prices)]


class Scripted:
    name = "scripted"
    label = "脚本"

    def prepare(self, bars):
        return {}

    def warmup(self):
        return 0

    def on_bar(self, bars, i, has_position, cache):
        return getattr(self, "plan", {}).get(i, Decision(reason="等"))


ENTER = Decision(enter=True, stop_distance=10.0, reason="第一次突破")


def run_two_syms(max_positions=1, signal_at=2, n=4):
    """两个标的同一根都给出买入信号，但账户只允许一个仓位 → 必然分叉的场景。"""
    prices = [100.0 + i for i in range(n)]
    plan = {signal_at: ENTER}
    strat_cls = type("S", (Scripted,), {"plan": plan})
    pol = dict(policy.defaults())
    pol["max_positions"] = max_positions
    return engine.run_portfolio(
        {"AAAUSDT": mk_bars(prices), "BBBUSDT": mk_bars(prices)},
        lambda: strat_cls(), initial=10_000.0, order=["AAAUSDT", "BBBUSDT"],
        policy=pol)


class AccountViewIsTruthTest(unittest.TestCase):
    """账户里没有的仓，页面的 last_decision 不许说成"有"。"""

    def test_last_bar_matches_account_not_single_symbol_book(self):
        # 第 2 根两根都出信号，第 3 根成交；名额只有一个 → 账户只买了 AAA。
        res = run_two_syms(max_positions=1, signal_at=2)
        acc = res["account"]
        self.assertEqual([p["symbol"] for p in acc["open"]], ["AAAUSDT"],
                         "这一拍只有一个仓位名额")

        ev = snapshot.eval_rows(acc, acc["open"])
        self.assertTrue(ev["AAAUSDT"]["has_position"])
        self.assertFalse(ev["BBBUSDT"]["has_position"],
                         "账户没买 BBB，最后一拍必须是空仓")

        # 单标的回测（平行宇宙）里 BBB 是持着仓的 —— 这正是日志说谎的来源
        bars = mk_bars([100.0, 101.0, 102.0, 103.0])
        single = engine.run(bars, type("S", (Scripted,), {"plan": {2: ENTER}})(),
                            initial=10_000.0, symbol="BBBUSDT")
        self.assertTrue(single["open_at_end"], "单标的账本里 BBB 应当还持着仓")

        # 页面读到的是账户视角：空仓、没出信号 → 不会冒出"已经有这笔仓位"
        blk = snapshot.build_symbol(bars, "donchian_atr", 10_000.0, "BBBUSDT",
                                   single, live_eval=ev["BBBUSDT"])
        ld = blk["last_decision"]
        self.assertFalse(ld["has_position"])
        self.assertEqual(ld["risk_state"], "idle")
        self.assertIsNone(ld["risk_code"])
        self.assertNotIn("已经有这笔仓位", ld["risk_note"] or "")

    def test_last_bar_blocked_reason_is_the_real_one(self):
        # 第 3 根（最后一根）两根都出信号：AAA 排上单，BBB 名额被占
        res = run_two_syms(max_positions=1, signal_at=3, n=4)
        ev = snapshot.eval_rows(res["account"], res["account"]["open"])
        self.assertEqual(ev["AAAUSDT"]["outcome"], "pending_buy")
        self.assertEqual(ev["BBBUSDT"]["outcome"], "blocked")
        self.assertEqual(ev["BBBUSDT"]["risk_code"], "slot_taken")
        self.assertNotEqual(ev["BBBUSDT"]["risk_code"], "already_in_position")

        blk = snapshot.build_symbol(
            mk_bars([100.0, 101.0, 102.0, 103.0]), "donchian_atr", 10_000.0, "BBBUSDT",
            engine.run(mk_bars([100.0, 101.0, 102.0, 103.0]),
                       type("S", (Scripted,), {"plan": {3: ENTER}})(),
                       initial=10_000.0, symbol="BBBUSDT"),
            live_eval=ev["BBBUSDT"])
        ld = blk["last_decision"]
        self.assertEqual(ld["risk_state"], "blocked")
        self.assertEqual(ld["risk_code"], "slot_taken")
        self.assertIn("只能持一个仓位", ld["risk_note"])
        self.assertNotIn("已经有这笔仓位", runmod.block_line(ld))


class BuildSymbolLiveEvalTest(unittest.TestCase):
    """live_eval 覆盖的是"有没有仓/为什么不动手"，不覆盖单标的的数字。"""

    def setUp(self):
        self.bars = mk_bars([100.0, 100.0, 101.0, 102.0])
        strat_cls = type("S", (Scripted,), {"plan": {0: ENTER}})
        self.res = engine.run(
            self.bars, strat_cls(), initial=10_000.0, symbol="AAAUSDT")

    def _build(self, live_eval=None):
        return snapshot.build_symbol(self.bars, "donchian_atr", 10_000.0, "AAAUSDT",
                                     self.res, live_eval=live_eval)

    def test_no_live_eval_keeps_old_behaviour(self):
        blk = self._build()
        self.assertTrue(blk["last_decision"]["has_position"])
        self.assertNotIn("source", blk["last_decision"])

    def test_live_eval_says_flat_and_gives_real_reason(self):
        blk = self._build({"bar_ts": 3 * 4 * 3600 * 1000, "close": 102.0,
                           "signal": True, "add": False, "has_position": False,
                           "outcome": "blocked", "risk_state": "blocked",
                           "risk_code": "slot_taken",
                           "risk_note": engine.SLOT_BLOCK_TEXT.format(n=1),
                           "reason": "第一次突破", "upper": 99.0, "atr": 2.0,
                           "gap_pct": 3.0, "stop": 92.0, "entry_px": None,
                           "unrealized_pct": 0.0, "action": "不动手（被风控拦下）"})
        ld = blk["last_decision"]
        self.assertFalse(ld["has_position"], "账户空仓，页面必须显示空仓")
        self.assertEqual(ld["risk_code"], "slot_taken")
        self.assertNotIn("已经有这笔仓位", ld["risk_note"] or "")
        self.assertEqual(ld["source"], "account")

    def test_single_symbol_numbers_untouched(self):
        plain = self._build()
        live = self._build({"has_position": False, "risk_state": "idle",
                            "risk_code": None, "risk_note": None,
                            "signal": False, "add": False, "close": 102.0,
                            "bar_ts": 0, "stop": None, "entry_px": None,
                            "unrealized_pct": 0.0, "action": "不动手"})
        self.assertEqual(plain["metrics"], live["metrics"])
        self.assertEqual(plain["equity"], live["equity"])
        self.assertEqual(plain["trades"], live["trades"])
        self.assertEqual(plain["tape"], live["tape"])

    def test_no_signal_is_idle_not_blocked(self):
        """没想买卖的那一拍不许写成"被拦下"。"""
        blk = self._build({"bar_ts": 0, "close": 102.0, "signal": False, "add": False,
                           "has_position": False, "outcome": "idle",
                           "risk_state": "idle", "risk_code": None,
                           "risk_note": None, "reason": "等",
                           "stop": None, "entry_px": None,
                           "unrealized_pct": 0.0, "action": "不动手"})
        self.assertEqual(blk["last_decision"]["risk_state"], "idle")
        self.assertIsNone(blk["last_decision"]["risk_code"])


class ExitIsAccountActionTest(unittest.TestCase):
    """持仓中给出 exit 的那一拍：账户下一根开盘就卖，页面不许写"继续持有，不动"。"""

    def test_exit_on_last_bar_says_sell_next_open(self):
        class ExitAtEnd(Scripted):
            plan = {}

            def on_bar(self, bars, i, has_position, cache):
                if i == 0 and not has_position:
                    return Decision(enter=True, stop_distance=10.0, reason="开仓")
                if has_position and i == 2:
                    return Decision(exit=True, reason="跌破出场线")
                return Decision(reason="等")

        res = engine.run_portfolio({"AAAUSDT": mk_bars([100.0, 100.5, 101.0])},
                                   ExitAtEnd, initial=10_000.0,
                                   policy=policy.defaults())
        ev = res["account"]["last_eval"]["AAAUSDT"]
        self.assertTrue(ev["exit"])
        self.assertEqual(ev["outcome"], "pending_sell")
        rows = snapshot.eval_rows(res["account"], [])
        row = rows["AAAUSDT"]
        self.assertTrue(row["has_position"])
        self.assertTrue(row["exit"])
        self.assertEqual(row["risk_state"], "pass")
        self.assertEqual(row["action"], "下一根开盘卖出")
        self.assertNotIn("继续持有", row["action"])
        # 日志那一行也不能说"买入成交"
        line = runmod.pass_line(dict(row, has_position=True))
        self.assertIn("卖出", line)

    def test_exit_wins_over_add_rejection(self):
        """同一条既说加又说出：出场优先，页面说的是"卖出"，不是"加仓被拒"。"""

        class AddAndExit(Scripted):
            def on_bar(self, bars, i, has_position, cache):
                if i == 0 and not has_position:
                    return Decision(enter=True, stop_distance=10.0, reason="开仓")
                if has_position and i == 1:
                    return Decision(add=True, exit=True, reason="又加又出")
                return Decision(reason="等")

        res = engine.run_portfolio({"AAAUSDT": mk_bars([100.0, 100.5])},
                                   AddAndExit, initial=10_000.0,
                                   policy=policy.defaults())
        row = snapshot.eval_rows(res["account"], [])["AAAUSDT"]
        self.assertTrue(row["exit"])
        self.assertEqual(row["action"], "下一根开盘卖出")


class LogLineTest(unittest.TestCase):
    """日志那两行文案：拦下说真实原因，通过分清买入和加仓。"""

    def test_block_line_uses_account_reason(self):
        d = {"has_position": False, "risk_code": "slot_taken",
             "risk_note": engine.SLOT_BLOCK_TEXT.format(n=1)}
        line = runmod.block_line(d)
        self.assertIn("只能持一个仓位", line)
        self.assertNotIn("已经有这笔仓位", line)

    def test_block_line_falls_back_to_code(self):
        self.assertIn("open_risk_full", runmod.block_line(
            {"risk_code": "open_risk_full", "risk_note": None}))

    def test_pass_line_distinguishes_add(self):
        self.assertIn("加仓", runmod.pass_line({"has_position": True, "add": True}))
        self.assertIn("成交", runmod.pass_line({"has_position": False}))

    def test_pass_line_says_sell_when_exiting(self):
        line = runmod.pass_line({"has_position": True, "exit": True})
        self.assertIn("卖出", line)
        self.assertNotIn("成交", line)


if __name__ == "__main__":
    unittest.main()
