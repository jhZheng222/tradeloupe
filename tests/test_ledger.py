"""账本测试：落库幂等、信号守恒、fills 重放对账。

这一组测的是"进程随时死，账本不会花"—— 新流程 v2 第 2、3、4 步的验收点。
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tradeloupe import engine, store, strategies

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
        st.append_ledger(a["trades"], a["equity"][-1], a["signals"], a["blocks"])
        n = st.ledger_summary()["fills"]
        st.close()
        self.assertEqual(n, len(a["trades"]) * 2)

    def test_append_twice_is_idempotent(self):
        """同一份结果落两次库，行数不涨 —— 重启重算不会重复记账。"""
        r = _run()
        a = r["account"]
        st = store.Store(self.path)
        st.append_ledger(a["trades"], a["equity"][-1], a["signals"], a["blocks"])
        first = st.ledger_summary()
        again = st.append_ledger(a["trades"], a["equity"][-1], a["signals"], a["blocks"])
        second = st.ledger_summary()
        st.close()
        self.assertEqual(again, 0)
        self.assertEqual(first["fills"], second["fills"])

    def test_signal_conservation_in_db(self):
        """signals 表里每一条都有结局：filled / rejected / lost_slot，不留 new。"""
        r = _run(sizing="full")
        a = r["account"]
        self.assertGreater(len(a["blocks"]), 0)
        st = store.Store(self.path)
        st.append_ledger(a["trades"], a["equity"][-1], a["signals"], a["blocks"])
        by_state = st.ledger_summary()["signals"]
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
        st.append_ledger(a["trades"], a["equity"][-1], a["signals"], a["blocks"])
        rep = st.reconcile(a["initial"], a["final"], a["equity"][-1])
        st.close()
        self.assertTrue(rep["ok"], rep["diff"])
        self.assertLess(abs(rep["items"][0][1] - rep["items"][1][1]), 0.01)

    def test_reconcile_catches_missing_fill(self):
        """删掉一笔卖出，对账必须报错 —— 对账本身不能是摆设。"""
        r = _run()
        a = r["account"]
        st = store.Store(self.path)
        st.append_ledger(a["trades"], a["equity"][-1], a["signals"], a["blocks"])
        st.conn.execute("DELETE FROM fills WHERE rowid IN"
                        " (SELECT rowid FROM fills WHERE side='sell' LIMIT 1)")
        st.conn.commit()
        rep = st.reconcile(a["initial"], a["final"], a["equity"][-1])
        st.close()
        self.assertFalse(rep["ok"])

    def test_snap_keeps_cash_and_position_mark(self):
        """账户快照要存现金，否则"账户停在哪"只能看到净值看不到现金。"""
        r = _run()
        a = r["account"]
        st = store.Store(self.path)
        st.append_ledger(a["trades"], a["equity"][-1], a["signals"], a["blocks"])
        row = st.conn.execute("SELECT cash, equity, in_pos FROM account_snap"
                              " ORDER BY ts DESC LIMIT 1").fetchone()
        st.close()
        self.assertAlmostEqual(row["equity"], a["final"], places=2)
        self.assertGreater(row["cash"], 0)

    def test_restart_reads_last_snap(self):
        """重启后能从库里读到"上一次停在哪"，不是从 10,000 重新开始。"""
        r = _run()
        a = r["account"]
        st = store.Store(self.path)
        st.append_ledger(a["trades"], a["equity"][-1], a["signals"], a["blocks"])
        st.close()
        st2 = store.Store(self.path)          # 模拟重启：同一个库重新打开
        s = st2.ledger_summary()
        st2.close()
        self.assertIsNotNone(s["last_snap_ts"])
        self.assertEqual(s["last_snap_ts"], a["equity"][-1]["ts"])
        self.assertAlmostEqual(s["last_equity"], a["final"], places=2)


if __name__ == "__main__":
    unittest.main()
