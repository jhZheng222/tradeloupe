"""v1.19 补丁批 2（ZCode 对 7d02deb/2f43224 的 P1/P2/P3 复检）的护栏测试。

盯四件事：
1. `equal` / `full` 两种定仓口径也要给出**这一单自己**的金额算式（不许串上一单的旧值）；
2. 同一根 4h K 线的第二次心跳不能把已经记下的成交擦掉（第 6 段不许闪一下就没）；
3. 大脑把 key 塞进 `diag` 也不能明文进 SQLite（脱敏优先，不另存一份未脱敏的）；
4. 规则手册里的心跳间隔跟着 `--poll` 走，改完参数规则缓存要作废。
"""
from __future__ import annotations

import collections
import json
import os
import sys
import threading
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import run  # noqa: E402
from tradeloupe import brain, cycle, engine, policy, rules, strategies  # noqa: E402
from tradeloupe.strategies.base import Decision  # noqa: E402

H4 = 4 * 3_600_000
T0 = 1_700_000_000_000


def _bars(n=150):
    out, px = [], 100.0
    for i in range(n):
        if i < 30:
            px *= 1.0
        elif i < 95:
            px *= 1.012
        else:
            px *= 0.982
        out.append({"ts": T0 + i * H4, "open": round(px, 6),
                    "high": round(px * 1.006, 6), "low": round(px * 0.994, 6),
                    "close": round(px, 6)})
    return out


def _pipe(sizing="equal"):
    p = dict(policy.DEFAULTS)
    p["sizing"] = sizing
    return engine.PortfolioPipeline({"AAAUSDT": _bars()},
                                    lambda: strategies.load("donchian_atr"),
                                    sizing=sizing, policy=p)


class EqualSizingBreakdown(unittest.TestCase):
    """P1-1：等额/全押路径过去不调 _plan_spend，算式是上一单的旧值甚至 None。"""

    def test_reserve_block_records_this_order_not_the_last(self):
        pipe = _pipe("equal")
        # 假装上一单留了个 risk 口径的旧算式：不修的话它会被原样挂到这一单上
        pipe._last_spend = {"sizing": "risk", "want": 999.0, "room_pos": 1.0,
                            "room_total": None, "room_open": None, "room_risk": None,
                            "room_cash": 1.0, "spend": 999.0, "binding": "want"}
        pipe._reserve_block("AAAUSDT", "buy", px=100.0, pb={"stop_distance": 5.0})
        bd = pipe._last_spend
        self.assertIsNotNone(bd, "等额第一单也必须有金额算式")
        self.assertEqual(bd["sizing"], "equal")
        self.assertEqual(bd["want"], round(pipe.budget, 2))
        self.assertEqual(bd["room_cash"], round(pipe.cash, 2))

    def test_two_symbols_do_not_share_one_breakdown(self):
        pipe = _pipe("equal")
        pipe._reserve_block("AAAUSDT", "buy", px=100.0, pb={"stop_distance": 5.0})
        first = dict(pipe._last_spend)
        pipe.cash = 123.45                     # 现金变了，第二单的算式必须跟着变
        pipe._reserve_block("BBBUSDT", "buy", px=100.0, pb={"stop_distance": 5.0})
        second = dict(pipe._last_spend)
        self.assertEqual(second["room_cash"], 123.45, "第二单不许沿用第一单的现金")
        self.assertNotEqual(first["room_cash"], second["room_cash"])
        self.assertLessEqual(second["spend"], second["room_cash"])

    def test_full_sizing_reports_cash(self):
        pipe = _pipe("full")
        pipe._reserve_block("AAAUSDT", "buy", px=100.0, pb={"stop_distance": 5.0})
        bd = pipe._last_spend
        self.assertEqual(bd["sizing"], "full")
        self.assertEqual(bd["spend"], round(pipe.cash, 2))
        self.assertEqual(bd["binding"], "cash")

    def test_risk_path_still_clears_stale_value(self):
        pipe = _pipe("risk")
        pipe._last_spend = {"sizing": "equal", "spend": 1.0}
        pipe._reserve_block("AAAUSDT", "buy", px=0.0, pb={"stop_distance": 5.0})
        # 坏价格：这一单没有算式（明确例外），但不能留着上一单的旧值
        self.assertIsNone(pipe._last_spend)

    def test_pending_buy_row_really_has_equal_breakdown(self):
        pipe = _pipe("equal")
        ts_all = sorted({b["ts"] for b in _bars()})
        hit = {}
        for ts in ts_all:
            pipe.step(ts)
            hit = {s: e for s, e in pipe.last_eval.items()
                   if e.get("outcome") == "pending_buy" and e.get("spend_breakdown")}
            if hit:
                break
        self.assertTrue(hit, "等额口径排上单的那一拍必须有金额算式")
        for e in hit.values():
            self.assertEqual(e["spend_breakdown"]["sizing"], "equal")


class SameBarExecuted(unittest.TestCase):
    """P1-2：同一拍第二次心跳把 executed 覆盖成 None，第 6 段成交就消失。"""

    def test_put_same_bar_keeps_executed(self):
        book = cycle.CycleBook()
        filled = {"AAAUSDT": {"kind": "fill", "text": "买入 @ 100", "ts": T0}}
        book.put({"bar_ts": T0, "executed": filled, "brain": None})
        book.put({"bar_ts": T0, "executed": {}, "brain": None})   # 60 秒后同拍再装一次
        self.assertEqual(book.get(T0)["executed"], filled)

    def test_put_new_bar_does_not_inherit_executed(self):
        book = cycle.CycleBook()
        book.put({"bar_ts": T0, "executed": {"A": {"kind": "fill", "text": "x"}}})
        book.put({"bar_ts": T0 + H4, "executed": {}, "brain": None})
        self.assertEqual(book.get(T0 + H4)["executed"], {})

    def _runner(self, bar):
        r = run.Runner.__new__(run.Runner)
        r._lock = threading.Lock()
        r._events = collections.deque(maxlen=400)
        r._event_seq = 0
        r._beat_executed = {}
        r._beat_executed_bar = None
        r._executed_by_bar = {}
        r._last_bar_ts = lambda: bar
        return r

    def test_drain_only_takes_this_bar(self):
        r = self._runner(T0)
        r._push_event("fill", "AAAUSDT", "买入 @ 100", {"qty": 1})
        self.assertEqual(r._drain_executed(T0 + H4), {}, "别的拍不该拿到这一拍的成交")
        got = r._drain_executed(T0)
        self.assertIn("AAAUSDT", got)

    def test_same_bar_second_heartbeat_still_has_it(self):
        r = self._runner(T0)
        r._push_event("fill", "AAAUSDT", "买入 @ 100", {})
        first = r._drain_executed(T0)
        self.assertIn("AAAUSDT", first)
        self.assertEqual(r._drain_executed(T0), {})       # 桶真的清空了
        r._push_event("fill", "BBBUSDT", "买入 @ 50", {})  # 同一拍又成交一笔
        again = r._drain_executed(T0)
        self.assertIn("BBBUSDT", again)

    def test_new_bar_archives_old_bucket(self):
        r = self._runner(T0)
        r._push_event("fill", "AAAUSDT", "买入 @ 100", {})
        r._last_bar_ts = lambda: T0 + H4                  # 换拍了
        r._push_event("fill", "BBBUSDT", "买入 @ 50", {})
        self.assertIn(T0, r._executed_by_bar, "换拍时上一拍的成交要留档")
        self.assertIn("AAAUSDT", r._executed_by_bar[T0])
        got = r._drain_executed(T0 + H4)
        self.assertIn("BBBUSDT", got)
        self.assertNotIn("AAAUSDT", got, "新一拍不许捡上一拍的成交")


class DiagRedaction(unittest.TestCase):
    """P2：diag 里夹带的 key 不许明文进 SQLite（脱敏优先口径）。"""

    def _brain(self):
        rows = []

        class Store:
            def put_brain_decisions(self, run_id, rs):
                rows.extend(rs)

        b = brain.Brain(mode="cmd", cmd="echo", store=Store(), run_id_fn=lambda: "run-1")
        return b, rows

    def test_diag_secrets_masked_before_sqlite(self):
        b, rows = self._brain()
        d = Decision(enter=True, stop_distance=5.0, reason="均线上方",
                     diag={"api_key": "sk-live-1", "access_key": "AKIA-2",
                           "private_key": "-----BEGIN", "session_id": "sess-3",
                           "ma20": 100.0, "ok": 1})
        b._persist(T0, {"AAAUSDT": d}, [], "ok", 12, None)
        self.assertEqual(len(rows), 1)
        diag = rows[0]["diag"]
        for k in ("api_key", "access_key", "private_key", "session_id"):
            self.assertEqual(diag[k], "***", "%s 没脱敏" % k)
        self.assertEqual(diag["ma20"], 100.0, "判断用的数字必须原样留着")
        blob = json.dumps(rows, ensure_ascii=False)
        for secret in ("sk-live-1", "AKIA-2", "BEGIN", "sess-3"):
            self.assertNotIn(secret, blob)

    def test_add_flag_survives_redaction(self):
        b, rows = self._brain()
        d = Decision(add=True, reason="加一点", diag={"token": "t"})
        b._persist(T0, {"AAAUSDT": d}, [], "ok", 5, None)
        diag = rows[0]["diag"]
        self.assertTrue(diag.get(brain.ADD_KEY), "加仓记号不能被脱敏弄丢")


class RulesPacing(unittest.TestCase):
    """P3：心跳间隔不许在手册里写死 60 秒。"""

    def test_poll_seconds_flows_into_pacing(self):
        v = rules.rules_view(policy.DEFAULTS, "regime_portfolio", poll_seconds=30)
        row = next(r for r in v["pacing"] if r["what"] == "心跳")
        self.assertIn("30 秒", row["when"])

    def test_default_when_not_given(self):
        v = rules.rules_view(policy.DEFAULTS, "regime_portfolio")
        row = next(r for r in v["pacing"] if r["what"] == "心跳")
        self.assertIn("--poll", row["when"])

    def test_saving_params_drops_rules_cache(self):
        with open(os.path.join(ROOT, "web", "template.html"), encoding="utf-8") as fh:
            src = fh.read()
        i = src.index("async function polSubmit")
        body = src[i:i + 3000]
        self.assertIn("RULES_CACHE = null", body,
                      "改完参数规则手册里的参数表就旧了，缓存必须作废")


class BeatMoneyAndLightNotes(unittest.TestCase):
    """P3：第 5 段的"上限按最近净值算"实时也要有；5 秒轮询的说明文不许停在旧值。"""

    def test_record_beat_money_carries_cap_note(self):
        with open(os.path.join(ROOT, "run.py"), encoding="utf-8") as fh:
            src = fh.read()
        i = src.index("def _record_beat")
        body = src[i:i + 2000]
        self.assertIn('"open_risk_cap_note"', body,
                      "实时 /api/cycle 的第 5 段靠这句，以前只有 light_view 带")

    def test_light_view_money_has_the_note(self):
        v = cycle.light_view(now=T0, cycles=3, new_bars=None, poll_seconds=30,
                             next_cycle_in_s=10, beat=None, brain_block=None,
                             account={"open_risk_cap": 500.0,
                                      "open_risk_cap_note": "上限按最近一拍净值算"},
                             scan=None, seq=1)
        self.assertEqual(v["money"]["open_risk_cap_note"], "上限按最近一拍净值算")

    def test_paint_light_updates_notes_too(self):
        with open(os.path.join(ROOT, "web", "template.html"), encoding="utf-8") as fh:
            src = fh.read()
        i = src.index("function paintLight(")
        body = src[i:src.index("function ", i + 10)]
        # patch6 起这一段抽到 paintMoney()（renderTop 结尾也要用它），一起看
        j = src.index("function paintMoney(")
        body += src[j:src.index("\nfunction ", j + 10)]
        # 只有这两句在报"这份价什么时候的"，必须跟着这五秒一起刷新；
        # 其余说明文不报时刻，保持 /api/state 那份更细的写法（别越刷越简陋）
        for note in ("topPosNote", "topFloatNote"):
            self.assertIn("'%s'" % note, body,
                          "5 秒轮询只刷数字不刷说明，会出现'数字新、说明旧'")
        self.assertNotIn("秒前", body.split("setText('topPosNote'")[1][:400],
                         "轮询写进去的说明文不许再报时刻")


if __name__ == "__main__":
    unittest.main()
