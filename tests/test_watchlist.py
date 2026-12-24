"""v0.6 页面自选多标的：校验规则、持久化、加/减流程、失败回滚、下载不阻塞状态接口。

不联网：行情走注入的假 get_json，返回结构和 Binance /api/v3/klines 一致；
交易对不存在时按 Binance 的真实行为抛 HTTP 400。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import run as runner_mod                       # noqa: E402
from tradeloupe import live, watchlist         # noqa: E402

H = 4 * 3600 * 1000
T0 = 1735689600000          # 2025-01-01T00:00:00Z


def series(symbol, n=160):
    """造 n 根有涨有跌的 4h K 线，最后一根早就收盘了。"""
    px = 100.0 + (sum(ord(c) for c in symbol) % 7)
    out = []
    for i in range(n):
        px = px * (1.02 if (i // 6) % 2 == 0 else 0.985)
        out.append({"ts": T0 + i * H, "open": px, "high": px * 1.01, "low": px * 0.99,
                    "close": px, "close_ts": T0 + i * H + H - 1})
    return out


def raw(bar):
    """Binance 原始数组形状。"""
    return [bar["ts"], str(bar["open"]), str(bar["high"]), str(bar["low"]),
            str(bar["close"]), "0", str(bar["close_ts"])]


class FakeMarket:
    """按 symbol 出行情；unknown 里的标的按 Binance 的行为回 400，delay 用来模拟慢网络。"""

    def __init__(self, n=160, unknown=(), delay=0.0):
        self.n = n
        self.unknown = set(unknown)
        self.delay = delay
        self.calls = []

    def __call__(self, url, timeout=10):
        q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        sym = q["symbol"][0]
        limit = int(q.get("limit", ["1000"])[0])
        start = int(q["startTime"][0]) if "startTime" in q else None
        self.calls.append((sym, limit, start))
        if self.delay:
            time.sleep(self.delay)
        if sym in self.unknown:
            raise urllib.error.HTTPError(url, 400, "Bad Request", None, None)
        bars = series(sym, self.n)
        if start is not None:
            bars = [b for b in bars if b["ts"] >= start]
        return [raw(b) for b in bars[:limit]]

    def calls_for(self, sym):
        return [c for c in self.calls if c[0] == sym]


def wait_until(fn, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        if fn():
            return True
        time.sleep(0.02)
    return False


class WatchlistRulesTest(unittest.TestCase):
    """校验规则：大小写、去重、非 USDT、上限、空列表。"""

    def test_uppercases_trims_and_dedupes(self):
        self.assertEqual(watchlist.normalize(["btcusdt", " ETHUSDT ", "BTCUSDT"]),
                         ["BTCUSDT", "ETHUSDT"])

    def test_rejects_non_usdt(self):
        for bad in (["BTCEUR"], ["BTCUSDT2"], ["USDT"], ["BTC-USDT"]):
            with self.assertRaises(watchlist.WatchlistError):
                watchlist.normalize(bad)

    def test_rejects_empty(self):
        for bad in ([], ["  "], None):
            with self.assertRaises(watchlist.WatchlistError):
                watchlist.normalize(bad)

    def test_rejects_too_many(self):
        with self.assertRaises(watchlist.WatchlistError):
            watchlist.normalize(["S%dUSDT" % i for i in range(watchlist.MAX_SYMBOLS + 1)])
        # 边界：正好 8 个要放行
        eight = ["S%dUSDT" % i for i in range(watchlist.MAX_SYMBOLS)]
        self.assertEqual(len(watchlist.normalize(eight)), watchlist.MAX_SYMBOLS)

    def test_bad_meta_falls_back_to_default(self):
        self.assertEqual(watchlist.loads("这不是 json"), list(watchlist.DEFAULT))
        self.assertEqual(watchlist.loads("[1,2,3]"), list(watchlist.DEFAULT))
        self.assertEqual(watchlist.loads(None), list(watchlist.DEFAULT))
        self.assertEqual(watchlist.loads('["solusdt"]'), ["SOLUSDT"])


class SymbolPickerTest(unittest.TestCase):
    """/api/symbols 背后的全部行为。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = os.path.join(self.tmp, "t.sqlite")
        self.runners = []

    def tearDown(self):
        for r in self.runners:
            r.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _runner(self, symbols, market, **kw):
        r = runner_mod.Runner(self.db, symbols, "donchian_atr", "http://fake.local",
                              poll_seconds=1, log=lambda *a: None, get_json=market, **kw)
        self.runners.append(r)
        return r

    def _seed(self, runner, sym, n=160):
        runner.store.upsert_klines(sym, series(sym, n))

    # ---- 加标的 ----
    def test_add_symbol_downloads_then_shows_up_with_same_contract(self):
        market = FakeMarket()
        r = self._runner(["BTCUSDT"], market)
        self._seed(r, "BTCUSDT")
        r.rebuild_state()

        code, block = r.apply_symbols({"symbols": ["BTCUSDT", "SOLUSDT"]})
        self.assertEqual(code, 200)
        self.assertEqual(block["watchlist"], ["BTCUSDT", "SOLUSDT"])
        self.assertIn("SOLUSDT", block["message"])

        self.assertTrue(wait_until(lambda: "SOLUSDT" in r._scan_symbols()),
                        "后台下载完，SOLUSDT 应该进入扫描列表")
        r.rebuild_state()
        payload = json.loads(r.state_json())
        self.assertEqual(sorted(payload["symbols"]), ["BTCUSDT", "SOLUSDT"])
        for sym, data in payload["symbols"].items():
            # 新标的必须复用同一套派生，不能缺块
            for key in ("metrics", "equity", "trades", "last_decision", "tape", "by_exit"):
                self.assertIn(key, data, sym + " 缺 " + key)
            self.assertEqual(data["by_exit"]["total"]["count"],
                             data["tape"]["funnel"]["closed"],
                             sym + " 的亏损归集要和漏斗对得上")

    def test_add_symbol_with_local_history_shows_up_immediately(self):
        """历史已经在本地（之前加过又移出）时，加回来要立刻出现在快照里，不能只改 watchlist。"""
        market = FakeMarket()
        r = self._runner(["BTCUSDT"], market)
        self._seed(r, "BTCUSDT")
        self._seed(r, "SOLUSDT")              # 数据在库里，但不在 watchlist
        r.rebuild_state()
        self.assertNotIn("SOLUSDT", json.loads(r.state_json())["symbols"])

        code, block = r.apply_symbols({"symbols": ["BTCUSDT", "SOLUSDT"]})
        self.assertEqual(code, 200)
        self.assertIn("直接参与扫描", block["message"])
        self.assertEqual(market.calls_for("SOLUSDT"), [], "本地有数据就不该再下载")
        self.assertIn("SOLUSDT", json.loads(r.state_json())["symbols"],
                      "加回来必须马上进快照，否则页面会出现「在扫描但没有 tab」")
        self.assertEqual(block["ready"], ["BTCUSDT", "SOLUSDT"])

    def test_probe_failure_keeps_old_list(self):
        market = FakeMarket(unknown={"NOSUCHUSDT"})
        r = self._runner(["BTCUSDT"], market)
        self._seed(r, "BTCUSDT")

        code, block = r.apply_symbols({"symbols": ["BTCUSDT", "NOSUCHUSDT"]})
        self.assertEqual(code, 400, "不存在的交易对必须当场拒绝")
        self.assertIn("NOSUCHUSDT", block["error"])
        self.assertIn("现货交易对", block["error"], "错误要说人话，不能只说 HTTP 400")
        self.assertEqual(r.watchlist, ["BTCUSDT"], "失败要整单回退，不留半截")
        self.assertEqual(watchlist.loads(r.store.get_meta(watchlist.META_KEY)), ["BTCUSDT"],
                         "库里的记录也不能被改")

    def test_bad_list_rejected_without_touching_anything(self):
        r = self._runner(["BTCUSDT"], FakeMarket())
        self._seed(r, "BTCUSDT")
        for bad in ({"symbols": []}, {"symbols": ["BTCEUR"]}, {"symbols": None}, {}):
            code, block = r.apply_symbols(bad)
            self.assertEqual(code, 400, bad)
            self.assertTrue(block.get("error"))
        self.assertEqual(r.watchlist, ["BTCUSDT"])

    def test_non_list_body_is_rejected_not_五百(self):
        """数字、dict、bytes 这类 body 要回 400 人话，不能让 TypeError 冒成 500。"""
        r = self._runner(["BTCUSDT"], FakeMarket())
        self._seed(r, "BTCUSDT")
        for bad in ({"symbols": 123}, {"symbols": {"BTCUSDT": 1}},
                    {"symbols": b"BTCUSDT"}, {"symbols": 1.5}, 123, [{"a": 1}]):
            code, block = r.apply_symbols(bad)
            self.assertEqual(code, 400, "这个 body 该被拒绝：%r" % (bad,))
            self.assertTrue(block.get("error"), bad)
        self.assertEqual(r.watchlist, ["BTCUSDT"], "拒绝之后列表一个字都不该变")
        self.assertEqual(watchlist.loads(r.store.get_meta(watchlist.META_KEY)), ["BTCUSDT"])

    def test_offline_refuses_new_symbol(self):
        market = FakeMarket()
        r = self._runner(["BTCUSDT"], market, offline=True)
        self._seed(r, "BTCUSDT")
        code, block = r.apply_symbols({"symbols": ["BTCUSDT", "SOLUSDT"]})
        self.assertEqual(code, 400)
        self.assertIn("离线", block["error"])
        self.assertEqual(r.watchlist, ["BTCUSDT"])
        self.assertEqual(market.calls_for("SOLUSDT"), [], "离线模式一次网络都不该发")

    # ---- 减标的 ----
    def test_remove_then_readd_does_not_refetch(self):
        market = FakeMarket()
        r = self._runner(["BTCUSDT"], market)
        self._seed(r, "BTCUSDT")
        code, _ = r.apply_symbols({"symbols": ["BTCUSDT", "SOLUSDT"]})
        self.assertEqual(code, 200)
        self.assertTrue(wait_until(lambda: "SOLUSDT" in r._scan_symbols()))
        before = r.store.count_bars("SOLUSDT")
        calls_before = len(market.calls_for("SOLUSDT"))

        code, block = r.apply_symbols({"symbols": ["BTCUSDT"]})
        self.assertEqual(code, 200)
        self.assertIn("已移除", block["message"])
        payload = json.loads(r.state_json())
        self.assertNotIn("SOLUSDT", payload["symbols"], "去掉的标的不该继续出现在页面上")
        self.assertEqual(r.store.count_bars("SOLUSDT"), before, "历史数据要留着，不是删库")

        code, _ = r.apply_symbols({"symbols": ["BTCUSDT", "SOLUSDT"]})
        self.assertEqual(code, 200)
        self.assertEqual(len(market.calls_for("SOLUSDT")), calls_before,
                         "加回来不该重新拉历史（库里已经有了）")
        self.assertIn("SOLUSDT", r._scan_symbols())

    def test_download_log_when_symbol_already_removed(self):
        """下载途中被移出：历史照写，但日志不能说"开始参与扫描"（那是假话）。"""
        logs = []
        market = FakeMarket()
        r = runner_mod.Runner(self.db, ["BTCUSDT"], "donchian_atr", "http://fake.local",
                              poll_seconds=1, log=lambda *a: logs.append(" ".join(str(x) for x in a)),
                              get_json=market)
        self.runners.append(r)
        self._seed(r, "BTCUSDT")
        r.rebuild_state()

        r._load_symbol("SOLUSDT")          # 不在 watchlist 里 = 下载途中刚被移出
        text = "\n".join(logs)
        self.assertIn("SOLUSDT", text)
        self.assertNotIn("开始参与扫描", text, "已经移出了，不能说它开始参与扫描")
        self.assertIn("已被移出扫描列表", text)
        self.assertIsNotNone(r.store.last_open_time("SOLUSDT"), "历史还是要落的，别白下载")
        self.assertNotIn("SOLUSDT", r._scan_symbols())

    # ---- 持久化 ----
    def test_watchlist_persists_and_cli_overrides(self):
        market = FakeMarket()
        r1 = self._runner(["BTCUSDT", "SOLUSDT"], market)
        self.assertEqual(watchlist.loads(r1.store.get_meta(watchlist.META_KEY)),
                         ["BTCUSDT", "SOLUSDT"])

        r2 = self._runner(None, market)          # 相当于不带 --symbols 再启动一次
        self.assertEqual(r2.watchlist, ["BTCUSDT", "SOLUSDT"], "上次选的要接着用")

        r3 = self._runner(["ETHUSDT"], market)   # --symbols 显式给出，以命令行为准
        self.assertEqual(r3.watchlist, ["ETHUSDT"])
        self.assertEqual(watchlist.loads(r3.store.get_meta(watchlist.META_KEY)), ["ETHUSDT"],
                         "命令行覆盖之后也要写回记录")

    def test_invalid_cli_symbols_raises(self):
        with self.assertRaises(watchlist.WatchlistError):
            self._runner(["BTCEUR"], FakeMarket())

    # ---- 下载期间的状态接口 ----
    def test_status_returns_fast_while_downloading(self):
        market = FakeMarket(delay=0.25, n=400)   # 每个请求慢 0.25 秒
        r = self._runner(["BTCUSDT"], market)
        self._seed(r, "BTCUSDT")
        r.rebuild_state()

        code, _ = r.apply_symbols({"symbols": ["BTCUSDT", "SOLUSDT"]})
        self.assertEqual(code, 200)
        try:
            t0 = time.time()
            st = r.status()
            cost = time.time() - t0
            self.assertLess(cost, 1.0, "下载在后台跑，状态接口必须立刻回（不等下载）")
            self.assertIn("SOLUSDT", st["watchlist"])
            self.assertIn("BTCUSDT", st["symbols"])
            # 正在下载时要能看出来
            if "SOLUSDT" not in st["symbols"]:
                self.assertIn("SOLUSDT", st.get("pending", []))
        finally:
            wait_until(lambda: "SOLUSDT" in r._scan_symbols())

    def test_failed_download_is_reported_in_words(self):
        market = FakeMarket(n=0)                 # 探测时给 5 根，全量时给空 → 触发"取不到数据"
        r = self._runner(["BTCUSDT"], market)
        self._seed(r, "BTCUSDT")
        r.rebuild_state()
        # 先把假行情换成"探测能过、全量失败"：用 n=5 让全量也返回 5 根（不空），改用抛错模拟
        market2 = FakeMarket(unknown=set())
        market2.n = 5
        r.feed.get_json = market2
        code, _ = r.apply_symbols({"symbols": ["BTCUSDT", "SOLUSDT"]})
        self.assertEqual(code, 200)
        self.assertTrue(wait_until(lambda: "SOLUSDT" in r._scan_symbols()))

        # 再换回会失败的市场：清掉这个标的的数据，让重试路径走一遍失败分支。
        # 这里同步调一次 _load_symbol，不赌线程调度（否则会偶发假失败）。
        with r.store.lock:
            r.store.conn.execute("DELETE FROM klines WHERE symbol='SOLUSDT'")
            r.store.conn.commit()
        r.feed.get_json = FakeMarket(unknown={"SOLUSDT"})
        r._load_symbol("SOLUSDT")
        self.assertIn("SOLUSDT", r._errors, "下载失败要留下人话错误，而不是默默消失")
        self.assertIn("现货交易对", r._errors["SOLUSDT"])
        self.assertEqual(r.store.last_open_time("SOLUSDT"), None, "失败不应该写进半截数据")
        code, block = r.apply_symbols({"symbols": ["BTCUSDT", "SOLUSDT"]})
        self.assertEqual(code, 400)
        self.assertIn("现货交易对", block["error"])

    # ---- HTTP 层 ----
    def test_http_layer_get_and_post(self):
        market = FakeMarket()
        r = self._runner(["BTCUSDT"], market)
        self._seed(r, "BTCUSDT")
        r.rebuild_state()

        server = live.LiveServer(host="127.0.0.1", port=0,
                                 status_fn=r.status, state_fn=r.state_json,
                                 page_fn=lambda: "<html>ok</html>",
                                 symbols_fn=r.symbols_block, set_symbols_fn=r.apply_symbols)
        server.start()
        try:
            get = json.loads(urllib.request.urlopen(server.url + "api/symbols", timeout=5).read())
            self.assertEqual(get["watchlist"], ["BTCUSDT"])
            self.assertIn("BTCUSDT", get["catalog"])
            self.assertEqual(get["max"], watchlist.MAX_SYMBOLS)

            req = urllib.request.Request(
                server.url + "api/symbols",
                data=json.dumps({"symbols": ["BTCEUR"]}).encode("utf-8"),
                headers={"Content-Type": "application/json"}, method="POST")
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req, timeout=5)
            self.assertEqual(ctx.exception.code, 400)
            body = json.loads(ctx.exception.read().decode("utf-8"))
            self.assertIn("USDT", body["error"])

            req2 = urllib.request.Request(
                server.url + "api/symbols",
                data=json.dumps({"symbols": ["BTCUSDT", "SOLUSDT"]}).encode("utf-8"),
                headers={"Content-Type": "application/json"}, method="POST")
            ok = json.loads(urllib.request.urlopen(req2, timeout=10).read())
            self.assertEqual(ok["watchlist"], ["BTCUSDT", "SOLUSDT"])

            # 只收 application/json：text/plain 是"简单请求"，任意网页能跨站发
            req_html = urllib.request.Request(
                server.url + "api/symbols",
                data=json.dumps({"symbols": ["BTCUSDT", "ETHUSDT"]}).encode("utf-8"),
                headers={"Content-Type": "text/plain"}, method="POST")
            with self.assertRaises(urllib.error.HTTPError) as ctxc:
                urllib.request.urlopen(req_html, timeout=5)
            self.assertEqual(ctxc.exception.code, 415)
            self.assertTrue(json.loads(ctxc.exception.read().decode("utf-8")).get("error"))
            now = json.loads(urllib.request.urlopen(server.url + "api/symbols", timeout=5).read())
            self.assertEqual(now["watchlist"], ["BTCUSDT", "SOLUSDT"], "被拒的请求不许动列表")

            req3 = urllib.request.Request(server.url + "api/symbols",
                                          data=b"not json",
                                          headers={"Content-Type": "application/json"},
                                          method="POST")
            with self.assertRaises(urllib.error.HTTPError) as ctx3:
                urllib.request.urlopen(req3, timeout=5)
            self.assertEqual(ctx3.exception.code, 400)
            self.assertTrue(json.loads(ctx3.exception.read().decode("utf-8")).get("error"))
        finally:
            server.stop()


if __name__ == "__main__":
    unittest.main()
