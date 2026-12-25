"""v1.20a：暂停 / 开始（手动控制第一批）

已拍口径（leader seq591）：
- 顶部 `▶ 开始交易 / ⏸ 暂停交易`，状态落库、重启保持、写事件日志；
- 暂停 = 不自动买、不自动卖（含止损），扫描/行情/估值/页面照常；持仓保留；
- 暂停 ≠ 停进程；暂停状态**不进 run_id**；
- **暂停只作用于 `bar_ts` 严格大于事件所在拍的拍**：按下暂停时那一拍里已经发生的成交
  不能被下一次重算抹掉（这是这批最容易写错、也最伤用户信任的一条）。

跑法：`/usr/bin/python3 -m unittest tests.test_v120_manual_a -v`
"""

import json
import os
import sys
import tempfile
import unittest
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from tradeloupe import brain, engine, live, strategies, store  # noqa: E402
from tradeloupe.strategies.base import Decision  # noqa: E402
import run as runner_mod  # noqa: E402

T0 = 1798185600000
H = 4 * 3600 * 1000

ECHO_ENTER = (
    "import json,sys\n"
    "c=json.load(sys.stdin)\n"
    "out=[{'symbol':s,'enter':True,'stop_distance':0.5,'reason':'买'}"
    " for s in c['symbols']]\n"
    "json.dump({'request_id':c['request_id'],'decisions':out},sys.stdout)\n"
)


def _bars(prices, t0=T0):
    """[(open, high, low, close)] → bar 列表（ts 每根隔 4h）。"""
    out = []
    for i, (o, h, l, c) in enumerate(prices):
        out.append({"ts": t0 + i * H, "open": o, "high": h, "low": l, "close": c,
                    "close_ts": t0 + i * H + H - 1})
    return out


class _BrainCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tl_v120a_")
        path = os.path.join(self.tmp, "brain.py")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(ECHO_ENTER)
        self.brain_impl = brain.Brain(mode="cmd", cmd="%s %s" % (sys.executable, path),
                                      timeout_ms=8000)
        self.ses = brain.BrainSession(self.brain_impl)
        self.ses.ask_from_ts = 0            # 这一段全问（等价于 warmup）
        brain.install(self.ses)

    def tearDown(self):
        brain.install(None)

    def _run(self, data, paused_at=None):
        self.ses.bind(data, account={"cash": 10000.0, "equity": 10000.0})
        # run.py 里这两件事是一起做的：pipeline 拿到闭包，session 也拿到同一份
        # （否则大脑还会在白问；见 v1.20 §5.3）
        self.ses.paused_at = paused_at
        p = engine.PortfolioPipeline(data, lambda: strategies.load("brain"),
                                     sizing="equal", paused_at=paused_at)
        return p.run()


# 平走 → 第 3 根砸下来触发止损 → 第 4 根空仓又收到买入信号（排单到下一拍）
# low 平时只比 open 低 0.2（止损距离 0.5，平时打不到），第 3 根故意砸到 90。
PRICES = [
    (100.0, 100.6, 99.8, 100.2),
    (101.0, 101.6, 100.8, 101.2),     # 第 1 根开盘买入（止损 ≈ 100.52）
    (102.0, 102.6, 101.8, 102.2),     # 没打到止损
    (95.0, 95.6, 90.0, 91.0),         # 低点穿过止损 → 触发 atr_stop（成交价 = 止损价）
    (91.0, 92.0, 90.5, 91.8),         # 空仓，大脑再说买 → 排单到下一拍
    (92.0, 93.0, 91.5, 92.5),         # 若没被暂停撤掉，这里开盘会成交
]


class PipelinePause(_BrainCase):
    def test_no_pause_baseline(self):
        data = {"AAAUSDT": _bars(PRICES)}
        res = self._run(data)
        reasons = [t["reason"] for t in res["account"]["trades"]]
        self.assertIn("atr_stop", reasons)            # 不暂停时止损照常
        # 第 4 根排的买单在第 5 根开盘成交（不暂停就有这一笔）
        self.assertTrue(any(t["entry_ts"] == T0 + 5 * H for t in res["account"]["trades"]),
                        "不暂停时第 5 根应该有新仓")

    def test_pause_blocks_stop_loss_after_the_event_bar(self):
        data = {"AAAUSDT": _bars(PRICES)}
        t3 = T0 + 3 * H
        res = self._run(data, paused_at=lambda ts: ts > t3)
        stops = [t for t in res["account"]["trades"] if t["reason"] == "atr_stop"]
        # 只有事件所在那拍（第 3 根）的止损，之后不再有
        self.assertEqual([t["exit_ts"] for t in stops], [t3])

    def test_pause_keeps_fills_of_the_pause_bar_itself(self):
        """`paused_at` 用"严格大于"：暂停那一拍自己已经发生的成交必须留着。"""
        data = {"AAAUSDT": _bars(PRICES)}
        t3 = T0 + 3 * H
        res = self._run(data, paused_at=lambda ts: ts > t3)
        stop_rows = [t for t in res["account"]["trades"] if t["reason"] == "atr_stop"]
        self.assertTrue(stop_rows, "第 3 根（暂停事件所在拍）的止损不能被抹掉")
        self.assertEqual(stop_rows[0]["exit_ts"], t3)

    def test_pause_stops_new_entries_and_leaves_a_block(self):
        data = {"AAAUSDT": _bars(PRICES)}
        t3 = T0 + 3 * H
        res = self._run(data, paused_at=lambda ts: ts > t3)
        # 第 4 根（暂停中）大脑仍说买，但一张单都不许排；第 5 根不能有成交
        late = [t for t in res["account"]["trades"] if t["entry_ts"] >= T0 + 4 * H]
        self.assertEqual(late, [], "暂停期间不许产生任何新成交")
        codes = [b["code"] for b in res["account"].get("blocks", [])]
        self.assertIn("paused", codes, "暂停拦下的单必须留一条可审计的结局")

    def test_paused_run_still_scans_and_keeps_equity_curve(self):
        """暂停不是停算：净值曲线、扫描计数照常（页面照常显示）。"""
        data = {"AAAUSDT": _bars(PRICES)}
        t3 = T0 + 3 * H
        res = self._run(data, paused_at=lambda ts: ts > t3)
        self.assertEqual(len(res["account"]["equity"]), len(PRICES))
        self.assertGreater(res["account"]["scanned"], 0)

    def test_signals_still_balanced_with_paused_blocks(self):
        """`signals = fills + blocks` 这条自检必须仍然成立，否则落库会炸。"""
        data = {"AAAUSDT": _bars(PRICES)}
        t3 = T0 + 3 * H
        res = self._run(data, paused_at=lambda ts: ts > t3)
        conn = store.connect(os.path.join(self.tmp, "bal.db"))
        try:
            # 未知拦截码会 ValueError；能落库就说明 paused 已注册
            store.append_ledger(conn, res["account"]["trades"], None,
                                res["account"]["signals"], res["account"]["blocks"],
                                "brain", "r-test")
            rows = {r["state"] for r in conn.execute("SELECT state FROM signals")}
            self.assertNotIn("new", rows, "暂停拦下的信号不能永远停在 new")
        finally:
            conn.close()

    def _exit_pipeline(self, prices, paused_at):
        """持仓 + 策略只喊出场（不买）的 pipeline，用来钉"暂停挡下出场要有说法"。"""
        class _Exit:
            name = "exit_only"

            def prepare(self, bars):
                return {}

            def on_bar(self, bars, i, held, cache):
                return Decision(enter=False, exit=True, reason="策略说出场",
                                       stop_distance=0.5,
                                       diag={"close": bars[i]["close"], "atr": None,
                                             "upper": None, "gap_pct": None})

        data = {"AAAUSDT": _bars(prices)}
        p = engine.PortfolioPipeline(data, lambda: _Exit(), sizing="equal",
                                     paused_at=paused_at)
        bar = data["AAAUSDT"][0]
        # 手工塞一个持仓：这样"出场"才有对象（等于"上一拍就已经买入了"）
        p.pos["AAAUSDT"] = {"symbol": "AAAUSDT", "strategy": "exit_only", "qty": 1.0,
                            "entry_px": 100.0, "entry_raw": 100.0, "entry_ts": bar["ts"],
                            "entry_i": 0, "stop": 90.0, "entry_fee": 0.1, "cash_before": 100.0,
                            "upper": None, "atr": None, "signal_id": 1, "legs": []}
        return p, data

    def test_paused_pure_exit_has_a_reason(self):
        """持仓 + 策略喊出场 + 暂停：不能只写 blocked 却不给原因（ZCode seq597 P2）。"""
        prices = [(100.0, 100.6, 99.8, 100.2)]
        p, data = self._exit_pipeline(prices, paused_at=lambda ts: True)
        ev = p.step(data["AAAUSDT"][0]["ts"])
        le = p.last_eval["AAAUSDT"]
        self.assertEqual(le["outcome"], "blocked")
        self.assertEqual(le["block_code"], "paused", "暂停挡下的出场必须写明原因")
        self.assertTrue(le["block_text"])
        self.assertEqual([b["code"] for b in ev["blocks"]], ["paused"])
        self.assertEqual(ev["fills"], [], "暂停期间不许卖出")

    def test_pause_cancels_pending_sell_with_a_reason(self):
        """上一拍排出的卖单被暂停撤掉：要留 block，也要把 last_eval 从 pending_sell 改过来。"""
        prices = [(100.0, 100.6, 99.8, 100.2), (101.0, 101.6, 100.8, 101.2)]
        t1 = T0 + H
        p, data = self._exit_pipeline(prices, paused_at=lambda ts: ts >= t1)
        p.step(data["AAAUSDT"][0]["ts"])          # 第 0 根：不暂停 → 排出卖单
        self.assertIn("AAAUSDT", p.pending_sell)
        self.assertEqual(p.last_eval["AAAUSDT"]["outcome"], "pending_sell")
        ev = p.step(t1)                            # 第 1 根：暂停 → 拍首撤单
        self.assertEqual(p.pending_sell, {})
        self.assertEqual([b["code"] for b in ev["blocks"]], ["paused"])
        self.assertEqual(p.last_eval["AAAUSDT"]["outcome"], "blocked")
        self.assertEqual(p.last_eval["AAAUSDT"]["block_code"], "paused")
        self.assertEqual(ev["fills"], [], "撤掉的卖单不许在暂停拍成交")

    def test_brain_is_not_asked_on_paused_bars(self):
        """暂停的拍不打扰大脑：问了也不执行，白花一次外部往返。"""
        data = {"AAAUSDT": _bars(PRICES)}
        t3 = T0 + 3 * H
        self._run(data, paused_at=lambda ts: ts > t3)
        paused_calls = self.brain_impl.calls
        self.assertEqual(paused_calls, 4, "6 根里 t4/t5 暂停 → 只该问 4 次")


class StoreGate(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tl_v120a_st_")
        self.store = store.Store(os.path.join(self.tmp, "t.db"))

    def tearDown(self):
        self.store.close()

    def test_no_table_means_not_paused(self):
        st = self.store.manual_state("run-x")
        self.assertFalse(st["paused"])
        self.assertEqual(st["events"], [])
        self.assertEqual(self.store.manual_timeline("run-x"), [])
        self.assertFalse(self.store.paused_at("run-x", T0))

    def test_pause_applies_only_after_its_bar(self):
        self.store.add_manual_event("run-x", "pause", 111, T0)
        # 严格小于：事件所在那一拍不算暂停，下一拍才算
        self.assertFalse(self.store.paused_at("run-x", T0))
        self.assertTrue(self.store.paused_at("run-x", T0 + H))
        self.assertTrue(self.store.manual_state("run-x")["paused"])

    def test_pause_then_resume_in_same_bar_means_not_paused(self):
        self.store.add_manual_event("run-x", "pause", 111, T0)
        self.store.add_manual_event("run-x", "resume", 222, T0)
        self.assertFalse(self.store.paused_at("run-x", T0 + H))
        self.assertFalse(self.store.manual_state("run-x")["paused"])

    def test_pause_survives_restart(self):
        path = os.path.join(self.tmp, "t.db")
        self.store.add_manual_event("run-x", "pause", 111, T0)
        self.store.close()
        again = store.Store(path)
        try:
            st = again.manual_state("run-x")
            self.assertTrue(st["paused"], "重启后必须还是暂停")
            self.assertEqual(st["since"], 111)
        finally:
            again.close()
        self.store = store.Store(path)      # tearDown 会再关一次，给它一个活的

    def test_duplicate_event_is_ignored(self):
        a = self.store.add_manual_event("run-x", "pause", 111, T0)
        b = self.store.add_manual_event("run-x", "pause", 111, T0)
        self.assertEqual(a, b)
        self.assertEqual(len(self.store.manual_events("run-x")), 1)

    def test_block_codes_registered(self):
        for code in ("paused", "manual_cooldown", "manual_close_cancel"):
            self.assertIn(code, store._BLOCK_STATE)
        for code in ("paused", "manual_cooldown", "manual_close_cancel"):
            self.assertIn(code, engine.PIPELINE_BLOCK_TEXT)

    def test_pause_not_pushed_out_by_a_busy_window(self):
        """20 条 close 之后仍要读到更早的 pause（ZCode seq597 P2/P3）。"""
        self.store.add_manual_event("run-x", "pause", 100, T0)
        for k in range(25):
            self.store.add_manual_event("run-x", "close", 200 + k, T0, symbol="AAAUSDT")
        st = self.store.manual_state("run-x")
        self.assertTrue(st["paused"], "close 再多也不能把暂停读成在跑")
        self.assertEqual(st["since"], 100)      # since 同源：仍是那条 pause

    def test_events_are_per_run(self):
        self.store.add_manual_event("run-a", "pause", 111, T0)
        self.assertFalse(self.store.manual_state("run-b")["paused"])


class RunnerManual(_BrainCase):
    def _runner(self):
        db = os.path.join(self.tmp, "live.db")
        seed = store.Store(db)
        seed.upsert_klines("AAAUSDT", _bars(PRICES))
        seed.close()
        return runner_mod.Runner(db, ["AAAUSDT"], "donchian_atr",
                                 "http://127.0.0.1:9", poll_seconds=5,
                                 log=lambda *a, **k: None)

    def test_pause_and_resume_round_trip(self):
        r = self._runner()
        try:
            run_id_before = r._config_run_id()
            code, obj = r.trade_action({}, action="pause")
            self.assertEqual(code, 200)
            self.assertTrue(obj["ok"])
            self.assertTrue(r.manual_view()["paused"])
            # 暂停不进 run_id：点一下按钮不许换账本
            self.assertEqual(r._config_run_id(), run_id_before)
            # 重复暂停 → 409，且不写第二行
            code2, obj2 = r.trade_action({}, action="pause")
            self.assertEqual(code2, 409)
            code3, obj3 = r.trade_action({}, action="resume")
            self.assertEqual(code3, 200)
            self.assertFalse(obj3["paused"])
            self.assertEqual(len(r.manual_view()["events"]), 2)
        finally:
            r.close()

    def test_close_is_routed_not_404(self):
        """a 批时 close/preview 回 501「还没上线」；b 批上线后改由 trade_action 处理：
        路由必须通（不是 404），且空仓要明确说「没有这个仓位」。"""
        r = self._runner()
        try:
            # b 批补丁起，close 服务端强制 confirm:true，缺了就是 400（先于「有没有仓」）
            code, obj = r.trade_action({"symbol": "AAAUSDT"}, action="close")
            self.assertEqual(code, 400)
            self.assertFalse(obj["ok"])
            code, obj = r.trade_action({"symbol": "AAAUSDT", "confirm": True}, action="close")
            self.assertEqual(code, 409)
            self.assertFalse(obj["ok"])
            self.assertIn("没有", obj["error"])
            code, obj = r.trade_action({"symbol": "AAAUSDT"}, action="preview")
            self.assertEqual(code, 409)
        finally:
            r.close()

    def test_paused_at_fn_uses_strict_bar(self):
        r = self._runner()
        try:
            run_id = r._config_run_id()
            bar = r._last_bar_ts()
            r.store.add_manual_event(run_id, "pause", 1, bar)
            fn = r._paused_at_fn(run_id)
            self.assertTrue(fn is not None)
            self.assertFalse(fn(bar), "事件所在那一拍不算暂停")
            self.assertTrue(fn(bar + H))
        finally:
            r.close()


class HttpRoutes(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.paused = False

        def manual():
            return {"paused": self.paused, "since": None, "events": []}

        def trade(body, action=None):
            self.calls.append(action)
            if action == "pause":
                self.paused = True
                return 200, {"ok": True, "paused": True}
            if action == "resume":
                self.paused = False
                return 200, {"ok": True, "paused": False}
            return 501, {"ok": False, "error": "还没上线"}

        self.server = live.LiveServer(port=0, manual_fn=manual, trade_fn=trade,
                                      page_fn=lambda: "<html>x</html>",
                                      log=lambda *a: None).start()

    def tearDown(self):
        self.server.stop()

    def _req(self, path, body=None):
        url = self.server.url.rstrip("/") + path
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(url, data=data,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=5) as fh:
                return fh.status, json.loads(fh.read() or b"{}")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def test_get_manual(self):
        code, obj = self._req("/api/manual")
        self.assertEqual(code, 200)
        self.assertIn("paused", obj)

    def test_post_pause_then_resume(self):
        code, obj = self._req("/api/trade/pause", {})
        self.assertEqual(code, 200)
        self.assertTrue(obj["paused"])
        code, obj = self._req("/api/trade/resume", {})
        self.assertEqual(code, 200)
        self.assertFalse(obj["paused"])
        self.assertEqual(self.calls, ["pause", "resume"])

    def test_close_and_preview_reach_trade_fn(self):
        code, obj = self._req("/api/trade/close", {})
        self.assertEqual(code, 501, "白名单要放行，让 trade_fn 说'还没上线'，不能 404")
        code, obj = self._req("/api/trade/preview", {})
        self.assertEqual(code, 501)
        self.assertEqual(self.calls, ["close", "preview"])

    def test_non_json_rejected(self):
        url = self.server.url.rstrip("/") + "/api/trade/pause"
        req = urllib.request.Request(url, data=b"{}",
                                     headers={"Content-Type": "text/plain"})
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(cm.exception.code, 415)


if __name__ == "__main__":
    unittest.main()
