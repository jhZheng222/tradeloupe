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


def _run_pipe(prices=PRICES, closes=None, strategy=None):
    """需要看引擎内部（last_eval / signals）时用这份：回 (pipeline, res)。"""
    data = {"AAAUSDT": _bars(prices)}

    def _closes(ts):
        return (closes or {}).get(ts) or {}

    p = engine.PortfolioPipeline(
        data, (strategy or (lambda: _BuyThenHold(1))), sizing="equal",
        manual_close_at=_closes)
    return p, p.run()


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

    def test_successful_close_has_its_own_outcome_not_blocked(self):
        """没有待撤单的成功平仓：last_eval 不能写成"被风控拦下/撤单"（ZCode seq606 P1）。"""
        t1 = T0 + H
        # 只跑到平仓这一拍：last_eval 才代表"刚平完"的那一拍（跑满全程看的是最后一拍）
        p, res = _run_pipe(prices=PRICES[:2], closes={t1: {"AAAUSDT": {"px": 101.0}}})
        ev = res["account"]["last_eval"]["AAAUSDT"]
        self.assertEqual(ev["outcome"], "manual_close", "成功平仓要有独立结局")
        self.assertIsNone(ev["block_code"], "成功平仓不该背一个拦截码")
        self.assertEqual([b for b in res["account"]["blocks"] if b["code"] == "manual_close_cancel"], [],
                         "没撤到单就不该留撤单 block")

    def test_snapshot_says_manual_close_in_plain_words(self):
        """页面那一层（snapshot.eval_rows）要把 manual_close 写成"已按你的指令手动平仓"，而不是拦下。"""
        from tradeloupe import snapshot
        from tradeloupe.strategies.base import Decision as _D
        d = _D(enter=False, stop_distance=5.0, reason="看着",
               diag={"close": 101.0, "atr": None, "upper": None, "gap_pct": None})
        rows = snapshot.eval_rows({"last_eval": {"AAAUSDT": {
            "ts": T0 + H, "close": 101.0, "decision": d, "held": True,
            "outcome": "manual_close", "ok": True, "exit": False}}}, [])
        row = rows["AAAUSDT"]
        self.assertEqual(row["risk_state"], "pass")
        self.assertEqual(row["action"], "已按你的指令手动平仓")
        self.assertIsNone(row["risk_code"])

    def test_cancel_keeps_original_signal_id(self):
        """平仓撤掉本拍刚排的加仓单时，block 要带**那张单的 signal_id**，账本才平。"""
        t1 = T0 + H
        data = {"AAAUSDT": _bars(PRICES[:2])}

        class _AddAt1(_BuyThenHold):
            def on_bar(self, bars, i, held, cache):
                d = super().on_bar(bars, i, held, cache)
                d.stop_distance = 20.0      # 买得小一点（5% 仓），留出加仓额度
                if held and i == 1:
                    d.add = True
                    d.trailing_stop = 101.1  # 止损抬到成本之上、但还在现价之下，加仓才允许
                return d

        p = engine.PortfolioPipeline(
            data, lambda: _AddAt1(1), sizing="risk",
            manual_close_at=lambda ts: ({"AAAUSDT": {"px": 101.0}} if ts == t1 else {}))
        res = p.run()
        cancels = [b for b in res["account"]["blocks"] if b["code"] == "manual_close_cancel"]
        self.assertEqual(len(cancels), 1, "本拍排的加仓单应该被撤掉并留一条 block")
        self.assertIsNotNone(cancels[0]["signal_id"],
                             "撤单 block 必须带原单的 signal_id，否则那条信号永远停在 new")
        # 账本平衡：这条加仓信号必须被这条 block 收掉（signal_id 不能悬空）
        self.assertEqual(cancels[0]["signal_id"], 2, "被撤的是第 2 条信号（那次加仓）")
        self.assertEqual([t["reason"] for t in res["account"]["trades"]], ["manual_close"],
                         "平仓本身仍然成立（撤单不等于不卖）")

    def test_frozen_qty_mismatch_does_not_touch_money(self):
        """账本里冻结的数量和现在的持仓对不上 → 只留 manual_close_stale，不动钱。"""
        t1 = T0 + H
        p, res = _run_pipe(prices=PRICES[:2],
                           closes={t1: {"AAAUSDT": {"px": 101.0, "qty": 1.0}}})  # 实际约 20 个
        self.assertEqual([t for t in res["account"]["trades"] if t["reason"] == "manual_close"], [],
                         "数量对不上时不许按冻结数量平出半笔仓")
        codes = [b["code"] for b in res["account"]["blocks"]]
        self.assertIn("manual_close_stale", codes)

    def test_eval_rows_says_no_position_after_manual_close(self):
        """平仓成功后 last_eval 的 has_position 必须是 False（ZCode seq622 P2）。

        以前 held 是 step 开头记的 True，平仓发生在拍尾后没回写 —— 页面会同时显示
        "持仓"（焦点卡）和"空仓"（账户区），要等下一根 K 线才自愈。
        """
        from tradeloupe import snapshot
        t1 = T0 + H
        p, res = _run_pipe(prices=PRICES[:2], closes={t1: {"AAAUSDT": {"px": 101.0}}})
        acc = res["account"]
        rows = snapshot.eval_rows(acc, acc.get("open_positions") or [])
        row = rows["AAAUSDT"]
        self.assertEqual(row["outcome"], "manual_close")
        self.assertFalse(row["has_position"], "平完就该是空仓，不能还写着持仓")
        self.assertEqual(row["action"], "已按你的指令手动平仓")

    def test_stale_close_is_reported_in_eval_rows(self):
        """数量对不上时，页面第 4 段要能读到"为什么没平"（不能只在 blocks 里）。"""
        from tradeloupe import snapshot
        t1 = T0 + H
        p, res = _run_pipe(prices=PRICES[:2],
                           closes={t1: {"AAAUSDT": {"px": 101.0, "qty": 1.0}}})
        acc = res["account"]
        rows = snapshot.eval_rows(acc, acc.get("open_positions") or [])
        row = rows["AAAUSDT"]
        self.assertEqual(row["outcome"], "manual_close_stale")
        self.assertEqual(row["risk_state"], "blocked")
        self.assertEqual(row["action"], "手动平仓没执行（账本数量对不上）")
        self.assertIn("对不上", row["risk_note"] or "")

    def test_frozen_qty_and_fee_are_the_only_source(self):
        """冻结的 qty/fee 必须成为成交行里的 qty/fees，不许再按现价重算（ZCode seq622 P2）。"""
        from tradeloupe import costs
        t1 = T0 + H
        frozen_fee = 0.5
        p, res = _run_pipe(prices=PRICES[:2],
                           closes={t1: {"AAAUSDT": {"px": 101.0, "fee": frozen_fee}}})
        t = [x for x in res["account"]["trades"] if x["reason"] == "manual_close"][0]
        self.assertAlmostEqual(t["fees"], t["entry_fee"] + frozen_fee,
                               msg="fees 必须用冻结费用，不能自己算 costs.fee(proceeds)")
        self.assertNotAlmostEqual(t["fees"], t["entry_fee"] + costs.fee(t["qty"] * 101.0),
                                  places=6)
        # net 与现金口径同源：net = 到手 - 投入，且 proceeds - fee - 投入 == net
        self.assertAlmostEqual(t["net"], t["qty"] * 101.0 - frozen_fee - (t["notional"] + t["entry_fee"]),
                               places=6)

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
        self.r._account = lambda: {"open_positions": [self._pos], "cash": 900.0,
                                   "last_ts": self.r._last_bar_ts()}
        self.r._manual_price = lambda sym: (101.0, "live_mid", 0.3)
        # 这个类只测接口层。真实 run 里"账本真的平了"由引擎重放决定，
        # 这里用桩代替那笔成交；引擎层的冻结 qty/fee 有单独的单测（下面 FrozenFeeTest）。
        self.r._manual_trade_in_account = lambda sym, ts: {"net": 1.6, "bars": 1,
                                                           "entry_px": 100.0}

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
        self.assertEqual(obj["px_source"], "live_mid")
        self.assertEqual(obj["basis"], "live_mid")
        # 一条事件都不许写
        self.assertEqual(self.r.store.manual_events(self.r._config_run_id()), [])

    def test_close_writes_once_and_is_idempotent(self):
        code, obj = self.r.trade_action({"symbol": "AAAUSDT", "confirm": True}, action="close")
        self.assertEqual(code, 200)
        self.assertTrue(obj["ok"])
        self.assertFalse(obj["duplicate"])
        run_id = self.r._config_run_id()
        rows = [e for e in self.r.store.manual_events(run_id) if e["kind"] == "close"]
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(rows[0]["px"], 101.0)
        self.assertEqual(rows[0]["symbol"], "AAAUSDT")
        # 再点一次：回同一次的结果，不写第二条
        code2, obj2 = self.r.trade_action({"symbol": "AAAUSDT", "confirm": True}, action="close")
        self.assertEqual(code2, 200)
        self.assertTrue(obj2["duplicate"])
        self.assertAlmostEqual(obj2["px"], 101.0)
        rows2 = [e for e in self.r.store.manual_events(run_id) if e["kind"] == "close"]
        self.assertEqual(len(rows2), 1)

    def test_preview_on_stale_account_writes_nothing(self):
        """账户停在上一拍时，预览要**只读**：回 409，账本一个字节都不写（ZCode seq622 P2）。

        以前 preview 会顺手 rebuild_state() → 写 fills/account_snap，于是"预览"把账动了。
        """
        fresh = self.r._account_bar_ts()
        self.r._account_bar_ts = lambda: fresh - 1     # 假装账户停在上一拍
        db = os.path.join(self.tmp, "live.db")
        import sqlite3
        def count_fills():
            c = sqlite3.connect(db)
            try:
                return c.execute("select count(*) from fills").fetchone()[0]
            finally:
                c.close()
        before = count_fills()
        code, obj = self.r.trade_action({"symbol": "AAAUSDT"}, action="preview")
        self.assertEqual(code, 409)
        self.assertIn("上一拍", obj["error"])
        self.assertEqual(count_fills(), before, "预览不许写账本")
        self.assertEqual(self.r.store.manual_events(self.r._config_run_id()), [])

    def test_close_reports_refusal_when_ledger_did_not_close(self):
        """落库成功但重放没平（数量对不上）时，接口要说"没平"，不能回 ok:true。"""
        self.r._manual_trade_in_account = lambda sym, ts: None
        self.r._manual_close_refusal = lambda sym: "手动平仓没执行：账本里冻结的数量和现在的持仓对不上"
        code, obj = self.r.trade_action({"symbol": "AAAUSDT", "confirm": True}, action="close")
        self.assertEqual(code, 409)
        self.assertFalse(obj["ok"])
        self.assertFalse(obj["closed"])
        self.assertIn("对不上", obj["error"])
        self.assertTrue(obj["rebuilt"])
        # 事件照留（可审计），但结论是"没平"
        rows = [e for e in self.r.store.manual_events(self.r._config_run_id()) if e["kind"] == "close"]
        self.assertEqual(len(rows), 1)

    def test_close_uses_user_note(self):
        """设计里允许用户写一句原因：body.note 要进账本，别总写默认那句。"""
        code, obj = self.r.trade_action({"symbol": "AAAUSDT", "confirm": True,
                                        "note": "到目标价了"}, action="close")
        self.assertEqual(code, 200)
        rows = [e for e in self.r.store.manual_events(self.r._config_run_id()) if e["kind"] == "close"]
        self.assertIn("到目标价了", rows[0]["note"])

    def test_close_without_position_is_409(self):
        self.r._account = lambda: {"open_positions": [], "cash": 1000.0,
                                   "last_ts": self.r._last_bar_ts()}
        code, obj = self.r.trade_action({"symbol": "AAAUSDT"}, action="preview")
        self.assertEqual(code, 409)
        self.assertIn("没有", obj["error"])
        code, obj = self.r.trade_action({"symbol": "AAAUSDT", "confirm": True}, action="close")
        self.assertEqual(code, 409)

    def test_close_without_symbol_is_400(self):
        code, obj = self.r.trade_action({}, action="close")
        self.assertEqual(code, 400)

    def test_close_without_confirm_is_400_and_writes_nothing(self):
        """服务端自己也要 confirm（不能只靠页面按两下）。"""
        code, obj = self.r.trade_action({"symbol": "AAAUSDT"}, action="close")
        self.assertEqual(code, 400)
        self.assertIn("confirm", obj["hint"])
        self.assertEqual(self.r.store.manual_events(self.r._config_run_id()), [],
                         "没确认就一条都不许写")

    def test_manual_price_three_states(self):
        """价源三态：live_mid / stale_mid / last_close（文案与账本 basis 一致）。"""
        class _Q:
            def __init__(self, items):
                self.items = items

            def snapshot(self):
                return {"items": self.items}

        import run as runner_mod
        del self.r._manual_price          # setUp 里塞了桩，这里要测真函数
        old = self.r.quotes
        try:
            self.r.quotes = _Q({"AAAUSDT": {"mid": 101.0, "age_s": 1.5}})
            self.assertEqual(self.r._manual_price("AAAUSDT")[1], "live_mid")
            self.r.quotes = _Q({"AAAUSDT": {"mid": 101.0, "age_s": 42.0}})
            px, basis, age = self.r._manual_price("AAAUSDT")
            self.assertEqual(basis, "stale_mid")
            self.assertAlmostEqual(px, 101.0)
            self.assertIn("停了", runner_mod._manual_price_note(basis, age))
            self.r.quotes = _Q({})
            px, basis, _ = self.r._manual_price("AAAUSDT")
            self.assertEqual(basis, "last_close")
            self.assertAlmostEqual(px, PRICES[-1][3])
        finally:
            self.r.quotes = old


if __name__ == "__main__":
    unittest.main()
