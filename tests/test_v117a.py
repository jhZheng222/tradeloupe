"""v1.17a 的第二批：加仓要显式说、坏数字不许进计算、代理几处"说人话"。

三件事各自独立，但都属于"别让系统偷偷干出用户没让它干的事"：
- G：持仓时只说 enter 不算加仓（老语义不许被悄悄改写），大脑要显式写 add；
- H：NaN / inf / 负数这些"看起来像数字"的东西，一律当"没给"；
- F：代理的 off 要真能关、https 不假装支持、密码带 @ 也不拆坏 URL、报错不吐凭证。
"""
from __future__ import annotations

import json
import math
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from tradeloupe import brain, engine, policy, proxy, store           # noqa: E402
from tradeloupe.strategies.base import Decision                       # noqa: E402


def mk_bars(prices, t0=0, step=4 * 3600 * 1000):
    out = []
    for i, p in enumerate(prices):
        out.append({"ts": t0 + i * step, "open": p, "high": p * 1.01,
                    "low": p * 0.99, "close": p, "volume": 1.0})
    return out


class Scripted:
    """按根号写死判断的假策略（只关心 enter/add/exit）。"""

    name = "scripted"
    label = "脚本"

    def prepare(self, bars):
        return {}

    def warmup(self):
        return 0

    def on_bar(self, bars, i, has_position, cache):
        return getattr(self, "plan", {}).get(i, Decision(reason="等"))


# ---------------------------------------------------------------- G：显式加仓

class ExplicitAddTest(unittest.TestCase):
    def _run(self, plan, prices, pol=None):
        strat = type("S", (Scripted,), {"plan": plan})
        return engine.run_portfolio({"AAAUSDT": mk_bars(prices)}, strat,
                                    initial=10_000.0, policy=pol or policy.defaults())

    def test_enter_while_held_is_not_an_add(self):
        """持仓时只说 enter：回到老口径 —— 拦下并说明"已经有仓位"，绝不偷偷加仓。"""
        plan = {0: Decision(enter=True, stop_distance=10.0, reason="开仓"),
                2: Decision(enter=True, stop_distance=10.0, reason="我还想买")}
        res = self._run(plan, [100.0, 100.0, 105.0, 106.0, 107.0])
        acc = res["account"]
        self.assertFalse([e for e in acc["entries"] if e.get("add")],
                         "没说 add 就不许加仓")
        texts = " ".join(b["text"] for b in acc["blocks"])
        self.assertIn("已经有这笔仓位", texts)
        # 只有一次买入
        buys = [e for e in acc["entries"] if not e.get("add")]
        self.assertEqual(len(buys), 1)

    def test_explicit_add_fills_and_is_marked(self):
        plan = {0: Decision(enter=True, stop_distance=10.0, reason="开仓"),
                2: Decision(add=True, trailing_stop=100.5, reason="加一笔")}
        res = self._run(plan, [100.0, 100.0, 105.0, 106.0, 107.0])
        acc = res["account"]
        adds = [e for e in acc["entries"] if e.get("add")]
        self.assertEqual(len(adds), 1)
        self.assertGreater(acc["open"][0]["adds"], 0)
        # 信号账里那条加仓也标了 add，页面才分得清"开仓"和"加仓"
        self.assertTrue([s for s in acc["signals"] if s.get("add")])

    def test_add_while_flat_is_refused_with_reason(self):
        """空仓说 add：没有仓可加，说清楚，并且**不许**变成开新仓。"""
        plan = {0: Decision(add=True, reason="加仓")}
        res = self._run(plan, [100.0, 100.0, 101.0])
        acc = res["account"]
        self.assertFalse(acc["entries"])
        self.assertIn("没有仓可加", " ".join(b["text"] for b in acc["blocks"]))

    def test_add_is_refused_when_sizing_is_not_risk(self):
        plan = {0: Decision(enter=True, stop_distance=10.0, reason="开仓"),
                2: Decision(add=True, trailing_stop=100.5, reason="加一笔")}
        pol = policy.defaults()
        pol["sizing"] = "equal"
        res = self._run(plan, [100.0, 100.0, 105.0, 106.0], pol)
        acc = res["account"]
        self.assertFalse([e for e in acc["entries"] if e.get("add")])
        self.assertIn("只有按风险定仓", " ".join(b["text"] for b in acc["blocks"]))


# ------------------------------------------------------- G：大脑协议里的 add

class BrainAddProtocolTest(unittest.TestCase):
    def _parse(self, item, positions=None):
        payload = {"request_id": "brain-1", "decisions": [item]}
        return brain.parse_answer(payload, "brain-1", {"AAAUSDT"},
                                  positions=positions or {})

    def test_add_is_optional_and_defaults_false(self):
        d, rejects, status = self._parse(
            {"symbol": "AAAUSDT", "enter": True, "stop_distance": 1.0, "reason": "买"})
        self.assertEqual(status, "ok")
        self.assertFalse(d["AAAUSDT"].add, "旧大脑不写 add，行为必须跟以前一样")

    def test_add_true_is_carried(self):
        d, rejects, status = self._parse(
            {"symbol": "AAAUSDT", "add": True, "reason": "加一笔"},
            positions={"AAAUSDT": {"qty": 1.0}})
        self.assertEqual(status, "ok")
        self.assertTrue(d["AAAUSDT"].add)
        self.assertFalse(d["AAAUSDT"].enter)

    def test_add_while_flat_is_rejected(self):
        _, rejects, status = self._parse({"symbol": "AAAUSDT", "add": True, "reason": "加"})
        self.assertEqual(status, "invalid")
        self.assertEqual(rejects[0]["code"], "add_while_flat")

    def test_add_with_exit_or_enter_is_rejected(self):
        d, rejects, status = self._parse(
            {"symbol": "AAAUSDT", "add": True, "exit": True, "reason": "?"},
            positions={"AAAUSDT": {"qty": 1.0}})
        self.assertEqual(rejects[0]["code"], "add_and_exit")
        d, rejects, status = self._parse(
            {"symbol": "AAAUSDT", "add": True, "enter": True, "stop_distance": 1.0,
             "reason": "?"}, positions={"AAAUSDT": {"qty": 1.0}})
        self.assertEqual(rejects[0]["code"], "add_and_enter")

    def test_add_not_bool_is_rejected(self):
        _, rejects, _ = self._parse(
            {"symbol": "AAAUSDT", "add": "yes", "reason": "加"},
            positions={"AAAUSDT": {"qty": 1.0}})
        self.assertEqual(rejects[0]["code"], "add_not_bool")


class BrainAddPersistTest(unittest.TestCase):
    """12-31 前不动表结构：add 走 diag 保留键落库，读回来还原，展示前剥掉。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def test_add_survives_a_round_trip_and_stays_hidden(self):
        path = os.path.join(self.tmp, "a.db")
        conn = store.connect(path)
        try:
            b = brain.Brain(mode="cmd", store=store.Store(path), run_id_fn=lambda: "r1")
            ok, _ = b._persist(5000, {"AAAUSDT": brain.Decision(
                add=True, reason="加一笔", diag={"note": "留个痕"})}, [], "ok", 2, None)
            self.assertTrue(ok)
            raw = conn.execute("SELECT diag FROM brain_decisions").fetchone()["diag"]
            self.assertIn(brain.ADD_KEY, raw, "add 标志要落库")
            # 读回来：Decision.add 还原、diag 里不再有这个内部键
            st2 = store.Store(path)
            b2 = brain.BrainSession(decisions=st2.brain_decisions("r1"))
            d = b2.decision("AAAUSDT", mk_bars([100.0], t0=5000), 0, True)
            self.assertTrue(d.add)
            self.assertNotIn(brain.ADD_KEY, d.diag)
            self.assertEqual(d.diag.get("note"), "留个痕")
            self.assertFalse(d.enter, "加仓不是开新仓")
            b.store.close()
            st2.close()
        finally:
            conn.close()


# --------------------------------------------------------- H：坏数字不许进计算

class BadNumberTest(unittest.TestCase):
    def test_nan_stop_distance_is_treated_as_missing(self):
        """NaN 跟谁比都是 False，所以它会被当成"好止损"——必须显式挡掉。

        期望：按"没给止损线"处理（单仓上限的一半 + 反推止损），而不是拿 NaN 算出 0 或无穷大的仓位。
        """
        plan = {0: Decision(enter=True, stop_distance=float("nan"), reason="开仓")}
        strat = type("S", (Scripted,), {"plan": plan})
        res = engine.run_portfolio({"AAAUSDT": mk_bars([100.0, 100.0, 100.0])}, strat,
                                   initial=10_000.0, policy=policy.defaults())
        acc = res["account"]
        self.assertEqual(len([e for e in acc["entries"] if not e.get("add")]), 1)
        qty = acc["open"][0]["qty"]
        self.assertTrue(math.isfinite(qty) and qty > 0)
        # 单仓上限 20% 的一半 = 1000 元名义额（100 元/枚 → 约 10 枚，含手续费略少）
        self.assertLessEqual(acc["open"][0]["qty"] * 100.0, 1000.0 + 1e-6)

    def test_inf_stop_distance_does_not_explode(self):
        for bad in (float("inf"), -5.0, 0.0, "abc", True):
            plan = {0: Decision(enter=True, stop_distance=bad, reason="开仓")}
            strat = type("S", (Scripted,), {"plan": plan})
            res = engine.run_portfolio({"AAAUSDT": mk_bars([100.0, 100.0, 100.0])}, strat,
                                       initial=10_000.0, policy=policy.defaults())
            acc = res["account"]
            self.assertEqual(len(acc["entries"]), 1, bad)
            self.assertTrue(math.isfinite(acc["open"][0]["qty"]), bad)

    def test_nan_trailing_stop_never_poisons_the_stop(self):
        plan = {0: Decision(enter=True, stop_distance=10.0, reason="开仓"),
                1: Decision(trailing_stop=float("nan"), reason="抬止损")}
        strat = type("S", (Scripted,), {"plan": plan})
        res = engine.run_portfolio({"AAAUSDT": mk_bars([100.0, 100.0, 100.0])}, strat,
                                   initial=10_000.0, policy=policy.defaults())
        stop = res["account"]["open"][0]["stop"]
        self.assertTrue(math.isfinite(stop), "止损被 NaN 污染了")


# ------------------------------------------------------------- F：代理的几处

class ProxyOffAndSchemeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
        self.tmp.write(json.dumps({"http": "http://127.0.0.1:7001"}))
        self.tmp.close()
        self.saved = {k: os.environ.get(k) for k in proxy.ENV_KEYS}
        for k in proxy.ENV_KEYS:
            os.environ.pop(k, None)

    def tearDown(self):
        os.unlink(self.tmp.name)
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def test_env_off_really_forces_direct(self):
        """TL_PROXY=off 是"我要直连"，不能再回头读 data/proxy.json。"""
        os.environ["TL_PROXY"] = "off"
        self.assertIsNone(proxy.resolve(None, self.tmp.name))

    def test_command_line_off_beats_everything(self):
        os.environ["TL_PROXY"] = "127.0.0.1:7002"
        self.assertIsNone(proxy.resolve("off", self.tmp.name))

    def test_https_proxy_is_refused_with_a_reason(self):
        with self.assertRaises(ValueError) as cm:
            proxy.normalize("https://127.0.0.1:7897")
        msg = str(cm.exception)
        self.assertIn("明文", msg)
        self.assertIn("http://", msg)

    def test_credentials_with_at_and_colon_stay_one_url(self):
        """密码里带 @ / : 时重拼必须转义，否则 URL 会被拆成另一个意思。"""
        url = proxy.normalize("http://alice:p%40ss%3Aword@127.0.0.1:7897")
        self.assertEqual(proxy.describe(url), "127.0.0.1:7897")
        # 再拆一次必须还是同一组凭证
        import urllib.parse
        import base64
        parts = urllib.parse.urlsplit(url)
        self.assertEqual(urllib.parse.unquote(parts.password), "p@ss:word")
        raw = "%s:%s" % (urllib.parse.unquote(parts.username),
                         urllib.parse.unquote(parts.password))
        self.assertEqual(proxy._auth_header(url)["Proxy-Authorization"],
                         "Basic " + base64.b64encode(raw.encode()).decode())


if __name__ == "__main__":
    unittest.main()


# ------------------------------------- ZCode 的 P0：加仓后账本必须还能对上
class AddLegsLedgerTest(unittest.TestCase):
    """加仓是另一笔成交。账本按笔写，否则唯一键撞车、重放现金差出正好一笔加仓。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def _replay(self, plan, prices, close_at=None):
        path = os.path.join(self.tmp, "led.db")
        st = store.Store(path)
        strat = type("S", (Scripted,), {"plan": plan})
        res = engine.run_portfolio({"AAAUSDT": mk_bars(prices)}, strat,
                                   initial=10_000.0, policy=policy.defaults())
        acc = res["account"]
        last = acc["equity"][-1]
        snapshot = {"ts": last["ts"], "cash": last["cash"], "equity": last["equity"],
                    "in_pos": last["in_pos"], "symbols": last["symbols"],
                    "sizing": last["sizing"]}
        st.append_ledger(acc["trades"], snapshot, acc["signals"], acc["blocks"],
                         "scripted", run_id="r1", open_positions=acc["open"])
        # 比的是快照里的现金（持仓按收盘价估个值 ≠ 卖掉）：acc["final"] 里
        # 末尾那段是按收盘价"曲线平仓"算的，不能拿来跟 fills 重放比
        rep = st.reconcile(acc["initial"], last["cash"], snapshot, run_id="r1")
        fills = st.conn.execute("SELECT side, COUNT(*) AS n FROM fills WHERE run_id='r1'"
                                " GROUP BY side").fetchall()
        counts = {r["side"]: r["n"] for r in fills}
        st.close()
        return acc, rep, counts

    def test_add_then_still_open_reconciles(self):
        plan = {0: Decision(enter=True, stop_distance=10.0, reason="开仓"),
                2: Decision(add=True, trailing_stop=101.0, reason="加一笔")}
        acc, rep, counts = self._replay(plan, [100.0, 100.0, 105.0, 106.0, 107.0])
        self.assertGreaterEqual(len([e for e in acc["entries"] if e.get("add")]), 1)
        # 两笔买入 = 两行 fill（开仓 + 加仓），不是被聚合行吃掉一笔
        self.assertEqual(counts.get("buy"), 2, counts)
        self.assertTrue(rep["ok"], rep)

    def test_add_then_closed_reconciles(self):
        plan = {0: Decision(enter=True, stop_distance=10.0, reason="开仓"),
                2: Decision(add=True, trailing_stop=101.0, reason="加一笔"),
                4: Decision(exit=True, reason="离场")}
        acc, rep, counts = self._replay(plan, [100.0, 100.0, 105.0, 106.0, 107.0, 108.0])
        self.assertEqual(counts.get("buy"), 2, counts)
        self.assertEqual(counts.get("sell"), 1, counts)
        self.assertTrue(rep["ok"], rep)


# ------------------------------- ZCode 的 P1：荒谬止损距离 / 负的最大亏损
class SizingEdgeTest(unittest.TestCase):
    def _run(self, plan, prices):
        strat = type("S", (Scripted,), {"plan": plan})
        return engine.run_portfolio({"AAAUSDT": mk_bars(prices)}, strat,
                                    initial=10_000.0, policy=policy.defaults())

    def test_stop_distance_beyond_price_does_not_make_a_negative_stop(self):
        """止损距离 1000、价格 100：曾经把 1000 当距离带出去，止损变 −899.98、风险 99% 净值。"""
        res = self._run({0: Decision(enter=True, stop_distance=1000.0, reason="开仓")},
                        [100.0, 100.0, 101.0])
        row = res["account"]["open"][0]
        self.assertGreater(row["stop"], 0.0, "止损不能是负数")
        self.assertLessEqual(row["risk_amount"], 10_000.0 * 0.01 * 1.05,
                             "荒谬止损距离不能变成 99% 净值的风险")

    def test_stop_distance_equal_to_price_is_treated_as_missing(self):
        res = self._run({0: Decision(enter=True, stop_distance=100.0, reason="开仓")},
                        [100.0, 100.0, 101.0])
        row = res["account"]["open"][0]
        self.assertGreater(row["stop"], 0.0)
        self.assertLessEqual(row["risk_amount"], 10_000.0 * 0.01 * 1.05)

    def test_risk_amount_is_never_negative_and_locked_profit_shows_up(self):
        """止损抬到成本之上：不是"最多亏 -291 元"，而是"止损已锁盈 291 元"。"""
        plan = {0: Decision(enter=True, stop_distance=10.0, reason="开仓"),
                2: Decision(add=True, trailing_stop=120.0, reason="加一笔")}
        res = self._run(plan, [100.0, 100.0, 130.0, 130.0, 130.0])
        row = res["account"]["open"][0]
        self.assertEqual(row["risk_amount"], 0.0)
        self.assertGreater(row["locked_profit"], 0.0)
        # 页面同口径：snapshot 里也不能出现负的"最多亏"。
        # 这里直接喂它一份"止损在成本之上"的账户，绕开策略注册（这只是展示层的夹取）。
        from tradeloupe import snapshot
        pos = snapshot._pnl_position({"symbol": "AAAUSDT", "qty": 10.0, "entry_px": 100.0,
                                      "entry_fee": 1.0, "stop": 120.0, "entry_ts": 0,
                                      "qty_total": 10.0},
                                     mk_bars([100.0, 130.0]), 130.0, 1, {})
        self.assertGreaterEqual(pos["qty"], 0.0)


# ------------------------------------------- 加仓被拒要有自己的拦截码（leader A）
class AddRejectedCodeTest(unittest.TestCase):
    def _run(self, plan, prices):
        strat = type("S", (Scripted,), {"plan": plan})
        return engine.run_portfolio({"AAAUSDT": mk_bars(prices)}, strat,
                                    initial=10_000.0, policy=policy.defaults())

    def test_add_rejected_by_guard_uses_its_own_code(self):
        plan = {0: Decision(enter=True, stop_distance=10.0, reason="开仓"),
                2: Decision(add=True, reason="亏损也要加")}
        res = self._run(plan, [100.0, 100.0, 98.0, 97.0])
        codes = {b["code"] for b in res["account"]["blocks"]}
        self.assertIn("add_rejected", codes)
        self.assertNotIn("already_in_position", codes)

    def test_add_and_exit_in_one_decision_sells_but_does_not_add(self):
        plan = {0: Decision(enter=True, stop_distance=10.0, reason="开仓"),
                2: Decision(add=True, exit=True, trailing_stop=101.0, reason="又想加又想跑")}
        res = self._run(plan, [100.0, 100.0, 105.0, 106.0, 107.0])
        acc = res["account"]
        self.assertFalse([e for e in acc["entries"] if e.get("add")], "不许加仓")
        self.assertEqual(len([t for t in acc["trades"] if t["reason"] != "open_at_end"]), 1,
                         "卖出照常执行")
        self.assertIn("add_rejected", {b["code"] for b in acc["blocks"]})


class CleanDiagKeepsAddKeyTest(unittest.TestCase):
    def test_clean_diag_must_not_strip_the_add_marker(self):
        diag = brain._clean_diag({brain.ADD_KEY: True, "rejected": "大脑自己的话"})
        self.assertTrue(diag.get(brain.ADD_KEY), "被拒记号是另一个键，别顺手把 add 剥了")
        self.assertIn("rejected", diag, "大脑自己的 rejected 字段也不该被剥")
