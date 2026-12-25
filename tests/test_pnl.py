"""交易损益：账户这本账要能把"钱在哪"说清楚。

用户的原话是"现在看不到有多少钱持仓了、有多少能用、哪些单赚了哪些亏了"。
这一组测试钉的就是这四件事的口径 —— 数字必须来自同一本账，
而且"已落袋"绝不能把"期末按收盘估值"那笔伪成交算进去。
"""
from __future__ import annotations

import json
import os
import sys
import threading
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import run  # noqa: E402
from tradeloupe import snapshot, strategies  # noqa: E402
from tradeloupe.strategies.base import Decision  # noqa: E402

TS0 = 1_735_689_600_000
INT = 14_400_000


def mk_bars(prices, start_ts=TS0):
    """收盘价序列 → 4h K 线。open=前一根收盘这类细节不影响这一组（只看净额与估值）。"""
    return [{"ts": start_ts + i * INT, "open": px, "high": px * 1.001,
             "low": px * 0.999, "close": px} for i, px in enumerate(prices)]


class Timed:
    """在第 buy 根（开盘）买、第 sell 根起离场；止损放远。"""

    name = "timed"
    label = "测试用定时策略"
    rules = "测试"
    p = {}

    def __init__(self, buy=1, sell=4, stop=5.0):
        self.buy, self.sell, self.stop = buy, sell, stop

    def prepare(self, bars):
        return {}

    def warmup(self):
        return 0

    def on_bar(self, bars, i, has_position, cache):
        if not has_position and i == self.buy:
            return Decision(enter=True, stop_distance=self.stop, reason="测试买入",
                            diag={"upper": bars[i]["close"], "atr": 0.5})
        if has_position and i >= self.sell:
            return Decision(exit=True, reason="测试离场",
                            diag={"upper": None, "atr": 0.5})
        return Decision(reason="等", diag={"upper": None, "atr": 0.5})


def account_of(bars, **kw):
    """用假策略跑一遍账户，不碰真实策略文件、不联网。"""
    with mock.patch.object(snapshot.strategies, "load", lambda name: Timed(**kw)):
        return snapshot.build_account(bars, "timed")


class AccountPnlFieldsTest(unittest.TestCase):
    def test_closed_and_open_split(self):
        """一笔真平掉（A）、一笔到期末还拿着（B）：已落袋只算 A。"""
        bars = {"A": mk_bars([100, 101, 104, 106, 108, 110]),
                "B": mk_bars([50, 51, 52])}          # B 太短，等不到第 4 根卖出
        a = account_of(bars)
        self.assertTrue(a["open_at_end"])
        self.assertEqual(len(a["open_positions"]), 1)
        self.assertEqual(a["open_positions"][0]["symbol"], "B")
        self.assertEqual(a["realized_count"], 1)
        self.assertEqual(a["recent_trades"][0]["symbol"], "A")
        # 老字段语义不动：trades 仍然含期末那一笔
        self.assertEqual(a["trades"], 2)
        # 已落袋就是那笔的净额本身
        self.assertAlmostEqual(a["realized_pnl"], a["recent_trades"][0]["net"], places=2)

    def test_cash_plus_positions_is_equity(self):
        bars = {"A": mk_bars([100, 101, 104, 106, 108]), "B": mk_bars([50, 51, 52])}
        a = account_of(bars)
        self.assertAlmostEqual(a["cash"] + a["positions_value"], a["equity_now"], places=2)
        # 净值是按收盘估；final 是"假设真卖掉"，只会更少，差额是卖出费与滑点
        self.assertGreaterEqual(a["equity_now"], a["final"])
        self.assertLess(a["equity_now"] - a["final"],
                        max(1.0, a["positions_value"] * 0.005))

    def test_initial_plus_realized_plus_unrealized_equals_equity(self):
        """账本恒等式：本金 + 已落袋 + 浮动盈亏 == 此刻净值。

        这个式子一旦不成立，页面就会同屏出现"净值"和"本金+已落袋+浮动"两套数，
        用户第一眼看到的就是假账。含买入费的口径下它必须成立（容差 1 分钱）。
        """
        cases = [
            ({"B": mk_bars([50, 51, 52])}, {}),                                  # 刚开 1 仓
            ({"A": mk_bars([100, 101, 104, 106, 108]), "B": mk_bars([50, 51, 52])}, {}),
            ({"A": mk_bars([100, 100, 100, 100, 100, 90, 95]),
              "B": mk_bars([50, 50, 51, 52, 53, 54, 55])}, {"sell": 5}),          # 一亏一盈后再开
        ]
        for bars, kw in cases:
            a = account_of(bars, **kw)
            got = a["initial"] + a["realized_pnl"] + a["unrealized_pnl"]
            self.assertAlmostEqual(got, a["equity_now"], delta=0.02,
                                   msg="本金+已落袋+浮动 != 净值：%r" % (a,))

    def test_no_open_position_means_zero_positions_value(self):
        bars = {"A": mk_bars([100, 101, 104, 106, 108, 110])}   # 第 4 根卖掉，期末空仓
        a = account_of(bars)
        self.assertFalse(a["open_at_end"])
        self.assertEqual(a["open_positions"], [])
        self.assertEqual(a["positions_value"], 0.0)
        self.assertEqual(a["unrealized_pnl"], 0.0)
        self.assertAlmostEqual(a["equity_now"], a["cash"], places=2)
        self.assertAlmostEqual(a["final"], a["cash"], places=2)

    def test_open_position_fields_are_readable(self):
        bars = {"B": mk_bars([50, 51, 52])}
        a = account_of(bars)
        p = a["open_positions"][0]
        for k in ("symbol", "qty", "entry_px", "entry_ts", "stop", "close",
                  "market_value", "cost", "unrealized_amount", "unrealized_pct",
                  "weight_pct", "bars_held"):
            self.assertIn(k, p, "持仓行少了字段：%s" % k)
        # cost = 名义额 + 买入费 = 这一笔实际花掉的钱
        self.assertAlmostEqual(p["cost"], p["qty"] * p["entry_px"] + a["last_entry"]["fee"], places=2)
        # 浮动盈亏必须扣掉买入手续费：市值 − 成本（cost 含买入费）才和账本对得上
        self.assertAlmostEqual(p["unrealized_amount"],
                               p["market_value"] - p["cost"], places=2)
        self.assertAlmostEqual(p["unrealized_pct"],
                               p["unrealized_amount"] / p["cost"], places=6)
        self.assertLess(p["unrealized_amount"], (p["close"] - p["entry_px"]) * p["qty"],
                        "没扣买入费就说明口径又回去了")
        # 第 1 根收盘决定买、第 2 根开盘成交，而第 2 根就是最后一根 → 刚买进来，还没走过一根
        self.assertEqual(p["bars_held"], 0)
        self.assertAlmostEqual(p["weight_pct"], 1.0, places=6)

    def test_weights_sum_to_one(self):
        bars = {"A": mk_bars([100, 101, 102]), "B": mk_bars([50, 51, 52]),
                "C": mk_bars([10, 11, 12])}
        a = account_of(bars)
        self.assertEqual(len(a["open_positions"]), 3)
        self.assertAlmostEqual(sum(p["weight_pct"] for p in a["open_positions"]), 1.0, places=4)

    def test_losing_trade_counts_as_loss(self):
        """亏的单子必须进 losses，并且净额是负的 —— "亏损照实记"要能在数字上验证。"""
        bars = {"A": mk_bars([100, 100, 100, 100, 100, 60, 60]),
                "B": mk_bars([50, 50, 50, 50, 50, 49, 48])}
        a = account_of(bars, sell=5)
        self.assertEqual(a["realized_count"], 2)
        self.assertEqual(a["realized_losses"], 2)
        self.assertEqual(a["realized_wins"], 0)
        self.assertLess(a["realized_pnl"], 0)
        self.assertLess(a["recent_trades"][0]["net_pct"], 0)
        self.assertEqual(a["realized_win_rate"], 0.0)

    def test_recent_trades_are_newest_first_and_capped(self):
        bars = {"A": mk_bars([100, 101, 104, 106, 108, 110, 112, 114]),
                "B": mk_bars([50, 51, 52, 53, 54, 55, 56, 57])}
        a = account_of(bars, sell=4)
        self.assertEqual(len(a["recent_trades"]), 2)
        self.assertGreaterEqual(a["recent_trades"][0]["exit_ts"],
                                a["recent_trades"][1]["exit_ts"])
        t = a["recent_trades"][0]
        for k in ("symbol", "entry_ts", "exit_ts", "entry_px", "exit_px", "qty",
                  "net", "net_pct", "fees", "bars", "reason", "reason_text"):
            self.assertIn(k, t)
        self.assertIn(t["reason"], ("atr_stop", "strategy_exit"))

    def test_open_at_end_never_enters_realized(self):
        """唯一一笔是期末估值时，已落袋必须是 0 —— 否则刚开仓就显示"胜率 100%"。"""
        bars = {"B": mk_bars([50, 51, 52, 53])}
        a = account_of(bars, sell=99)
        self.assertTrue(a["open_at_end"])
        self.assertEqual(a["realized_count"], 0)
        self.assertEqual(a["recent_trades"], [])
        self.assertEqual(a["realized_pnl"], 0.0)
        self.assertEqual(a["realized_win_rate"], 0.0)
        self.assertEqual(a["trades"], 1)            # 老口径仍然记着那一笔

    def test_payload_is_valid_json(self):
        bars = {"A": mk_bars([100, 101, 104, 106, 108]), "B": mk_bars([50, 51, 52])}
        with mock.patch.object(snapshot.strategies, "load", lambda name: Timed()):
            payload = snapshot.build_payload(bars, "timed", with_account=True)
        blob = json.dumps(snapshot.jsonable(payload), ensure_ascii=False, allow_nan=False)
        acc = json.loads(blob)["account"]
        self.assertIn("equity_now", acc)
        self.assertIn("open_positions", acc)
        self.assertIn("recent_trades", acc)
        # 曲线还是曲线，不能被净值那个小数顶掉
        self.assertTrue(isinstance(acc["equity"], list))
        self.assertTrue(isinstance(acc["equity"][0], list))

    def test_last_entry_has_spend_and_fee(self):
        bars = {"A": mk_bars([100, 101, 102])}
        a = account_of(bars)
        e = a["last_entry"]
        self.assertEqual(e["symbol"], "A")
        self.assertAlmostEqual(e["spend"], e["notional"] + e["fee"], places=6)
        self.assertLess(e["spend"], a["initial"] + 1e-6)
        self.assertLess(e["stop"], e["entry_px"])


def fake_runner(account=None, defs=None):
    r = run.Runner.__new__(run.Runner)
    r._lock = threading.Lock()
    r._events = __import__("collections").deque(maxlen=400)
    r._cycles_hist = __import__("collections").deque(maxlen=40)
    r._event_seq = 0
    r._last_event_key = {}
    r._last_scan = None
    r.cycles = 1
    r.poll_seconds = 60
    r.last_cycle_at = None
    r.last_cycle_ms = None
    r.new_bars = 0
    r._state_json = json.dumps({"symbols": {}, "account": account})
    return r


class ActivityTextTest(unittest.TestCase):
    """活动日志必须让人从一句话里读出"花了多少、赚了多少"，而不是只有"已成交"。"""

    def account(self):
        return {
            "cash": 8750.0, "positions_value": 1263.0, "equity_now": 10013.0,
            "initial": 10000.0, "final": 10013.0,
            "last_entry": {"symbol": "BTCUSDT", "entry_px": 48372.81, "qty": 0.025831,
                           "notional": 1249.0, "fee": 1.25, "spend": 1250.25,
                           "stop": 46520.0, "ts": TS0},
            "recent_trades": [{
                "symbol": "BTCUSDT", "entry_px": 48372.81, "exit_px": 49000.0,
                "qty": 0.025831, "net": 13.5, "net_pct": 0.0108, "fees": 2.51,
                "entry_fee": 1.25, "exit_fee": 1.26, "proceeds": 1263.7,
                "bars": 3, "reason": "strategy_exit", "reason_text": "策略离场",
            }],
        }

    def test_fill_line_has_money_qty_fee_stop(self):
        r = fake_runner(self.account())
        r._event_fill("BTCUSDT")
        ev = [e for e in r._events if e["kind"] == "fill"][0]
        self.assertIn("模拟买入 BTC/USDT", ev["text"])
        self.assertIn("48,372.81", ev["text"])
        self.assertIn("0.025831", ev["text"])
        self.assertIn("花掉 1,250.25", ev["text"])
        self.assertIn("手续费 1.25", ev["text"])
        self.assertIn("止损 46,520.00", ev["text"])
        self.assertIn("-3.83%", ev["text"], "止损离成本多远要算给用户")
        self.assertEqual(ev["data"]["spend"], 1250.25)

    def test_two_fills_in_one_beat_both_get_numbers(self):
        """一拍里两个标的都成交时，两条日志都要带自己的钱，不能一条有数字一条没有。"""
        acc = self.account()
        acc["recent_entries"] = [
            {"symbol": "ETHUSDT", "entry_px": 2650.0, "qty": 0.47, "notional": 1245.5,
             "fee": 1.25, "spend": 1246.75, "stop": 2560.0, "ts": TS0},
            {"symbol": "BTCUSDT", "entry_px": 48372.81, "qty": 0.025831,
             "notional": 1249.0, "fee": 1.25, "spend": 1250.25, "stop": 46520.0, "ts": TS0},
        ]
        r = fake_runner(acc)
        r._event_fill("BTCUSDT")
        r._event_fill("ETHUSDT")
        texts = [e["text"] for e in r._events if e["kind"] == "fill"]
        self.assertIn("模拟买入 BTC/USDT", texts[0])
        self.assertIn("花掉 1,250.25", texts[0])
        self.assertIn("模拟买入 ETH/USDT", texts[1])
        self.assertIn("花掉 1,246.75", texts[1])

    def test_exit_line_has_proceeds_fee_pnl_reason(self):
        r = fake_runner(self.account())
        r._event_exit("BTCUSDT")
        ev = [e for e in r._events if e["kind"] == "exit"][0]
        self.assertIn("模拟卖出 BTC/USDT", ev["text"])
        self.assertIn("到账 1,262.44", ev["text"])       # 1263.7 − 1.26
        self.assertIn("扣手续费 1.26", ev["text"])
        self.assertIn("本笔净赚 +13.50", ev["text"])
        self.assertIn("+1.08%", ev["text"])
        self.assertIn("持有 3 根 4h", ev["text"])
        self.assertIn("策略离场", ev["text"])
        self.assertEqual(ev["data"]["reason"], "strategy_exit")
        self.assertEqual(ev["data"]["bars"], 3)

    def test_losing_exit_says_net_loss(self):
        acc = self.account()
        acc["recent_trades"][0].update({"net": -25.4, "net_pct": -0.0203,
                                        "reason": "atr_stop", "reason_text": "触发止损"})
        r = fake_runner(acc)
        r._event_exit("BTCUSDT")
        txt = [e for e in r._events if e["kind"] == "exit"][0]["text"]
        self.assertIn("本笔净亏 -25.40", txt)
        self.assertIn("-2.03%", txt)
        self.assertIn("触发止损", txt)
        self.assertNotIn("落袋（亏损照实记）", txt, "嘴上说亏损，不如把数字写出来")

    def test_flip_events_go_through_account(self):
        """真翻仓时走的是新的两句日志，不是老的占位话。"""
        acc = self.account()
        r = fake_runner(acc, defs=None)
        base = {"bar_ts": TS0, "close": 48372.81, "upper": 49000.0, "gap_pct": -1.0,
                "exit_line": 46520.0, "has_position": False, "signal": False,
                "risk_state": "idle", "risk_code": "", "risk_note": "",
                "action": "不动手", "entry_px": None, "data_ok": True}
        r._state_json = json.dumps({"symbols": {"BTCUSDT": {"last_decision": base}},
                                    "account": acc})
        r._record_cycle(0)
        base2 = dict(base, has_position=True, entry_px=48372.81)
        r._state_json = json.dumps({"symbols": {"BTCUSDT": {"last_decision": base2}},
                                    "account": acc})
        r.cycles = 2
        r._record_cycle(0)
        fill = [e for e in r._events if e["kind"] == "fill"][0]
        self.assertIn("花掉", fill["text"])
        r.cycles = 3
        r._state_json = json.dumps({"symbols": {"BTCUSDT": {"last_decision": base}},
                                    "account": acc})
        r._record_cycle(0)
        ex = [e for e in r._events if e["kind"] == "exit"][0]
        self.assertIn("到账", ex["text"])


class PageHasPnlUiTest(unittest.TestCase):
    def test_template_has_the_card(self):
        with open(os.path.join(ROOT, "web", "template.html"), encoding="utf-8") as fh:
            html = fh.read()
        for token in ("id=\"pnlCard\"", "持仓明细", "最近平仓", "可用现金",
                      "浮动盈亏", "已落袋", "renderPnl()", "pnlGrid"):
            self.assertIn(token, html, "页面缺少：%s" % token)
        # 顶栏不能再用"含期末估值"的口径冒充成交
        self.assertIn("a.realized_count", html)
        self.assertIn("已平 ", html)


class DecisionStopTest(unittest.TestCase):
    """换大脑之后，"这根有没有止损线"必须和持仓表是同一个来源。

    原来 last_decision 只有 exit_line（Donchian 的 low10），大脑入场时是 null，
    于是焦点卡说"这套判断没给止损线"，而同一屏持仓表却写着 stop 1,462.33 —— 自相矛盾。
    """

    def test_last_decision_carries_position_stop(self):
        bars = mk_bars([50, 51, 52])           # 第 1 根收盘买、第 2 根开盘成交，第 2 根即最后一根
        with mock.patch.object(snapshot.strategies, "load", lambda name: Timed()):
            s = snapshot.build_symbol(bars, "timed", symbol="B")
        d = s["last_decision"]
        self.assertTrue(d["has_position"])
        self.assertIsNone(d["exit_line"], "这套策略没有通道线，exit_line 就该是 None")
        self.assertIsNotNone(d["stop"], "有仓位就必须把仓位自己的止损价交出来")
        self.assertGreater(d["stop"], 0)
        self.assertLess(d["stop"], d["entry_px"], "止损价必须在成本价下方（只做多）")

    def test_flat_decision_has_no_stop(self):
        bars = mk_bars([50, 51, 52, 53, 54, 55])   # 第 4 根给离场信号，下一根开盘卖掉
        with mock.patch.object(snapshot.strategies, "load", lambda name: Timed()):
            s = snapshot.build_symbol(bars, "timed", symbol="A")
        d = s["last_decision"]
        self.assertFalse(d["has_position"])
        self.assertIsNone(d["stop"], "空仓时不该凭空给一个止损价")


if __name__ == "__main__":
    unittest.main()
