"""24h ticker：只测"拿到就解开、拿不到就闭嘴"。

它和 K 线状态机是两条独立的线 —— 行情灯不能因为 ticker 挂了变红，
页面也不能因为拿不到就显示 0。这两条都在这里钉住。
"""
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from tradeloupe import datafeed  # noqa: E402


def row(sym="BTCUSDT", last="49551.31", chg="5.111"):
    return {"symbol": sym, "lastPrice": last, "priceChangePercent": chg,
            "highPrice": "49964.84", "lowPrice": "47000.47",
            "quoteVolume": "1487715951.45", "closeTime": 1798161074008}


class FetchTickerTest(unittest.TestCase):
    def test_parses_a_batch_in_one_request(self):
        calls = []

        def get(url, timeout=10):
            calls.append(url)
            return [row("BTCUSDT"), row("ETHUSDT", last="1567.27", chg="2.555")]

        out = datafeed.fetch_ticker(["BTCUSDT", "ETHUSDT"], get_json=get)
        self.assertEqual(len(calls), 1, "8 个标的必须一次请求拿完，不能串行 8 次")
        self.assertIn("symbols=", calls[0])
        self.assertAlmostEqual(out["BTCUSDT"]["last"], 49551.31, places=2)
        self.assertAlmostEqual(out["ETHUSDT"]["chg_pct"], 2.555, places=3)

    def test_network_failure_returns_empty_and_does_not_raise(self):
        def boom(url, timeout=10):
            raise datafeed.FeedError("network", "断了")

        self.assertEqual(datafeed.fetch_ticker(["BTCUSDT"], get_json=boom), {})

    def test_bad_row_is_dropped_others_survive(self):
        bad = {"symbol": "BADUSDT", "lastPrice": "不是数字"}
        out = datafeed.fetch_ticker(["BTCUSDT", "BADUSDT"],
                                    get_json=lambda u, t: [row(), bad])
        self.assertIn("BTCUSDT", out)
        self.assertNotIn("BADUSDT", out, "单行坏了只丢这一行")

    def test_single_symbol_dict_response(self):
        """带 ?symbol= 时交易所返回的是对象不是数组，两种都要认。"""
        out = datafeed.fetch_ticker(["BTCUSDT"], get_json=lambda u, t: row())
        self.assertIn("BTCUSDT", out)

    def test_empty_symbols_makes_no_request(self):
        def get(url, timeout=10):
            raise AssertionError("没有标的就不该发请求")
        self.assertEqual(datafeed.fetch_ticker([], get_json=get), {})

    def test_all_fields_are_numbers(self):
        out = datafeed.fetch_ticker(["BTCUSDT"], get_json=lambda u, t: [row()])
        q = out["BTCUSDT"]
        for k in ("last", "chg_pct", "high", "low", "quote_volume", "ts"):
            self.assertIsInstance(q[k], (int, float), k)


if __name__ == "__main__":
    unittest.main()
