"""曲线抽点：只测三件事 —— 首尾在、点数受控、末点等于账本终值。

为什么值得单独钉：这条曲线是页面净值图的唯一来源，抽点抽错了会让"图上末端"和
"最终净值"这两个数字对不上，那正是本项目最不允许的"同一件事两种说法"。
"""
import random
import unittest

from tradeloupe import engine, snapshot, strategies


def synth_bars(n=4000, seed=7):
    rnd = random.Random(seed)
    price, out = 30_000.0, []
    for i in range(n):
        drift = rnd.gauss(0, 0.012)
        price = max(1.0, price * (1 + drift))
        high = price * (1 + abs(rnd.gauss(0, 0.004)))
        low = price * (1 - abs(rnd.gauss(0, 0.004)))
        out.append({"ts": 1_735_689_600_000 + i * 4 * 3600 * 1000,
                    "open": price, "high": high, "low": low, "close": price})
    return out


class TestDownsample(unittest.TestCase):
    def test_short_list_untouched(self):
        pts = [[0, 1.0], [1, 2.0], [2, 3.0]]
        self.assertEqual(snapshot._downsample(pts, 720), pts)

    def test_long_list_capped(self):
        # 目标 720 点；实际 step 取整后允许略超（4335 根 → 724 点），但必须远小于原始根数
        pts = [[i, float(i)] for i in range(4335)]
        out = snapshot._downsample(pts, 720)
        self.assertLess(out.__len__(), 800)
        self.assertGreater(len(out), 600)

    def test_first_and_last_kept(self):
        pts = [[i, float(i)] for i in range(4335)]
        out = snapshot._downsample(pts, 720)
        self.assertEqual(out[0], [0, 0.0])
        self.assertEqual(out[-1], [4334, 4334.0])

    def test_last_value_matches_not_last_index(self):
        # 长度不是 step 整数倍时，末点必须单独补，不能靠切片带出来
        pts = [[i, float(i)] for i in range(1000)]
        out = snapshot._downsample(pts, 333)
        self.assertEqual(out[-1][0], 999)

    def test_single_point(self):
        self.assertEqual(snapshot._downsample([[5, 1.0]], 720), [[5, 1.0]])


class TestBuildSymbolCurves(unittest.TestCase):
    def test_curve_tail_equals_metrics_final(self):
        bars = synth_bars()
        s = snapshot.build_symbol(bars, "donchian_atr", 10_000.0, "TESTUSDT")
        self.assertEqual(s["equity"][-1][1], s["metrics"]["final"])
        self.assertEqual(s["equity"][0][0], bars[0]["ts"])
        self.assertEqual(s["equity"][-1][0], bars[-1]["ts"])

    def test_curve_is_downsampled_but_ordered(self):
        bars = synth_bars()
        s = snapshot.build_symbol(bars, "donchian_atr", 10_000.0, "TESTUSDT")
        self.assertLess(len(s["equity"]), len(bars))
        ts = [p[0] for p in s["equity"]]
        self.assertEqual(ts, sorted(ts))
        self.assertEqual(len(s["equity"]), len(s["drawdown"]))

    def test_drawdown_never_positive(self):
        bars = synth_bars()
        s = snapshot.build_symbol(bars, "donchian_atr", 10_000.0, "TESTUSDT")
        self.assertTrue(all(p[1] <= 0 for p in s["drawdown"]))

    def test_deterministic(self):
        bars = synth_bars()
        a = snapshot.build_symbol(bars, "dip_buyer_atr", 10_000.0, "TESTUSDT")
        b = snapshot.build_symbol(bars, "dip_buyer_atr", 10_000.0, "TESTUSDT")
        self.assertEqual(a["equity"], b["equity"])


if __name__ == "__main__":
    unittest.main()
