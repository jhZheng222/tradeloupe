"""v1.17c：加仓信号要有自己的身份证，以及四笔"一行到几行"的小洞。

leader 在 d883cbb 上实测出 P0 的同族洞：加仓那笔成交顶着**开仓的** signal_id 记账，
signals 表里那条加仓信号永远停在 new —— 账本金额是对的，但"信号数 = 成交 + 没成交"
这条守恒等式破了，页面上永远挂着一条不会结束的信号。

本文件同时盖住 v1.17b 剩下的四条：
- 加仓护栏"止损在成本之上"必须是严格大于（等于成本打掉还要白付手续费）；
- 加仓单排到下一拍、仓位已经没了（被止损）时要留一条 no_position 结局；
- risk 模式下不再用"现金够半个仓位"这道门槛；
- min_order_pct=0 时 spend=0 不许生成 qty=0 的空仓位。
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from tradeloupe import engine, policy, snapshot, store        # noqa: E402
from tradeloupe.strategies.base import Decision                # noqa: E402


def mk_bars(prices, t0=0, step=4 * 3600 * 1000):
    out = []
    for i, p in enumerate(prices):
        out.append({"ts": t0 + i * step, "open": p, "high": p * 1.01,
                    "low": p * 0.99, "close": p, "volume": 1.0})
    return out


class Scripted:
    name = "scripted"
    label = "脚本"

    def prepare(self, bars):
        return {}

    def warmup(self):
        return 0

    def on_bar(self, bars, i, has_position, cache):
        return getattr(self, "plan", {}).get(i, Decision(reason="等"))


def run_pf(plan, prices, pol=None, path=None):
    strat = type("S", (Scripted,), {"plan": plan})
    return engine.run_portfolio({"AAAUSDT": mk_bars(prices)}, strat,
                                initial=10_000.0, policy=pol or policy.defaults())


class AddSignalOwnershipTest(unittest.TestCase):
    """加仓那笔成交必须挂在自己的 signal_id 上。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def _persist(self, plan, prices):
        path = os.path.join(self.tmp, "own.db")
        st = store.Store(path)
        res = run_pf(plan, prices)
        acc = res["account"]
        last = acc["equity"][-1]
        snap = {"ts": last["ts"], "cash": last["cash"], "equity": last["equity"],
                "in_pos": last["in_pos"], "symbols": last["symbols"],
                "sizing": last["sizing"]}
        st.append_ledger(acc["trades"], snap, acc["signals"], acc["blocks"],
                         "scripted", run_id="r1", open_positions=acc["open"])
        return st, acc

    def test_add_signal_is_filled_and_own_fill_row_uses_its_id(self):
        plan = {0: Decision(enter=True, stop_distance=10.0, reason="开仓"),
                2: Decision(add=True, trailing_stop=101.0, reason="加一笔")}
        st, acc = self._persist(plan, [100.0, 100.0, 105.0, 106.0, 107.0])
        try:
            states = {r["id"]: r["state"] for r in
                      st.conn.execute("SELECT id, state FROM signals WHERE run_id='r1'")}
            # 两条信号（开仓 + 加仓）都得有结局，不能有一条永远 new
            self.assertTrue(states, states)
            self.assertNotIn("new", states.values(), states)
            add_sig = [s["id"] for s in acc["signals"] if s.get("add")]
            self.assertTrue(add_sig, "加仓那条信号没进 signals")
            buy_rows = st.conn.execute(
                "SELECT ts, signal_id FROM fills WHERE run_id='r1' AND side='buy'"
                " ORDER BY ts").fetchall()
            self.assertEqual(len(buy_rows), 2, [dict(r) for r in buy_rows])
            # 第二行（加仓）必须记加仓信号，不是开仓那个
            self.assertEqual(buy_rows[1]["signal_id"], add_sig[0])
            self.assertNotEqual(buy_rows[1]["signal_id"], buy_rows[0]["signal_id"])
        finally:
            st.close()

    def test_add_then_closed_keeps_each_signal_own_row(self):
        plan = {0: Decision(enter=True, stop_distance=10.0, reason="开仓"),
                2: Decision(add=True, trailing_stop=101.0, reason="加一笔"),
                4: Decision(exit=True, reason="离场")}
        st, acc = self._persist(plan, [100.0, 100.0, 105.0, 106.0, 107.0, 108.0])
        try:
            states = [r["state"] for r in
                      st.conn.execute("SELECT state FROM signals WHERE run_id='r1'")]
            self.assertTrue(states)
            self.assertNotIn("new", states, states)
            buy_ids = [r["signal_id"] for r in st.conn.execute(
                "SELECT signal_id FROM fills WHERE run_id='r1' AND side='buy' ORDER BY ts")]
            self.assertEqual(len(set(buy_ids)), len(buy_ids),
                             "两条买入不能共用同一个 signal_id")
        finally:
            st.close()


class AddGuardStrictTest(unittest.TestCase):
    """止损正好压在成本上不算"在成本之上"。"""

    def test_stop_equal_to_entry_is_refused(self):
        plan = {0: Decision(enter=True, stop_distance=10.0, reason="开仓"),
                2: Decision(add=True, trailing_stop=100.0, reason="止损抬到成本")}
        res = run_pf(plan, [100.0, 100.0, 105.0, 106.0])
        acc = res["account"]
        self.assertFalse([e for e in acc["entries"] if e.get("add")])
        self.assertIn("成本", " ".join(b["text"] for b in acc["blocks"]))

    def test_stop_just_above_entry_still_adds(self):
        plan = {0: Decision(enter=True, stop_distance=10.0, reason="开仓"),
                2: Decision(add=True, trailing_stop=100.2, reason="刚好在成本之上")}
        res = run_pf(plan, [100.0, 100.0, 105.0, 106.0])
        self.assertTrue([e for e in res["account"]["entries"] if e.get("add")])


class PendingAddWithoutPositionTest(unittest.TestCase):
    """加仓单排到下一拍、那一拍仓位已经被止损掉了：必须有结局，不许静默消失。"""

    def test_pending_add_without_position_leaves_a_block(self):
        """手工构造"加仓单排上了、仓位已经没了"：必须留 no_position 拦截。

        正常时序里仓位先成交、加仓单在下一拍开盘前执行，所以这一支是防御性的；
        但静默 continue 的代价是"有一条信号永远停在 new"，所以它必须有结局。
        """
        bars = mk_bars([100.0, 100.0, 105.0, 106.0])
        plan = {0: Decision(enter=True, stop_distance=10.0, reason="开仓")}
        strat = type("S", (Scripted,), {"plan": plan})
        pipe = engine.PortfolioPipeline({"AAAUSDT": bars}, strat,
                                        initial=10_000.0,
                                        policy=policy.defaults())
        tss = [b["ts"] for b in bars]
        pipe.step(tss[0])          # 出信号，排买单
        pipe.step(tss[1])          # 开盘成交，建仓
        self.assertIn("AAAUSDT", pipe.pos)
        # 人为制造"加仓单已排、仓位已没"（比如策略出场后又被外部清掉）
        add_sig = pipe._signal(ts=tss[1], symbol="AAAUSDT", close=105.0, upper=None,
                               atr=None, gap_pct=None, reason="加一笔", add=True,
                               state="new")
        pipe.pending_add["AAAUSDT"] = {"stop_distance": 5.0, "diag": {},
                                       "strategy": "scripted",
                                       "signal_id": add_sig["id"], "signal_ts": tss[1],
                                       "add": True}
        pipe.pos.clear()
        ev = pipe.step(tss[2])
        codes = [b["code"] for b in ev["blocks"]]
        self.assertIn("no_position", codes, codes)
        self.assertEqual(add_sig["id"],
                         [b["signal_id"] for b in ev["blocks"]
                          if b["code"] == "no_position"][0])

    def test_no_position_code_is_accepted_by_store(self):
        # 新拦截码必须显式登记，store 才肯收（未登记的码会直接 ValueError）
        self.assertIn("no_position", store._BLOCK_STATE)
        self.assertEqual(store._BLOCK_STATE["no_position"], "cancelled")


class RiskModeSkipsHalfBudgetGateTest(unittest.TestCase):
    """risk 模式：钱由 _plan_spend 按风险算，"现金够半个仓位"那道门槛不该再生效。"""

    def test_small_risk_sized_order_is_not_blocked_by_half_budget(self):
        # 单标的、止损 10% → 按 1% 风险算出来约 1,000 元，远小于半个 budget（5,000）
        res = run_pf({0: Decision(enter=True, stop_distance=10.0, reason="开仓")},
                     [100.0, 100.0, 101.0])
        entries = res["account"]["entries"]
        self.assertEqual(len(entries), 1, res["account"]["blocks"])
        self.assertLess(entries[0]["notional"], 10_000.0 * 0.5)


class ZeroSpendTest(unittest.TestCase):
    """min_order_pct=0 时 floor 也是 0：0 元不是订单，不许生成 qty=0 的空仓位。"""

    def test_zero_spend_makes_no_position(self):
        pol = policy.defaults()
        pol["min_order_pct"] = 0.0
        # 总敞口先被别的仓位吃满 → 这个标的 room_total 可能是 0
        plan = {0: Decision(enter=True, stop_distance=0.001, reason="开仓")}
        res = engine.run_portfolio({"AAAUSDT": mk_bars([100.0, 100.0, 101.0])},
                                   type("S", (Scripted,), {"plan": plan}),
                                   initial=10_000.0, policy=pol)
        acc = res["account"]
        for row in acc["open"]:
            self.assertGreater(row["qty"], 0.0)
        for e in acc["entries"]:
            self.assertGreater(e["qty"], 0.0)


class SymbolSizingTest(unittest.TestCase):
    """单标的焦点卡必须跟账户用同一个 sizing 口径。"""

    def test_build_symbol_passes_sizing_to_screen(self):
        bars = mk_bars([100.0 + i for i in range(40)])
        with mock.patch.object(snapshot.engine, "screen", wraps=engine.screen) as m:
            s = snapshot.build_symbol(bars, "donchian_atr", 10_000.0, "AAAUSDT",
                                      sizing="risk")
        self.assertTrue(m.called)
        passed = [c.args[2] if len(c.args) > 2 else c.kwargs.get("sizing")
                  for c in m.call_args_list]
        self.assertIn("risk", passed, passed)
        self.assertIn(s["last_decision"]["risk_state"], ("idle", "pass", "blocked"))

    def test_default_stays_equal_for_old_callers(self):
        """不传 sizing 的老调用保持原口径（screen 默认 equal），行为不变。"""
        bars = mk_bars([100.0 + i for i in range(40)])
        with mock.patch.object(snapshot.engine, "screen", wraps=engine.screen) as m:
            snapshot.build_symbol(bars, "donchian_atr", 10_000.0, "AAAUSDT")
        passed = [c.args[2] if len(c.args) > 2 else c.kwargs.get("sizing")
                  for c in m.call_args_list]
        self.assertTrue(all(p is None for p in passed), passed)


if __name__ == "__main__":
    unittest.main()
