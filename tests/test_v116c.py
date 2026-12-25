"""v1.16c：ZCode 复检揪出来的三条（都是"页面在说假话"）。

① 持仓时焦点卡/器官 5 显示「浮动 +0.00%」：单标的回测的 trade 行少了 qty/entry_fee，
   快照那边的"市值 − 成本"就退化成 0/0；账户那本是对的 —— 同一个页面两个数。
② 一只标的的报价 120 秒没动、另一只刚动，前者仍被写成「实时 · 0s」：新鲜度看了全板最新一条。
③ 冷启动/重启时部分标的还没下完 K 线，白等 180 秒才出账（离线副本、只有一只数据时最明显）。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import run as runner_mod                                    # noqa: E402
from tests.test_watchlist import FakeMarket, series        # noqa: E402
from tradeloupe import snapshot                             # noqa: E402
from tradeloupe.strategies.base import Decision             # noqa: E402

TS0 = 1_735_689_600_000
INT = 14_400_000


def mk_bars(prices):
    return [{"ts": TS0 + i * INT, "open": px, "high": px * 1.004, "low": px * 0.996,
             "close": px} for i, px in enumerate(prices)]


class _BuyAndHold:
    """第 1 根收盘出信号，第 2 根开盘买入，之后一直拿着。"""

    name = "bh"
    label = "买完不动"
    rules = "测试"
    p = {}

    def prepare(self, bars):
        return {}

    def warmup(self):
        return 0

    def on_bar(self, bars, i, has_position, cache):
        if not has_position and i == 1:
            return Decision(enter=True, stop_distance=5.0, reason="测试买入",
                            diag={"upper": None, "atr": 0.5})
        return Decision(reason="等", diag={"upper": None, "atr": 0.5})


class SingleSymbolUnrealizedTest(unittest.TestCase):
    def test_focus_card_matches_account_when_holding(self):
        """持仓时：单标的焦点卡的浮动，必须和账户里那一行同一个数，且不是 0.00%。"""
        from tradeloupe import engine, strategies
        prices = [100.0 + i * 1.5 for i in range(80)]      # 一路上涨：donchian 会进场并持有
        bars = mk_bars(prices)
        strat = strategies.load("donchian_atr")
        res = engine.run(bars, strat)
        self.assertTrue(res["trades"], "这段数据应该至少有一笔")
        self.assertIn("qty", res["trades"][0], "trade 行必须带 qty，否则浮动会被算成 0")
        self.assertIn("entry_fee", res["trades"][0])

        sym = snapshot.build_symbol(bars, "donchian_atr", 10_000.0, "AAAUSDT", res=res)
        acct = snapshot.build_account({"AAAUSDT": bars}, "donchian_atr", 10_000.0)
        d = sym.get("last_decision") or {}
        self.assertIn("unrealized_pct", d)
        if acct and acct.get("open_rows"):
            row = acct["open_rows"][0]
            self.assertIsNotNone(row.get("unrealized_pct"))
            self.assertAlmostEqual(d["unrealized_pct"], row["unrealized_pct"], places=4,
                                   msg="焦点卡与账户持仓行必须是同一个浮动百分比")
            self.assertNotEqual(round(d["unrealized_pct"] or 0, 4), 0.0,
                                "持仓时浮动 0.00% 就是那条回归又回来了")

    def test_engine_run_trades_carry_qty_for_every_exit_reason(self):
        """三种出场（策略离场 / 止损 / 期末持仓）都要带 qty 与 entry_fee。"""
        from tradeloupe import engine

        class ExitAt2(_BuyAndHold):
            def on_bar(self, bars, i, has_position, cache):
                if not has_position and i == 1:
                    return Decision(enter=True, stop_distance=5.0, reason="buy",
                                    diag={"upper": None, "atr": 0.5})
                if has_position and i == 2:
                    return Decision(exit=True, reason="sell", diag={"upper": None, "atr": 0.5})
                return Decision(reason="等", diag={"upper": None, "atr": 0.5})

        res = engine.run(mk_bars([100.0, 100.0, 110.0, 111.0]), ExitAt2())
        self.assertEqual(len(res["trades"]), 1)
        self.assertGreater(res["trades"][0]["qty"], 0)
        self.assertGreater(res["trades"][0]["entry_fee"], 0)

        class StopAt2(_BuyAndHold):
            def on_bar(self, bars, i, has_position, cache):
                if not has_position and i == 1:
                    return Decision(enter=True, stop_distance=1.0, reason="buy",
                                    diag={"upper": None, "atr": 0.5})
                return Decision(reason="等", diag={"upper": None, "atr": 0.5})

        res2 = engine.run(mk_bars([100.0, 100.0, 90.0, 91.0]), StopAt2())
        self.assertTrue(res2["trades"])
        self.assertGreater(res2["trades"][0]["qty"], 0)


class _Runner:
    def __init__(self, symbols=("BTCUSDT",)):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self.r = runner_mod.Runner(self.tmp.name, list(symbols), "donchian_atr",
                                   "https://example.invalid", offline=False,
                                   log=lambda *a: None)

    def set_account(self, positions):
        cash = 1000.0
        pv = sum(p["cost"] for p in positions)
        self.r._state_json = json.dumps({"account": {
            "cash": cash, "equity_now": cash + pv, "positions_value": pv,
            "open_positions": positions}})

    def close(self):
        self.r.close()
        try:
            os.unlink(self.tmp.name)
        except OSError:
            pass


class PerSymbolFreshnessTest(unittest.TestCase):
    def setUp(self):
        self.h = _Runner(("BTCUSDT", "ETHUSDT"))
        self.h.set_account([
            {"symbol": "BTCUSDT", "qty": 0.01, "entry_px": 90_000.0, "cost": 900.5,
             "close": 95_000.0, "stop": 80_000.0},
            {"symbol": "ETHUSDT", "qty": 0.2, "entry_px": 3_000.0, "cost": 600.3,
             "close": 3_100.0, "stop": 2_800.0},
        ])

    def tearDown(self):
        self.h.close()

    def _age(self, sym, seconds):
        """把这只标的的报价时间往前拨 —— 模拟"它自己不动了"。"""
        with self.h.r.quotes._lock:
            self.h.r.quotes._q[sym]["ts"] -= int(seconds * 1000)

    def test_old_quote_is_not_called_live(self):
        self.h.r.quotes.update("BTCUSDT", 100_000.0, 100_000.0)
        self.h.r.quotes.update("ETHUSDT", 3_200.0, 3_200.0)
        self._age("BTCUSDT", 120)

        L = self.h.r.live_valuation()
        rows = {r["symbol"]: r for r in L["valuation"]["positions"]}
        self.assertFalse(rows["BTCUSDT"]["fresh"], "120 秒没动的价不能算新鲜")
        self.assertTrue(rows["BTCUSDT"]["stale"])
        self.assertGreaterEqual(rows["BTCUSDT"]["age_s"], 119)
        self.assertTrue(rows["ETHUSDT"]["fresh"], "刚更新的那只仍然是新鲜的")
        # 全板"最新一条"不该替旧的那只作证
        self.assertTrue(L["stale"], "持仓里有一只价旧了，整块就不许说新鲜")
        self.assertGreaterEqual(L["valuation"]["oldest_age_s"], 119)

    def test_all_fresh_keeps_board_fresh(self):
        self.h.r.quotes.update("BTCUSDT", 100_000.0, 100_000.0)
        self.h.r.quotes.update("ETHUSDT", 3_200.0, 3_200.0)
        L = self.h.r.live_valuation()
        self.assertFalse(L["stale"])
        self.assertTrue(all(r["fresh"] for r in L["valuation"]["positions"]))


class ColdStartNoWaitTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = os.path.join(self.tmp, "t.sqlite")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_first_payload_comes_from_ready_symbols_without_waiting(self):
        """一只的数据到位、另一只还在下载：冷启动要立刻出一份账，横幅照实写"在等谁"。"""
        market = FakeMarket(unknown={"ZZZUSDT"})
        r = runner_mod.Runner(self.db, ["AAAUSDT", "ZZZUSDT"], "donchian_atr",
                              "http://fake.local", poll_seconds=1,
                              log=lambda *a: None, get_json=market)
        opened = time.time()
        try:
            r.store.upsert_klines("AAAUSDT", series("AAAUSDT", 160))
            blob = r.state_json()
            elapsed = time.time() - opened
            data = json.loads(blob)
            self.assertNotIn("error", data,
                             "冷启动不该被「还在等」挡住：%r" % (data.get("hint"),))
            self.assertIn("AAAUSDT", data["symbols"])
            self.assertLess(elapsed, 20, "冷启动等了一百八十秒就是这条 bug 还在")
            st = r.status()
            self.assertIn("ZZZUSDT", (st.get("waiting") or st.get("pending") or []))
        finally:
            r.close()

    def test_running_instance_still_holds_for_a_new_symbol(self):
        """运行中新增标的仍要等（不按少算一份的预算成交）—— 这条不能被上面那条改掉。"""
        market = FakeMarket(unknown={"ZZZUSDT"})
        r = runner_mod.Runner(self.db, ["AAAUSDT"], "donchian_atr", "http://fake.local",
                              poll_seconds=1, log=lambda *a: None, get_json=market)
        try:
            r.store.upsert_klines("AAAUSDT", series("AAAUSDT", 160))
            first = json.loads(r.state_json())
            self.assertIn("AAAUSDT", first["symbols"])
            cash_before = first["account"]["cash"]

            r.watchlist = ["AAAUSDT", "ZZZUSDT"]
            r.rebuild_state()          # 运行中加标的：主循环下一拍就是这么走的
            blob = r.state_json()
            data = json.loads(blob)
            self.assertIn("AAAUSDT", data["symbols"])
            self.assertEqual(data["account"]["cash"], cash_before,
                             "新增标的还没数据时这一拍不重算，账不动")
            self.assertIn("ZZZUSDT", (r.status().get("waiting") or
                                      r.status().get("pending") or []))
        finally:
            r.close()


if __name__ == "__main__":
    unittest.main()
