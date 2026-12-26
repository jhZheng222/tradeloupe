"""v1.18 第 4 步补丁：扫描卡不再让人以为"系统没在扫"。

用户 12-25 的原话是"扫描次数一直没有变，你是不是骗我的"。
原因不是没扫，而是卡上那个大数字是**历史回放计数**（10 标的 × 约 4,340 根 4h），
只有新的一根 4h 收盘才 +1 —— 四小时才动一次的米，摆在最显眼的位置。

这里钉四件事：
1. `/api/activity` 每一拍都带 `beat`（第几拍/检查几个/本拍几根新 K 线），
   并且它跟着 `cycles` 走，不像 `scan` 只在重算快照时才写；
2. 扫描卡主数字取 `beat`（不是 `scan`），单位是"拍"；
3. 页面直说"下一根 4h 收盘 HH:MM —— 那一刻才重新问策略"；
4. 历史回放降级为副行，漏斗第一格改叫"历史回放 4h K 线"，观察池数字带单位。
"""
from __future__ import annotations

import os
import sys
import threading
import unittest
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import run as runmod                                          # noqa: E402

TEMPLATE = os.path.join(ROOT, "web", "template.html")


def _runner(**over):
    base = dict(
        _lock=threading.Lock(), _events=[], _event_seq=0, _cycles_hist=[],
        last_cycle_at=1_700_000_000_000, last_cycle_ms=1200, poll_seconds=30,
        cycles=7, new_bars=0, _last_scan=None, _beat=None,
    )
    base.update(over)
    return SimpleNamespace(**base)


class ActivityBeatTest(unittest.TestCase):
    def test_activity_reports_a_beat_every_time(self):
        r = _runner(_beat={"cycle": 7, "ts": 1, "new_bars": 0, "bars": 10})
        a = runmod.Runner.activity(r, limit=5)
        self.assertEqual(a["beat"]["cycle"], 7)
        self.assertEqual(a["beat"]["bars"], 10)

    def test_beat_moves_even_when_scan_is_stale(self):
        # 线上就是这种状态：没新 K 线 → _last_scan 停在 107，但拍数一直在涨
        stale_scan = {"ts": 1, "cycle": 107, "new_bars": 0, "bars": 10, "per": []}
        r = _runner(cycles=108, _last_scan=stale_scan,
                    _beat={"cycle": 108, "ts": 2, "new_bars": 0, "bars": 10})
        a = runmod.Runner.activity(r, limit=5)
        self.assertEqual(a["scan"]["cycle"], 107, "scan 允许是旧的")
        self.assertEqual(a["beat"]["cycle"], 108, "拍数必须是新的")

    def test_activity_without_beat_does_not_crash(self):
        a = runmod.Runner.activity(_runner(), limit=5)
        self.assertIsNone(a["beat"])


class ScanCardTemplateTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(TEMPLATE, encoding="utf-8") as fh:
            cls.html = fh.read()

    def test_main_number_is_the_beat(self):
        self.assertIn("ACT.beat", self.html)
        self.assertIn('unit: LIVE ? "拍" : "根"', self.html)

    def test_says_when_the_next_bar_closes(self):
        # v1.21：周期可配，"下一根 X 收盘"的 X 来自 meta.timeframe（TF），
        # 静态标记里留的是 4h 默认值 + 由 boot() 改写。
        self.assertIn("下一根 4h 收盘", self.html)
        self.assertIn("function next4hClose(", self.html)
        self.assertIn("那一刻才重新问策略", self.html)
        self.assertIn('"下一根 " + TF + " 收盘 "', self.html)

    def test_history_replay_is_demoted(self):
        # v1.21：漏斗标题按周期渲染（TF 可能是 15m），所以查的是模板串而不是写死的 4h
        self.assertIn("历史回放 ${TF} K 线", self.html)
        self.assertNotIn("<div class=\"k\">① 扫描</div>", self.html,
                         "漏斗第一格不许再叫「扫描」——它就是回放根数")

    def test_pool_count_carries_its_unit(self):
        self.assertIn('" 个 / 上限 "', self.html)
        self.assertNotIn('扫描标的（几个）', self.html)


if __name__ == "__main__":
    unittest.main()
