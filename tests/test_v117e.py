"""v1.17e：定仓口径必须从 policy 里捞出来，别等调用方传。

ZCode 在 `454b892` 复检时抓到：`run.py` 走的是
`snapshot.build_payload(..., policy=self.policy)`，**没传 sizing**；
`build_payload` 的 `sizing=None` 又原样传给 `build_symbol`，
`engine.screen(decision, has_pos, None)` 于是按 equal 判 —— 账户在按风险定仓，
焦点卡与第 3 步却按"等额分仓"把"没给止损距离"写成拦下。

修法：`build_payload` 里先算 `eff_sizing = sizing or policy["sizing"] or "equal"`，
账户与单标的焦点卡都吃同一份。
"""
from __future__ import annotations

import os
import sys
import traceback
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from tradeloupe import policy, snapshot                        # noqa: E402


def mk_bars(prices, step=4 * 3600 * 1000):
    return [{"ts": i * step, "open": p, "high": p * 1.01, "low": p * 0.99,
             "close": p, "volume": 1.0} for i, p in enumerate(prices)]


BARS = mk_bars([100.0, 101.0, 102.0, 103.0, 104.0, 105.0, 106.0, 107.0,
                108.0, 109.0, 110.0, 111.0, 112.0, 113.0, 114.0, 115.0,
                116.0, 117.0, 118.0, 119.0, 120.0, 121.0, 122.0, 123.0, 124.0])


class PolicySizingReachesScreenTest(unittest.TestCase):
    def _payload(self, pol):
        return snapshot.build_payload(
            {"BTCUSDT": BARS}, strategy_name="donchian_atr", initial=10_000.0,
            generated_at=0, policy=pol)

    def test_policy_sizing_is_used_when_caller_forgets(self):
        pol = dict(policy.defaults())
        pol["sizing"] = "risk"
        payload = self._payload(pol)
        self.assertEqual(payload["account"]["sizing"], "risk",
                         "账户这本必须按 policy 的定仓口径")

    def test_equal_policy_still_equal(self):
        pol = dict(policy.defaults())
        pol["sizing"] = "equal"
        payload = self._payload(pol)
        self.assertEqual(payload["account"]["sizing"], "equal")

    def test_screen_really_receives_risk(self):
        """ZCode 那条：走 build_payload 的真实路径，screen() 收到的必须是 risk。"""
        pol = dict(policy.defaults())
        pol["sizing"] = "risk"
        seen = []
        real = snapshot.engine.screen

        def spy(decision, has_position, sizing="equal"):
            # 只关心 build_symbol（焦点卡/第 1–4 步）这一处；
            # engine.run 自己那次是"单标的基线"，本来就按 equal，不动它。
            if "build_symbol" in [f.name for f in traceback.extract_stack()]:
                seen.append(sizing)
            return real(decision, has_position, sizing)

        with mock.patch.object(snapshot.engine, "screen", side_effect=spy):
            self._payload(pol)
        self.assertTrue(seen, "build_symbol 应当真的问过 screen()")
        self.assertEqual(set(seen), {"risk"},
                         "每一标的的 screen() 都必须拿到 policy 的 risk")

    def test_explicit_sizing_wins_over_policy(self):
        pol = dict(policy.defaults())
        pol["sizing"] = "risk"
        payload = snapshot.build_payload(
            {"BTCUSDT": BARS}, strategy_name="donchian_atr", initial=10_000.0,
            generated_at=0, policy=pol, sizing="equal")
        self.assertEqual(payload["account"]["sizing"], "equal",
                         "显式传的 sizing 优先（对照实验靠它）")


if __name__ == "__main__":
    unittest.main()
