"""v1.20b：手动平仓（手动控制第二批）

已拍口径（leader seq591 + 设计稿 rev2）：
- 平仓在**拍尾**执行（`step()` 四步走完、记净值之前）：上一拍排的买单本拍拍首成交之后，
  页面才显示有仓，用户此刻点平仓 → 事件挂本拍，所以不能放拍首；
- 成交价**照抄**库里冻结的价，重放不再叠滑点；
- 平仓后**冷却 1 拍**：下一个完整拍不自动开新仓，再下一拍恢复；
- 拍内刚开的仓也能平（bars=0）；
- 同一 `(run_id, bar_ts, symbol)` 已有 close → 回那次结果，不重复记账；
- `signals = fills + blocks` 仍要平衡（平仓撤掉的单必须留 `manual_close_cancel`）。

跑法：`/usr/bin/python3 -m unittest tests.test_v120_manual_b -v`
"""

import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from tradeloupe import engine, store  # noqa: E402
from tradeloupe.strategies.base import Decision  # noqa: E402

T0 = 1798185600000
H = 4 * 3600 * 1000


def _bars(prices, t0=T0):
    out = []
    for i, (o, h, l, c) in enumerate(prices):
        out.append({"ts": t0 + i * H, "open": o, "high": h, "low": l, "close": c,
                    "close_ts": t0 + i * H + H - 1})
    return out


class _BuyThenHold:
    """前 n 根喊买，之后一直不表态（持仓保持）。"""

    name = "buy_then_hold"

    def __init__(self, buy_first=1):
        self.buy_first = buy_first

    def prepare(self, bars):
        return {}

    def on_bar(self, bars, i, held, cache):
        enter = (not held) and i < self.buy_first
        return Decision(enter=enter, stop_distance=5.0, reason="买" if enter else "看着",
                        diag={"close": bars[i]["close"], "atr": None, "upper": None,
                              "gap_pct": None})


PRICES = [
    (100.0, 100.6, 99.8, 100.2),   # 0：买入信号 → 第 1 根开盘买
    (101.0, 101.6, 100.6, 101.2),  # 1：开盘成交；这一拍可以手动平（bars=0）
    (102.0, 103.6, 101.8, 103.2),  # 2
    (104.0, 105.6, 103.8, 105.2),  # 3
]


def _run(prices=PRICES, closes=None, buy_first=1):
    data = {"AAAUSDT": _bars(prices)}

    def _closes(ts):
        return (closes or {}).get(ts) or {}

    p = engine.PortfolioPipeline(data, lambda: _BuyThenHold(buy_first), sizing="equal",
                                 manual_close_at=_closes)
    return p.run()


class PipelineClose(unittest.TestCase):
    def test_close_at_bar_tail_after_the_fill_of_the_same_bar(self):
        """拍首成交的买单、拍尾平掉 → bars=0，且必须真的平在这根上。"""
        t1 = T0 + H
        res = _run(closes={t1: {"AAAUSDT": {"px": 101.0, "note": "手动平仓（测试）"}}})
        trades = [t for t in res["account"]["trades"] if t["reason"] == "manual_close"]
        self.assertEqual(len(trades), 1, "手动平仓必须产生一笔成交")
        t = trades[0]
        self.assertEqual(t["entry_ts"], t1, "买入和卖出在同一根：说明是拍首成交后拍的尾巴")
        self.assertEqual(t["exit_ts"], t1)
        self.assertEqual(t["bars"], 0, "拍内刚开的仓也能平（bars=0 允许）")

    def test_frozen_price_is_copied_not_slipped(self):
        """成交价照抄事件里的价：容器里给 101.0，账本就该是 101.0（不再叠滑点）。"""
        t1 = T0 + H
        res = _run(closes={t1: {"AAAUSDT": {"px": 101.0}}})
        t = [x for x in res["account"]["trades"] if x["reason"] == "manual_close"][0]
        self.assertAlmostEqual(t["exit_px"], 101.0, places=9)
        # 重放两次必须逐分相同（同一份冻结价 → 同一个结果）
        res2 = _run(closes={t1: {"AAAUSDT": {"px": 101.0}}})
        t2 = [x for x in res2["account"]["trades"] if x["reason"] == "manual_close"][0]
        self.assertAlmostEqual(t["net"], t2["net"], places=9)
        self.assertEqual(t["qty"], t2["qty"])

    def test_close_cancels_pending_sell_and_leaves_a_block(self):
        """平仓时刚排下的卖单要作废（否则就是"卖两遍"），并留 manual_close_cancel。"""
        t1 = T0 + H
        data = {"AAAUSDT": _bars(PRICES)}

        class _ExitAt1(_BuyThenHold):
            def on_bar(self, bars, i, held, cache):
                d = super().on_bar(bars, i, held, cache)
                if held and i == 1:
                    d.exit = True
                return d

        p = engine.PortfolioPipeline(
            data, lambda: _ExitAt1(1), sizing="equal",
            manual_close_at=lambda ts: ({"AAAUSDT": {"px": 101.0}} if ts == t1 else {}))
        res = p.run()
        self.assertEqual(p.pending_sell, {}, "刚平掉的仓位不该还挂着卖单")
        codes = [b["code"] for b in res["account"]["blocks"]]
        self.assertIn("manual_close_cancel", codes, "被平仓撤掉的单必须留结局")
        # 只有一笔"手动平仓"，没有第二笔"策略出场"（否则就是卖了两次）
        reasons = [t["reason"] for t in res["account"]["trades"]]
        self.assertEqual(reasons.count("manual_close"), 1)
        self.assertEqual(reasons.count("strategy_exit"), 0)

    def test_no_position_event_leaves_a_block(self):
        """库里有一条 close、账户里那时还没有这个仓：不静默吞，留一条可审计的结局。"""
        res = _run(prices=PRICES, closes={T0: {"AAAUSDT": {"px": 100.0}}})   # 第 0 根还没买
        self.assertEqual([t for t in res["account"]["trades"]
                          if t["reason"] == "manual_close"], [],
                         "那时没仓位，不该凭空平出成交")
        codes = [b["code"] for b in res["account"]["blocks"]]
        self.assertIn("manual_close_cancel", codes)


class StoreClose(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tl_v120b_")
        self.store = store.Store(os.path.join(self.tmp, "t.db"))

    def tearDown(self):
        try:
            self.store.close()
        except Exception:
            pass

    def test_closes_map_by_bar(self):
        t1 = T0 + H
        self.store.add_manual_event("run-x", "close", 111, t1, symbol="AAAUSDT",
                                    px=101.5, qty=2.0, fee=0.203, basis="realtime",
                                    note="手动平仓")
        m = self.store.manual_closes("run-x")
        self.assertEqual(list(m.keys()), [t1])
        self.assertAlmostEqual(m[t1]["AAAUSDT"]["px"], 101.5)
        self.assertEqual(m[t1]["AAAUSDT"]["note"], "手动平仓")

    def test_close_result_is_idempotent(self):
        t1 = T0 + H
        self.store.add_manual_event("run-x", "close", 111, t1, symbol="AAAUSDT", px=101.5)
        again = self.store.add_manual_event("run-x", "close", 222, t1, symbol="AAAUSDT",
                                            px=999.0)
        rows = self.store.manual_events("run-x")
        self.assertEqual(len(rows), 1, "同一个 (run, 拍, 标的) 不许写第二条")
        got = self.store.manual_close_result("run-x", t1, "AAAUSDT")
        self.assertAlmostEqual(got["px"], 101.5)
        self.assertIsNotNone(again)

    def test_other_symbol_or_bar_not_confused(self):
        t1 = T0 + H
        self.store.add_manual_event("run-x", "close", 111, t1, symbol="AAAUSDT", px=101.5)
        self.assertIsNone(self.store.manual_close_result("run-x", t1, "BBBUSDT"))
        self.assertIsNone(self.store.manual_close_result("run-x", T0, "AAAUSDT"))


class RunnerClose(unittest.TestCase):
    """接口层：preview 只算不写、close 落库并重算、同拍重复点回那次结果。"""

    def setUp(self):
        import run as runner_mod
        self.runner_mod = runner_mod
        self.tmp = tempfile.mkdtemp(prefix="tl_v120b_r_")
        db = os.path.join(self.tmp, "live.db")
        seed = store.Store(db)
        seed.upsert_klines("AAAUSDT", _bars(PRICES))
        seed.close()
        self.r = runner_mod.Runner(db, ["AAAUSDT"], "donchian_atr",
                                   "http://127.0.0.1:9", poll_seconds=5,
                                   log=lambda *a, **k: None)
        # 账户里塞一个有仓位的快照（真实 run 里这份来自上一拍重算）
        self._pos = {"symbol": "AAAUSDT", "qty": 2.0, "entry_px": 100.0,
                     "entry_fee": 0.2, "cost": 200.2, "entry_ts": T0, "bars": 1}
        self.r._account = lambda: {"open_positions": [self._pos], "cash": 900.0}
        self.r._manual_price = lambda sym: (101.0, "realtime", 0.3)

    def tearDown(self):
        try:
            self.r.store.close()
        except Exception:
            pass

    def test_preview_does_not_write(self):
        code, obj = self.r.trade_action({"symbol": "AAAUSDT"}, action="preview")
        self.assertEqual(code, 200)
        self.assertTrue(obj["preview"])
        self.assertAlmostEqual(obj["px"], 101.0)
        self.assertAlmostEqual(obj["gross"], 202.0)
        self.assertAlmostEqual(obj["fee"], 0.202)      # 0.1% / 边，唯一来源 costs.py
        self.assertAlmostEqual(obj["net"], 202.0 - 0.202)
        self.assertAlmostEqual(obj["pnl"], 202.0 - 0.202 - 200.2)
        self.assertEqual(obj["px_source"], "realtime")
        # 一条事件都不许写
        self.assertEqual(self.r.store.manual_events(self.r._config_run_id()), [])

    def test_close_writes_once_and_is_idempotent(self):
        code, obj = self.r.trade_action({"symbol": "AAAUSDT"}, action="close")
        self.assertEqual(code, 200)
        self.assertTrue(obj["ok"])
        self.assertFalse(obj["duplicate"])
        run_id = self.r._config_run_id()
        rows = [e for e in self.r.store.manual_events(run_id) if e["kind"] == "close"]
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(rows[0]["px"], 101.0)
        self.assertEqual(rows[0]["symbol"], "AAAUSDT")
        # 再点一次：回同一次的结果，不写第二条
        code2, obj2 = self.r.trade_action({"symbol": "AAAUSDT"}, action="close")
        self.assertEqual(code2, 200)
        self.assertTrue(obj2["duplicate"])
        self.assertAlmostEqual(obj2["px"], 101.0)
        rows2 = [e for e in self.r.store.manual_events(run_id) if e["kind"] == "close"]
        self.assertEqual(len(rows2), 1)

    def test_close_without_position_is_409(self):
        self.r._account = lambda: {"open_positions": [], "cash": 1000.0}
        code, obj = self.r.trade_action({"symbol": "AAAUSDT"}, action="preview")
        self.assertEqual(code, 409)
        self.assertIn("没有", obj["error"])
        code, obj = self.r.trade_action({"symbol": "AAAUSDT"}, action="close")
        self.assertEqual(code, 409)

    def test_close_without_symbol_is_400(self):
        code, obj = self.r.trade_action({}, action="close")
        self.assertEqual(code, 400)


if __name__ == "__main__":
    unittest.main()
