"""v0.8 运行控制台的数据契约：/api/activity 有什么、什么时候才记一条事件。

不联网、不开浏览器：只把 Runner 的事件与生命周期这一段拿出来，喂给它假的 last_decision。
页面上的"活"必须来自这里，所以这里错一个字，页面就在说谎。
"""
from __future__ import annotations

import collections
import json
import os
import sys
import threading
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import run  # noqa: E402


def decision(**kw):
    base = {"bar_ts": 1735689600000, "close": 100.0, "upper": 101.0, "gap_pct": -1.0,
            "exit_line": 95.0, "has_position": False, "signal": False,
            "risk_state": "idle", "risk_code": "", "risk_note": "", "action": "不动手",
            "entry_px": None, "data_ok": True}
    base.update(kw)
    return base


def fake_runner(defs, last_cycle_at=None, cycle_ms=None, poll=60, cycles=1):
    """只造 event/activity 用到的那几个属性，不碰数据库和网络。"""
    r = run.Runner.__new__(run.Runner)
    r._lock = threading.Lock()
    r._events = collections.deque(maxlen=400)
    r._cycles_hist = collections.deque(maxlen=40)
    r._event_seq = 0
    r._last_event_key = {}
    r._last_scan = None
    r.cycles = cycles
    r.poll_seconds = poll
    r.last_cycle_at = last_cycle_at
    r.last_cycle_ms = cycle_ms
    r.new_bars = 0
    r._state_json = json.dumps({"symbols": {k: {"last_decision": v} for k, v in defs.items()}})
    return r


class BeatHistoryTest(unittest.TestCase):
    """"心跳节奏"那张小图只画真实的每拍耗时，这里钉住它与 activity 的契约。"""

    def test_recent_cycles_appears_in_activity(self):
        r = fake_runner({"BTCUSDT": decision()})
        r._cycles_hist.append({"ts": 1735689600000, "ms": 120, "bars": 0})
        r._cycles_hist.append({"ts": 1735689660000, "ms": 340, "bars": 1})
        a = r.activity()
        self.assertEqual(len(a["recent_cycles"]), 2)
        self.assertEqual(a["recent_cycles"][-1]["bars"], 1)
        self.assertEqual(a["recent_cycles"][-1]["ms"], 340)

    def test_activity_survives_runner_without_history(self):
        r = fake_runner({"BTCUSDT": decision()})
        del r._cycles_hist
        self.assertEqual(r.activity()["recent_cycles"], [], "没有历史也不能抛，页面会被 500 打断")


class EventStreamTest(unittest.TestCase):
    def kinds(self, r):
        return [e["kind"] for e in list(r._events)]

    def test_first_cycle_says_boot_and_scan_digest(self):
        r = fake_runner({"BTCUSDT": decision()})
        r._record_cycle(0)
        self.assertEqual(self.kinds(r), ["boot"], "第一拍只该有一条启动说明")
        scan = r._last_scan
        self.assertEqual(scan["cycle"], 1)
        self.assertEqual(scan["bars"], 1)
        self.assertIn("第 1 拍", scan["text"])
        self.assertIn("BTCUSDT", scan["per"][0]["text"])

    def test_same_state_twice_records_nothing_new(self):
        """状态没变就不许往事件流里塞东西，否则每 60 秒一条会把真事埋掉。"""
        r = fake_runner({"BTCUSDT": decision()})
        r._record_cycle(0)
        r.cycles = 2
        r._record_cycle(0)
        r.cycles = 3
        r._record_cycle(0)
        self.assertEqual(self.kinds(r), ["boot"], "同一个状态连着三拍，只该有启动那一条")
        self.assertEqual(r._last_scan["cycle"], 3, "扫描摘要还是要每拍更新")

    def test_new_bar_is_recorded(self):
        r = fake_runner({"BTCUSDT": decision()})
        r._record_cycle(0)
        r.cycles = 2
        r._record_cycle(3)                     # 这一拍真的拿到 3 根新 K 线
        self.assertIn("bar", self.kinds(r))

    def test_signal_then_pass_is_recorded(self):
        r = fake_runner({"ETHUSDT": decision()})
        r._record_cycle(0)
        r.cycles = 2
        r._record_cycle(0)
        r._record_cycle_decision = None
        r._state_json = json.dumps({"symbols": {"ETHUSDT": {"last_decision": decision(
            bar_ts=1735689600000 + 4 * 3600 * 1000, signal=True, risk_state="pass",
            action="下一根开盘买入")}}})
        r.cycles = 3
        r._record_cycle(0)
        kinds = self.kinds(r)
        self.assertIn("signal", kinds)
        self.assertIn("pass", kinds)

    def test_signal_text_does_not_fake_a_donchian_channel(self):
        """大脑模式没有 upper：事件不能说"突破前 20 根最高 —"。"""
        r = fake_runner({"ETHUSDT": decision()})
        r._record_cycle(0)
        r._state_json = json.dumps({"symbols": {"ETHUSDT": {"last_decision": decision(
            bar_ts=1735689600000 + 4 * 3600 * 1000, signal=True, upper=None,
            exit_line=None, reason="通道没给触发线，我决定买")}}})
        r.cycles = 2
        r._record_cycle(0)
        sig = [e for e in r._events if e["kind"] == "signal"]
        self.assertEqual(len(sig), 1)
        self.assertNotIn("前 20 根最高", sig[0]["text"])
        self.assertNotIn("—", sig[0]["text"])
        self.assertIn("出现买入信号", sig[0]["text"])

    def test_signal_text_keeps_channel_when_strategy_gives_one(self):
        r = fake_runner({"ETHUSDT": decision()})
        r._record_cycle(0)
        r._state_json = json.dumps({"symbols": {"ETHUSDT": {"last_decision": decision(
            bar_ts=1735689600000 + 4 * 3600 * 1000, signal=True, upper=1590.5)}}})
        r.cycles = 2
        r._record_cycle(0)
        sig = [e for e in r._events if e["kind"] == "signal"]
        self.assertIn("前 20 根最高", sig[0]["text"])

    def test_block_text_comes_from_the_field(self):
        r = fake_runner({"BTCUSDT": decision()})
        r._record_cycle(0)
        r._state_json = json.dumps({"symbols": {"BTCUSDT": {"last_decision": decision(
            signal=True, risk_state="blocked", risk_code="already_in_position",
            risk_note="已经有一笔在手上，不重复买")}}})
        r.cycles = 2
        r._record_cycle(0)
        blocks = [e for e in r._events if e["kind"] == "block"]
        self.assertEqual(len(blocks), 1)
        self.assertIn("不重复买", blocks[0]["text"], "拦截原话必须来自快照，不许页面自己编")

    def test_position_flip_makes_fill_and_exit(self):
        r = fake_runner({"BTCUSDT": decision()})
        r._record_cycle(0)
        r._state_json = json.dumps({"symbols": {"BTCUSDT": {"last_decision": decision(
            has_position=True, entry_px=123.45, unrealized_pct=0.01)}}})
        r.cycles = 2
        r._record_cycle(0)
        self.assertIn("fill", self.kinds(r))
        r._state_json = json.dumps({"symbols": {"BTCUSDT": {"last_decision": decision(
            has_position=False)}}})
        r.cycles = 3
        r._record_cycle(0)
        self.assertIn("exit", self.kinds(r))

    def test_no_data_says_so(self):
        r = fake_runner({})
        r.cycles = 1
        r._record_cycle(0)
        self.assertIn("error", self.kinds(r), "一个标的都没有时要说出来，不能装没事")

    def test_event_seq_is_monotonic(self):
        r = fake_runner({"BTCUSDT": decision(), "ETHUSDT": decision()})
        r._record_cycle(0)
        r.cycles = 2
        r._state_json = json.dumps({"symbols": {
            "BTCUSDT": {"last_decision": decision(signal=True, risk_state="pass")},
            "ETHUSDT": {"last_decision": decision(has_position=True, entry_px=9.9)}}})
        r._record_cycle(1)
        seqs = [e["seq"] for e in r._events]
        self.assertEqual(seqs, sorted(seqs))
        self.assertEqual(len(seqs), len(set(seqs)), "seq 不许重复，页面靠它增量拉")

    def test_record_cycle_never_raises_on_bad_payload(self):
        """快照坏了也不能把主循环带走。"""
        r = fake_runner({})
        r._state_json = "{ 这不是 json"
        r.cycles = 1
        r._record_cycle(0)                     # 不抛异常就算过


class ActivityPayloadTest(unittest.TestCase):
    def test_payload_shape(self):
        r = fake_runner({"BTCUSDT": decision()}, last_cycle_at=1000000, cycle_ms=3000)
        r._record_cycle(0)
        a = r.activity()
        for key in ("now", "cycles", "poll_seconds", "last_cycle_at", "cycle_ms",
                    "new_bars", "next_cycle_at", "next_cycle_in_s", "seq", "scan", "events"):
            self.assertIn(key, a, "页面依赖这个字段：" + key)
        self.assertEqual(a["cycles"], 1)
        self.assertEqual(a["scan"]["cycle"], 1)

    def test_next_cycle_counts_the_work_itself(self):
        """一拍的真实周期 = 算这一拍的耗时 + 等待；只拿 poll 当周期会永远显示'正在扫'。"""
        r = fake_runner({"BTCUSDT": decision()}, last_cycle_at=run.now_ms() - 1000,
                        cycle_ms=3000, poll=60)
        a = r.activity()
        self.assertIsNotNone(a["next_cycle_at"])
        span = a["next_cycle_at"] - a["last_cycle_at"]
        self.assertEqual(span, 3000 + 60 * 1000)
        self.assertGreater(a["next_cycle_in_s"], 55)

    def test_since_filters_old_events(self):
        r = fake_runner({"BTCUSDT": decision()})
        r._record_cycle(0)
        r.cycles = 2
        r._state_json = json.dumps({"symbols": {"BTCUSDT": {"last_decision": decision(
            has_position=True, entry_px=1.0)}}})
        r._record_cycle(0)
        first = list(r._events)[0]["seq"]
        fresh = r.activity(since=first)
        self.assertTrue(fresh["events"])
        self.assertTrue(all(e["seq"] > first for e in fresh["events"]))

    def test_limit_caps_events(self):
        r = fake_runner({"AUSDT": decision(), "BUSDT": decision(), "CUSDT": decision()})
        r.cycles = 1
        r._record_cycle(1)
        self.assertGreater(r._event_seq, 1)
        self.assertLessEqual(len(r.activity(limit=2)["events"]), 2)


if __name__ == "__main__":
    unittest.main()
