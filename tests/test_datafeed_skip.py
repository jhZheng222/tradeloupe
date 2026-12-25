"""K 线还没收盘就别问交易所。

4h 周期、60 秒一拍，每 4 小时有 240 拍，其中只有 1 拍真的有新的已收盘 K 线。
以前每一拍都对 8 个标的各发一次请求，拉回来的是未收盘的那根，再被 only_closed
丢掉 —— 8 个标的 × 239 拍 = 约 1920 次无用请求/4h，既慢又不礼貌。

这里钉住跳过逻辑，同时钉住两条不能跳过的例外：
1. 本地还没有数据（新加的标的）必须照拉；
2. 本地已经落后一根以上（漏过拍、进程停过）必须照拉 —— 否则一次失败就永久卡住。
"""
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from tradeloupe import datafeed, store  # noqa: E402

H = 4 * 3600 * 1000
T0 = 1735689600000        # 2025-01-01 00:00 UTC，正好一根 4h 的开盘时刻
GRACE = datafeed.CLOSE_GRACE_MS


def fake_row(open_ms, close=100.0):
    """交易所原始数组形态（datafeed.parse_rows 吃这个）。"""
    return [open_ms, str(close), str(close + 1), str(close - 1), str(close),
            "0", str(open_ms + H - 1)]


def fake_bar(open_ms, close=100.0):
    """库里的 dict 形态（store.upsert_klines 吃这个）。"""
    return {"ts": open_ms, "open": close, "high": close + 1,
            "low": close - 1, "close": close, "close_ts": open_ms + H - 1}


class CountingSource:
    """记下每个标的被问了几次。"""

    def __init__(self):
        self.count = {}

    def __call__(self, url, timeout=10):
        sym = url.split("/klines?symbol=")[1].split("&")[0]
        self.count[sym] = self.count.get(sym, 0) + 1
        return [fake_row(T0 + i * H, close=100 + i) for i in range(1)]


class SkipBeforeCloseTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.store = store.Store(os.path.join(self.tmp, "t.db"))
        self.src = CountingSource()
        self.feed = datafeed.Feed(self.store, ["AAAUSDT"], get_json=self.src, seed_ms=T0)

    def tearDown(self):
        self.store.close()

    def asked(self):
        return self.src.count.get("AAAUSDT", 0)

    def seed_one_bar(self):
        self.store.upsert_klines("AAAUSDT", [fake_bar(T0, close=100.0)])

    def test_skips_while_bar_still_open(self):
        self.seed_one_bar()
        # 最后一根 T0 的收盘时刻是 T0+H；收盘前 1 分钟来问，应该什么都不发
        self.feed.sync_once(now_ms=T0 + H - 60_000)
        self.assertEqual(self.asked(), 0, "还没收盘就不该发请求")
        self.assertEqual(self.feed.skipped_last_cycle, ["AAAUSDT"])
        self.assertEqual(self.feed.state, "ok", "全部跳过不能被当成行情失败")

    def test_skips_whole_next_bar_lifetime(self):
        """最后一根 T0 收盘后，下一根（T0+H 开、T0+2H 收）整段都不该问。"""
        self.seed_one_bar()
        self.feed.sync_once(now_ms=T0 + H + 1000)       # 下一根刚开盘
        self.assertEqual(self.asked(), 0, "下一根刚开，问也只会拿回未收盘的")
        self.feed.sync_once(now_ms=T0 + 2 * H - 60_000)  # 下一根快收盘
        self.assertEqual(self.asked(), 0)

    def test_skips_during_grace_window(self):
        self.seed_one_bar()
        self.feed.sync_once(now_ms=T0 + 2 * H + 1000)   # 下一根刚收盘，还在宽限期内
        self.assertEqual(self.asked(), 0, "宽限期内也不该抢跑")

    def test_fetches_once_past_grace(self):
        self.seed_one_bar()
        self.feed.sync_once(now_ms=T0 + 2 * H + GRACE)
        self.assertEqual(self.asked(), 1, "过了宽限期必须真的去拉")

    def test_new_symbol_without_data_is_always_fetched(self):
        self.feed.sync_once(now_ms=T0 + 60_000)        # 库里没有数据
        self.assertEqual(self.asked(), 1, "新标的必须立刻补历史")

    def test_lagging_symbol_is_always_fetched(self):
        """本地落后 5 根（进程停过 / 漏过拍）→ 无条件拉，不能靠"等到 due"。"""
        self.seed_one_bar()                            # 只有 T0 一根
        self.feed.sync_once(now_ms=T0 + H * 5)         # 早就过 due 了
        self.assertEqual(self.asked(), 1, "落后时不能跳过")

    def test_skipped_list_is_reset_each_cycle(self):
        self.seed_one_bar()
        self.feed.sync_once(now_ms=T0 + H - 60_000)
        self.assertEqual(self.feed.skipped_last_cycle, ["AAAUSDT"])
        self.feed.sync_once(now_ms=T0 + 2 * H + GRACE)
        self.assertEqual(self.feed.skipped_last_cycle, [], "这一拍没跳过就应该是空的")


if __name__ == "__main__":
    unittest.main()
