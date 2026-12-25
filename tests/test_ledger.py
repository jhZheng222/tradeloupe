"""账本测试：落库幂等、信号守恒、fills 重放对账。

这一组测的是"进程随时死，账本不会花"—— 新流程 v2 第 2、3、4 步的验收点。
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tradeloupe import engine, snapshot, store, strategies

DAY = 86_400_000
H4 = 4 * 3_600_000
T0 = 1_700_000_000_000


def _bars(shift=0, n=150):
    """横盘 → 突破 → 回落，够 donchian 进一次再出一次。shift 用来错开两个标的。"""
    out, px = [], 100.0
    for i in range(n):
        j = i - shift
        if j < 30:
            px *= 1.0
        elif j < 95:
            px *= 1.012
        else:
            px *= 0.982
        out.append({"ts": T0 + i * H4, "open": round(px, 6),
                    "high": round(px * 1.006, 6), "low": round(px * 0.994, 6),
                    "close": round(px, 6)})
    return out


def _bars_up(n=120):
    """只涨不跌：donchian 突破后一路持有到样本末尾（用来测 open_at_end）。"""
    out, px = [], 100.0
    for i in range(n):
        px *= 1.0 if i < 30 else 1.008
        out.append({"ts": T0 + i * H4, "open": round(px, 6),
                    "high": round(px * 1.004, 6), "low": round(px * 0.998, 6),
                    "close": round(px, 6)})
    return out


def _data():
    return {"AAAUSDT": _bars(0), "BBBUSDT": _bars(9)}


def _run(sizing="equal"):
    p = engine.PortfolioPipeline(_data(), lambda: strategies.load("donchian_atr"), sizing=sizing)
    return p.run()


class LedgerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.path = os.path.join(self.tmp, "t.db")

    def tearDown(self):
        for name in os.listdir(self.tmp):
            os.unlink(os.path.join(self.tmp, name))
        os.rmdir(self.tmp)

    def test_fills_two_rows_per_trade(self):
        r = _run()
        a = r["account"]
        self.assertGreater(len(a["trades"]), 0)
        st = store.Store(self.path)
        st.append_ledger(a["trades"], a["equity"][-1], a["signals"], a["blocks"],
                         run_id="r1")
        n = st.ledger_summary("r1")["fills"]
        st.close()
        self.assertEqual(n, len(a["trades"]) * 2)

    def test_append_twice_is_idempotent(self):
        """同一份结果落两次库，行数不涨 —— 重启重算不会重复记账。"""
        r = _run()
        a = r["account"]
        st = store.Store(self.path)
        n1 = st.append_ledger(a["trades"], a["equity"][-1], a["signals"], a["blocks"],
                              run_id="r1")
        first = st.ledger_summary("r1")
        n2 = st.append_ledger(a["trades"], a["equity"][-1], a["signals"], a["blocks"],
                              run_id="r1", open_positions=a.get("open"))
        second = st.ledger_summary("r1")
        snaps = st.conn.execute("SELECT COUNT(*) AS c FROM account_snap"
                                " WHERE run_id='r1'").fetchone()["c"]
        st.close()
        # 成交行数不能涨 —— 这才是"重启重算不重复记账"。
        # account_snap 是"账户此刻长什么样"，同一拍覆盖，行数只能是 1。
        self.assertEqual(first["fills"], second["fills"])
        self.assertEqual(snaps, 1)
        # 返回值是"真正新写入的行数"：第一遍 > 0，第二遍必须是 0。
        self.assertGreater(n1, 0)
        self.assertEqual(n2, 0)

    def test_signal_conservation_in_db(self):
        """signals 表里每一条都有结局：filled / rejected / lost_slot，不留 new。"""
        r = _run(sizing="full")
        a = r["account"]
        self.assertGreater(len(a["blocks"]), 0)
        st = store.Store(self.path)
        st.append_ledger(a["trades"], a["equity"][-1], a["signals"], a["blocks"],
                         run_id="r1")
        by_state = st.ledger_summary("r1")["signals"]
        st.close()
        self.assertNotIn("new", by_state)
        self.assertEqual(by_state.get("filled", 0), len(a["trades"]))
        self.assertEqual(sum(v for k, v in by_state.items() if k != "filled"),
                         len(a["blocks"]))

    def test_reconcile_matches(self):
        """把 fills 重放一遍，现金要跟 Pipeline 算出来的一致到分。"""
        r = _run()
        a = r["account"]
        st = store.Store(self.path)
        st.append_ledger(a["trades"], a["equity"][-1], a["signals"], a["blocks"],
                         run_id="r1")
        rep = st.reconcile(a["initial"], a["final"], a["equity"][-1], "r1")
        st.close()
        self.assertTrue(rep["ok"], rep["diff"])
        self.assertLess(abs(rep["items"][0][1] - rep["items"][1][1]), 0.01)

    def test_reconcile_catches_missing_fill(self):
        """删掉一笔卖出，对账必须报错 —— 对账本身不能是摆设。"""
        r = _run()
        a = r["account"]
        st = store.Store(self.path)
        st.append_ledger(a["trades"], a["equity"][-1], a["signals"], a["blocks"],
                         run_id="r1")
        st.conn.execute("DELETE FROM fills WHERE rowid IN"
                        " (SELECT rowid FROM fills WHERE side='sell' AND run_id='r1' LIMIT 1)")
        st.conn.commit()
        rep = st.reconcile(a["initial"], a["final"], a["equity"][-1], "r1")
        st.close()
        self.assertFalse(rep["ok"])

    def test_snap_keeps_cash_and_position_mark(self):
        """账户快照要存现金，否则"账户停在哪"只能看到净值看不到现金。"""
        r = _run()
        a = r["account"]
        st = store.Store(self.path)
        st.append_ledger(a["trades"], a["equity"][-1], a["signals"], a["blocks"],
                         run_id="r1")
        row = st.conn.execute("SELECT cash, equity, in_pos FROM account_snap"
                              " WHERE run_id='r1' ORDER BY ts DESC LIMIT 1").fetchone()
        st.close()
        self.assertAlmostEqual(row["equity"], a["final"], places=2)
        self.assertGreater(row["cash"], 0)

    def test_open_at_end_is_not_a_fill(self):
        """样本末尾的"按收盘价估个值"不是成交，绝不能写进账本。

        写成成交的后果：持仓每跨一根新 K 线就多一条同仓位的卖单，旧那条还留着，
        重放出来的现金一路虚高 —— 页面上的对账会永久亮红，而且越算越红。
        """
        bars = {"AAAUSDT": _bars_up(120)}
        p = engine.PortfolioPipeline(bars, lambda: strategies.load("donchian_atr"),
                                     sizing="full")
        a = p.run()["account"]
        self.assertTrue(a["open_at_end"], "这组数据要停在持仓上才测得到")
        self.assertTrue(any(t["reason"] == "open_at_end" for t in a["trades"]))
        st = store.Store(self.path)
        st.append_ledger(a["trades"], a["equity"][-1], a["signals"], a["blocks"],
                         run_id="r1", open_positions=a.get("open"))
        n = st.ledger_summary("r1")["fills"]
        closed = [t for t in a["trades"] if t["reason"] != "open_at_end"]
        st.close()
        # 已平仓：一买一卖两行；只剩持仓：只记买入那一条腿（绝不伪造卖出）
        self.assertEqual(n, len(closed) * 2 + len(a["open"]))

    def test_open_at_end_does_not_break_reconcile(self):
        """持仓跨 bar 重算多次，账本不涨、现金仍然对得上。"""
        st = store.Store(self.path)
        prev = 0
        for n in (100, 110, 118):
            bars = {"AAAUSDT": _bars_up(n)}
            a = engine.PortfolioPipeline(bars, lambda: strategies.load("donchian_atr"),
                                         sizing="full").run()["account"]
            st.append_ledger(a["trades"], a["equity"][-1], a["signals"], a["blocks"],
                             run_id="r1", open_positions=a.get("open"))
            info = st.ledger_summary("r1")
            rep = st.reconcile(a["initial"], a["equity"][-1]["cash"],
                               a["equity"][-1], "r1")
            self.assertTrue(rep["ok"], "n=%d: %s" % (n, rep["diff"]))
            self.assertGreaterEqual(info["fills"], prev, "账本只能长不能短")
            prev = info["fills"]
        st.close()

    def test_run_id_isolates_configs(self):
        """换配置换一本账：旧 fills 不参与新账的重放，否则永久亮红且自愈不了。"""
        st = store.Store(self.path)
        a = _run()["account"]
        st.append_ledger(a["trades"], a["equity"][-1], a["signals"], a["blocks"],
                         run_id="r1")
        # 另一套配置（换标的）算出来的账，起点一样但成交不同
        other = engine.PortfolioPipeline({"CCCUSDT": _bars(3)},
                                         lambda: strategies.load("donchian_atr"),
                                         sizing="full").run()["account"]
        st.append_ledger(other["trades"], other["equity"][-1], other["signals"],
                         other["blocks"], run_id="r2")
        rep = st.reconcile(other["initial"], other["equity"][-1]["cash"],
                           other["equity"][-1], "r2")
        st.close()
        self.assertTrue(rep["ok"], rep["diff"])

    def test_restart_reads_last_snap(self):
        """重启后能从库里读到"上一次停在哪"，不是从 10,000 重新开始。"""
        r = _run()
        a = r["account"]
        st = store.Store(self.path)
        st.append_ledger(a["trades"], a["equity"][-1], a["signals"], a["blocks"],
                         run_id="r1")
        st.close()
        st2 = store.Store(self.path)          # 模拟重启：同一个库重新打开
        s = st2.ledger_summary("r1")
        st2.close()
        self.assertIsNotNone(s["last_snap_ts"])
        self.assertEqual(s["last_snap_ts"], a["equity"][-1]["ts"])
        self.assertAlmostEqual(s["last_equity"], a["final"], places=2)

    def test_open_position_shows_in_holding_and_snap(self):
        """末尾还有仓时，holding / 快照 in_pos / open 三处必须是同一件事。

        v1.5 第一次改的时候把末拍 equity 行的 in_pos/symbols 清空了，
        结果账户卡显示"0 个标的有仓"，而 open_at_end=True、open 里明明有仓位。
        """
        # 截断到"刚好还拿着"的那一拍：donchian 在这里会留着仓位
        data = _data()
        cut = None
        for n in range(60, len(list(data.values())[0]) + 1):
            sub = {k: v[:n] for k, v in data.items()}
            res = engine.run_portfolio(sub, lambda: strategies.load("donchian_atr"),
                                       sizing="equal")
            if res["account"]["open_at_end"]:
                cut = (sub, res)
                break
        self.assertIsNotNone(cut, "样本里找不到末尾持仓的切片，测试前提失效")
        sub, res = cut
        a = res["account"]
        held = sorted({p["symbol"] for p in a["open"]})
        self.assertTrue(held)
        self.assertTrue(a["equity"][-1]["in_pos"])
        self.assertEqual(sorted(a["equity"][-1]["symbols"]), held)
        pay = snapshot.build_payload(sub, "donchian_atr", sizing="equal")
        self.assertEqual(sorted(pay["account"]["holding"]), held)

    def test_signal_state_mapping(self):
        """state 三值：规则拦 rejected / 没抢到 lost_slot / 订单没成立 cancelled。

        ZCode 指出：no_bar / duplicate 只写在 code 里，state 里根本没有 cancelled。
        这条把四种拦截码 → state 的映射钉死，以后谁加拦截码就得选一边。
        """
        st = store.Store(self.path)
        sigs = [{"id": "s%d" % i, "ts": i, "symbol": "AAAUSDT", "reason": "r"}
                for i in range(1, 5)]
        blocks = [{"signal_id": "s1", "code": "already_in_position"},
                  {"signal_id": "s2", "code": "slot_taken"},
                  {"signal_id": "s3", "code": "no_bar"},
                  {"signal_id": "s4", "code": "unfilled"}]
        st.append_ledger([], {"ts": 4, "equity": 1.0, "cash": 1.0,
                              "in_pos": 0, "symbols": []}, sigs, blocks, run_id="r1")
        cnt = st.ledger_summary("r1")["signals"]
        st.close()
        self.assertEqual(cnt, {"rejected": 1, "lost_slot": 1, "cancelled": 2})

    def test_signal_count_matches_signals_table(self):
        """库里 state 计数之和 == pipeline 出的信号数，一条都不能丢。"""
        a = _run(sizing="full")["account"]
        st = store.Store(self.path)
        st.append_ledger(a["trades"], a["equity"][-1], a["signals"], a["blocks"],
                         run_id="r1")
        cnt = st.ledger_summary("r1")["signals"]
        st.close()
        self.assertEqual(sum(cnt.values()), len(a["signals"]))
        self.assertEqual(cnt.get("filled", 0),
                         sum(1 for t in a["trades"] if t.get("reason") != "open_at_end"))

    def test_reconcile_flags_snap_ts_mismatch(self):
        """库里末拍 ts 和重算末拍不是同一拍 → 必须 ok=False，不能只写 diff 还亮绿。"""
        a = _run()["account"]
        st = store.Store(self.path)
        st.append_ledger(a["trades"], {"ts": 1, "cash": a["equity"][-1]["cash"],
                                       "equity": a["final"], "in_pos": False,
                                       "symbols": [], "sizing": "equal"},
                         a["signals"], a["blocks"], run_id="r1")
        rep = st.reconcile(a["initial"], a["equity"][-1]["cash"],
                           a["equity"][-1], "r1")
        st.close()
        self.assertFalse(rep["ok"], rep)
        self.assertTrue(any("末拍 ts" in x for x in rep["diff"]), rep["diff"])

    def test_reconcile_flags_missing_snap(self):
        """库里有 fills 但没有账户快照 → 也不能算对上了。"""
        a = _run()["account"]
        st = store.Store(self.path)
        st.append_ledger(a["trades"], None, a["signals"], a["blocks"], run_id="r1")
        rep = st.reconcile(a["initial"], a["equity"][-1]["cash"],
                           a["equity"][-1], "r1")
        st.close()
        self.assertFalse(rep["ok"], rep)
        self.assertTrue(any("没有这个 run 的账户快照" in x for x in rep["diff"]), rep["diff"])

    def test_block_state_table_covers_every_code(self):
        """拦截码 → 终态一张表覆盖全部 code；未知码在 append_ledger 里直接报错。"""
        from tradeloupe import engine as eng
        codes = set(eng.BLOCK_TEXT) | set(eng.PIPELINE_BLOCK_TEXT)
        self.assertEqual(codes - set(store._BLOCK_STATE), set())

        st = store.Store(self.path)
        sigs = [{"id": "s1", "ts": 1, "symbol": "AAAUSDT", "reason": "r"}]
        with self.assertRaises(ValueError):
            st.append_ledger([], {"ts": 1, "equity": 1.0, "cash": 1.0,
                                  "in_pos": 0, "symbols": []}, sigs,
                             [{"signal_id": "s1", "code": "made_up_code"}], run_id="r1")
        # 整段事务回滚：快照、信号一条都不留
        self.assertEqual(st.ledger_summary("r1")["signals"], {})
        self.assertIsNone(st.ledger_summary("r1")["last_snap_ts"])
        st.close()

    def test_signal_cannot_be_both_filled_and_blocked(self):
        """同一个信号既在成交里又在拦截里 → 结果自相矛盾，报错并回滚。"""
        st = store.Store(self.path)
        sigs = [{"id": "s1", "ts": 1, "symbol": "AAAUSDT", "reason": "r"}]
        with self.assertRaises(ValueError):
            st.append_ledger([{"signal_id": "s1"}], {"ts": 1, "equity": 1.0,
                             "cash": 1.0, "in_pos": 0, "symbols": []}, sigs,
                             [{"signal_id": "s1", "code": "slot_taken"}], run_id="r1")
        self.assertEqual(st.ledger_summary("r1")["signals"], {})
        st.close()


class _BuyOnLast:
    """只在最后一根出买信号 —— 逼出"还挂着没成交"的那张单。"""
    name = "buy_on_last"
    label = "测试用"

    def __init__(self, n):
        self.n = n

    def prepare(self, bars):
        return {}

    def warmup(self):
        return 0

    def on_bar(self, bars, i, has_position, cache):
        from tradeloupe.strategies.base import Decision
        if not has_position and i == self.n - 1:
            return Decision(enter=True, stop_distance=5.0, reason="最后一根买",
                            diag={"upper": bars[i]["close"], "atr": 0.1})
        return Decision(reason="等", diag={"upper": None, "atr": 0.1})


class PendingAtEndTest(unittest.TestCase):
    """ZCode 指出的边界：最后一根出信号 → 这单等不到下一根开盘，必须有结局。

    不补的话 signals 里会留一条 state='new'，
    "filled + rejected + lost_slot + cancelled" 比信号数少 1，守恒和分类同时错。
    """

    def test_last_bar_signal_gets_pending_at_end(self):
        bars = [{"ts": i * 1000, "open": 100.0 + i, "high": 101.0 + i,
                 "low": 99.0 + i, "close": 100.5 + i} for i in range(5)]
        res = engine.run_portfolio({"AAAUSDT": bars},
                                   lambda: _BuyOnLast(5), sizing="equal")
        a = res["account"]
        self.assertEqual(len(a["signals"]), 1)
        self.assertEqual(len(a["trades"]), 0)
        codes = [b["code"] for b in a["blocks"]]
        self.assertEqual(codes, ["pending_at_end"])
        self.assertEqual(a["blocks"][0]["signal_id"], a["signals"][0]["id"])

    def test_pending_at_end_lands_as_cancelled(self):
        bars = [{"ts": i * 1000, "open": 100.0 + i, "high": 101.0 + i,
                 "low": 99.0 + i, "close": 100.5 + i} for i in range(5)]
        a = engine.run_portfolio({"AAAUSDT": bars},
                                 lambda: _BuyOnLast(5), sizing="equal")["account"]
        st = store.Store(tempfile.mktemp(suffix=".db"))
        st.append_ledger(a["trades"], a["equity"][-1], a["signals"], a["blocks"],
                         run_id="r1")
        cnt = st.ledger_summary("r1")["signals"]
        st.close()
        self.assertEqual(cnt, {"cancelled": 1})     # 不留 new

    def test_pending_at_end_then_filled_on_next_bar(self):
        """末根信号上一拍落成 cancelled，下一根 K 线到来成交后必须改判 filled。

        旧写法 `UPDATE ... WHERE state='new'` 会把 cancelled 钉死：
        库里同时出现"信号已取消"和"同一 signal_id 有买卖成交"。
        """
        bars5 = [{"ts": i * 1000, "open": 100.0 + i, "high": 101.0 + i,
                  "low": 99.0 + i, "close": 100.5 + i} for i in range(5)]
        st = store.Store(tempfile.mktemp(suffix=".db"))
        a = engine.run_portfolio({"AAAUSDT": bars5},
                                 lambda: _BuyOnLast(5), sizing="equal")["account"]
        st.append_ledger(a["trades"], a["equity"][-1], a["signals"], a["blocks"],
                         run_id="r1")
        self.assertEqual(st.ledger_summary("r1")["signals"], {"cancelled": 1})

        # 第 6 根 K 线到来：第 5 根开盘成交，持仓到末尾
        bars6 = bars5 + [{"ts": 5 * 1000, "open": 105.0, "high": 106.0,
                          "low": 104.0, "close": 105.5}]
        a = engine.run_portfolio({"AAAUSDT": bars6},
                                 lambda: _BuyOnLast(5), sizing="equal")["account"]
        st.append_ledger(a["trades"], a["equity"][-1], a["signals"], a["blocks"],
                         run_id="r1", open_positions=a.get("open"))
        info = st.ledger_summary("r1")
        row = st.conn.execute("SELECT state, code, text FROM signals"
                              " WHERE run_id='r1' AND id=1").fetchone()
        st.close()
        self.assertEqual(info["signals"], {"filled": 1}, "cancelled 必须能改判 filled")
        self.assertEqual(row["state"], "filled")
        self.assertIsNone(row["code"])
        self.assertIsNone(row["text"])
        self.assertGreaterEqual(info["fills"], 1, "成交了就该有买入腿")


if __name__ == "__main__":
    unittest.main()
