"""策略矩阵（books）与制度字段的契约测试。

钉住三件事：
1. books 里同策略同标的的收益，必须与 symbols 里那份 metrics 完全相等 —— 一处算账；
2. active 只能由 regime.REGIME_ALLOWED 决定，不能页面/后端各写一份；
3. 缺数据、单标的、不传 books 时都不炸，字段该在的都在。
"""
import unittest

from tradeloupe import regime, snapshot
from tests.test_regime import daily_to_4h, trend


def two_symbols():
    up = daily_to_4h(trend(220))
    down = list(reversed(up[-900:]))          # 反向序列当第二个标的，够长即可
    return {"AAAUSDT": up, "BBBUSDT": down}


class BooksTest(unittest.TestCase):
    def setUp(self):
        self.bars = two_symbols()

    def test_books_one_accounting(self):
        """books 与 symbols 的数字必须逐字相等（同一次 engine.run 的结果）。"""
        p = snapshot.build_payload(self.bars, "regime_portfolio", generated_at=1,
                                   books=["regime_portfolio", "donchian_atr"])
        for sym, row in p["books"]["regime_portfolio"]["symbols"].items():
            m = p["symbols"][sym]["metrics"]
            self.assertAlmostEqual(row["total_return"], m["total_return"], places=12)
            self.assertEqual(row["trades"], m["trades"])
            self.assertAlmostEqual(row["win_rate"], m["win_rate"], places=12)

    def test_books_roles(self):
        p = snapshot.build_payload(self.bars, "regime_portfolio", generated_at=1,
                                   books=["regime_portfolio", "donchian_atr"])
        self.assertEqual(p["books"]["regime_portfolio"]["role"], "main")
        self.assertEqual(p["books"]["donchian_atr"]["role"], "control")

    def test_active_follows_regime_allowlist(self):
        p = snapshot.build_payload(self.bars, "regime_portfolio", generated_at=1,
                                   books=["regime_portfolio", "donchian_atr"])
        allowed = regime.REGIME_ALLOWED[p["regime"]["state"]]
        for name, book in p["books"].items():
            self.assertEqual(book["active"], name in allowed)

    def test_ledger_totals(self):
        p = snapshot.build_payload(self.bars, "regime_portfolio", generated_at=1,
                                   books=["regime_portfolio"])
        L = p["books"]["regime_portfolio"]["ledger"]
        rows = p["books"]["regime_portfolio"]["symbols"]
        self.assertEqual(L["trades"], sum(r["trades"] for r in rows.values()))
        self.assertAlmostEqual(L["initial_total"], 10_000.0 * len(rows), places=6)
        self.assertAlmostEqual(L["net_return"],
                               L["final_total"] / L["initial_total"] - 1, places=12)
        self.assertLessEqual(L["max_dd"], 0.0)

    def test_regime_is_per_symbol(self):
        """制度按每个标的自己的日线判：页面显示的和账本用的是同一件事。

        以前只算 BTC 一份给页面看，但 RegimePortfolio 是拿标的自己的日线跑的，
        于是 BTC 趋势向下时页面说"不许开仓"、ETH 却在自己趋势向上里照开 ——
        宣称与实现不符。现在两边都按标的来。
        """
        p = snapshot.build_payload(self.bars, "regime_portfolio", generated_at=1)
        r = p["regime"]
        self.assertEqual(r["source"], "per_symbol")
        self.assertEqual(set(r["by_symbol"]), {"AAAUSDT", "BBBUSDT"})
        for sym, one in r["by_symbol"].items():
            for k in ("state", "text", "note", "allowed", "numbers"):
                self.assertIn(k, one, sym)
            self.assertIn(one["state"],
                          ("trend_up", "trend_down", "range", "high_vol", "unknown"))

    def test_state_follows_the_asked_symbol(self):
        """顶层 state 是给"只要一个总状态"的地方用的，取参考标的，不能瞎猜。"""
        bars = dict(self.bars)
        bars["BTCUSDT"] = daily_to_4h(trend(220, start=100.0, step=0.006))
        p = snapshot.build_payload(bars, "regime_portfolio", generated_at=1)
        self.assertEqual(p["regime"]["state"], p["regime"]["by_symbol"]["BTCUSDT"]["state"])
        self.assertEqual(p["regime"]["state"], "trend_up")

    def test_books_active_is_per_symbol_too(self):
        """每本账在每个标的上"此刻让不让上场"由那个标的自己的制度决定。"""
        p = snapshot.build_payload(self.bars, "regime_portfolio", generated_at=1,
                                   books=["regime_portfolio"])
        for sym, row in p["books"]["regime_portfolio"]["symbols"].items():
            st = p["regime"]["by_symbol"][sym]["state"]
            self.assertEqual(row["regime"], st)
            self.assertEqual(row["active"], "regime_portfolio" in regime.REGIME_ALLOWED[st])

    def test_no_books_field_when_not_asked(self):
        """不传 books 时 payload 里没有这个键 —— 老调用方（含离线页）行为不变。"""
        p = snapshot.build_payload(self.bars, "regime_portfolio", generated_at=1)
        self.assertNotIn("books", p)

    def test_short_bars_do_not_crash(self):
        p = snapshot.build_payload({"AAAUSDT": self.bars["AAAUSDT"][:40]},
                                   "regime_portfolio", generated_at=1,
                                   books=["regime_portfolio"])
        self.assertEqual(p["regime"]["state"], "unknown")
        self.assertFalse(p["books"]["regime_portfolio"]["active"])

    def test_books_deterministic(self):
        a = snapshot.build_payload(self.bars, "regime_portfolio", generated_at=1,
                                   books=["regime_portfolio", "donchian_atr"])
        b = snapshot.build_payload(self.bars, "regime_portfolio", generated_at=1,
                                   books=["regime_portfolio", "donchian_atr"])
        self.assertEqual(a["books"], b["books"])


if __name__ == "__main__":
    unittest.main()
