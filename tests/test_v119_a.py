"""v1.19 A 档测试：金额算式（spend_breakdown）+ /api/light 轻量字段 + warmup 来源。

这一组盯三件事：

1. 页面「这一拍」第 5b 段念的六项数值与瓶颈项，必须是**引擎这一拍的算式**，
   而且 spend 真等于六项取最小 —— 不允许页面自己再算一遍（两套账）。
2. /api/light 要能把顶栏每一个数都给全（含持仓市值、上限、已平数），否则
   5 秒轮询只能刷一半，剩下一半还要靠 1 MB 的 /api/state。
3. 启动时对最新根补问的那一次标 `warmup`，不再冒充心跳那一拍（leader seq505）。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tradeloupe import brain, cycle, engine, policy, snapshot, strategies

H4 = 4 * 3_600_000
T0 = 1_700_000_000_000


def _bars(shift=0, n=150):
    """横盘 → 突破 → 回落：够 donchian 进一次、再出一次（同 test_ledger）。"""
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


SIX = ("want", "room_pos", "room_total", "room_open", "room_risk", "room_cash")


class SpendBreakdownTest(unittest.TestCase):
    def _walk_until_pending(self, pipe):
        """一拍拍喂进去，停在"真的排了下一根开盘的买单"那一拍。

        跑完整段会看到"已平仓 + idle"，金额算式只在排单那一拍存在，
        所以这里要停在那一拍取 last_eval（不是拿最后一份快照冒充）。
        """
        ts_all = sorted({b["ts"] for bars in _data().values() for b in bars})
        for ts in ts_all:
            pipe.step(ts)
            hits = {s: e for s, e in pipe.last_eval.items()
                    if e.get("spend_breakdown") and e.get("outcome") == "pending_buy"}
            if hits:
                return hits
        return {}

    def _run(self, **pol):
        p = dict(policy.DEFAULTS)
        p.update(pol)
        pipe = engine.PortfolioPipeline(_data(), lambda: strategies.load("donchian_atr"),
                                        sizing="risk", policy=p)
        return pipe, self._walk_until_pending(pipe)

    def _with_bd(self, last_eval):
        return {s: e for s, e in last_eval.items() if e.get("spend_breakdown")}

    def test_pending_buy_has_breakdown_with_six_numbers(self):
        _pipe, le = self._run()
        rows = self._with_bd(le)
        self.assertTrue(rows, "至少有一个标的排上了单，应该带着金额算式")
        for sym, e in rows.items():
            bd = e["spend_breakdown"]
            for k in SIX:
                self.assertIn(k, bd, "%s 缺 %s" % (sym, k))
            self.assertEqual(bd["sizing"], "risk")
            self.assertIn(bd["binding"], SIX)
            cands = [bd[k] for k in SIX if bd[k] is not None]
            self.assertAlmostEqual(bd["spend"], min(cands), places=2)

    def test_binding_names_the_smallest_item(self):
        _pipe, le = self._run()
        rows = self._with_bd(le)
        self.assertTrue(rows)
        for sym, e in rows.items():
            bd = e["spend_breakdown"]
            # 瓶颈项的值必须等于 spend（页面写"瓶颈：X"时用户能对上数字）
            self.assertAlmostEqual(bd[bd["binding"]], bd["spend"], places=2,
                                   msg="%s 的 binding=%s 对不上 spend" % (sym, bd["binding"]))

    def test_tight_open_risk_cap_binds_room_open(self):
        # 组合风险上限压到 0.5%、单仓/敞口放宽到不会先卡住：
        # 1% 的单笔预算只该被 room_open 压小 —— 这时瓶颈必须是它（而不是笼统"太小了"）。
        _pipe, le = self._run(max_open_risk_pct=0.5, max_position_pct=80.0,
                              max_total_exposure_pct=90.0)
        rows = self._with_bd(le)
        self.assertTrue(rows, "缩小的单仍应排上（不是整单拒绝）")
        binds = {e["spend_breakdown"]["binding"] for e in rows.values()}
        self.assertIn("room_open", binds)

    def test_equal_sizing_also_reports(self):
        p = dict(policy.DEFAULTS)
        p["sizing"] = "equal"
        pipe = engine.PortfolioPipeline(_data(), lambda: strategies.load("donchian_atr"),
                                        sizing="equal", policy=p)
        rows = self._walk_until_pending(pipe)
        self.assertTrue(rows)
        for e in rows.values():
            self.assertEqual(e["spend_breakdown"]["sizing"], "equal")

    def test_no_order_no_breakdown(self):
        # always_flat 从不下单：每拍都没有金额算式，页面就该写"这一拍没排单"
        pipe = engine.PortfolioPipeline(_data(), lambda: strategies.load("always_flat"),
                                        sizing="risk", policy=policy.DEFAULTS)
        out = pipe.run()
        le = (out.get("account") or {}).get("last_eval") or {}
        self.assertEqual(self._with_bd(le), {})


class BreakdownThroughPageTest(unittest.TestCase):
    """eval_rows → build_entry → cycle_view 一路都得带着，页面才拿得到。"""

    def test_eval_rows_passes_breakdown(self):
        bd = {"sizing": "risk", "want": 1000.0, "room_pos": 2000.0, "room_total": 8000.0,
              "room_open": 4000.0, "room_risk": None, "room_cash": 9000.0,
              "spend": 1000.0, "binding": "want"}

        class _D:
            enter = True
            add = False
            exit = False
            reason = "突破"
            trailing_stop = None
            diag = {}

        acc = {"last_eval": {"AAAUSDT": {"ts": T0, "close": 100.0, "decision": _D(),
                                         "held": False, "ok": True, "outcome": "pending_buy",
                                         "spend_breakdown": bd}}}
        rows = snapshot.eval_rows(acc, [])
        self.assertEqual(rows["AAAUSDT"]["spend_breakdown"], bd)

    def test_build_entry_carries_breakdown(self):
        bd = {"sizing": "risk", "want": 1000.0, "room_pos": None, "room_total": None,
              "room_open": None, "room_risk": None, "room_cash": 9000.0,
              "spend": 1000.0, "binding": "want"}
        entry = cycle.build_entry(T0, 1, T0, 0, None,
                                  {"AAAUSDT": {"action": "下一根开盘买入",
                                               "spend_breakdown": bd}}, None)
        self.assertEqual(entry["symbols"]["AAAUSDT"]["spend_breakdown"], bd)
        book = cycle.CycleBook()
        book.put(entry)
        view = cycle.cycle_view(book)
        self.assertEqual(view["symbols"][0]["spend_breakdown"]["binding"], "want")


class ExecutedThroughBeatTest(unittest.TestCase):
    """成交明细（价/量/费/净额/信号号）要能进档案件，页面第 6 段才念得出数字。"""

    def test_build_entry_keeps_executed_data_and_history(self):
        executed = {"AAAUSDT": {
            "kind": "exit", "text": "模拟卖出", "ts": T0 + 10,
            "data": {"exit_px": 120.5, "qty": 19.5, "proceeds": 2349.75, "fee": 2.35,
                     "net": 349.75, "net_pct": 0.1748, "bars": 65,
                     "reason": "atr_stop", "reason_text": "触发止损", "signal_id": 7},
            "all": [
                {"kind": "fill", "text": "模拟买入", "ts": T0,
                 "data": {"entry_px": 102.43, "qty": 19.5, "spend": 2000.0,
                          "fee": 2.0, "signal_id": 7}},
                {"kind": "exit", "text": "模拟卖出", "ts": T0 + 10,
                 "data": {"exit_px": 120.5, "net": 349.75, "signal_id": 7}},
            ]}}
        entry = cycle.build_entry(T0, 3, T0, 0, None,
                                  {"AAAUSDT": {"action": "下一根开盘卖出"}},
                                  executed)
        ex = entry["symbols"]["AAAUSDT"]["executed"]
        self.assertEqual(ex["kind"], "exit")
        self.assertEqual(ex["data"]["signal_id"], 7)
        self.assertEqual([x["kind"] for x in ex["all"]], ["fill", "exit"])
        # 同一标的先买后卖两条都留着 —— 只剩"卖出"会把买入从这一拍抹掉
        self.assertEqual(ex["all"][0]["data"]["entry_px"], 102.43)


class LightMoneyTest(unittest.TestCase):
    def _view(self):
        acc = {"equity_now": 10061.93, "final": 9900.0, "cash": 2000.0,
               "positions_value": 8061.93, "unrealized_pnl": 61.93,
               "realized_pnl": -12.5, "realized_count": 3, "realized_wins": 1,
               "realized_losses": 2, "initial": 10000.0,
               "open_positions": [{"symbol": "AAAUSDT"}],
               "open_risk_parts": {"held": 300.0, "pending": 58.81, "total": 358.81},
               "open_risk_cap": 500.0}
        return cycle.light_view(now=T0, cycles=7, new_bars=0, poll_seconds=60,
                                next_cycle_in_s=42, beat={"bar_ts": T0, "cycle": 7,
                                                          "new_bars": 0},
                                brain_block={"enabled": True, "state": "ok",
                                             "request": {"bytes": 53781, "version": 2}},
                                account=acc, scan={"text": "第 7 拍", "bars": 10}, seq=99)

    def test_all_top_bar_numbers_are_server_side(self):
        m = self._view()["money"]
        for k in ("equity", "cash", "positions_value", "unrealized", "realized",
                  "open_risk", "open_risk_held", "open_risk_pending", "open_risk_cap",
                  "realized_count", "realized_wins", "realized_losses", "initial"):
            self.assertIn(k, m, "顶栏要显示的数都得由服务端给：缺 %s" % k)
        self.assertAlmostEqual(m["positions_value"] + m["cash"], m["equity"], places=2)

    def test_light_stays_small(self):
        v = self._view()
        self.assertLess(cycle.light_bytes(v), 4 * 1024,
                        "/api/light 是 5 秒轮询用的，不能长成 /api/state")
        # 明细与原文一律不进轻量态
        blob = json.dumps(v, ensure_ascii=False)
        self.assertNotIn("answer", blob)
        self.assertNotIn("spend_breakdown", blob)


class WarmupSourceTest(unittest.TestCase):
    def test_startup_ask_is_warmup_then_live(self):
        sess = brain.BrainSession()
        sess.bars = {"AAAUSDT": [{"ts": T0}, {"ts": T0 + H4}]}
        newest = T0 + H4
        self.assertEqual(sess.source_for(newest), "warmup",
                         "启动时对最新根的那一次是补问，不是心跳那一拍")
        self.assertEqual(sess.source_for(T0), "replay")
        sess.live_started = True
        self.assertEqual(sess.source_for(newest), "live")
        self.assertEqual(sess.source_for(T0), "replay")

    def test_cycle_view_notes_warmup_call(self):
        tmp = tempfile.mkdtemp()
        path = os.path.join(tmp, "brain_raw.jsonl")
        entry = cycle.build_entry(T0, 1, T0, 0,
                                  {"enabled": True, "state": "ok", "request_id": "r1",
                                   "request": {"as_of": T0, "symbols": 1}, "answer": "x"},
                                  {"AAAUSDT": {"action": "不动手"}}, None)
        cycle.append_raw(path, {"bar_ts": T0, "request_id": "r1", "ts": T0,
                                "status": "ok", "source": "warmup",
                                "answer_raw": "下一根开盘买入 AAAUSDT",
                                "answer_truncated": False})
        book = cycle.CycleBook()
        book.put(entry)
        view = cycle.cycle_view(book, T0, raw_path=path)
        self.assertEqual(view["brain"]["answer_call"], "warmup")
        joined = " ".join(view.get("notes") or [])
        self.assertIn("启动时补问", joined)


class TemplateTest(unittest.TestCase):
    """模板是唯一渲染路径：5b 段与 5 秒轻量轮询都得真的在里面。"""

    def setUp(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "web", "template.html"), encoding="utf-8") as fh:
            self.tpl = fh.read()

    def test_light_polling_wired(self):
        self.assertIn("/api/light", self.tpl)
        self.assertIn("function pollLight", self.tpl)
        self.assertIn("setInterval(pollLight, 5000)", self.tpl)

    def test_no_duplicate_top_level_declaration(self):
        """整页 JS 是一个作用域：重名 let/const 会让整段脚本直接不执行。

        这个坑真踩过（`let LIGHT` 撞上已有的 `const LIGHT` 配色表）：页面所有数字
        变 "—"、弹窗点不开，但 Python 侧测试全绿 —— 静态查一遍声明名单更省事。
        """
        import re
        # 允许在不同函数里各自 `const x`（函数作用域互不影响），只查行首无缩进的顶层声明。
        top = {}
        for m in re.finditer(r"(?m)^(?:const|let|var)\s+([A-Za-z_$][\w$]*)", self.tpl):
            top[m.group(1)] = top.get(m.group(1), 0) + 1
        dups = sorted(k for k, v in top.items() if v > 1)
        self.assertEqual(dups, [], "顶层重复声明：%s（会让整页脚本不执行）" % dups)

    def test_breakdown_section_present(self):
        self.assertIn("每一单的钱怎么算的", self.tpl)
        self.assertIn("瓶颈：", self.tpl)
        self.assertIn("spend_breakdown", self.tpl)

    def test_order_section_present_and_numbered(self):
        # B 档：第 6 段是排单与成交，缺口段退到第 7 段，编号不缺不重
        self.assertIn("6 · 排单与成交", self.tpl)
        self.assertIn("7 · 这一拍的缺口", self.tpl)
        self.assertIn("已排队：下一根开盘成交", self.tpl)
        self.assertIn("信号 #", self.tpl)

    def test_no_double_percent_sign(self):
        # fmtSigned 自己会补 %；外面再拼一个就是 "-155.00%%" 这种给用户看的丑字
        import re as _re
        self.assertEqual(_re.findall(r"fmtSigned\([^)]*\)\s*\+\s*'%'", self.tpl), [])

    def test_no_browser_side_arithmetic_of_money(self):
        # 页面不算账：5b 段只念服务端给的数，不得出现"净值 - 现金"这类推导
        block = self.tpl.split("每一单的钱怎么算的")[1].split("6 · 排单与成交")[0]
        self.assertNotIn("equity", block)
        self.assertNotIn("cash -", block)


if __name__ == "__main__":
    unittest.main()
