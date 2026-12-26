# -*- coding: utf-8 -*-
"""v1.21 补丁：ZCode seq637「不通过」的逐条回归。

v1.21 把决策周期做成可配，但**15m 这条路径从来没被真正跑起来过**——旧测试都是
先手动 `_make_v2` 再读写，把"新库根本没有 klines_v2"和"Feed 按 4h 落库"两件事
一起绕过去了。所以这里钉的不是函数，而是**真路径**：

1. `Feed(interval="15m")` 写库必须进 v2、按 15m 记，不许落到老 `klines` 装 4h；
2. 全新库 + `Runner(interval="15m")` 要不建表就能跑（自动建 v2），
   `_last_bar_ts` / `/api/state` / `pause` 全都按 15m 那一拍；
3. 生产库那道闸不许被这条自动建表绕过（12-31 前 schema 冻结）；
4. 拍尾的手动平仓**没成交就不许清仓**（stale 保持 held=True）；
5. 同一拍再点平仓、上一笔其实没成交，要回 409 不许 200 假成功。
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

import run as run_mod                                    # noqa: E402
from tradeloupe import datafeed, engine, policyapi, store  # noqa: E402

STEP = 900_000
T0 = 1_767_225_600_000          # 2026-01-01T00:00:00Z，15m 的一根开盘时刻


def rows(n=200, t0=T0):
    """交易所原始数组形态的 15m K 线（都是早已收盘的老数据）。"""
    out = []
    for i in range(n):
        px = 100.0 + i * 0.1
        ts = t0 + i * STEP
        out.append([ts, "%.2f" % px, "%.2f" % (px + 0.5), "%.2f" % (px - 0.5),
                    "%.2f" % px, "1", "0", str(ts + STEP - 1)])
    return out


def market(url, timeout=10):
    return rows()


def tables(conn):
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


class FeedIntervalTest(unittest.TestCase):
    """P0-1：Feed 的三个入口都要带本实例周期。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tl-f121-")
        self.st = store.Store(os.path.join(self.tmp, "a.db"))
        self.st.ensure_kline_v2()      # 这条路径在 Runner 里由非 4h 实例自动做

    def tearDown(self):
        self.st.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_sync_once_writes_15m_into_v2(self):
        feed = datafeed.Feed(self.st, ["AAAUSDT"], interval="15m",
                             get_json=market, seed_ms=T0)
        res = feed.sync_once(now_ms=T0 + 400 * STEP)
        self.assertTrue(res["ok"])
        self.assertGreater(res["inserted"], 0, "15m 实例一根都没写进去")
        self.assertEqual(self.st.conn.execute("SELECT COUNT(*) FROM klines").fetchone()[0], 0,
                         "15m 不许写进老表（老表只能存 4h）")
        bars = self.st.bars("AAAUSDT", "15m")
        self.assertGreaterEqual(len(bars), 100)
        # 落库周期必须是 15m：写成 4h 会让读 15m 的永远空、读 4h 的多出一堆 15m 时间戳
        ivs = {r[0] for r in self.st.conn.execute(
            "SELECT DISTINCT interval FROM klines_v2")}
        self.assertEqual(ivs, {"15m"})

    def test_next_start_uses_own_interval(self):
        feed = datafeed.Feed(self.st, ["AAAUSDT"], interval="15m",
                             get_json=market, seed_ms=T0)
        self.assertEqual(feed.next_start("AAAUSDT"), T0, "没数据时从 seed 起")
        self.st.upsert_klines("AAAUSDT", [{"ts": T0, "open": 100.0, "high": 101.0,
                                           "low": 99.0, "close": 100.5,
                                           "close_ts": T0 + STEP - 1}], "15m")
        self.assertEqual(feed.next_start("AAAUSDT"), T0 + STEP,
                         "下一根必须按 15m 走一格，不是按 4h 走四小时")


class NewDbStartsShortTest(unittest.TestCase):
    """P0-2 + P0-3：全新库直接 `--interval 15m` 要能真跑起来。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tl-n121-")
        self.db = os.path.join(self.tmp, "n.db")
        self.runners = []

    def tearDown(self):
        for r in self.runners:
            r.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _runner(self):
        r = run_mod.Runner(self.db, ["AAAUSDT"], "donchian_atr", "http://fake.local",
                           poll_seconds=1, log=lambda *a: None, get_json=market,
                           interval="15m")
        self.runners.append(r)
        return r

    def test_new_db_gets_v2_and_first_cycle_works(self):
        r = self._runner()
        self.assertIn("klines_v2", tables(r.conn), "15m 新实例必须自己建 klines_v2")
        ok, inserted = r.cycle()
        self.assertTrue(ok)
        self.assertGreater(inserted, 0)
        self.assertGreaterEqual(len(r.store.bars("AAAUSDT", "15m")), 100)
        last = r._last_bar_ts()
        self.assertIsNotNone(last, "_last_bar_ts 必须按 15m 读到最后一根")
        self.assertEqual(last, r.store.last_open_time("AAAUSDT", "15m"))
        st = json.loads(r.state_json())
        self.assertNotIn("error", st, "15m 实例算不出状态：%s" % st.get("error"))
        self.assertEqual(st["meta"]["timeframe"], "15m")

    def test_pause_uses_the_15m_bar(self):
        r = self._runner()
        r.cycle()
        last = r._last_bar_ts()
        code, body = r.trade_action({}, "pause")
        self.assertEqual(code, 200, body)
        self.assertEqual(body["bar_ts"], last, "暂停事件挂错拍（按 4h 时间戳落库了）")

    def test_duplicate_close_without_fill_is_409(self):
        """P2-1：同一拍再点平仓、上一笔其实没成交，不许 200 假成功。"""
        r = self._runner()
        r.cycle()
        bar_ts = r._last_bar_ts()
        run_id = r._config_run_id()
        # 造一条"库里记了、账本里没成交"的平仓事件（重放时被判 stale 就是这么留下的）
        r.store.add_manual_event(run_id, "close", run_id and bar_ts + 1, bar_ts,
                                 symbol="AAAUSDT", px=100.0, qty=1.0, fee=0.1,
                                 note="测试用 stale 平仓")
        code, body = r.trade_action({"symbol": "AAAUSDT", "confirm": True}, "close")
        self.assertEqual(code, 409, body)
        self.assertFalse(body["closed"])
        self.assertTrue(body["duplicate"])
        self.assertIn("error", body)


class ProductionGuardTest(unittest.TestCase):
    """P0-2 的另一半：自动建表不许碰生产库（12-31 前 schema 冻结）。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tl-g121-")
        self.db = os.path.join(self.tmp, "g.db")
        self.runners = []

    def tearDown(self):
        for r in self.runners:
            r.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_prod_path_is_not_allowed(self):
        self.assertFalse(policyapi.history_allowed(policyapi.PROD_DB),
                         "生产库必须继续冻结")

    def test_gate_off_means_no_v2_created(self):
        orig = run_mod.policyapi.history_allowed
        run_mod.policyapi.history_allowed = lambda _p: False
        try:
            r = run_mod.Runner(self.db, ["AAAUSDT"], "donchian_atr", "http://fake.local",
                               poll_seconds=1, log=lambda *a: None, get_json=market,
                               interval="15m")
            self.runners.append(r)
        finally:
            run_mod.policyapi.history_allowed = orig
        self.assertNotIn("klines_v2", tables(r.conn), "闸关着也建了表 —— 生产库会被动到")


class MarkEvalHeldTest(unittest.TestCase):
    """P2-2：只有真成交才许清仓。"""

    class Fake(object):
        def __init__(self, pos):
            self.pos = pos
            self.last_eval = {"AAAUSDT": {"held": True}}

    def _mark(self, outcome, pos):
        fake = self.Fake(pos)
        engine.PortfolioPipeline._mark_eval(fake, "AAAUSDT", outcome)
        return fake.last_eval["AAAUSDT"]

    def test_manual_close_clears_position(self):
        ev = self._mark("manual_close", {})
        self.assertFalse(ev["held"])

    def test_stale_keeps_position(self):
        ev = self._mark("manual_close_stale", {"AAAUSDT": {"qty": 1.0}})
        self.assertTrue(ev["held"], "仓位还在却被显示成空仓")

    def test_cancel_follows_the_book(self):
        self.assertTrue(self._mark("manual_close_cancel", {"AAAUSDT": {"qty": 1.0}})["held"])
        self.assertFalse(self._mark("manual_close_cancel", {})["held"])


class MiscTest(unittest.TestCase):
    """P3：几个"看着能用、其实不合法"的入口。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tl-m121-")
        self.db = os.path.join(self.tmp, "m.db")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_resolve_interval_with_none_is_legal(self):
        iv, why = run_mod.resolve_interval(None, None)
        self.assertIn(iv, run_mod.DECISION_INTERVALS, "None 不该返回 auto：%r" % (iv,))
        self.assertEqual(iv, "15m")
        self.assertTrue(why)
        # 现有 4h 老库 + requested=None：跟库走，仍然是 4h
        st = store.Store(self.db)
        st.upsert_klines("AAAUSDT", [{"ts": T0, "open": 1.0, "high": 1.0, "low": 1.0,
                                      "close": 1.0, "close_ts": T0 + STEP - 1}])
        st.close()
        self.assertEqual(run_mod.resolve_interval(self.db, None)[0], "4h")

    def test_log_every_zero_means_every_cycle(self):
        r = run_mod.Runner(self.db, ["AAAUSDT"], "donchian_atr", "http://fake.local",
                           offline=True, interval="4h", log=lambda *a: None, log_every=0)
        try:
            self.assertEqual(r.log_every, 1, "0 就是每拍都写，不能被吞成默认 12")
        finally:
            r.close()
        r2 = run_mod.Runner(self.db, ["AAAUSDT"], "donchian_atr", "http://fake.local",
                            offline=True, interval="4h", log=lambda *a: None)
        try:
            self.assertEqual(r2.log_every, run_mod.DEFAULT_LOG_EVERY)
        finally:
            r2.close()

    def test_count_bars_reads_the_right_table(self):
        st = store.Store(self.db)
        st.ensure_kline_v2()
        src = rows(10)
        st.upsert_klines("AAAUSDT", [{"ts": r[0], "open": float(r[1]), "high": float(r[2]),
                                      "low": float(r[3]), "close": float(r[4]),
                                      "close_ts": int(r[7])} for r in src], "15m")
        try:
            self.assertEqual(st.count_bars("AAAUSDT", "15m"), 10,
                             "15m-only 的 v2 被当成老表数成了 0")
        finally:
            st.close()


if __name__ == "__main__":
    unittest.main()
