"""整轮发现走公开行情原始形状，确认入池走真实 HTTP 和临时 SQLite。"""
import json
import os
import tempfile
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from unittest.mock import patch

import run
from tradeloupe import datafeed, discovery, live, policy, watchlist


class Market:
    def __init__(self, n=3, interval="15m"):
        self.symbols = ["S%02dUSDT" % i for i in range(n)]
        self.now = 1_790_000_000_000
        self.step = datafeed.INTERVAL_MS[interval]
        self.calls = []
        self.broken = set()

    def __call__(self, url, timeout):
        self.calls.append(url)
        if "exchangeInfo" in url:
            return {"symbols": [dict(symbol=s, quoteAsset="USDT", status="TRADING",
                                     isSpotTradingAllowed=True) for s in self.symbols]}
        if "ticker/24hr" in url:
            return [dict(symbol=s, lastPrice="105", highPrice="110", lowPrice="100",
                         priceChangePercent="-1", quoteVolume="5000000", closeTime=self.now)
                    for s in self.symbols]
        q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        sym = q["symbol"][0]
        if sym in self.broken:
            raise TimeoutError()
        out = []
        for i in range(-21, 1):
            ts = self.now // self.step * self.step + i * self.step
            # 第一个刚好达到放量门槛，第二个突破；未收盘那根永远大涨放量。
            close = 999 if i == 0 else 107 if i == -1 and sym == self.symbols[1] else 104
            amount = 9999 if i == 0 else 150 if i == -1 and sym == self.symbols[0] else 100
            out.append([ts, 103, max(105, close), 100, close, 1, ts + self.step - 1, amount])
        return out

    def scanner(self):
        return discovery.Scanner("http://fixture", "15m", lambda: [], self,
                                 clock=lambda: self.now / 1000)


class DiscoveryTest(unittest.TestCase):
    def test_fresh_trading_spot_only_and_watchlist_excluded(self):
        m = Market(10)
        info = m(discovery.INFO, 1)
        info["symbols"][0]["isSpotTradingAllowed"] = False
        info["symbols"][1]["status"] = "HALT"
        info["symbols"][2]["quoteAsset"] = "BTC"
        rows = m(discovery.TICKERS, 1)
        rows[3]["quoteVolume"] = "NaN"
        rows[4]["closeTime"] -= 601000
        rows[5]["closeTime"] += 70000
        rows[6]["quoteVolume"] = "4999999"
        rows[7].update(highPrice=102, lastPrice=101)
        count, pool = discovery.shortlist(rows + rows, discovery.active_symbols(info),
                                          [m.symbols[8]], m.now)
        self.assertEqual(count, 4)
        self.assertEqual([x["symbol"] for x in pool], [m.symbols[9]])
        with self.assertRaises(ValueError):
            discovery.shortlist(rows, discovery.active_symbols(info), [], m.now + 900000)

    def test_closed_only_ranking_cache_rollover_and_watch_changes(self):
        m = Market()
        s = m.scanner()
        s.scan()
        result = s.view([])
        self.assertEqual([r["symbol"] for r in result["items"]], [m.symbols[1], m.symbols[0]])
        self.assertEqual(result["items"][1]["volume_ratio"], 1.5)
        self.assertEqual(s.view([m.symbols[1]])["matches"], 1)
        self.assertTrue(all("interval=15m" in url for url in m.calls if "klines" in url))
        m.calls.clear()
        s.scan()
        self.assertEqual(len(m.calls), 1)
        m.now = result["close_at"] + m.step
        self.assertEqual(s.view([])["state"], "stale")
        s.scan()
        self.assertEqual(s.view([])["close_at"], m.now)
        self.assertEqual(sum("klines" in url for url in m.calls), 3)

    def test_gaps_and_invalid_volume_do_not_count_as_a_pass(self):
        m = Market()
        raw = m("http://fixture/klines?symbol=S00USDT", 1)
        for field, value in ((0, 0), (6, 0), (7, "inf"), (7, 0), (2, -1)):
            rows = [list(r) for r in raw]
            rows[8][field] = value
            self.assertIsNone(discovery.inspect_bars(datafeed.parse_rows(rows, m.symbols[0]),
                                                     raw[-1][0], m.step))

    def test_failures_do_not_starve_the_next_batch(self):
        m = Market(15)
        m.broken.update(m.symbols[:12])
        s = m.scanner()
        s.scan()
        self.assertEqual((s.result["failed"], s.result["pending"]), (12, 3))
        s.scan()
        self.assertEqual(s.result["checked"], 3)
        m.broken.clear()
        s.scan()
        self.assertEqual(s.view([])["matches"], 2)
        self.assertEqual(s.result["checked"], 15)

    def test_rate_limit_marks_old_result_and_honors_retry_after(self):
        m = Market()
        s = m.scanner()
        s.scan()
        err = urllib.error.HTTPError("fixture", 429, "busy", {"Retry-After": "777"}, None)
        with patch.object(s, "get", side_effect=err), patch.object(
                s.stop_event, "wait", side_effect=lambda delay: s.stop_event.set()) as wait:
            s.run()
        wait.assert_called_once_with(777)
        self.assertEqual(s.view([])["state"], "error")
        self.assertEqual(s.view([])["matches"], 2)

    def runner(self, **kwargs):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        r = run.Runner(os.path.join(tmp.name, "test.db"), ["BTCUSDT"], "always_flat",
                       "http://fixture", interval="15m", discover=True, log=lambda *a: None,
                       **kwargs)
        self.addCleanup(r.close)
        return r

    def test_offline_no_network_and_capacity_enforced_on_server(self):
        m = Market()
        r = self.runner(offline=True, get_json=m, policy=dict(policy.defaults(), max_symbols=1))
        self.assertEqual(r.status()["discovery"]["state"], "offline")
        code, response = r.apply_symbols({"symbols": ["BTCUSDT", "SOLUSDT"]})
        self.assertEqual(code, 400)
        self.assertIn("最多", response["error"])
        self.assertEqual(m.calls, [])

    def test_live_http_discovery_does_not_trade_or_change_list_until_confirmed(self):
        m = Market()
        m.now = int(time.time() * 1000)
        r = self.runner(get_json=m)
        server = live.LiveServer(port=0, status_fn=r.status, set_symbols_fn=r.apply_symbols)
        server.start()
        self.addCleanup(server.stop)
        base = 'http://127.0.0.1:%d/api/' % server.port
        with urllib.request.urlopen(base + 'status', timeout=3) as res:
            st = json.load(res)
        self.assertEqual(st["discovery"]["matches"], 2)
        self.assertEqual(st["watchlist"], ["BTCUSDT"])
        self.assertIsNone(r.store.last_open_time(m.symbols[0], "15m"))
        self.assertIsNone(st["ledger"])
        r._record_discovery()
        r._record_discovery()
        self.assertEqual([e["kind"] for e in r.activity()["events"]], ["discover"])

        def join(sym):
            data = json.dumps(dict(symbols=["BTCUSDT", sym], candidate=sym)).encode()
            req = urllib.request.Request(base + 'symbols', data=data,
                                         headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=3) as res:
                return json.load(res)

        with self.assertRaises(urllib.error.HTTPError) as ex:
            join(m.symbols[2])
        self.assertEqual(ex.exception.code, 409)
        self.assertEqual(watchlist.loads(r.store.get_meta(watchlist.META_KEY)), ["BTCUSDT"])
        self.assertEqual(join(m.symbols[0])["watchlist"], ["BTCUSDT", m.symbols[0]])
        self.assertEqual(r.status()["discovery"]["matches"], 1)
        with self.assertRaises(urllib.error.HTTPError) as ex:
            join(m.symbols[1])  # 老页面不能把刚加进来的第一个挤掉
        self.assertEqual(ex.exception.code, 409)
        self.assertIn(m.symbols[0], r.watchlist)


# ---------------------------------------------------------------- v1.23 策略独立评估
from tradeloupe import strategies                                    # noqa: E402
from tradeloupe.strategies.base import Decision                      # noqa: E402


class DeepMarket(Market):
    """比 Market 多给两根：已收盘的够 22 根，donchian_atr（warmup 21）才判得出来。"""

    def __call__(self, url, timeout):
        if "klines" not in url:
            return Market.__call__(self, url, timeout)
        self.calls.append(url)
        q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        sym = q["symbol"][0]
        if sym in self.broken:
            raise TimeoutError()
        out = []
        for i in range(-22, 1):
            ts = self.now // self.step * self.step + i * self.step
            close = 999 if i == 0 else 107 if i == -1 and sym == self.symbols[1] else 104
            amount = 9999 if i == 0 else 150 if i == -1 and sym == self.symbols[0] else 100
            out.append([ts, 103, max(105, close), 100, close, 1, ts + self.step - 1, amount])
        return out


class FakeStrategy(object):
    """只回"收盘价过线就买"，用来钉判定的接线，不掺真实指标。"""

    label = "假策略"

    def __init__(self, enter_if=105.0, warmup=5, boom=False):
        self.enter_if = enter_if
        self.warmup_n = warmup
        self.boom = boom

    def warmup(self):
        return self.warmup_n

    def prepare(self, bars):
        return {}

    def on_bar(self, bars, i, has_position, cache):
        if self.boom:
            raise RuntimeError("boom")
        return Decision(enter=bars[i]["close"] > self.enter_if, stop_distance=2.0,
                        reason="收盘 %.2f %s %.2f" % (
                            bars[i]["close"], ">", self.enter_if))


class StrategyEvalTest(unittest.TestCase):
    def scanner(self, m, **kw):
        return discovery.Scanner("http://fixture", "15m", kw.pop("watch_fn", lambda: []),
                                 m, clock=lambda: m.now / 1000, **kw)

    def test_verdict_comes_from_the_strategy_and_ranks_first(self):
        m = Market()
        s = self.scanner(m, strategy=FakeStrategy(), strategy_label="假策略")
        s.scan()
        view = s.view([])
        self.assertEqual([r["symbol"] for r in view["items"]], [m.symbols[1], m.symbols[0]])
        first, second = view["items"]
        self.assertTrue(first["eval"]["enter"])
        self.assertAlmostEqual(first["eval"]["stop_pct"], 2.0 / 107 * 100, places=4)
        self.assertIn("收盘 107.00", first["eval"]["reason"])
        self.assertFalse(second["eval"]["enter"])
        self.assertEqual(view["approved"], 1)
        self.assertEqual(view["strategy"]["label"], "假策略")
        self.assertTrue(view["strategy"]["on"])
        self.assertEqual(view["strategy"]["max_bars"], discovery.EVAL_MAX_BARS)
        self.assertEqual(view["strategy"]["source"], "本地策略 假策略")
        self.assertFalse(view["strategy"]["reference"])

    def test_candidate_that_only_moved_price_is_not_called_a_buy(self):
        # 放量但没突破、策略也不认：命中要靠价格事实，排序要靠策略，但"命中≠该买"
        m = Market()
        s = self.scanner(m, strategy=FakeStrategy(enter_if=500.0))
        s.scan()
        view = s.view([])
        self.assertEqual(view["matches"], 2)
        self.assertEqual(view["approved"], 0)
        self.assertEqual([r["symbol"] for r in view["items"]], [m.symbols[1], m.symbols[0]],
                         "策略都不点头时仍按突破、放量排")

    def test_cannot_judge_is_said_out_loud(self):
        m = Market()
        for strategy, state in ((FakeStrategy(warmup=10_000), "too_short"),
                                (FakeStrategy(boom=True), "error"),
                                (None, "off")):
            with self.subTest(state=state):
                s = self.scanner(m, strategy=strategy)
                s.scan()
                ev = s.view([])["items"][0]["eval"]
                self.assertEqual(ev["state"], state)
                self.assertFalse(ev.get("enter"))
                self.assertTrue(ev["text"])

    def test_real_donchian_agrees_and_costs_no_extra_request(self):
        m = DeepMarket()
        s = self.scanner(m, strategy=strategies.load("donchian_atr"),
                         strategy_label="donchian_atr")
        s.scan()
        view = s.view([])
        self.assertEqual(len([u for u in m.calls if "klines" in u]), 3, "一个候选只许一次请求")
        self.assertTrue(view["items"][0]["eval"]["enter"])
        self.assertIn("突破前 20 根最高", view["items"][0]["eval"]["reason"])
        self.assertFalse(view["items"][1]["eval"]["enter"])
        self.assertEqual(view["approved"], 1)

    def test_runner_passes_its_own_strategy_and_never_trades(self):
        m = Market()
        m.now = int(time.time() * 1000)

        def deep(url, timeout):
            return DeepMarket.__call__(m, url, timeout)

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        r = run.Runner(os.path.join(tmp.name, "eval.db"), ["BTCUSDT"], "donchian_atr",
                       "http://fixture", interval="15m", discover=True, get_json=deep,
                       log=lambda *a: None)
        self.addCleanup(r.close)
        self.assertEqual(r.discovery.strategy_label, "donchian_atr")
        self.assertIsNot(r.discovery.strategy, None)
        r.discovery.scan()
        view = r.status()["discovery"]
        self.assertTrue(view["items"], "池外该有候选")
        self.assertTrue(any((it["eval"] or {}).get("enter") for it in view["items"]))
        self.assertEqual(r.store.count_trades(), 0, "池外评估不许下单")
        self.assertEqual(r.watchlist, ["BTCUSDT"], "池外评估不许改进观察池")
        self.assertIsNone(r.store.last_open_time(m.symbols[0], "15m"), "池外不许落库")


class DecisionSourceTest(unittest.TestCase):
    """接了外部大脑时，本地信号只是参考 —— 页面/接口都必须说清谁在决策。"""

    def test_external_brain_is_named(self):
        m = Market()
        s = discovery.Scanner("http://fixture", "15m", lambda: [], m,
                              clock=lambda: m.now / 1000, strategy=FakeStrategy(),
                              decision_source="外部大脑 我的LLM")
        s.scan()
        view = s.view([])
        self.assertEqual(view["strategy"]["source"], "外部大脑 我的LLM")
        self.assertTrue(view["strategy"]["reference"])

    def test_runner_reports_brain_as_the_source(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        r = run.Runner(os.path.join(tmp.name, "brain.db"), ["BTCUSDT"], "donchian_atr",
                       "http://fixture", interval="15m", discover=True, brain_push=True,
                       get_json=Market(), log=lambda *a: None)
        self.addCleanup(r.close)
        self.assertTrue(r.discovery.decision_source.startswith("外部大脑"))
        self.assertTrue(r.status()["discovery"]["strategy"]["reference"])


class DiscoveryPageTest(unittest.TestCase):
    """页面只显示服务端算好的判断，自己不算信号、不算钱。"""

    @classmethod
    def setUpClass(cls):
        with open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                              "web", "template.html"), encoding="utf-8") as fh:
            cls.page = fh.read()

    def test_page_shows_verdict_and_reason_but_does_not_judge(self):
        # 口径必须写到层级：这是"本地策略信号"，没过风控、不会自动下单
        self.assertIn("本地策略信号：买（未过风控）", self.page)
        self.assertIn("本地策略信号：不买", self.page)
        self.assertNotIn("策略会买", self.page, "字面说成'会买'会让人以为系统已决定下单")
        self.assertIn("历史不够，未评估", self.page)
        self.assertIn("r.eval", self.page)
        # 页面不许自己算仓位/金额：候选行里没有 fiat 换算或乘仓位比例的痕迹
        self.assertNotIn("stop_pct * ", self.page)

    def test_rules_text_names_the_strategy(self):
        self.assertIn("独立判断", self.page)
        self.assertIn("入池仍要你点确认", self.page)
        self.assertIn("不会自动下单", self.page)
        self.assertIn("dScopeSrc", self.page, "接了外部大脑时页面必须点名真正的决策源")

class DiscoveryStageTest(unittest.TestCase):
    """扫描链路最长的一步是"取全市场清单"：页面要说清卡在哪一步，别只写"正在连接"。"""

    def test_stage_says_which_step_is_slow(self):
        m = Market()
        s = discovery.Scanner("http://fixture", "15m", lambda: [], m,
                              clock=lambda: m.now / 1000, strategy=FakeStrategy())
        self.assertEqual((s.view([])["state"], s.view([])["stage"]), ("loading", "universe"))
        s.scan()
        s._stage("universe")            # 已经有结果了：不许把 ok 退回 loading
        self.assertEqual(s.view([])["state"], "ok")
        self.assertEqual(s.result["stage"], "checked")
