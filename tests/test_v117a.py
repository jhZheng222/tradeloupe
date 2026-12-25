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
