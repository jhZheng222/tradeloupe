"""v1.18 第 3 步：连续扫描 —— K 线推流（收盘帧）+ 幂等写库 + REST 兜底对账。

以前 K 线只有 REST：每 60 秒问一次"有没有新的一根"，4h 周期下 240 次里 239 次白问，
而新 K 线最慢要等下一拍才被看见。这一步把"什么时候有一根收完了"交给推流，
再留一条 REST 对账兜底：WS 活着但某标的的收盘帧丢了，靠兜底才不会永远不决策。

钉的五件事：
1. 推流消息解析（合并流 / 单流 / 坏帧 / 非 K 线）；
2. 一条连接最多 20 条流，标的多了要分桶；
3. 未收盘的帧不进库、不决策；已收盘的帧幂等写库（同一根两次只算一次）；
4. REST 对账只补"缺的根"，补完再对账是 0；
5. 决策周期（4h）收盘会叫醒主循环，其余周期不会。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import run as runmod                                          # noqa: E402
from tradeloupe import datafeed, livefeed, store              # noqa: E402

TS0 = 1_735_689_600_000
FOUR_H = 4 * 3600 * 1000
HOUR = 3600 * 1000


def kline_frame(symbol="BTCUSDT", interval="4h", ts=TS0, close=100.0, closed=True):
    """一条 Binance 合并流形状的 K 线消息。"""
    return json.dumps({"stream": "%s@kline_%s" % (symbol.lower(), interval),
                       "data": {"e": "kline", "s": symbol,
                                "k": {"t": ts, "T": ts + FOUR_H - 1, "i": interval,
                                      "o": "99.0", "h": "101.0", "l": "98.0",
                                      "c": str(close), "x": closed}}})


class ParseTest(unittest.TestCase):
    def test_parses_combined_and_single_shapes(self):
        sym, interval, bar, closed = livefeed.parse_kline_message(kline_frame())
        self.assertEqual((sym, interval, closed), ("BTCUSDT", "4h", True))
        self.assertEqual(bar["ts"], TS0)
        self.assertEqual(bar["close"], 100.0)
        # 收盘时刻 = open + 一根周期 − 1ms，和 REST 的 close_ts 同口径
        self.assertEqual(bar["close_ts"], TS0 + FOUR_H - 1)
        single = json.loads(kline_frame())["data"]
        self.assertEqual(livefeed.parse_kline_message(json.dumps(single))[0], "BTCUSDT")

    def test_bad_frames_are_none_not_exceptions(self):
        for text in ("not json", "{}", '{"result":null,"id":1}',
                     '{"e":"kline"}', '{"e":"kline","s":"X","k":{"t":"bad"}}'):
            with self.subTest(text=text):
                self.assertIsNone(livefeed.parse_kline_message(text))

    def test_open_bar_is_marked_not_closed(self):
        self.assertFalse(livefeed.parse_kline_message(kline_frame(closed=False))[3])


class StreamBucketTest(unittest.TestCase):
    def test_twenty_streams_per_connection(self):
        streams = livefeed.kline_streams(["S%dUSDT" % i for i in range(24)],
                                         ["4h", "1h", "30m", "15m", "5m", "1m"])
        self.assertEqual(len(streams), 144)
        chunks = livefeed.chunk_streams(streams)
        self.assertEqual(len(chunks), 8)               # 144 / 20 → 8 条连接
        self.assertTrue(all(len(c) <= livefeed.MAX_STREAMS for c in chunks))
        self.assertEqual(sum(len(c) for c in chunks), 144)

    def test_url_lists_every_stream(self):
        url = livefeed.kline_url(livefeed.kline_streams(["BTCUSDT"], ["4h"]))
        self.assertTrue(url.startswith("wss://data-stream.binance.vision"))
        self.assertIn("btcusdt@kline_4h", url)


class _FakeGet:
    """假 REST：按 symbol 给一段 K 线（Binance 原始数组形状）。"""

    def __init__(self, rows_by_symbol):
        self.rows = rows_by_symbol
        self.calls = []

    def __call__(self, url, timeout=10):
        self.calls.append(url)
        sym = url.split("symbol=")[1].split("&")[0]
        start = int(url.split("startTime=")[1].split("&")[0]) if "startTime=" in url else 0
        return [r for r in self.rows.get(sym, []) if r[0] >= start]


def store_with_v2(tmp, symbol="BTCUSDT", ts=TS0):
    """造一个"已经切到 klines_v2"的库：v2 里必须**先有数据**才算切过去了。"""
    st = store.Store(os.path.join(tmp, "t.db"))
    conn = store.connect(os.path.join(tmp, "t.db"))
    conn.executescript(store.KLINE_V2_SCHEMA)
    conn.execute("INSERT INTO klines_v2 (symbol, interval, open_time, open, high, low,"
                 " close, close_time) VALUES (?,?,?,?,?,?,?,?)",
                 (symbol, "4h", ts, 99.0, 101.0, 98.0, 100.0, ts + FOUR_H - 1))
    conn.commit()
    conn.close()
    st.close()
    return store.Store(os.path.join(tmp, "t.db"))


def _row(ts, close=100.0, interval="4h"):
    step = FOUR_H if interval == "4h" else HOUR
    return [ts, str(close), str(close + 1), str(close - 1), str(close), "1",
            ts + step - 1]


class ReconcileTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.st = store.Store(os.path.join(self.tmp, "t.db"))

    def tearDown(self):
        self.st.close()

    def _feed(self, rows, now_ms):
        get = _FakeGet({"BTCUSDT": rows})
        feed = datafeed.Feed(self.st, ["BTCUSDT"], get_json=get,
                             clock=lambda: now_ms / 1000.0)
        return feed, get

    def test_fills_the_missing_closed_bar(self):
        # 本地只有 TS0 那根；现在过了两根的时间，缺一根 → 对账补上
        self.st.upsert_klines("BTCUSDT", datafeed.parse_rows([_row(TS0)], "BTCUSDT"))
        now = TS0 + 2 * FOUR_H + 60_000
        feed, get = self._feed([_row(TS0), _row(TS0 + FOUR_H, 101.0)], now)
        rec = feed.reconcile_recent(count=2)
        self.assertEqual(rec["behind"], ["BTCUSDT"])
        self.assertEqual(rec["inserted"], 1)
        self.assertEqual(self.st.count_bars("BTCUSDT"), 2)

    def test_up_to_date_costs_no_request(self):
        self.st.upsert_klines("BTCUSDT", datafeed.parse_rows(
            [_row(TS0), _row(TS0 + FOUR_H)], "BTCUSDT"))
        now = TS0 + 2 * FOUR_H + 60_000
        feed, get = self._feed([], now)
        rec = feed.reconcile_recent(count=2)
        self.assertEqual(rec["inserted"], 0)
        self.assertEqual(rec["behind"], [])
        self.assertEqual(get.calls, [], "已经在库里就不该去问交易所")

    def test_reconcile_twice_inserts_once(self):
        self.st.upsert_klines("BTCUSDT", datafeed.parse_rows([_row(TS0)], "BTCUSDT"))
        now = TS0 + 2 * FOUR_H + 60_000
        rows = [_row(TS0), _row(TS0 + FOUR_H, 101.0)]
        feed, get = self._feed(rows, now)
        self.assertEqual(feed.reconcile_recent(count=2)["inserted"], 1)
        calls = len(get.calls)
        self.assertEqual(feed.reconcile_recent(count=2)["inserted"], 0)
        self.assertEqual(len(get.calls), calls, "补完之后再对账不该再发请求")

    def test_last_closed_bar_ignores_the_running_one(self):
        # now 正好落在 TS0+2 根的开头 → 正在走的是 TS0+2H 那根，最后一根收盘的是 TS0+H
        feed = datafeed.Feed(self.st, ["BTCUSDT"], get_json=lambda *a, **k: [],
                             clock=lambda: (TS0 + 2 * FOUR_H) / 1000.0)
        self.assertEqual(feed.last_closed_open_time(), TS0 + FOUR_H)


class BarClosedWiringTest(unittest.TestCase):
    """run.py 里"推流收到收盘帧"之后到底做了什么。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.st = store.Store(os.path.join(self.tmp, "t.db"))
        self.fake = SimpleNamespace(
            store=self.st, _db_lock=threading.Lock(), _lock=threading.Lock(),
            kline_new=0, _bar_event=threading.Event(),
            watchlist=["BTCUSDT"],
            feed=SimpleNamespace(interval="4h"))
        # 订阅周期是 Runner 的真方法（老表只有 4h、v2 才订上下文周期），
        # 假的 runner 也要用真的那份，否则测的就不是线上逻辑。
        self.fake._kline_intervals = lambda: runmod.Runner._kline_intervals(self.fake)
        self.call = runmod.Runner._on_kline_closed

    def tearDown(self):
        self.st.close()

    def test_closed_decision_bar_inserts_and_wakes(self):
        n = self.call(self.fake, "BTCUSDT", "4h",
                      datafeed.parse_rows([_row(TS0)], "BTCUSDT")[0])
        self.assertEqual(n, 1)
        self.assertEqual(self.fake.kline_new, 1)
        self.assertTrue(self.fake._bar_event.is_set(), "4h 收盘要叫醒主循环")

    def test_same_bar_twice_does_not_wake_or_double_count(self):
        bar = datafeed.parse_rows([_row(TS0)], "BTCUSDT")[0]
        self.call(self.fake, "BTCUSDT", "4h", bar)
        self.fake._bar_event.clear()
        self.assertEqual(self.call(self.fake, "BTCUSDT", "4h", bar), 0)
        self.assertFalse(self.fake._bar_event.is_set(), "同一根不该再决策一次")
        self.assertEqual(self.fake.kline_new, 1)

    def test_context_interval_never_wakes_the_decision_loop(self):
        st = store_with_v2(self.tmp)
        try:
            self.fake.store = st          # 1h 只有 klines_v2 装得下
            n = self.call(self.fake, "BTCUSDT", "1h",
                          datafeed.parse_rows([_row(TS0, interval="1h")], "BTCUSDT")[0])
        finally:
            st.close()
        self.assertEqual(n, 1)
        self.assertFalse(self.fake._bar_event.is_set(), "1h 只作上下文，不触发决策")

    def test_frame_for_a_symbol_out_of_watchlist_is_dropped(self):
        """重订阅窗口里旧连接送的最后一帧：标的已经移出池子，不许再写库。"""
        self.fake.watchlist = ["ETHUSDT"]
        n = self.call(self.fake, "BTCUSDT", "4h",
                      datafeed.parse_rows([_row(TS0)], "BTCUSDT")[0])
        self.assertEqual(n, 0)
        self.assertIsNone(self.st.last_open_time("BTCUSDT"), "移出的标的不能进库")
        self.assertFalse(self.fake._bar_event.is_set())

    def test_interval_outside_subscriptions_is_dropped(self):
        """老表不订 1h（klines 主键没有 interval）：1h 帧来了也不能往老表里塞。"""
        n = self.call(self.fake, "BTCUSDT", "1h",
                      datafeed.parse_rows([_row(TS0, interval="1h")], "BTCUSDT")[0])
        self.assertEqual(n, 0)

    def test_wait_next_returns_early_when_bar_arrives(self):
        stop = threading.Event()

        def wake():
            time.sleep(0.2)
            self.fake._bar_event.set()

        threading.Thread(target=wake, daemon=True).start()
        started = time.time()
        fired = runmod.Runner.wait_next(self.fake, stop, timeout=5.0)
        self.assertTrue(fired)
        self.assertLess(time.time() - started, 2.0)
        self.assertFalse(self.fake._bar_event.is_set(), "叫醒之后要清掉，别连跑两拍")


class IntervalPlanTest(unittest.TestCase):
    def test_context_intervals_only_after_klines_v2(self):
        tmp = tempfile.mkdtemp()
        st = store.Store(os.path.join(tmp, "t.db"))
        try:
            fake = SimpleNamespace(store=st, feed=SimpleNamespace(interval="4h"))
            self.assertEqual(runmod.Runner._kline_intervals(fake), ["4h"],
                             "老表只装得下 4h，别去订 1m 再写库失败")
        finally:
            st.close()
        st2 = store_with_v2(tmp)
        try:
            fake2 = SimpleNamespace(store=st2, feed=SimpleNamespace(interval="4h"))
            self.assertEqual(runmod.Runner._kline_intervals(fake2),
                             ["4h", "1h", "15m"],
                             "v2 之后只订定稿的两档上下文周期（1h/15m）")
        finally:
            st2.close()


class KlineFrameGuardTest(unittest.TestCase):
    """`parse_kline_message`：和 REST 同口径，坏价格一律不进库。"""

    @staticmethod
    def _msg(close="101.5", o="100", h="102", l="99"):
        return json.dumps({"e": "kline", "s": "BTCUSDT",
                           "k": {"t": TS0, "T": TS0 + FOUR_H - 1, "i": "4h", "x": True,
                                 "o": o, "h": h, "l": l, "c": close}})

    def test_nan_close_is_rejected(self):
        self.assertIsNone(livefeed.parse_kline_message(self._msg(close="NaN")))

    def test_inf_high_is_rejected(self):
        self.assertIsNone(livefeed.parse_kline_message(self._msg(h="Infinity")))

    def test_zero_or_negative_price_is_rejected(self):
        self.assertIsNone(livefeed.parse_kline_message(self._msg(close="0")))
        self.assertIsNone(livefeed.parse_kline_message(self._msg(o="-1")))

    def test_good_frame_still_parses(self):
        parsed = livefeed.parse_kline_message(self._msg())
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed[2]["close"], 101.5)


class KlineSleeveStopTest(unittest.TestCase):
    """外层叫停必须能把正在读 socket 的 sleeve 一起带走（ZCode P2-1）。"""

    def test_outer_stop_sets_sleeve_stop_and_exits(self):
        outer = threading.Event()
        sleeve = threading.Event()
        th = threading.Thread(target=livefeed._bridge_stop, args=(outer, sleeve), daemon=True)
        th.start()
        self.assertFalse(sleeve.is_set())
        outer.set()
        th.join(timeout=2.0)
        self.assertTrue(sleeve.is_set(), "外层叫停要连带置位 sleeve 的 stop")

    def test_run_klines_stops_promptly_on_outer_stop(self):
        stop = threading.Event()
        opened = []

        def fake_connect(url, on_text, stop_event, idle_timeout=90):
            opened.append(url)
            stop_event.wait(5.0)              # 假装在 socket 上阻塞

        old = livefeed.connect_stream
        livefeed.connect_stream = fake_connect
        try:
            th = threading.Thread(
                target=livefeed.run_klines,
                args=(lambda: ["BTCUSDT"], lambda: ["4h"], lambda *a: None, stop),
                kwargs={"log": lambda *a: None, "idle_timeout": 1}, daemon=True)
            th.start()
            for _ in range(50):
                if opened:
                    break
                time.sleep(0.02)
            self.assertTrue(opened, "应该已经连过一次")
            stop.set()
            th.join(timeout=3.0)
            self.assertFalse(th.is_alive(), "叫停后 3 秒内必须退出，不能拖到 idle_timeout")
        finally:
            livefeed.connect_stream = old


class ReconcileGapTest(unittest.TestCase):
    """对账按缺口补、有上限（leader 拍板 2）。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.st = store.Store(os.path.join(self.tmp, "t.db"))

    def tearDown(self):
        self.st.close()

    def _feed(self, rows, now_ms, **kw):
        calls = []

        def get(url, timeout=None):
            calls.append(url)
            return rows

        feed = datafeed.Feed(self.st, ["BTCUSDT"], get_json=get,
                             timeout=10, clock=lambda: now_ms / 1000.0, **kw)
        return feed, calls

    def test_gap_of_six_bars_asks_for_six_not_two(self):
        self.st.upsert_klines("BTCUSDT", datafeed.parse_rows([_row(TS0)], "BTCUSDT"))
        now = TS0 + 7 * FOUR_H + 60_000       # 缺 6 根
        rows = [_row(TS0 + i * FOUR_H, 100.0 + i) for i in range(1, 8)]
        feed, calls = self._feed(rows, now)
        rec = feed.reconcile_recent()
        self.assertEqual(rec["inserted"], 6)
        self.assertIn("limit=6", calls[0], "要按缺口要根数，不是固定 2 根")

    def test_gap_is_capped(self):
        self.st.upsert_klines("BTCUSDT", datafeed.parse_rows([_row(TS0)], "BTCUSDT"))
        now = TS0 + 100 * FOUR_H + 60_000     # 缺 99 根，超过上限
        rows = [_row(TS0 + i * FOUR_H, 100.0 + i) for i in range(1, 100)]
        feed, calls = self._feed(rows, now)
        feed.reconcile_recent()
        self.assertIn("limit=%d" % datafeed.RECONCILE_MAX_BARS, calls[0],
                      "缺口再大也只追上限那么多根")


if __name__ == "__main__":
    unittest.main()
