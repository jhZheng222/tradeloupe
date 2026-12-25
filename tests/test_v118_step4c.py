"""v1.18 补丁2：ZCode 复检 9d0c953 仍未修的 4 个 P1 + 4 个小项。

这一组钉的是"用户会亲眼看见的错"：

1. **20:00 那根 4h 是推流写进来的**：cycle 只看 REST 的 inserted 就会停在旧 K 线上；
2. **坏价格（0 / NaN）**：equal / full 以前直接除，ZeroDivisionError 或 qty=nan 进账本；
3. **同一批标的换个顺序**：账本不能变（run_id 里没有顺序，变了就会对账不平）；
4. **预占假拦**：组合额度只够开半仓时，应该缩着开，而不是报"排不进去"；
5. 收尾：run_klines 退出前要把每条 sleeve 收干净（socket 最长阻塞 5 秒）；
6. 页面：`beat.new_bars=0` 不许回落到旧的 scan 值；4h 收盘倒计时按 UTC 取整。
"""
from __future__ import annotations

import math
import os
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import run as runmod                                         # noqa: E402
from tradeloupe import engine, livefeed, policy, store       # noqa: E402
from tradeloupe.strategies.base import Decision               # noqa: E402

TS0 = 1_735_689_600_000
INT = 14_400_000


def mk_prices(n=40, start=100.0, drift=0.5):
    return [{"ts": TS0 + i * INT, "open": start + i * drift,
             "high": (start + i * drift) * 1.003,
             "low": (start + i * drift) * 0.997,
             "close": start + i * drift} for i in range(n)]


class BuyOnce:
    """第一根之后一直喊买，止损 5%。"""

    name = "buyonce"
    label = "只喊买"
    rules = "测试"
    p = {}

    def __init__(self):
        self.i = -1

    def prepare(self, bars):
        return {}

    def warmup(self):
        return 0

    def on_bar(self, bars, i, held, cache):
        bar = bars[i]
        return Decision(enter=(i >= 1), stop_distance=(bar["close"] * 0.05),
                        reason="测试喊买")


class StreamBarCounterTest(unittest.TestCase):
    def test_decision_interval_increments_and_is_taken_once(self):
        fake = SimpleNamespace(_lock=threading.Lock(), _kline_new_decision=0)
        fake._take_stream_new = runmod.Runner._take_stream_new.__get__(fake)
        fake._kline_new_decision = 3
        self.assertEqual(fake._take_stream_new(), 3)
        self.assertEqual(fake._take_stream_new(), 0, "取过一次就清零，不能重复触发重建")

    def test_context_interval_does_not_count_as_decision_new(self):
        path = os.path.join(tempfile.mkdtemp(), "t.db")
        conn = store.connect(path)
        conn.executescript(store.KLINE_V2_SCHEMA)
        conn.execute("INSERT INTO klines_v2(symbol, interval, open_time, open, high, low,"
                     " close, close_time) VALUES ('BTCUSDT','4h',?,1,1,1,1,?)",
                     (TS0 - INT, TS0))
        conn.commit()
        conn.close()
        st = store.Store(path)
        try:
            fake = SimpleNamespace(
                _lock=threading.Lock(), _db_lock=threading.Lock(),
                store=st, feed=SimpleNamespace(interval="4h"),
                watchlist=["BTCUSDT"], _bar_event=threading.Event(),
                kline_new=0, _kline_new_decision=0)
            fake._kline_intervals = lambda: ["4h", "1h", "15m"]
            fake._on_kline_closed = runmod.Runner._on_kline_closed.__get__(fake)
            bar = {"ts": TS0, "open": 1, "high": 1, "low": 1, "close": 1,
                   "close_ts": TS0 + INT - 1}
            fake._on_kline_closed("BTCUSDT", "1h", dict(bar))
            self.assertEqual(fake._kline_new_decision, 0,
                             "1h 上下文每根都算的话，会每分钟重建一次快照")
            fake._on_kline_closed("BTCUSDT", "4h", dict(bar))
            self.assertEqual(fake._kline_new_decision, 1)
            self.assertEqual(fake.kline_new, 2)
        finally:
            st.close()


class BadPriceTest(unittest.TestCase):
    def _run(self, sizing, bad):
        bars = mk_prices(12)
        bars[2]["open"] = bad
        bars[2]["close"] = bad
        bars[2]["high"] = bad
        bars[2]["low"] = bad
        books = {"AAAUSDT": bars}
        pol = policy.defaults()
        pol["sizing"] = sizing
        return engine.run_portfolio(books, lambda: BuyOnce(), initial=10_000.0,
                                    sizing=sizing, policy=pol)["account"]

    def test_equal_and_full_survive_zero_price(self):
        for sizing in ("equal", "full"):
            out = self._run(sizing, 0.0)
            for t in out.get("trades") or []:
                self.assertTrue(all(math.isfinite(t.get(k, 0.0))
                                    for k in ("entry_px", "exit_px", "qty")),
                                "坏价格不许变成 0/NaN 的成交")

    def test_equal_and_full_survive_nan_price(self):
        for sizing in ("equal", "full"):
            out = self._run(sizing, float("nan"))
            for t in out.get("trades") or []:
                self.assertTrue(math.isfinite(t.get("qty") or 0.0))
            for p in (out.get("open_at_end") or {}).values() if isinstance(
                    out.get("open_at_end"), dict) else []:
                self.assertTrue(math.isfinite(p["qty"]), "NaN 价格不许换来 NaN 持仓")

    def test_risk_sizing_blocks_bad_price_with_reason(self):
        out = self._run("risk", 0.0)
        codes = [b.get("code") for b in (out.get("blocks") or [])]
        self.assertIn("too_small", codes)


class OrderDeterminismTest(unittest.TestCase):
    def test_same_symbols_different_order_same_account(self):
        books = {"S%dUSDT" % i: mk_prices(20, start=100.0 + i) for i in range(3)}
        pol = policy.defaults()
        a = engine.run_portfolio(books, lambda: BuyOnce(), initial=10_000.0,
                                 order=["S0USDT", "S1USDT", "S2USDT"],
                                 sizing="risk", policy=pol)["account"]
        b = engine.run_portfolio(books, lambda: BuyOnce(), initial=10_000.0,
                                 order=["S2USDT", "S0USDT", "S1USDT"],
                                 sizing="risk", policy=pol)["account"]
        self.assertAlmostEqual(a["final"], b["final"], places=6)
        self.assertEqual([(t["symbol"], round(t["qty"], 8)) for t in a["trades"]],
                         [(t["symbol"], round(t["qty"], 8)) for t in b["trades"]],
                         "改顺序只能改显示，不能改谁先拿到风险额度")


class ReserveShrinkTest(unittest.TestCase):
    def test_tight_open_risk_opens_smaller_instead_of_blocking(self):
        books = {"AAAUSDT": mk_prices(20)}
        pol = policy.defaults()
        pol.update({"sizing": "risk", "risk_pct": 1.0, "max_open_risk_pct": 0.5})
        out = engine.run_portfolio(books, lambda: BuyOnce(), initial=10_000.0,
                                   sizing="risk", policy=pol)["account"]
        self.assertTrue(out["trades"], "额度只够半仓时应该缩着开，不是拦下")
        codes = [b.get("code") for b in (out.get("blocks") or [])]
        self.assertNotIn("open_risk_full", codes)


class SleeveJoinTest(unittest.TestCase):
    def test_run_klines_waits_for_sleeves_on_exit(self):
        alive_after = []
        orig = livefeed.connect_stream

        def fake_connect(url, on_text, sleeve_stop, idle_timeout=90):
            # 模拟"忽略 stop 直到 recv 超时"：0.4 秒后才醒，期间 stop 已置位
            deadline = time.monotonic() + 0.4
            while time.monotonic() < deadline:
                time.sleep(0.02)
            alive_after.append(True)
            return None

        livefeed.connect_stream = fake_connect
        stop = threading.Event()
        th = threading.Thread(
            target=livefeed.run_klines,
            args=(lambda: ["BTCUSDT"], lambda: ["4h"], lambda *a: 1, stop),
            kwargs={"log": lambda *_: None, "wake_s": 0.05},
            daemon=True)
        try:
            th.start()
            time.sleep(0.15)
            stop.set()
            th.join(timeout=10.0)
            self.assertFalse(th.is_alive(), "run_klines 必须把 sleeve 收完再退出")
            self.assertTrue(alive_after, "假连接至少跑过一次，否则这条测试没意义")
        finally:
            livefeed.connect_stream = orig


class PageWiringTest(unittest.TestCase):
    def test_template_does_not_fall_back_on_zero_new_bars(self):
        path = os.path.join(ROOT, "web", "template.html")
        with open(path, encoding="utf-8") as fh:
            html = fh.read()
        self.assertIn("ACT.beat.new_bars != null", html)

    def test_next4h_close_uses_utc_boundary(self):
        path = os.path.join(ROOT, "web", "template.html")
        with open(path, encoding="utf-8") as fh:
            html = fh.read()
        self.assertIn("STEP4H", html)
        self.assertIn("Math.floor(nowMs / STEP4H)", html)

    def test_context_tfs_is_one_hour_and_fifteen_minutes(self):
        self.assertEqual(tuple(runmod.CONTEXT_TFS), ("1h", "15m"))


if __name__ == "__main__":
    unittest.main()
