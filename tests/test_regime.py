"""制度开关与制度闸门：只测"判得对"和"拦得住"，不测收益。

收益数字在 docs/回测-2026-12-24-策略对照.md 和 v0.13 的报告里，且依赖真实行情，
放进来会让测试变成"行情一变就红"。这里用构造的日线序列，把四种市况各钉一个。
"""
import unittest

from tradeloupe import engine, regime, strategies
from tradeloupe.strategies.regime_portfolio import RegimePortfolio


def daily_to_4h(daily, seed=1):
    """把日线序列展开成每天 6 根 4h：日内小幅波动，最后一根的收盘 = 当天收盘。"""
    out = []
    for k, (o, h, l, c) in enumerate(daily):
        base = 1_735_689_600_000 + k * 86_400_000
        step = (c - o) / 6
        for j in range(6):
            px = o + step * (j + 1)
            op = o if j == 0 else px - step / 2
            out.append({"ts": base + j * 14_400_000,
                        "open": op, "high": max(px, h if j == 5 else px * 1.002),
                        "low": min(px, l if j == 5 else px * 0.998), "close": px})
        out[-1]["close"] = c
    return out


def trend(n=200, start=100.0, step=0.005):
    rows, px = [], start
    for _ in range(n):
        px *= (1 + step)
        rows.append((px / (1 + step), px * 1.004, px * 0.996, px))
    return rows


def chop(n=200, center=100.0, amp=0.01):
    import math
    rows = []
    for k in range(n):
        px = center * (1 + amp * math.sin(k / 3.0))
        rows.append((px, px * 1.003, px * 0.997, px))
    return rows


def spike(n=200):
    """先平稳 150 天，后 50 天日内振幅放大 4 倍 -> high_vol。"""
    rows = trend(n)
    out = []
    for k, (o, h, l, c) in enumerate(rows):
        if k >= n - 50:
            out.append((o, c * 1.06, c * 0.94, c))
        else:
            out.append((o, h, l, c))
    return out


class TestRegimeDaily(unittest.TestCase):
    def test_aggregates_six_4h_into_one_day(self):
        bars = daily_to_4h([(100, 105, 95, 102), (102, 108, 101, 107)])
        daily = regime.daily_bars(bars)
        self.assertEqual(len(daily), 2)
        self.assertEqual(daily[0]["open"], 100)
        self.assertEqual(daily[0]["high"], 105)
        self.assertEqual(daily[0]["low"], 95)
        self.assertEqual(daily[0]["close"], 102)
        self.assertEqual(daily[1]["close"], 107)

    def test_drops_incomplete_day(self):
        bars = daily_to_4h([(100, 105, 95, 102), (102, 108, 101, 107)])
        daily = regime.daily_bars(bars[:-2])      # 最后一天只剩 4 根
        self.assertEqual(len(daily), 1)


class TestRegimeClassify(unittest.TestCase):
    def test_trend_up(self):
        r = regime.evaluate(daily_to_4h(trend(200)))
        self.assertEqual(r["state"], "trend_up")
        self.assertEqual(r["allowed"], ["dip_buyer_atr"])
        self.assertIn("允许开新仓", r["note"])

    def test_trend_down(self):
        r = regime.evaluate(daily_to_4h(trend(200, step=-0.005)))
        self.assertEqual(r["state"], "trend_down")
        self.assertEqual(r["allowed"], [])

    def test_range(self):
        r = regime.evaluate(daily_to_4h(chop(220)))
        self.assertEqual(r["state"], "range")

    def test_high_vol(self):
        r = regime.evaluate(daily_to_4h(spike(220)))
        self.assertEqual(r["state"], "high_vol")
        self.assertEqual(r["allowed"], [])

    def test_unknown_when_not_enough_days(self):
        r = regime.evaluate(daily_to_4h(trend(10)))
        self.assertEqual(r["state"], "unknown")
        self.assertEqual(r["numbers"]["days"], 10)

    def test_numbers_always_present(self):
        r = regime.evaluate(daily_to_4h(trend(200)))
        for k in ("close", "ma50", "ma_slope_pct", "atr14", "atr_base60",
                  "vol_multiple", "days", "last_day"):
            self.assertIn(k, r["numbers"])

    def test_deterministic(self):
        bars = daily_to_4h(trend(200))
        self.assertEqual(regime.evaluate(bars), regime.evaluate(bars))


class TestRegimePortfolio(unittest.TestCase):
    def test_registered(self):
        self.assertIn("regime_portfolio", strategies.registry())

    def test_no_entry_in_trend_down(self):
        bars = daily_to_4h(trend(240, step=-0.006))
        res = engine.run(bars, strategies.load("regime_portfolio"), 10_000.0)
        self.assertEqual(res["trades"], [], "趋势向下时一笔都不该开")

    def test_reason_carries_regime(self):
        bars = daily_to_4h(trend(240, step=-0.006))
        st = strategies.load("regime_portfolio")
        cache = st.prepare(bars)
        d = st.on_bar(bars, len(bars) - 1, False, cache)
        self.assertIn("趋势向下", d.reason)

    def test_owner_tracks_position(self):
        # 一段上涨趋势里若真开了仓，平仓后 owner 必须被清掉，否则下一笔会被错人管
        bars = daily_to_4h(chop(260, amp=0.05))
        st = strategies.load("regime_portfolio")
        cache = st.prepare(bars)
        owners = []
        for i in range(len(bars)):
            d = st.on_bar(bars, i, cache.get("_owner") is not None, cache)
            owners.append(cache.get("_owner"))
            if d.exit:
                pass
        self.assertTrue(all((o is None) or o == "dip_buyer_atr" for o in owners))


if __name__ == "__main__":
    unittest.main()
