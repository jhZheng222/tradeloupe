"""v1.18 补丁3：ZCode 复检 78f2caa 报的 8 项（两处未来泄漏 + 六个口径/计数修正）。

钉住的东西：

1. **上下文周期必须按这一拍截断**：塞一根未来的 1h/15m 根，历史拍的摘要不许变；
2. **`return_pct` 边界**：`i >= back` —— i=5 时 d1 是 null，不许读成整列表最后一根；
3. `my_last` 从库里的 `diag["__tl_add__"]` 认出"加仓"，重启/回放不能读成"不动手"；
4. `store.bars()` 纯读：不 ALTER、不 commit（连别人没提交的事务也不许替它提交）；
5. `recent_closed()` 不把 `finish()` 的 `open_at_end` 伪成交当已平仓；
6. `backfill_volume` 的 `updated` 是**真写入行数**，重跑第二次是 0；
7. 迁移遇到目标库已有的 8 列老 `klines_v2` 要先补量列，不然 10 列 INSERT 会死；
8. `chg20_pct` 是 20 根**间隔**；24 标的默认形态（1h/15m + 成交量）压在 148 KB 内。
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))

from test_v118_step3b import FOUR_H, TS0, mk                       # noqa: E402
from tradeloupe import brain, context, engine, store              # noqa: E402

HOUR = 3_600_000
MIN15 = 900_000


def mk_tf(n, tf, end_ts, start=100.0, drift=0.01, volume=None):
    """从 end_ts 往前 n 根、周期 tf 的 K 线（最后一根的 open_time 正好是 end_ts）。"""
    first = end_ts - (n - 1) * tf
    out = []
    for i in range(n):
        px = start + i * drift + ((i % 7) - 3) * 0.4
        b = {"ts": first + i * tf, "open": px, "high": px * 1.004, "low": px * 0.996,
             "close": px, "close_ts": first + i * tf + tf - 1}
        if volume is not None:
            b["volume"] = volume(i) if callable(volume) else volume
            b["quote_volume"] = None
        out.append(b)
    return out


class ContextAsOfTest(unittest.TestCase):
    """P1-1：上下文周期不许吃未来。"""

    def setUp(self):
        self.bars = mk(260, start=20.0, drift=0.05, volume=lambda i: 100.0 + i)
        self.ts = self.bars[-1]["ts"]
        self.cut = self.bars[-1]["close_ts"]
        # 1h / 15m 都得"往前够长"：历史拍（i=200）也要能在里面找到 ≤ 它收盘的根，
        # 否则测的就不是截断而是"没数据"。
        last_hour = (self.ts // HOUR) * HOUR - HOUR
        self.ctx = {"BTCUSDT": {
            "1h": mk_tf(1000, HOUR, last_hour, start=20.0, drift=0.01,
                        volume=lambda i: 5.0 + i % 50),
            "15m": mk_tf(1000, MIN15, (self.ts // MIN15) * MIN15 - MIN15,
                         start=20.0, drift=0.005, volume=lambda i: 2.0 + i % 50)}}

    def _ctx(self, context_bars):
        return brain.build_context(self.ts, {"BTCUSDT": self.bars},
                                   context_bars=context_bars,
                                   params={"context_tfs": ("1h", "15m")})

    def test_future_context_bar_does_not_leak(self):
        base = self._ctx(self.ctx)
        self.assertIn("1h", base["symbols"]["BTCUSDT"]["context"])
        bad = json.loads(json.dumps(self.ctx))
        bad["BTCUSDT"]["1h"].append({
            "ts": self.cut + 1, "open": 9999.0, "high": 9999.0, "low": 9999.0,
            "close": 9999.0, "close_ts": self.cut + HOUR, "volume": 1.0})
        bad["BTCUSDT"]["15m"].append({
            "ts": self.cut + 1, "open": 8888.0, "high": 8888.0, "low": 8888.0,
            "close": 8888.0, "close_ts": self.cut + MIN15, "volume": 1.0})
        got = self._ctx(bad)
        self.assertEqual(got["symbols"]["BTCUSDT"]["context"],
                         base["symbols"]["BTCUSDT"]["context"],
                         "收盘晚于这一拍的上下文根不许进摘要")

    def test_historical_as_of_only_sees_context_before_it(self):
        i = 200
        hist_ts = self.bars[i]["ts"]
        hist_cut = self.bars[i]["close_ts"]
        ctx = brain.build_context(hist_ts, {"BTCUSDT": self.bars[:i + 1]},
                                  context_bars=self.ctx,
                                  params={"context_tfs": ("1h", "15m")})
        one = ctx["symbols"]["BTCUSDT"]["context"]["1h"]
        self.assertNotIn("missing", one)
        self.assertLessEqual(one["as_of_close_ts"], hist_cut,
                             "as_of_close_ts 不许越过这一拍的收盘时刻")

    def test_context_missing_when_nothing_closed_before_as_of(self):
        early = self.bars[1]["ts"]
        ctx = brain.build_context(early, {"BTCUSDT": self.bars[:2]},
                                  context_bars=self.ctx,
                                  params={"context_tfs": ("1h",)})
        self.assertTrue(ctx["symbols"]["BTCUSDT"]["context"]["1h"]["missing"])


class ReturnPctBoundaryTest(unittest.TestCase):
    """P1-2：return_pct 用 i >= back，不许 i=5 就取到 bars[-1]。"""

    def test_short_history_is_null_not_last_bar(self):
        s = context.long_summary(mk(6, start=100.0, drift=1.0), 5)
        self.assertIsNone(s["return_pct"]["d1"], "6 根时第 6 根的回看 6 根应该是 null")

    def test_boundary_values_are_taken_from_the_right_bar(self):
        bars = mk(50, start=100.0, drift=1.0)
        # i=6：d1 = bars[0]
        s = context.long_summary(bars, 6)
        want = round((bars[6]["close"] / bars[0]["close"] - 1) * 100, 4)
        self.assertAlmostEqual(s["return_pct"]["d1"], want, places=4)
        # i=41：d7（back=42）仍不够
        s41 = context.long_summary(bars, 41)
        self.assertIsNone(s41["return_pct"]["d7"])
        # i=42：d7 成立，取 bars[0]
        s42 = context.long_summary(bars, 42)
        self.assertIsNotNone(s42["return_pct"]["d7"])
        self.assertAlmostEqual(
            s42["return_pct"]["d7"],
            round((bars[42]["close"] / bars[0]["close"] - 1) * 100, 4), places=4)

    def test_d30_needs_180_back(self):
        bars = mk(260, start=100.0, drift=0.4)
        self.assertIsNone(context.long_summary(bars, 179)["return_pct"]["d30"])
        self.assertIsNotNone(context.long_summary(bars, 180)["return_pct"]["d30"])

    def test_changing_future_bars_does_not_change_history(self):
        bars = mk(260, start=100.0, drift=0.3)
        before = context.long_summary(bars, 5)
        bars2 = [dict(b) for b in bars]
        for b in bars2[6:]:
            b["close"] = b["close"] * 3 + 500
        after = context.long_summary(bars2, 5)
        self.assertEqual(before["return_pct"], after["return_pct"])
        self.assertIsNone(after["return_pct"]["d1"])


class Chg20Test(unittest.TestCase):
    def test_chg20_is_twenty_bars_apart(self):
        bars = mk(40, start=100.0, drift=1.0)
        s = context.tf_summary(bars[:21], level=1)      # i=20
        self.assertAlmostEqual(
            s["chg20_pct"], round((bars[20]["close"] / bars[0]["close"] - 1) * 100, 4),
            places=4)
        s19 = context.tf_summary(bars[:20], level=1)    # i=19：不够 20 根间隔
        self.assertIsNone(s19["chg20_pct"])


class MyLastAddTest(unittest.TestCase):
    """P2-3：加仓记号藏在 diag 里，重启回放要能认出来。"""

    def test_add_from_diag_is_not_flat(self):
        sess = brain.BrainSession(brain=None, decisions={
            (TS0, "BTCUSDT"): {"bar_ts": TS0, "symbol": "BTCUSDT", "enter": False,
                               "exit": False, "reason": "再补一笔",
                               "diag": {brain.ADD_KEY: True}},
        })
        got = sess._my_last(TS0 + FOUR_H)
        self.assertEqual(got["BTCUSDT"]["action"], "加仓")

    def test_store_map_surfaces_add(self):
        tmp = tempfile.mkdtemp()
        st = store.Store(os.path.join(tmp, "a.db"))
        try:
            store.put_brain_decisions(st.conn, "run-x", [{
                "bar_ts": TS0, "symbol": "BTCUSDT", "enter": True, "exit": False,
                "stop_distance": 1.0, "trailing_stop": None, "reason": "突破",
                "diag": {brain.ADD_KEY: True}, "request_id": "brain-%d" % TS0}])
            m = store.brain_decision_map(st.conn, "run-x")
            self.assertTrue(m[(TS0, "BTCUSDT")]["add"], "重放时 add 要从 diag 提出来")
        finally:
            st.close()


class BarsReadOnlyTest(unittest.TestCase):
    """P2-4：读 API 不改 schema、不替别人 commit。"""

    def test_read_does_not_commit_open_transaction(self):
        tmp = tempfile.mkdtemp()
        path = os.path.join(tmp, "b.db")
        conn = store.connect(path)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("INSERT INTO klines(symbol, open_time, open, high, low, close,"
                         " close_time) VALUES ('BTCUSDT',?,1,1,1,1,?)", (TS0, TS0 + 1))
            conn.commit()
            conn.execute("INSERT INTO klines(symbol, open_time, open, high, low, close,"
                         " close_time) VALUES ('BTCUSDT',?,2,2,2,2,?)",
                         (TS0 + FOUR_H, TS0 + FOUR_H + 1))
            self.assertTrue(conn.in_transaction, "前置：这条还没提交")
            got = store.bars(conn, "BTCUSDT")
            self.assertEqual(len(got), 2, "同一连接看得见自己没提交的行（SQLite 语义）")
            self.assertTrue(conn.in_transaction, "bars() 不许替调用方 commit")
            other = sqlite3.connect(path)
            try:
                self.assertEqual(
                    other.execute("SELECT COUNT(*) FROM klines").fetchone()[0], 1,
                    "另一个连接只该看到 1 行 —— 证明没被偷偷提交")
            finally:
                other.close()
        finally:
            conn.close()


class RecentClosedTest(unittest.TestCase):
    """P2-5：open_at_end 不是已平仓。"""

    def _pipe(self):
        class Flat:
            def prepare(self, bars):
                return {}

            def warmup(self):
                return 0

            def on_bar(self, bars, i, held, cache):
                return None

        bars = {"BTCUSDT": mk(30)}
        p = engine.PortfolioPipeline(bars, make_strategy=lambda: Flat(), initial=10_000.0)
        p.trades = [
            {"symbol": "BTCUSDT", "entry_ts": 1, "entry_px": 1.0, "exit_ts": 2,
             "exit_px": 1.1, "net": 10.0, "reason": "atr_stop", "reason_text": "止损"},
            {"symbol": "ETHUSDT", "entry_ts": 3, "entry_px": 1.0, "exit_ts": 4,
             "exit_px": 1.2, "net": 20.0, "reason": "open_at_end", "reason_text": "期末持仓"},
        ]
        return p

    def test_open_at_end_filtered_out(self):
        got = self._pipe().recent_closed(5)
        self.assertEqual([t["reason"] for t in got], ["atr_stop"])

    def test_newest_first_and_capped(self):
        """文档说"最近 5 笔、按 exit_ts 倒序" —— 代码就得是最新的在最前面。"""
        p = self._pipe()
        p.trades = [{"symbol": "S%dUSDT" % i, "entry_ts": i, "entry_px": 1.0,
                     "exit_ts": 100 + i, "exit_px": 1.1, "net": float(i),
                     "reason": "atr_stop", "reason_text": "止损"} for i in range(8)]
        p.trades.append({"symbol": "ENDUSDT", "entry_ts": 9, "entry_px": 1.0,
                         "exit_ts": 999, "exit_px": 1.0, "net": 0.0,
                         "reason": "open_at_end", "reason_text": "期末持仓"})
        got = p.recent_closed(5)
        self.assertEqual([t["symbol"] for t in got],
                         ["S7USDT", "S6USDT", "S5USDT", "S4USDT", "S3USDT"],
                         "取最近 5 笔、最新的在前，期末伪成交不进")
        self.assertEqual([t["exit_ts"] for t in got], sorted((t["exit_ts"] for t in got),
                                                             reverse=True))

    def test_all_closed_filtered_gives_empty(self):
        p = self._pipe()
        p.trades = [t for t in p.trades if t["reason"] == "open_at_end"]
        self.assertEqual(p.recent_closed(5), [])


class BackfillCountTest(unittest.TestCase):
    """P2-6：updated 是真写入行数。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.path = os.path.join(self.tmp, "bf.db")
        conn = sqlite3.connect(self.path)
        conn.executescript(store.KLINE_V2_SCHEMA)
        for i in range(3):
            conn.execute("INSERT INTO klines_v2(symbol, interval, open_time, open, high,"
                         " low, close, close_time) VALUES ('BTCUSDT','4h',?,1,1,1,1,?)",
                         (TS0 + i * FOUR_H, TS0 + i * FOUR_H + FOUR_H - 1))
        conn.commit()
        conn.close()

    def _run(self, **kw):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "tl_backfill", os.path.join(ROOT, "scripts", "backfill_volume.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        def fake_fetch(symbol, interval, start_ms=None, limit=1000, get_json=None):
            k = start_ms
            page = []
            for i in range(3):
                ts = TS0 + i * FOUR_H
                if ts >= k:
                    page.append({"ts": ts, "volume": 10.0 + i, "quote_volume": 100.0 + i})
            return page

        # 只在这一个用例里换掉 fetch_page，跑完必须还原：
        # `mod.datafeed` 和别处 import 的是同一个模块对象，改它就是改全局。
        original = mod.datafeed.fetch_page
        mod.datafeed.fetch_page = fake_fetch
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        try:
            return mod.backfill(conn, "BTCUSDT", interval="4h", log=lambda *_: None, **kw)
        finally:
            mod.datafeed.fetch_page = original
            conn.close()

    def test_updated_counts_real_writes_and_is_idempotent(self):
        first = self._run()
        self.assertEqual(first["updated"], 3)
        second = self._run()
        self.assertEqual(second["updated"], 0, "没有 NULL 行了，重跑就是 0 行")
        self.assertEqual(second["candidates"], 3, "候选还是 3 根（API 照样给）")

    def test_dry_run_reports_candidates_without_writing(self):
        got = self._run(dry_run=True)
        self.assertEqual(got["updated"], 3, "dry-run 报的是预计值")
        conn = sqlite3.connect(self.path)
        try:
            left = conn.execute("SELECT COUNT(*) FROM klines_v2 WHERE volume IS NULL"
                                ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(left, 3, "dry-run 一行都不许写")


class MigrateOldV2Test(unittest.TestCase):
    """P2-7：目标库已有 8 列老 klines_v2 时，迁移要先补列再 INSERT。"""

    def test_migrate_into_legacy_v2_table(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "tl_migrate", os.path.join(ROOT, "scripts", "migrate_klines_v2.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        tmp = tempfile.mkdtemp()
        src = os.path.join(tmp, "src.db")
        dst = os.path.join(tmp, "dst.db")
        c = sqlite3.connect(src)
        c.execute("CREATE TABLE klines (symbol TEXT NOT NULL, open_time INTEGER NOT NULL,"
                  " open REAL, high REAL, low REAL, close REAL, close_time INTEGER,"
                  " PRIMARY KEY (symbol, open_time))")
        for i in range(3):
            c.execute("INSERT INTO klines VALUES ('BTCUSDT',?,1,1,1,1,?)",
                      (TS0 + i * FOUR_H, TS0 + i * FOUR_H + FOUR_H - 1))
        c.commit()
        c.close()
        d = sqlite3.connect(dst)
        d.execute("CREATE TABLE klines_v2 (symbol TEXT NOT NULL, interval TEXT NOT NULL,"
                  " open_time INTEGER NOT NULL, open REAL NOT NULL, high REAL NOT NULL,"
                  " low REAL NOT NULL, close REAL NOT NULL, close_time INTEGER NOT NULL,"
                  " PRIMARY KEY (symbol, interval, open_time))")
        d.commit()
        d.close()
        stats = mod.migrate(src, dst, interval="4h", force=True, log=lambda *_: None)
        self.assertTrue(stats)
        conn = sqlite3.connect(dst)
        try:
            n = conn.execute("SELECT COUNT(*) FROM klines_v2 WHERE interval='4h'").fetchone()[0]
            cols = {r[1] for r in conn.execute("PRAGMA table_info(klines_v2)")}
        finally:
            conn.close()
        self.assertEqual(n, 3)
        self.assertIn("volume", cols)


class SizeTargetTest(unittest.TestCase):
    """默认形态（1h/15m + 成交量 + 24 标的）要留余量，不是压在 150 KB 上。"""

    def test_24_symbols_with_context_and_volume(self):
        b, cb = {}, {}
        for i in range(24):
            s = "S%02dUSDT" % i
            b[s] = mk(260, start=10.0 + i, drift=0.05, volume=lambda k: 100.0 + k)
            ts = b[s][-1]["ts"]
            cb[s] = {"1h": mk_tf(40, HOUR, (ts // HOUR) * HOUR - HOUR,
                                 start=10.0 + i, drift=0.01, volume=lambda k: 5.0 + k),
                     "15m": mk_tf(40, MIN15, (ts // MIN15) * MIN15 - MIN15,
                                  start=10.0 + i, drift=0.005, volume=lambda k: 2.0 + k)}
        ts = max(v[-1]["ts"] for v in b.values())
        ctx = brain.build_context(ts, b, context_bars=cb,
                                  params={"risk": {"risk_pct": 1.0}})
        self.assertLessEqual(ctx["ctx_bytes"], 148_000,
                             "24 标的默认形态要 <=148 KB，给以后加字段留 2 KB 余量")
        self.assertIsNone(ctx["ctx_truncated"], "这个形态不该触发降级")


if __name__ == "__main__":
    unittest.main()
