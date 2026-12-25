"""v1.18 3b：大脑上下文 v2（长窗口摘要 + 多周期 + 账户约束 + 成交量 + 体积硬顶）。

用户 seq449「这点数据足够支撑大脑判断么」→ 结论是不够；seq451「我们需要给大脑足够多的
数据才能更好的帮助他们判断」。leader 把 3b 扩成 A–G 七项。这里钉住最容易退化的几点：

1. **不许看未来**：同一根 bar 上算出来的摘要，与"把后面的 K 线全砍掉"算出来的完全一致；
2. **短历史给 null，不编数**；无量时 `volume.available=false`，有量时量比要对；
3. 体积超顶按 `recent_bars → context_tfs → summaries` 依次降级，并如实标 `ctx_truncated`；
4. `context_tfs` 进 `interval_fp`（改上下文就是另一本账）；
5. `my_last` / `recent_trades` / `risk_limits` 的来源与字段都在；
6. 成交量列：v2 表能存能读，老表不动，老 v2 表能幂等补列；
7. 24 标的的体积在 150 KB 目标内。
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import run as runmod                                             # noqa: E402
from tradeloupe import brain, context, datafeed, engine, livefeed, policy, store  # noqa: E402

TS0 = 1_735_689_600_000
FOUR_H = 14_400_000


def mk(n=260, start=100.0, drift=0.3, volume=None, tf=FOUR_H, ts0=TS0):
    out = []
    for i in range(n):
        px = start + i * drift + ((i % 7) - 3) * 0.4
        b = {"ts": ts0 + i * tf, "open": px, "high": px * 1.004, "low": px * 0.996,
             "close": px, "close_ts": ts0 + i * tf + tf - 1}
        if volume is not None:
            b["volume"] = volume(i) if callable(volume) else volume
            b["quote_volume"] = None
        out.append(b)
    return out


class SummaryTest(unittest.TestCase):
    def test_no_future_data(self):
        bars = mk(260)
        i = 200
        a = context.long_summary(bars, i)
        b = context.long_summary(bars[:i + 1], i)
        self.assertEqual(a["trend"], b["trend"])
        self.assertEqual(a["channel"], b["channel"])
        self.assertEqual(a["return_pct"], b["return_pct"])
        self.assertEqual(a["rsi14"], b["rsi14"])
        # 把"未来"改成完全不同的价格，摘要一个数字都不许变
        mutated = [dict(x) for x in bars]
        for j in range(i + 1, len(mutated)):
            mutated[j]["close"] = 999.0
            mutated[j]["high"] = 1000.0
        c = context.long_summary(mutated, i)
        self.assertEqual(a, c)

    def test_short_history_gives_null_not_numbers(self):
        bars = mk(30)
        s = context.long_summary(bars, len(bars) - 1)
        self.assertIsNone(s["trend"]["ma60"])
        self.assertIsNone(s["trend"]["ma200"])
        self.assertIsNone(s["range_30d"]["high"])
        self.assertIsNone(s["return_pct"]["d30"])
        self.assertIsNotNone(s["trend"]["ma20"], "20 根够，就该算出来")

    def test_volume_absent_is_flagged_not_zeroed(self):
        bars = mk(120)                       # 完全没有 volume 字段
        s = context.long_summary(bars, len(bars) - 1)
        self.assertFalse(s["volume"]["available"])
        self.assertIsNone(s["volume"]["ratio"])

    def test_volume_ratio(self):
        # 最后一根放量到 300，前 19 根都是 100 → 20 根均量 = (19*100+300)/20 = 110
        bars = mk(120, volume=lambda i: 300.0 if i == 119 else 100.0)
        s = context.long_summary(bars, len(bars) - 1)
        self.assertTrue(s["volume"]["available"])
        self.assertAlmostEqual(s["volume"]["ratio"], 300 / 110.0, places=4)

    def test_regime_label_comes_from_regime_module(self):
        bars = mk(260, drift=1.0)
        s = context.long_summary(bars, len(bars) - 1)
        self.assertIn(s["regime"]["state"], ("trend_up", "range", "trend_down", "high_vol",
                                            "unknown"))
        self.assertTrue(s["regime"]["text"])


class PackTest(unittest.TestCase):
    def _ctx(self, n_sym=2, n_bars=48):
        syms = {}
        for k in range(n_sym):
            syms["S%dUSDT" % k] = {"close": 100.0,
                                   "recent_bars": [{"ts": i, "open": 1, "high": 1,
                                                    "low": 1, "close": 1, "volume": 1.0}
                                                   for i in range(n_bars)],
                                   "trend": {"ma20": 1.0}, "channel": {"high20": 1.0},
                                   "return_pct": {"d1": 0.0},
                                   "volume": {"available": True, "ratio": 1.0},
                                   "context": {"1h": {"close": 1.0, "ma20": 1.0,
                                                      "atr_pct": 0.1, "chg20_pct": 0.2,
                                                      "where": "均线上方"},
                                               "15m": {"close": 1.0, "ma20": 1.0,
                                                       "atr_pct": 0.1, "chg20_pct": 0.2,
                                                       "where": "均线上方"}}}
        return {"symbols": syms, "account": {"cash": 1.0}}

    def test_small_context_untouched(self):
        c = context.pack(self._ctx(), cap=10_000_000)
        self.assertIsNone(c["ctx_truncated"])
        self.assertEqual(len(c["symbols"]["S0USDT"]["recent_bars"]), 48)

    def test_truncation_ladder(self):
        full = context.pack(self._ctx(), cap=10**9)
        size = full["ctx_bytes"]
        c1 = context.pack(self._ctx(), cap=int(size * 0.75))
        self.assertEqual(c1["ctx_truncated"], "recent_bars")
        self.assertEqual(len(c1["symbols"]["S0USDT"]["recent_bars"]),
                         context.RECENT_BARS_MIN)
        c2 = context.pack(self._ctx(), cap=int(size * 0.35))
        self.assertIn(c2["ctx_truncated"], ("context_tfs", "summaries"))
        c3 = context.pack(self._ctx(), cap=200)
        self.assertEqual(c3["ctx_truncated"], "summaries")
        self.assertNotIn("trend", c3["symbols"]["S0USDT"])
        self.assertLessEqual(c3["ctx_bytes"], 60_000, "降到底也不许无限大")

    def test_bytes_always_reported(self):
        c = context.pack(self._ctx(), cap=10**9)
        self.assertGreater(c["ctx_bytes"], 0)


class BuildContextTest(unittest.TestCase):
    def _bars(self):
        return {"BTCUSDT": mk(260), "ETHUSDT": mk(260, start=2000.0, drift=1.0)}

    def test_shape_and_version(self):
        b = self._bars()
        ts = b["BTCUSDT"][-1]["ts"]
        ctx = brain.build_context(ts, b, positions={}, account={"cash": 100.0})
        self.assertEqual(ctx["context_version"], 2)
        self.assertEqual(ctx["context_tfs"], list(context.CONTEXT_TFS))
        sym = ctx["symbols"]["BTCUSDT"]
        for key in ("trend", "channel", "return_pct", "range_30d", "volume",
                    "regime", "my_last", "recent_bars", "close", "atr14"):
            self.assertIn(key, sym)
        self.assertLessEqual(len(sym["recent_bars"]), context.RECENT_BARS)

    def test_missing_context_tf_is_marked(self):
        b = self._bars()
        ts = b["BTCUSDT"][-1]["ts"]
        ctx = brain.build_context(ts, b)
        one = ctx["symbols"]["BTCUSDT"]["context"]["1h"]
        self.assertTrue(one["missing"], "没有 1h 数据必须明说，不能拿 4h 冒充")

    def test_context_tf_summary_used_when_present(self):
        b = self._bars()
        ts = b["BTCUSDT"][-1]["ts"]
        cb = {"BTCUSDT": {"1h": mk(60, tf=3_600_000, ts0=ts - 59 * 3_600_000)}}
        ctx = brain.build_context(ts, b, context_bars=cb)
        one = ctx["symbols"]["BTCUSDT"]["context"]["1h"]
        self.assertNotIn("missing", one)
        self.assertIn("where", one)
        self.assertEqual(one["bars"], 60)

    def test_risk_limits_and_recent_trades_passed_through(self):
        b = self._bars()
        ts = b["BTCUSDT"][-1]["ts"]
        risk = {"risk_pct": 1.0, "open_risk": 3.0, "open_risk_cap": 50.0}
        tr = [{"symbol": "BTCUSDT", "net": 12.3}]
        ctx = brain.build_context(ts, b, params={"risk": risk, "recent_trades": tr})
        self.assertEqual(ctx["account"]["risk_limits"], risk)
        self.assertEqual(ctx["account"]["recent_trades"], tr)

    def test_my_last_shows_up(self):
        b = self._bars()
        ts = b["BTCUSDT"][-1]["ts"]
        ctx = brain.build_context(ts, b, params={"my_last": {
            "BTCUSDT": {"action": "不动手", "reason": "x" * 400}}})
        got = ctx["symbols"]["BTCUSDT"]["my_last"]
        self.assertEqual(got["action"], "不动手")
        self.assertLessEqual(len(got["reason"]), 120, "理由要截断，别把上下文撑大")

    def test_24_symbols_within_target(self):
        b = {"S%02dUSDT" % i: mk(260, start=10.0 + i, drift=0.05)
             for i in range(24)}
        ts = max(v[-1]["ts"] for v in b.values())
        ctx = brain.build_context(ts, b, params={
            "risk": {"risk_pct": 1.0}, "context_tfs": ()})
        self.assertLessEqual(ctx["ctx_bytes"], context.SIZE_TARGET,
                             "24 标的的目标是 <=150KB；超了就该降级而不是硬塞")
        self.assertEqual(len(ctx["symbols"]), 24)


class MyLastTest(unittest.TestCase):
    def test_uses_only_strictly_older_bars(self):
        sess = brain.BrainSession()
        sess.decisions = {
            (100, "BTCUSDT"): {"exit": False, "enter": True, "add": False, "reason": "买"},
            (200, "BTCUSDT"): {"exit": True, "enter": False, "add": False, "reason": "卖"},
        }
        got = sess._my_last(200)
        self.assertEqual(got["BTCUSDT"]["action"], "买入", "只能是更早那一拍")
        got2 = sess._my_last(300)
        self.assertEqual(got2["BTCUSDT"]["action"], "离场")


class IntervalFingerprintTest(unittest.TestCase):
    def test_context_tfs_enters_interval_fp(self):
        fake = SimpleNamespace(feed=SimpleNamespace(interval="4h"))
        fp1 = runmod.Runner._interval_fp(fake)
        old = context.CONTEXT_TFS
        try:
            context.CONTEXT_TFS = ("1h", "30m")
            fp2 = runmod.Runner._interval_fp(fake)
        finally:
            context.CONTEXT_TFS = old
        self.assertNotEqual(fp1, fp2, "改上下文周期必须换 run_id")
        self.assertEqual(len(fp1), 8)

    def test_decision_tf_enters_interval_fp(self):
        a = runmod.Runner._interval_fp(SimpleNamespace(feed=SimpleNamespace(interval="4h")))
        b = runmod.Runner._interval_fp(SimpleNamespace(feed=SimpleNamespace(interval="1h")))
        self.assertNotEqual(a, b)


class AccountBlocksTest(unittest.TestCase):
    def test_risk_block_and_recent_closed(self):
        b = {"BTCUSDT": mk(30)}
        i = len(b["BTCUSDT"]) - 1
        ts = b["BTCUSDT"][i]["ts"]

        class S:
            name = "s"
            label = "s"
            rules = ""
            p = {}
            scan_note = ""

            def prepare(self, bars):
                return {}

            def warmup(self):
                return 0

        pol = policy.defaults()
        pipe = engine.PortfolioPipeline(b, lambda: S(), initial=10_000.0,
                                        policy=pol, sizing="risk")
        block = pipe.risk_block(10_000.0)
        self.assertEqual(block["risk_pct"], pol["risk_pct"])
        self.assertEqual(block["max_open_risk_pct"], pol["max_open_risk_pct"])
        self.assertIn("open_risk_cap", block)
        pipe.trades = [{"symbol": "BTCUSDT", "entry_ts": ts, "entry_px": 1.0,
                        "exit_ts": ts, "exit_px": 2.0, "net": 3.0,
                        "reason": "atr_stop", "reason_text": "触发止损"}]
        recent = pipe.recent_closed()
        self.assertEqual(recent[0]["net"], 3.0)
        self.assertEqual(recent[0]["symbol"], "BTCUSDT")


class VolumeStorageTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def test_v2_stores_and_reads_volume(self):
        conn = store.connect(os.path.join(self.tmp, "a.db"))
        conn.executescript(store.KLINE_V2_SCHEMA)
        # 先放一根 4h 行：只有 v2 里真有 4h 数据，store 才会切到 v2（切表判据见 store.kline_table）
        conn.execute("INSERT INTO klines_v2(symbol, interval, open_time, open, high, low,"
                     " close, close_time) VALUES ('BTCUSDT','4h',?,1,1,1,1,?)",
                     (TS0 - FOUR_H, TS0))
        conn.commit()
        bars = mk(5, volume=lambda i: 10.0 + i)
        for b in bars:
            b["quote_volume"] = 1000.0 + b["ts"] % 7
        st = store.Store(os.path.join(self.tmp, "a.db"))
        try:
            self.assertEqual(st.upsert_klines("BTCUSDT", bars, "4h"), 5)
            got = st.bars("BTCUSDT", "4h")
            # 第 0 根是上面手动插的"占位行"（没有量），所以从第 1 根开始比重
            self.assertEqual([x["volume"] for x in got[1:]],
                             [10.0, 11.0, 12.0, 13.0, 14.0])
            self.assertTrue(all(x["quote_volume"] for x in got[1:]))
        finally:
            st.close()

    def test_old_table_returns_none_volume(self):
        st = store.Store(os.path.join(self.tmp, "b.db"))
        try:
            st.upsert_klines("BTCUSDT", mk(3))
            got = st.bars("BTCUSDT")
            self.assertEqual(len(got), 3)
            self.assertIsNone(got[0]["volume"], "老表没有量，读出来必须是 None")
        finally:
            st.close()

    def test_legacy_v2_table_gets_columns_added(self):
        path = os.path.join(self.tmp, "c.db")
        conn = store.connect(path)
        conn.execute("CREATE TABLE klines_v2 (symbol TEXT NOT NULL, interval TEXT NOT NULL,"
                     " open_time INTEGER NOT NULL, open REAL NOT NULL, high REAL NOT NULL,"
                     " low REAL NOT NULL, close REAL NOT NULL, close_time INTEGER NOT NULL,"
                     " PRIMARY KEY (symbol, interval, open_time))")
        conn.execute("INSERT INTO klines_v2(symbol, interval, open_time, open, high, low,"
                     " close, close_time) VALUES ('ETHUSDT','4h',?,1,1,1,1,?)",
                     (TS0 - FOUR_H, TS0))
        conn.commit()
        conn.close()
        st = store.Store(path)
        try:
            st.upsert_klines("BTCUSDT", mk(2, volume=lambda i: 5.0), "4h")
            got = st.bars("BTCUSDT", "4h")
            self.assertEqual(got[0]["volume"], 5.0, "老 v2 表要先 ALTER 出 volume 列再写")
        finally:
            st.close()

    def test_read_only_bars_does_not_try_to_alter(self):
        """读路径不许写库：只读连接上读没有量列的老 v2 表，必须能读回 NULL 而不是炸。

        老实现里 bars() 会先 ensure_v2_volume_columns()（ALTER + commit），
        在 mode=ro（看副本、页面重建）上直接报 attempt to write a readonly database。
        """
        path = os.path.join(self.tmp, "d.db")
        conn = sqlite3.connect(path)                    # 故意不用 store.connect（它会把库切 WAL）
        conn.execute("CREATE TABLE klines_v2 (symbol TEXT NOT NULL, interval TEXT NOT NULL,"
                     " open_time INTEGER NOT NULL, open REAL NOT NULL, high REAL NOT NULL,"
                     " low REAL NOT NULL, close REAL NOT NULL, close_time INTEGER NOT NULL,"
                     " PRIMARY KEY (symbol, interval, open_time))")
        conn.execute("INSERT INTO klines_v2(symbol, interval, open_time, open, high, low,"
                     " close, close_time) VALUES ('BTCUSDT','4h',?,1,2,0.5,1.5,?)",
                     (TS0 - FOUR_H, TS0))
        conn.commit()
        conn.close()
        ro = sqlite3.connect("file:%s?mode=ro" % path, uri=True)
        ro.row_factory = sqlite3.Row
        try:
            got = store.bars(ro, "BTCUSDT", "4h")
            self.assertEqual(len(got), 1)
            self.assertIsNone(got[0]["volume"], "没有量列就按 NULL 读回")
            self.assertIsNone(got[0]["quote_volume"])
            cols = [r[1] for r in ro.execute("PRAGMA table_info(klines_v2)").fetchall()]
            self.assertNotIn("volume", cols, "读一遍不许给表加列")
        finally:
            ro.close()

    def test_parse_rows_picks_volume_columns(self):
        rows = [[TS0, "1", "2", "0.5", "1.5", "123.5", TS0 + FOUR_H - 1, "456.7", 9]]
        bars = datafeed.parse_rows(rows, "BTCUSDT")
        self.assertEqual(bars[0]["volume"], 123.5)
        self.assertEqual(bars[0]["quote_volume"], 456.7)

    def test_parse_rows_keeps_bad_volume_as_none(self):
        rows = [[TS0, "1", "2", "0.5", "1.5", "NaN", TS0 + FOUR_H - 1, "-1", 9]]
        bars = datafeed.parse_rows(rows, "BTCUSDT")
        self.assertEqual(len(bars), 1)
        self.assertIsNone(bars[0]["volume"])
        self.assertIsNone(bars[0]["quote_volume"])

    def test_stream_frame_carries_volume(self):
        frame = json.dumps({"e": "kline", "s": "BTCUSDT",
                            "k": {"t": TS0, "T": TS0 + FOUR_H - 1, "i": "4h",
                                  "o": "1", "h": "2", "l": "0.5", "c": "1.5",
                                  "x": True, "v": "77.5", "q": "1234.5"}})
        sym, tf, bar, closed = livefeed.parse_kline_message(frame)
        self.assertEqual(bar["volume"], 77.5)
        self.assertEqual(bar["quote_volume"], 1234.5)
        self.assertTrue(closed)


class PageTest(unittest.TestCase):
    """页面必须把"大脑看到多少东西"说人话：版本、体积、裁没裁。"""

    def test_template_shows_context_version_and_size(self):
        path = os.path.join(ROOT, "web", "template.html")
        with open(path, encoding="utf-8") as fh:
            html = fh.read()
        self.assertIn("上下文 v", html)
        self.assertIn("未超限未截断", html)
        self.assertIn("先砍最近 K 线", html)

    def test_snapshot_exposes_request_version(self):
        import inspect
        src = inspect.getsource(brain)
        for key in ("req_version", "req_bytes", "req_truncated"):
            self.assertIn(key, src)


if __name__ == "__main__":
    unittest.main()
