"""v1.19 patch6：18085 那条"成交了、日志滚了，顶栏的钱不动"（leader seq 580）
＋ ZCode 对 patch5 的 P2（`brain_decision_at` 没排除被拒行，seq 579）。

页面 bug 的两个成因：
1. `pollActivity()` 用 `ACT.cycles` 当"上一拍"，而 `paintLight()`（5 秒轻量轮询）
   会把它改写成更新的拍数 → `a.cycles > prevCycles` 永远为假 → `refreshState()`
   不触发 → `DATA` 停在旧快照（日志流照常追加，因为不依赖它）。
2. 就算轻量态把钱写对了，`pollStatus()→applyStatus()→renderTop()` 每 5 秒又用旧
   `DATA.account` 重写 `topCash/topPos/...`，于是钱又回到旧数。

修法：拍数只由 `pollActivity` 自己记（`_lastCyclesSeen`）；只要这一轮有新事件
（STATE_KINDS）或新 K 线就 `refreshState()`；钱那一段抽成 `paintMoney()`，
`paintLight` 记下 `LIGHT_MONEY`，`renderTop()` 最后用它收尾，`loadState()` 成功才作废。

跑法：`/usr/bin/python3 -m unittest tests.test_v119_patch6 -v`
"""

import os
import re
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from tradeloupe import store  # noqa: E402

TS0 = 1798185600000
TPL = os.path.join(ROOT, "web", "template.html")


def _tpl():
    with open(TPL, encoding="utf-8") as fh:
        return fh.read()


def _fn(tpl, name):
    """抠出一个 top-level function 的源码段（到下一个 column-0 的 }; 为止）。"""
    i = tpl.index("function " + name + "(")
    j = tpl.index("\n}\n", i)
    return tpl[i:j]


class ActivityRefresh(unittest.TestCase):
    """① 拍数不能从会被 paintLight 改写的 ACT 读。"""

    def test_prev_cycles_is_own_counter(self):
        tpl = _tpl()
        self.assertIn("let _lastCyclesSeen = null;", tpl)
        seg = _fn(tpl, "pollActivity")
        self.assertIn("const prevCycles = _lastCyclesSeen;", seg)
        self.assertNotIn("ACT ? ACT.cycles", seg)          # 老写法（被 paintLight 抢跑）
        self.assertIn("_lastCyclesSeen = a.cycles;", seg)

    def test_new_events_alone_trigger_refresh(self):
        seg = _fn(_tpl(), "pollActivity")
        # refreshState 不能嵌在 "拍数变大" 那个分支里
        flat = re.sub(r"\s+", " ", seg)
        # patch7 把条件抽成 activityWantsState 纯函数（为了能做行为测试）：
        # 这里守"判定结果直接决定要不要刷新"，不嵌在拍数分支里。
        self.assertIn("const seen = activityWantsState(a, prevCycles);", flat)
        self.assertIn("if(seen.want) refreshState();", flat)
        self.assertIn("if(seen.advanced) runPulse(a.events);", flat)
        self.assertNotIn("if(prevCycles !== null && a.cycles > prevCycles)", flat)


class MoneyNotClobbered(unittest.TestCase):
    """② 轻量态的钱要被 renderTop 尊重，不能被旧 DATA 盖回去。"""

    def test_paint_money_is_shared(self):
        tpl = _tpl()
        self.assertEqual(tpl.count("function paintMoney(m){"), 1)
        money = _fn(tpl, "paintMoney")
        # 那几个"钱"的格子是同一段代码写的：paintLight 用它，renderTop 结尾也用它
        for id_ in ("topCash", "topPos", "topBalance", "topFloat", "topReal"):
            self.assertIn("setText('%s'" % id_, money)
        self.assertIn("paintMoney(m);", _fn(tpl, "paintLight"))
        self.assertIn("if(LIGHT_MONEY) paintMoney(LIGHT_MONEY);", _fn(tpl, "renderTop"))

    def test_light_money_wins_in_render_top(self):
        tpl = _tpl()
        self.assertIn("let LIGHT_MONEY = null;", tpl)
        self.assertIn("LIGHT_MONEY = m;", _fn(tpl, "paintLight"))
        self.assertIn("if(LIGHT_MONEY) paintMoney(LIGHT_MONEY);", _fn(tpl, "renderTop"))
        # 整份 /api/state 到了就作废（它比轻量态更全）
        self.assertIn("LIGHT_MONEY = null;", _fn(tpl, "loadState"))

    def test_render_top_still_last_word_is_live(self):
        # 实时价那一段仍然在 paintMoney 之后跑（否则"钱"会把实时估值盖掉）
        seg = _fn(_tpl(), "renderTop")
        self.assertLess(seg.index("if(LIGHT_MONEY) paintMoney(LIGHT_MONEY);"),
                        seg.index("applyLive(LIVE_STATUS)"))


class DecisionProbeSkipsRejects(unittest.TestCase):
    """③ 被拒行不是判断：`brain_decision_at` 要和 `brain_decision_map` 一个口径。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tl_p6_dec_")
        self.store = store.Store(os.path.join(self.tmp, "t.db"))

    def tearDown(self):
        self.store.close()

    def test_rejected_only_is_not_a_decision(self):
        self.store.put_brain_decisions("run-a", [
            {"bar_ts": TS0, "symbol": "AAAUSDT", "reason": "格式不认",
             "diag": {"__tl_reject__": True, "text": "少了 enter"}}])
        self.assertFalse(self.store.brain_decision_at("run-a", TS0))
        self.assertEqual(self.store.brain_decisions("run-a"), {})

    def test_rejected_plus_real_counts(self):
        self.store.put_brain_decisions("run-a", [
            {"bar_ts": TS0, "symbol": "AAAUSDT", "diag": {"__tl_reject__": True}},
            {"bar_ts": TS0, "symbol": "BBBUSDT", "enter": True, "reason": "突破"}])
        self.assertTrue(self.store.brain_decision_at("run-a", TS0))

    def test_ordinary_diag_named_rejected_is_fine(self):
        # 大脑自己的 diag 里带 rejected 字段是合法诊断，不能被当成"被拒"
        self.store.put_brain_decisions("run-a", [
            {"bar_ts": TS0, "symbol": "AAAUSDT", "enter": True,
             "diag": {"rejected": True}}])
        self.assertTrue(self.store.brain_decision_at("run-a", TS0))


class ProbeQuery(unittest.TestCase):
    def test_limits_and_filters_by_run_and_bar(self):
        tmp = tempfile.mkdtemp(prefix="tl_p6_q_")
        s = store.Store(os.path.join(tmp, "t.db"))
        try:
            s.put_brain_decisions("run-a", [
                {"bar_ts": TS0, "symbol": "AAAUSDT", "enter": True}])
            self.assertTrue(s.brain_decision_at("run-a", TS0))
            self.assertFalse(s.brain_decision_at("run-a", TS0 + 1))
            self.assertFalse(s.brain_decision_at("run-b", TS0))
        finally:
            s.close()

    def test_more_rows_than_old_limit(self):
        """行为测试替掉原来的源码断言（ZCode 复检 P3）：以前只查源码里有 LIMIT，
        测不出"LIMIT 32 < max_symbols 上限 50"这个洞。40 条被拒 + 第 41 条合法时必须为真。
        """
        tmp = tempfile.mkdtemp(prefix="tl_p6_many_")
        s = store.Store(os.path.join(tmp, "t.db"))
        try:
            rows = [{"bar_ts": TS0, "symbol": "R%02dUSDT" % i,
                     "diag": {"__tl_reject__": True, "text": "少了 enter"}} for i in range(40)]
            rows.append({"bar_ts": TS0, "symbol": "OKUSDT", "enter": True, "reason": "突破"})
            s.put_brain_decisions("run-a", rows)
            self.assertTrue(s.brain_decision_at("run-a", TS0))
            # 反过来：50 条全被拒 → 没有判断
            rows = [{"bar_ts": TS0 + 4, "symbol": "R%02dUSDT" % i,
                     "diag": {"__tl_reject__": True}} for i in range(50)]
            s.put_brain_decisions("run-a", rows)
            self.assertFalse(s.brain_decision_at("run-a", TS0 + 4))
        finally:
            s.close()


if __name__ == "__main__":
    unittest.main()
