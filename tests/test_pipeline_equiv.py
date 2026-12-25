"""一条链的证明：单标的全仓时，PortfolioPipeline 必须和 engine.run() 算出同一笔账。

这是"回测和运行共用同一份状态机"能不能成立的前提。
如果哪天有人给 pipeline 加了个 run() 没有的规则（或者反过来），这条测试会先炸，
而不是等页面上两个数字对不上才被发现 —— v1.1 那次制度口径 bug 就是这么来的。
"""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tradeloupe import engine, strategies

H4 = 4 * 3_600_000
T0 = 1_700_000_000_000


def _bars(shift=0, n=160):
    """横盘 → 突破上涨 → 回落。够 donchian 进一次、出一次、也可能止损一次。"""
    out, px = [], 100.0
    for i in range(n):
        j = i - shift
        if j < 30:
            px *= 1.0
        elif j < 100:
            px *= 1.011
        else:
            px *= 0.983
        out.append({"ts": T0 + i * H4, "open": round(px, 6),
                    "high": round(px * 1.007, 6), "low": round(px * 0.993, 6),
                    "close": round(px, 6)})
    return out


def _key(t):
    """只比会影响钱的东西：进出时刻、净额、原因。"""
    return (t["entry_ts"], t["exit_ts"], round(t["net"], 9), t["reason"])


class PipelineEquivalenceTest(unittest.TestCase):
    def test_donchian_single_symbol_full_equals_run(self):
        bars = _bars(0)
        r = engine.run(bars, strategies.load("donchian_atr"), 10_000.0)
        a = engine.PortfolioPipeline({"AAAUSDT": bars},
                                     lambda: strategies.load("donchian_atr"),
                                     sizing="full").run()["account"]
        self.assertGreater(len(r["trades"]), 0, "这组数据必须真的成交过，否则测了个空")
        self.assertEqual([_key(t) for t in r["trades"]],
                         [_key(t) for t in a["trades"]])
        self.assertAlmostEqual(r["final"], a["final"], places=9)

    def test_regime_single_symbol_full_equals_run(self):
        bars = _bars(7)
        r = engine.run(bars, strategies.load("regime_portfolio"), 10_000.0)
        a = engine.PortfolioPipeline({"AAAUSDT": bars},
                                     lambda: strategies.load("regime_portfolio"),
                                     sizing="full").run()["account"]
        self.assertEqual([_key(t) for t in r["trades"]],
                         [_key(t) for t in a["trades"]])
        self.assertAlmostEqual(r["final"], a["final"], places=9)

    def test_full_means_all_in_not_capped(self):
        """full 必须是"把现金全投进去"，不是"每仓最多 initial"。

        这两者在一路赚钱之后会差出好几个点：赚到 12,000 之后，
        全押应该投 12,000，封顶只投 10,000。上一版就是错在封顶。
        """
        bars = _bars(0)
        strat = strategies.load("donchian_atr")
        a = engine.PortfolioPipeline({"AAAUSDT": bars},
                                     lambda: strategies.load("donchian_atr"),
                                     sizing="full").run()["account"]
        # 找第一笔之后的第二笔买入：它的 cash_before 应该等于当时全部现金，
        # 而不是初始资金 10,000（除非恰好相等）
        r = engine.run(bars, strat, 10_000.0)
        # 最硬的验证：全程与 run() 一致（run 没有任何仓位上限）
        self.assertEqual([_key(t) for t in r["trades"]],
                         [_key(t) for t in a["trades"]])
        self.assertAlmostEqual(r["final"], a["final"], places=9)

    def test_equal_does_not_leak_single_symbol_assumption(self):
        """equal 模式：两个标的各拿一半钱，不能有任何一仓超过 initial/2。"""
        data = {"AAAUSDT": _bars(0), "BBBUSDT": _bars(5)}
        a = engine.PortfolioPipeline(data, lambda: strategies.load("donchian_atr"),
                                     sizing="equal").run()["account"]
        self.assertEqual(a["budget"], 5_000.0)
        for e in a["entries"]:
            self.assertLessEqual(e["notional"], 5_000.0 * 1.001,
                                 "单笔买入不该超过自己那一份预算")


if __name__ == "__main__":
    unittest.main()
