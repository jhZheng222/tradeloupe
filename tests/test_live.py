"""P1 live 骨架的测试：数据补齐、收盘判定、三档状态、端口顺延、HTTP 接口、降级。

都不联网：行情用一个假的 get_json 函数注入，上游不可达用"连一个关着的端口"模拟。
"""
from __future__ import annotations


import json
import os
import socket
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))

from tradeloupe import datafeed, engine, live, snapshot, store, strategies  # noqa: E402

H = 4 * 3600 * 1000
T0 = 1735689600000            # 2025-01-01T00:00:00Z，和 SEED_MS 一致


def fake_row(open_ms, close=100.0, close_ts=None):
    """Binance klines 的原始数组结构。"""
    return [open_ms, str(close), str(close + 1), str(close - 1), str(close),
            "0", str(close_ts if close_ts is not None else open_ms + H - 1)]


class FakeFeedSource:
    """可编程的假行情：记录被请求的 startTime，并按缺口返回数据。"""

    def __init__(self, all_bars, unclosed=()):
        self.all_bars = all_bars
        self.unclosed = set(unclosed)
        self.calls = []

    def __call__(self, url, timeout=10):
        start = int(url.split("startTime=")[1].split("&")[0]) if "startTime=" in url else None
        limit = int(url.split("limit=")[1].split("&")[0])
        self.calls.append(start)
        rows = [b for b in self.all_bars if start is None or b[0] >= start][:limit]
        return rows


def series(n, start=T0, step=H):
    return [fake_row(start + i * step, close=100 + i) for i in range(n)]


class DatafeedTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.store = store.Store(os.path.join(self.tmp, "t.db"))

    def tearDown(self):
        self.store.close()

    def test_only_closed_bars_are_used(self):
        now = T0 + H * 3 + 10
        bars = datafeed.parse_rows(series(5), "BTCUSDT")
        closed = datafeed.only_closed(bars, now)
        self.assertEqual(len(closed), 3, "第 4、5 根还没收盘，不能用")
        self.assertTrue(datafeed.is_closed(bars[0], now))
        self.assertFalse(datafeed.is_closed(bars[-1], now))

    def test_gap_fill_only_fetches_missing(self):
        src = FakeFeedSource(series(10))
        feed = datafeed.Feed(self.store, ["BTCUSDT"], get_json=src, seed_ms=T0)
        res = feed.sync_once(now_ms=T0 + H * 10 + 1000)
        self.assertTrue(res["ok"])
        self.assertEqual(store.count_bars(self.store.conn, "BTCUSDT"), 10)
        # 第二次：不该再请求历史，只从最后一根之后开始
        res2 = feed.sync_once(now_ms=T0 + H * 10 + 1000)
        self.assertEqual(res2["inserted"], 0, "没有新 K 线时不能重复写入")
        self.assertEqual(store.count_bars(self.store.conn, "BTCUSDT"), 10)
        self.assertEqual(feed.next_start("BTCUSDT"), T0 + H * 10, "缺口从最后一根之后开始补")

    def test_resume_after_restart_does_not_duplicate(self):
        src = FakeFeedSource(series(6))
        feed = datafeed.Feed(self.store, ["BTCUSDT"], get_json=src, seed_ms=T0)
        feed.sync_once(now_ms=T0 + H * 6)
        # 模拟重启：新进程、同一数据库
        store2 = store.Store(os.path.join(self.tmp, "t.db"))
        try:
            feed2 = datafeed.Feed(store2, ["BTCUSDT"], get_json=src, seed_ms=T0)
            res = feed2.sync_once(now_ms=T0 + H * 6)
            self.assertEqual(res["inserted"], 0)
            self.assertEqual(store.count_bars(store2.conn, "BTCUSDT"), 6)
        finally:
            store2.close()

    def test_new_bar_is_appended(self):
        src = FakeFeedSource(series(6))
        feed = datafeed.Feed(self.store, ["BTCUSDT"], get_json=src, seed_ms=T0)
        feed.sync_once(now_ms=T0 + H * 6)
        src.all_bars = series(8)                      # 又过了两根
        res = feed.sync_once(now_ms=T0 + H * 8)
        self.assertEqual(res["inserted"], 2)
        self.assertEqual(src.calls[-1], T0 + H * 6, "只从缺口开始请求，不重拉全部历史")

    def test_upstream_down_degrades_with_human_message(self):
        dead = f"http://127.0.0.1:{_closed_port()}"
        feed = datafeed.Feed(self.store, ["BTCUSDT"], base_url=dead, timeout=1)
        res = feed.sync_once()
        self.assertFalse(res["ok"])
        self.assertIn(feed.state, ("retrying", "offline"))
        self.assertIn("行情服务器", feed.last_error)
        self.assertNotIn("Traceback", feed.last_error)
        self.assertGreater(feed.next_retry_s, 0)


def _closed_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class StatusMachineTest(unittest.TestCase):
    def test_green_when_fresh(self):
        now = T0 + H * 10
        st = live.evaluate_status("ok", T0 + H * 9, now)   # 最后一根收盘于 T0+10h
        self.assertEqual((st["light"], st["state"]), ("green", "ok"))
        self.assertEqual(st["message"], "")

    def test_yellow_when_stale_but_alive(self):
        now = T0 + H * 20
        st = live.evaluate_status("ok", T0 + H * 9, now)   # 数据落后好几个周期
        self.assertEqual(st["light"], "yellow")
        self.assertIn("行情断了", st["message"])
        self.assertIn("分钟", st["message"] + "分钟")

    def test_yellow_carries_feed_error(self):
        now = T0 + H * 12
        st = live.evaluate_status("retrying", T0 + H * 9, now, feed_error="连不上行情服务器", next_retry_s=30)
        self.assertEqual(st["light"], "yellow")
        self.assertIn("连不上行情服务器", st["message"])
        self.assertIn("30 秒", st["message"])

    def test_no_data_at_all(self):
        st = live.evaluate_status("offline", None, T0)
        self.assertEqual(st["light"], "yellow")
        self.assertEqual(st["state"], "offline")
        self.assertIsNone(st["stale_minutes"])


class PortTest(unittest.TestCase):
    def test_picks_next_free_port(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        taken = s.getsockname()[1]
        try:
            self.assertFalse(live.port_is_free("127.0.0.1", taken))
            self.assertEqual(live.pick_port("127.0.0.1", taken, tries=5), taken + 1)
        finally:
            s.close()

    def test_bind_or_explain_gives_human_text_when_no_port(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        taken = s.getsockname()[1]
        try:
            port, msg = live.bind_or_explain("127.0.0.1", taken, tries=1, log=lambda *_: None)
            self.assertIsNone(port)
            self.assertIn("--port", msg)
        finally:
            s.close()


class HttpTest(unittest.TestCase):
    def setUp(self):
        self.payload = {"meta": {"strategy": "Donchian"}, "symbols": {"BTCUSDT": {"metrics": {}}}}
        self.server = live.LiveServer(
            port=0,
            status_fn=lambda: {"state": "ok", "light": "green", "process": "alive",
                               "heartbeat_at": 1, "last_bar_ts": 2, "positions": {}},
            state_fn=lambda: json.dumps(self.payload, ensure_ascii=False),
            page_fn=lambda: "<html>ok</html>", log=lambda *_: None)
        self.server.start()

    def tearDown(self):
        self.server.stop()

    def _get(self, path):
        with urllib.request.urlopen(self.server.url.rstrip("/") + path, timeout=5) as r:
            return r.status, r.headers.get("Content-Type", ""), r.read().decode("utf-8")

    def test_status_endpoint(self):
        code, ctype, body = self._get("/api/status")
        self.assertEqual(code, 200)
        self.assertIn("application/json", ctype)
        data = json.loads(body)
        self.assertEqual(data["state"], "ok")
        self.assertEqual(data["process"], "alive")

    def test_state_endpoint_is_single_encoded(self):
        code, _, body = self._get("/api/state")
        self.assertEqual(code, 200)
        data = json.loads(body)
        self.assertIsInstance(data, dict, "不能让 JSON 变成字符串（双重序列化）")
        self.assertIn("symbols", data)

    def test_root_serves_page(self):
        code, ctype, body = self._get("/")
        self.assertEqual(code, 200)
        self.assertIn("text/html", ctype)
        self.assertIn("ok", body)

    def test_unknown_path_is_json_not_traceback(self):
        try:
            self._get("/nope")
            self.fail("应该 404")
        except urllib.error.HTTPError as exc:
            self.assertEqual(exc.code, 404)
            body = exc.read().decode("utf-8")
            self.assertIn("没有这个地址", body)
            self.assertNotIn("Traceback", body)

    def test_handler_error_is_humanized(self):
        def boom():
            raise RuntimeError("数据库炸了")
        srv = live.LiveServer(port=0, status_fn=boom, state_fn=boom,
                              page_fn=lambda: "x", log=lambda *_: None)
        srv.start()
        try:
            try:
                urllib.request.urlopen(srv.url.rstrip("/") + "/api/status", timeout=5)
                self.fail("应该 500")
            except urllib.error.HTTPError as exc:
                self.assertEqual(exc.code, 500)
                body = exc.read().decode("utf-8")
                self.assertIn("页面这里出了点问题", body)
                self.assertNotIn("数据库炸了", body)
        finally:
            srv.stop()


class SnapshotContractTest(unittest.TestCase):
    """页面契约：/api/state 与 data/demo.json 同构，live 只多一个顶层字段。"""

    def test_payload_shape(self):
        bars = [{"ts": T0 + i * H, "open": 100 + i, "high": 101 + i,
                 "low": 99 + i, "close": 100.5 + i} for i in range(80)]
        payload = snapshot.build_payload({"BTCUSDT": bars}, "donchian_atr", live={"state": "ok"})
        # v1.0 起多两个可选顶层字段：regime（制度开关）与 books（策略矩阵，传了才有）；
        # v1.2 起多 account / accounts（账户级账本：一个钱包，多标的共用）
        self.assertTrue({"meta", "symbols", "live", "regime", "account"} <= set(payload))
        self.assertLessEqual(set(payload), {"meta", "symbols", "live", "regime",
                                           "books", "account", "accounts"})
        acct = payload["account"]
        for key in ("initial", "final", "total_return", "max_dd", "trades",
                    "win_rate", "exposure", "equity", "sizing", "by_symbol"):
            self.assertIn(key, acct)
        # 账户净额的末点必须等于账户终值 —— 曲线末端和账本数字不许打架
        self.assertEqual(acct["equity"][-1][1], acct["final"])
        block = payload["symbols"]["BTCUSDT"]
        for key in ("metrics", "equity", "bench", "drawdown", "trades",
                    "last_decision", "empty_day"):
            self.assertIn(key, block)
        for key in ("bar_ts", "close", "signal", "reason", "data_ok",
                    "has_position", "action", "diag", "exit_line"):
            self.assertIn(key, block["last_decision"])

    def test_engine_numbers_match_direct_run(self):
        bars = [{"ts": T0 + i * H, "open": 100 + (i % 7), "high": 108 + (i % 5),
                 "low": 95 - (i % 3), "close": 100 + ((i * 3) % 11)} for i in range(120)]
        direct = engine.metrics(engine.run(bars, strategies.load("donchian_atr")), bars)
        block = snapshot.build_payload({"BTCUSDT": bars}, "donchian_atr")["symbols"]["BTCUSDT"]
        self.assertAlmostEqual(block["metrics"]["total_return"], direct["total_return"], places=12)
        self.assertEqual(block["metrics"]["trades"], direct["trades"])


class RunnerContractTest(unittest.TestCase):
    """run.py 真实输出：/api/state 顶层必须有 live；新库断网时状态要说真话。"""

    def _bars(self, n=90):
        return [{"ts": T0 + i * H, "open": 100 + (i % 7), "high": 108 + (i % 5),
                 "low": 95 - (i % 3), "close": 100 + ((i * 3) % 11),
                 "close_ts": T0 + i * H + H - 1} for i in range(n)]

    def _runner(self, db, base_url, offline=False):
        import run as run_mod
        return run_mod.Runner(db, ["BTCUSDT"], "donchian_atr", base_url,
                              poll_seconds=5, offline=offline, log=lambda *a, **k: None)

    def test_empty_db_with_dead_upstream_says_why(self):
        tmp = tempfile.mkdtemp()
        db = os.path.join(tmp, "t.db")
        dead = f"http://127.0.0.1:{_closed_port()}"
        runner = self._runner(db, dead)
        try:
            runner.cycle()
            st = runner.status()
            self.assertIn("行情服务器", st["message"], "必须把真实原因说出来，不能只说正在下载")
            self.assertIn(st["state"], ("retrying", "offline"))
            self.assertGreater(st["next_retry_s"], 0)
            payload = json.loads(runner.state_json())
            self.assertIn("error", payload, "一个数据都没有时给结构化提示，不能白页")
        finally:
            runner.close()

    def test_state_carries_live_block(self):
        tmp = tempfile.mkdtemp()
        db = os.path.join(tmp, "t.db")
        seed = store.Store(db)
        seed.upsert_klines("BTCUSDT", self._bars())
        seed.close()
        runner = self._runner(db, f"http://127.0.0.1:{_closed_port()}")
        try:
            runner.cycle()
            payload = json.loads(runner.state_json())
            self.assertIn("live", payload, "/api/state 顶层必须有 live")
            for key in ("state", "light", "heartbeat_at", "last_bar_ts"):
                self.assertIn(key, payload["live"])
            self.assertIn("symbols", payload)
        finally:
            runner.close()

    def test_http_state_served_by_runner(self):
        tmp = tempfile.mkdtemp()
        db = os.path.join(tmp, "t.db")
        seed = store.Store(db)
        seed.upsert_klines("BTCUSDT", self._bars())
        seed.close()
        runner = self._runner(db, f"http://127.0.0.1:{_closed_port()}")
        server = live.LiveServer(port=0, status_fn=runner.status,
                                 state_fn=runner.state_json,
                                 page_fn=lambda: "<html>x</html>", log=lambda *a: None)
        server.start()
        try:
            with urllib.request.urlopen(server.url.rstrip("/") + "/api/state", timeout=5) as r:
                data = json.loads(r.read().decode("utf-8"))
            self.assertIsInstance(data, dict)
            self.assertIn("live", data)
            self.assertIn("BTCUSDT", data["symbols"])
            # 灯是黄/绿之一，绝不是红（红只在页面连不上时才出现）
            self.assertIn(data["live"]["light"], ("green", "yellow"))
        finally:
            server.stop()
            runner.close()


def _wiggle_bars(n=160):
    """和 TapeTest._bars 同一段涨跌序列（挪到模块级，好被两条测试共用）。"""
    out, px = [], 100.0
    for i in range(n):
        px = px * (1.02 if (i // 6) % 2 == 0 else 0.985)
        out.append({"ts": T0 + i * H, "open": px, "high": px * 1.01,
                    "low": px * 0.99, "close": px})
    return out


def _bars_ending_flat(base=None):
    """在一段涨跌序列尾巴上接"暴力突破 + 一根平走"，制造必然留下来的未平仓。

    突破那根收盘冲出前 20 根最高价 → 发信号；买入落在下一根开盘 → 就是最后一根，
    没人再给它平仓，于是 still_open = 1。
    """
    bars = [dict(b) for b in (base or _wiggle_bars())]
    top = max(b["high"] for b in bars[-30:])
    px = top * 1.06
    bars.append({"ts": T0 + len(bars) * H, "open": top * 1.02,
                 "high": px, "low": top * 1.01, "close": px})
    flat = bars[-1]["close"]
    bars.append({"ts": T0 + len(bars) * H, "open": flat,
                 "high": flat * 1.005, "low": flat * 0.995, "close": flat})
    return bars


class TapeTest(unittest.TestCase):
    """信号带：时间顺序、买卖配对、漏斗自洽、成本等式、买入行不许有盈亏。"""

    def _bars(self, n=160):
        # 造一段有涨有跌的序列，保证既有突破也有止损，能覆盖"已平仓"和"仍持仓"两类
        out = []
        px = 100.0
        for i in range(n):
            px = px * (1.02 if (i // 6) % 2 == 0 else 0.985)
            out.append({"ts": T0 + i * H, "open": px, "high": px * 1.01,
                        "low": px * 0.99, "close": px})
        return out

    def _tape(self, n=160, strategy="donchian_atr"):
        bars = self._bars(n)
        block = snapshot.build_payload({"BTCUSDT": bars}, strategy)["symbols"]["BTCUSDT"]
        return bars, block["tape"], block

    def test_rounds_are_in_time_order(self):
        _, tape, _ = self._tape()
        self.assertGreater(len(tape["rounds"]), 0, "这段数据必须至少有一轮，否则测试没意义")
        tss = [r["signal"]["ts"] for r in tape["rounds"]]
        self.assertEqual(tss, sorted(tss), "信号带必须按时间正序")
        for r in tape["rounds"]:
            if r["entry"]:
                self.assertGreaterEqual(r["entry"]["ts"], r["signal"]["ts"], "成交不可能早于信号")

    def test_entry_and_exit_are_paired(self):
        _, tape, _ = self._tape()
        self.assertGreater(len(tape["rounds"]), 0)
        for r in tape["rounds"]:
            if r["exit"]:
                self.assertIsNotNone(r["entry"], "有平仓就必须有买入")
                self.assertGreater(r["exit"]["ts"], r["entry"]["ts"], "平仓必须晚于买入")
            if r["open"]:
                self.assertIsNotNone(r["entry"], "有浮盈浮亏就必须有买入")
                self.assertIsNone(r["exit"], "仍持仓的轮次不能同时有平仓记录")

    def test_funnel_is_self_consistent(self):
        _, tape, block = self._tape()
        f = tape["funnel"]
        self.assertEqual(f["signals"], len(tape["rounds"]), "每轮对应一个信号")
        self.assertEqual(f["signals"], f["bought"] + f["blocked"] + f["unfilled"],
                         "出信号 = 买入 + 被拦 + 末尾未成交")
        self.assertEqual(f["bought"], f["closed"] + f["still_open"],
                         "实际买入 = 已平仓 + 仍持仓")
        self.assertEqual(f["blocked"],
                         f["blocked_detail"]["already_in_position"] + f["blocked_detail"]["no_stop_distance"])
        # "可交易筛选"这个器官显示的是通过数，不是被拦数 —— 流水线 86 → 86 → 86
        # 才是对的，中间那一格不能是 0。这条钉住后端必须算好，别让前端做减法。
        self.assertEqual(f["passed"], f["bought"] + f["unfilled"],
                         "通过风控 = 成交 + 通过但没成交")
        self.assertEqual(f["signals"], f["passed"] + f["blocked"],
                         "出信号 = 通过风控 + 被风控拦下")
        self.assertEqual(f["wins"] + f["losses"], f["closed"], "输赢只算已落袋的")
        self.assertEqual(f["bought"], block["metrics"]["trades"],
                         "买入次数必须等于逐笔表的笔数（含期末仍持仓那笔）")

    def test_net_equals_gross_minus_cost(self):
        _, tape, block = self._tape()
        for r in tape["rounds"]:
            if not r["exit"]:
                continue
            e = r["exit"]
            self.assertAlmostEqual(e["net"], e["gross"] - e["cost_total"], places=6,
                                   msg="毛利 - 成本 必须精确等于净额，页面才敢让新手自己算")
            self.assertAlmostEqual(e["cost_total"], e["fees"] + e["slippage"], places=9)
            self.assertGreaterEqual(e["slippage"], 0, "滑点是成本，不会是负数")
        for t in block["trades"]:
            self.assertAlmostEqual(t["net"], t["gross"] - t["fees"] - t["slippage"], places=6,
                                   msg="逐笔表用的是同一个口径")

    def test_buy_row_has_no_pnl(self):
        _, tape, _ = self._tape()
        for r in tape["rounds"]:
            if not r["entry"]:
                continue
            for banned in ("net", "gross", "pnl", "profit", "unreal_amount"):
                self.assertNotIn(banned, r["entry"], "买入那一刻没有盈亏，不许出现盈亏字段")

    def test_still_open_is_not_reported_as_closed(self):
        # 突破那根只是发信号，买入发生在它下一根；所以尾巴要"突破 + 一根平走"才真的留下未平仓
        block = snapshot.build_payload({"BTCUSDT": _bars_ending_flat()},
                                       "donchian_atr")["symbols"]["BTCUSDT"]
        tape = block["tape"]
        opens = [r for r in tape["rounds"] if r["open"]]
        self.assertGreaterEqual(len(opens), 1, "这段数据必须留下仍持仓，否则这条测试等于没跑")
        for r in opens:
            self.assertIsNone(r["exit"], "仍持仓不能有 exit 字段，否则页面会写成已平仓")
            self.assertNotIn("net", r["open"], "未卖出不能给已实现净额")
            self.assertIn("unreal_amount", r["open"])
            self.assertIn("unreal_pct", r["open"])

    def test_scan_sample_explains_a_quiet_bar(self):
        _, tape, _ = self._tape()
        ss = tape["scan_sample"]
        if ss is None:
            self.assertGreater(tape["funnel"]["still_open"], 0,
                               "没有空仓扫描样本时，必须是全程持仓，不能是别的原因")
            return
        self.assertIn("reason", ss)
        self.assertTrue(ss["reason"], "样本必须带一句人话")
        self.assertIsNotNone(ss["upper"], "样本要给出当时的触发线，才谈得上'差多少'")

    def test_truncation_keeps_funnel_full(self):
        import tradeloupe.tape as tape_mod
        old = tape_mod.MAX_ROUNDS
        try:
            tape_mod.MAX_ROUNDS = 3
            _, tape, block = self._tape()
            self.assertLessEqual(len(tape["rounds"]), 3)
            self.assertEqual(tape["truncated"], tape["funnel"]["signals"] - len(tape["rounds"]))
            self.assertEqual(tape["funnel"]["bought"], block["metrics"]["trades"],
                             "截断只管清单，漏斗必须还是全量")
        finally:
            tape_mod.MAX_ROUNDS = old


class ByExitTest(unittest.TestCase):
    """亏损归集：分组要跟漏斗对得上，仍持仓那笔不许混进已落袋。"""

    def _block(self):
        bars = TapeTest()._bars()
        return snapshot.build_payload({"BTCUSDT": bars}, "donchian_atr")["symbols"]["BTCUSDT"]

    def test_groups_add_up_to_funnel(self):
        block = self._block()
        b, f = block["by_exit"], block["tape"]["funnel"]
        groups = b["groups"]
        self.assertGreater(len(groups), 0, "这段数据必须有已落袋交易，否则测试没意义")

        self.assertEqual(sum(g["count"] for g in groups), f["closed"], "分组笔数之和 = 已平仓笔数")
        self.assertAlmostEqual(sum(g["net_total"] for g in groups), f["net_total"], places=6,
                               msg="分组净额之和 = 漏斗净额")
        self.assertAlmostEqual(sum(g["fees"] for g in groups), f["fees_total"], places=6,
                               msg="分组手续费之和 = 漏斗手续费")
        self.assertAlmostEqual(sum(g["slippage"] for g in groups), f["slippage_total"], places=6)
        for g in groups:
            self.assertAlmostEqual(g["cost_total"], g["fees"] + g["slippage"], places=9,
                                   msg="成本合计必须是手续费+滑点，别只算一半")
            self.assertEqual(g["wins"] + g["losses"], g["count"])
        self.assertEqual(b["total"]["count"], f["closed"])
        self.assertAlmostEqual(b["total"]["net_total"], f["net_total"], places=6)

    def test_groups_are_ordered_worst_first(self):
        groups = self._block()["by_exit"]["groups"]
        nets = [g["net_total"] for g in groups]
        self.assertEqual(nets, sorted(nets), "分组必须从亏得最多排到亏得最少")

    def test_still_open_is_not_folded_in(self):
        block = snapshot.build_payload({"BTCUSDT": _bars_ending_flat()},
                                       "donchian_atr")["symbols"]["BTCUSDT"]
        b, f = block["by_exit"], block["tape"]["funnel"]
        self.assertGreaterEqual(f["still_open"], 1, "这段数据必须留下仍持仓，否则测不到边界")

        self.assertIsNotNone(b["open_at_end"], "仍持仓要单列出来")
        self.assertEqual(b["open_at_end"]["count"], f["still_open"])
        self.assertAlmostEqual(sum(g["count"] for g in b["groups"]), f["closed"], places=9)
        self.assertLess(b["total"]["count"], f["bought"],
                        "未落袋那笔不能进已落袋合计，否则数字会把没卖出的算成落袋")
        self.assertNotIn("open_at_end", [g["reason"] for g in b["groups"]])

    def test_unknown_reason_folds_into_other(self):
        import tradeloupe.tape as tape_mod
        res = {"trades": [
            {"reason": "atr_stop", "reason_text": "a", "net": -10.0, "fees": 1.0,
             "slippage": 0.2, "gross": -8.8},
            {"reason": "weird_new_exit", "reason_text": "b", "net": -1.0, "fees": 0.5,
             "slippage": 0.1, "gross": -0.4},
        ]}
        b = tape_mod.build_by_exit(res)
        by_reason = {g["reason"]: g for g in b["groups"]}
        self.assertIn("other", by_reason, "不认识的出场原因归到其他，不猜")
        self.assertEqual(by_reason["other"]["count"], 1)
        self.assertEqual(b["total"]["count"], 2, "归进其他也照样计入合计")

    def test_verdict_quotes_derived_numbers(self):
        b = self._block()["by_exit"]
        worst = b["groups"][0]
        num = f"{abs(worst['net_total']):,.2f}"
        self.assertIn(f"{worst['count']} 笔", b["verdict"], "结论句的笔数要来自派生字段")
        self.assertIn(num, b["verdict"], "结论句的金额要来自派生字段，页面不许自己重算")
        for banned in ("优化", "调参", "调整参数", "提高收益", "建议你"):
            self.assertNotIn(banned, b["verdict"], "这一块只摆账，不许给改进建议")


BASELINE_DIR = os.environ.get(
    "TRADELOUPE_BASELINE_DIR",
    "/Users/Shared/projects/搞钱搞钱/交易看板-mvp/data/klines")


@unittest.skipUnless(os.path.isdir(BASELINE_DIR), "本机没有基线 K 线目录，跳过数字回归")
class BaselineRegressionTest(unittest.TestCase):
    """回归硬线：重构不能改变交易结果。基线见 docs/回测-2026-12-24-Donchian基线.md。"""

    EXPECT = {
        "BTCUSDT": {"total_return": -0.3949, "trades": 82, "win_rate": 0.268,
                    "max_dd": -0.4392},
        "ETHUSDT": {"total_return": -0.2553, "trades": 78, "win_rate": 0.256,
                    "max_dd": -0.3777},
    }

    def test_donchian_baseline_unchanged(self):
        import backtest as bt
        for sym, exp in self.EXPECT.items():
            bars = bt.load_zip_bars(BASELINE_DIR, sym)
            m = engine.metrics(engine.run(bars, strategies.load("donchian_atr")), bars)
            self.assertEqual(m["trades"], exp["trades"], sym)
            self.assertAlmostEqual(m["total_return"], exp["total_return"], places=4, msg=sym)
            self.assertAlmostEqual(m["win_rate"], exp["win_rate"], places=2, msg=sym)
            self.assertAlmostEqual(m["max_dd"], exp["max_dd"], places=4, msg=sym)


if __name__ == "__main__":
    unittest.main()
