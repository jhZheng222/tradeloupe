"""一个标的取不到行情，不许把整轮拖停。

这条以前没有测试，但它是"8 个标的互相拖死"的根源：
外层一个大 try，第 3 个标的抛错就整轮返回 inserted=0，
前面已经写进库的 K 线白拿，后面的标的永远轮不到。
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from tradeloupe import datafeed, store  # noqa: E402

H = 4 * 3600 * 1000
T0 = 1735689600000


def fake_row(open_ms, close=100.0):
    return [open_ms, str(close), str(close + 1), str(close - 1), str(close),
            "0", str(open_ms + H - 1)]


def series(n, start=T0):
    return [fake_row(start + i * H, close=100 + i) for i in range(n)]


class SelectiveSource:
    """按标的决定给不给数据；坏标的抛 FeedError。"""

    def __init__(self, bad=(), raw_exc=False):
        self.bad = set(bad)
        self.raw_exc = raw_exc
        self.seen = []

    def __call__(self, url, timeout=10):
        sym = url.split("/klines?symbol=")[1].split("&")[0]
        self.seen.append(sym)
        if sym in self.bad:
            if self.raw_exc:
                raise ValueError("假的意外错误")
            raise datafeed.FeedError("network", "取不到 %s" % sym)
        return series(4)


class SymbolIsolationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.store = store.Store(os.path.join(self.tmp, "t.db"))

    def tearDown(self):
        self.store.close()

    def make_feed(self, src, symbols):
        return datafeed.Feed(self.store, symbols, get_json=src, seed_ms=T0)

    def test_one_bad_symbol_does_not_block_the_others(self):
        src = SelectiveSource(bad=("BADUSDT",))
        feed = self.make_feed(src, ["AAAUSDT", "BADUSDT", "BBBUSDT"])
        res = feed.sync_once(now_ms=T0 + H * 4)

        self.assertTrue(res["ok"], "有三个里两个取到了，整轮不能算失败")
        self.assertEqual(res["failed"], ["BADUSDT"])
        self.assertEqual(res["inserted"], 8, "两个好标的各 4 根，都得入库")
        self.assertEqual(store.count_bars(self.store.conn, "AAAUSDT"), 4)
        self.assertEqual(store.count_bars(self.store.conn, "BBBUSDT"), 4)
        self.assertEqual(store.count_bars(self.store.conn, "BADUSDT"), 0)
        self.assertIn("BBBUSDT", src.seen, "坏标的前面的标的不能被跳过")

    def test_partial_failure_still_reports_retrying_and_human_message(self):
        src = SelectiveSource(bad=("BADUSDT",))
        feed = self.make_feed(src, ["AAAUSDT", "BADUSDT"])
        feed.sync_once(now_ms=T0 + H * 4)
        self.assertEqual(feed.state, "retrying")
        self.assertIn("BADUSDT", feed.last_error)
        self.assertNotIn("Traceback", feed.last_error)
        self.assertGreater(feed.next_retry_s, 0)

    def test_partial_failure_retry_hint_equals_real_poll(self):
        """页面要写"几秒后再试"，那个数必须等于主循环真正的间隔。

        以前部分失败硬写 30 秒，可 --poll 60 时下一拍是 60 秒后，
        用户等 30 秒没动静就会以为卡死了。
        """
        src = SelectiveSource(bad=("BADUSDT",))
        feed = datafeed.Feed(self.store, ["AAAUSDT", "BADUSDT"], get_json=src,
                             seed_ms=T0, poll_hint_s=60)
        feed.sync_once(now_ms=T0 + H * 4)
        self.assertEqual(feed.next_retry_s, 60)

    def test_retry_hint_falls_back_when_poll_unknown(self):
        """拿不到 --poll（脚本里手工建 Feed）就退回 30 秒的说法，不能报 0。"""
        src = SelectiveSource(bad=("BADUSDT",))
        feed = datafeed.Feed(self.store, ["AAAUSDT", "BADUSDT"], get_json=src, seed_ms=T0)
        feed.sync_once(now_ms=T0 + H * 4)
        self.assertEqual(feed.next_retry_s, 30)

    def test_all_bad_also_uses_real_poll(self):
        src = SelectiveSource(bad=("AAAUSDT", "BBBUSDT"))
        feed = datafeed.Feed(self.store, ["AAAUSDT", "BBBUSDT"], get_json=src,
                             seed_ms=T0, poll_hint_s=120)
        feed.sync_once(now_ms=T0 + H * 4)
        self.assertEqual(feed.next_retry_s, 120)

    def test_all_bad_is_a_real_failure(self):
        src = SelectiveSource(bad=("AAAUSDT", "BBBUSDT"))
        feed = self.make_feed(src, ["AAAUSDT", "BBBUSDT"])
        res = feed.sync_once(now_ms=T0 + H * 4)
        self.assertFalse(res["ok"])
        self.assertEqual(res["inserted"], 0)
        self.assertIn(feed.state, ("retrying", "offline"))

    def test_unexpected_exception_also_stays_local(self):
        src = SelectiveSource(bad=("BADUSDT",), raw_exc=True)
        feed = self.make_feed(src, ["AAAUSDT", "BADUSDT", "BBBUSDT"])
        res = feed.sync_once(now_ms=T0 + H * 4)
        self.assertTrue(res["ok"], "非 FeedError 的意外也只该影响那一个标的")
        self.assertEqual(res["inserted"], 8)

    def test_good_cycle_clears_failed_list(self):
        src = SelectiveSource(bad=("BADUSDT",))
        feed = self.make_feed(src, ["AAAUSDT", "BADUSDT"])
        feed.sync_once(now_ms=T0 + H * 4)
        self.assertEqual(feed.failed_symbols, ["BADUSDT"])
        src.bad.clear()
        feed.sync_once(now_ms=T0 + H * 4)
        self.assertEqual(feed.failed_symbols, [])
        self.assertEqual(feed.state, "ok")
        self.assertEqual(feed.last_error, "")


if __name__ == "__main__":
    unittest.main()
