"""账本对不上：watchlist 里新加的标的还没下完 K 线时，绝不能按少算一份的预算去成交。

现场（2026-12-25，用户在演示页复现）：watchlist 从 7 个加到 8 个，新标的 ADAUSDT
的 K 线还没下完，系统重建了一次 —— pipeline 只喂到 7 个标的，预算 10000/7=1428.57，
7 笔把现金花光；等 ADA 到位后按 8 个重算（预算 1250），但 fills 是幂等写入，
旧的 1428.57 行改不掉 → 重放现金 0 vs Pipeline 1250，账本永久"对不上"。

根子是 run_id 按 watchlist 算（8 个）、pipeline 按有数据的算（7 个）。两道保险：
① 有标的缺数据时这一拍不重建（HOLD_FOR_DATA_S 内），页面写"等它到位再算"；
② 就算等超时了，run_id 也只用有数据的清单，两边永远同一份账。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import run as runner_mod                       # noqa: E402
from tests.test_watchlist import FakeMarket, series  # noqa: E402


class LedgerHoldsForMissingDataTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = os.path.join(self.tmp, "t.sqlite")
        self.runners = []

    def tearDown(self):
        for r in self.runners:
            r.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _runner(self, symbols, market):
        r = runner_mod.Runner(self.db, symbols, "donchian_atr", "http://fake.local",
                              poll_seconds=1, log=lambda *a: None, get_json=market)
        self.runners.append(r)
        return r

    def _seed(self, runner, sym, n=160):
        runner.store.upsert_klines(sym, series(sym, n))

    def test_missing_data_does_not_trade_and_does_not_move_budget(self):
        """先有 7 个的账，再加一个没数据的：这一拍不重建，预算仍是 10000/7。"""
        syms = ["AAAUSDT", "BBBUSDT", "CCCUSDT", "DDDUSDT", "EEEUSDT", "FFFUSDT", "GGGUSDT"]
        market = FakeMarket(unknown={"ADAUSDT"})
        r = self._runner(syms, market)
        for s_ in syms:
            self._seed(r, s_)

        before = json.loads(r.state_json())
        self.assertEqual(len(before["symbols"]), 7)
        cash_before = before["account"]["cash"]
        self.assertGreater(cash_before, 0, "7 个标的先算出账")
        self.assertAlmostEqual(before["account"]["budget"], 10000 / 7, places=2)

        # 用户在页面上加了 ADAUSDT，K 线还没到位
        r.watchlist = syms + ["ADAUSDT"]

        r.rebuild_state()
        self.assertIn("ADAUSDT", r._waiting, "页面要知道在等谁")
        payload = json.loads(r.state_json())
        self.assertEqual(len(payload["symbols"]), 7, "保留上一拍快照，不按残缺的清单重算")
        self.assertEqual(payload["account"]["cash"], cash_before, "等待期间一分钱都不许动")
        self.assertAlmostEqual(payload["account"]["budget"], 10000 / 7, places=2,
                               msg="预算不能因为一个还没数据的标的就变成 10000/8")

    def test_run_id_and_pipeline_use_the_same_symbol_list(self):
        """run_id 只按有数据的标的算：加一个没数据的标的，账本标识不许变。"""
        syms = ["AAAUSDT", "BBBUSDT", "CCCUSDT"]
        market = FakeMarket(unknown={"ADAUSDT"})
        r7 = self._runner(syms, market)
        for s_ in syms:
            self._seed(r7, s_)
        run_id_clean = r7._config_run_id()

        r8 = self._runner(syms + ["ADAUSDT"], market)
        for s_ in syms:
            self._seed(r8, s_)
        self.assertEqual(r8._book_symbols(), syms, "没数据的标的进不了账本")
        self.assertEqual(r8._config_run_id(), run_id_clean,
                         "watchlist 加了个还没数据的标的，不许另起一本账")

    def test_waiting_clears_once_data_arrives(self):
        """数据到位后立刻恢复，不用等满 HOLD_FOR_DATA_S。"""
        syms = ["AAAUSDT", "BBBUSDT"]
        market = FakeMarket()
        r = self._runner(syms + ["SOLUSDT"], market)
        for s in syms:
            self._seed(r, s)

        r.rebuild_state()
        self.assertEqual(r._waiting, ["SOLUSDT"])

        # 模拟下载完成
        self._seed(r, "SOLUSDT")
        r.rebuild_state()
        self.assertEqual(r._waiting, [], "到位后不该继续挂着")
        payload = json.loads(r.state_json())
        self.assertEqual(sorted(payload["symbols"]), ["AAAUSDT", "BBBUSDT", "SOLUSDT"])
        self.assertIn("SOLUSDT", r._book_symbols())
        self.assertNotEqual(r._config_run_id(), "", "到位后账本标识才带上它")

    def test_stuck_symbol_falls_back_to_consistent_book(self):
        """一直下不来的标的：等满 HOLD_FOR_DATA_S 后用有数据的先算，账本仍自洽。"""
        syms = ["AAAUSDT", "BBBUSDT"]
        market = FakeMarket(unknown={"ADAUSDT"})
        r = self._runner(syms + ["ADAUSDT"], market)
        for s in syms:
            self._seed(r, s)

        r.rebuild_state()
        self.assertTrue(r._waiting, "先等")

        # 把"开始缺"的时间往前拨，模拟等够了
        with r._lock:
            for k in r._missing_since:
                r._missing_since[k] -= (runner_mod.HOLD_FOR_DATA_S + 1) * 1000

        r.rebuild_state()
        self.assertEqual(r._waiting, [], "等够了不再拦")
        payload = json.loads(r.state_json())
        self.assertEqual(sorted(payload["symbols"]), sorted(syms))
        acct = payload["account"]
        # 预算按有数据的 2 个标的平分，和成交、和账本都是一本账
        self.assertAlmostEqual(acct["budget"], 10000 / 2, places=2)
        for t in acct["recent_entries"]:
            self.assertNotEqual(t["symbol"], "ADAUSDT")
        self.assertNotIn("Infinity", json.dumps(payload))


    def test_scan_line_never_prints_a_dash_for_a_missing_line(self):
        """右栏扫描行：大脑模式没有 upper/low10 时不许写"看离场线 —""冲过触发线 —"。"""
        syms = ["AAAUSDT"]
        r = self._runner(syms, FakeMarket())
        self._seed(r, "AAAUSDT")
        r.cycles = 2
        r._record_cycle(0)
        # 直接喂一份"换了大脑"的决策块：upper / exit_line 都是 None
        r._decisions = lambda: {"AAAUSDT": {"close": 1565.0, "upper": None, "exit_line": None,
                                           "gap_pct": None, "signal": True, "has_position": False,
                                           "risk_state": "pass", "action": "下一根开盘买入"}}
        r._record_cycle(0)
        texts = [x["text"] for x in r._last_scan["per"]]
        joined = " ".join(texts)
        self.assertNotIn("触发线 —", joined)
        self.assertNotIn("离场线 —", joined)
        self.assertIn("大脑给了买入判断", joined)

    def test_hint_names_the_symbol_being_waited_on(self):
        """冷启动就缺数据时，页面要说人话"还在等 ADAUSDT 的历史行情"。"""
        market = FakeMarket(unknown={"ADAUSDT"})
        r = self._runner(["ADAUSDT"], market)
        r.rebuild_state()
        payload = json.loads(r.state_json())
        blob = json.dumps(payload, ensure_ascii=False)
        self.assertIn("ADAUSDT", blob, "得点名在等谁")
        self.assertNotIn("Infinity", blob)
        self.assertNotIn("NaN", blob)


if __name__ == "__main__":
    unittest.main()
