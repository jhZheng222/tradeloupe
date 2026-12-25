"""v1.19 补丁批（ZCode 复检 P1/P2/P3）的护栏测试。

盯四件事，都是"页面会不会说谎"层面的：

1. 原始往返落盘前必须脱敏 —— 带 api_key 的 push body 不许明文进 brain_raw.jsonl；
2. 「这一拍」的成交/平仓要按拍收，不许去 events 的尾部窗口捞（会串拍、会漏报）；
3. 原始往返日志跟数据库同目录 —— 跑测试不许往仓库 data/ 里写东西；
4. 离线快照的 asked_this_beat 只认"有请求号有标的"，不再拿 as_of 跟 close_ts 硬比。
"""
from __future__ import annotations

import collections
import json
import os
import re
import sys
import tempfile
import threading
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import run  # noqa: E402
from tradeloupe import brain, cycle, engine, policy, strategies  # noqa: E402

T0 = 1_700_000_000_000
H4 = 4 * 3_600_000


def _src(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as f:
        return f.read()


def _bare_runner():
    """只摆 _push_event / _drain_executed 用到的那几个属性，不起库不联网。"""
    r = run.Runner.__new__(run.Runner)
    r._lock = threading.Lock()
    r._events = collections.deque(maxlen=400)
    r._event_seq = 0
    r._beat_executed = {}
    return r


class RedactTest(unittest.TestCase):
    """P1：提交原文里的凭据不许落明文。"""

    def test_masks_secret_keys_at_any_depth(self):
        body = {"symbols": 24, "api_key": "sk-live-123", "nested": {
            "token": "t-abc", "ok": 1, "deep": [{"password": "p", "x": 2}]}}
        out = brain._redact(body)
        self.assertEqual(out["symbols"], 24, "普通字段必须原样留着")
        self.assertEqual(out["api_key"], "***")
        self.assertEqual(out["nested"]["token"], "***")
        self.assertEqual(out["nested"]["ok"], 1)
        self.assertEqual(out["nested"]["deep"][0]["password"], "***")
        self.assertEqual(out["nested"]["deep"][0]["x"], 2)

    def test_redacted_json_never_contains_the_secret(self):
        raw = json.dumps(brain._redact({"api_key": "sk-live-123"}), ensure_ascii=False)
        self.assertNotIn("sk-live-123", raw)

    def test_submit_path_redacts_before_writing(self):
        src = _src("tradeloupe", "brain.py")
        line = [ln for ln in src.splitlines() if '"submitted_raw"' in ln]
        self.assertTrue(line, "submit 里得有 submitted_raw")
        self.assertTrue(any("_redact(" in ln for ln in line),
                        "submitted_raw 落盘前必须过 _redact：带 api_key 的 body 不许明文进日志")


class BeatExecutedTest(unittest.TestCase):
    """P1：成交要按拍收，不许从事件尾部窗口里捞。"""

    def test_fill_survives_a_flood_of_later_events(self):
        r = _bare_runner()
        r._push_event("fill", "AAAUSDT", "模拟买入成交", {"entry_px": 100.0})
        for i in range(60):                      # 把这条挤出 events[-40:] 窗口
            r._push_event("bar", "BBBUSDT", f"第 {i} 条行情事件")
        ex = r._drain_executed()
        self.assertIn("AAAUSDT", ex, "同一拍里成交之后来了一堆日志，也不能把成交弄丢")
        self.assertEqual(ex["AAAUSDT"]["data"]["entry_px"], 100.0)

    def test_bucket_is_drained_so_old_fills_do_not_leak_into_next_beat(self):
        r = _bare_runner()
        r._push_event("fill", "AAAUSDT", "模拟买入成交", {"entry_px": 100.0})
        first = r._drain_executed()
        self.assertIn("AAAUSDT", first)
        self.assertEqual(r._drain_executed(), {},
                         "取过就得清空：上一拍的成交不许在下一拍再念一遍")

    def test_fill_then_exit_same_symbol_keeps_both_in_order(self):
        r = _bare_runner()
        r._push_event("fill", "AAAUSDT", "模拟买入成交", {"entry_px": 100.0})
        r._push_event("exit", "AAAUSDT", "模拟卖出成交", {"exit_px": 110.0})
        ex = r._drain_executed()["AAAUSDT"]
        self.assertEqual(ex["kind"], "exit", "末条当最新")
        self.assertEqual([x["kind"] for x in ex["all"]], ["fill", "exit"])

    def test_other_kinds_are_not_collected(self):
        r = _bare_runner()
        r._push_event("signal", "AAAUSDT", "发现信号")
        r._push_event("block", "AAAUSDT", "拦截")
        self.assertEqual(r._drain_executed(), {}, "只有 fill/exit 算成交")

    def test_record_beat_uses_the_drain(self):
        src = _src("run.py")
        # 拍要传进去：同一根 4h 线上的成交只能算这一拍（v1.19 patch2）
        self.assertIn("executed = self._drain_executed(bar_ts)", src)
        self.assertNotIn("list(self._events)[-40:]", src,
                         "别再回事件流尾部那个窗口捞成交")


class RawPathTest(unittest.TestCase):
    """P2：原始往返日志跟着数据库走，测试不许污染仓库 data/。"""

    def test_path_helper_is_next_to_the_db(self):
        self.assertEqual(cycle.raw_path_for("/tmp/x"), "/tmp/x/brain_raw.jsonl")

    def test_module_level_raw_path_is_gone(self):
        src = _src("run.py")
        self.assertFalse(re.search(r"^RAW_PATH\s*=", src, re.M),
                         "模块级 RAW_PATH 写死仓库 data/：跑测试会往仓库里写 brain_raw.jsonl")
        self.assertIn("raw_path=raw_path or cycle_mod.raw_path_for(", src)

    def test_runner_puts_raw_log_next_to_tmp_db(self):
        tmp = tempfile.mkdtemp()

        class Market:                      # 不联网：只有取不到数据这一条路
            def __call__(self, url):
                raise OSError("no network in tests")

        r = run.Runner(os.path.join(tmp, "t.sqlite"), ["AAAUSDT"], "donchian_atr",
                       "http://fake.local", poll_seconds=1, log=lambda *a: None,
                       get_json=Market())
        try:
            self.assertEqual(r._raw_path, os.path.join(tmp, "brain_raw.jsonl"))
            r._push_event("fill", "AAAUSDT", "模拟买入成交", {"entry_px": 1.0})
            self.assertTrue(r._drain_executed())
        finally:
            r.close()
            import shutil
            shutil.rmtree(tmp, ignore_errors=True)


class SourceForReplayTest(unittest.TestCase):
    """P2：重启后先重放历史再补问 —— 重放的那几次都要标 replay。"""

    def _sess(self):
        sess = brain.BrainSession()
        sess.bars = {"AAAUSDT": [{"ts": T0}, {"ts": T0 + H4}, {"ts": T0 + 2 * H4}],
                     "BBBUSDT": [{"ts": T0}, {"ts": T0 + 2 * H4}]}
        return sess

    def test_startup_replay_then_warmup_then_live(self):
        sess = self._sess()
        newest = T0 + 2 * H4
        # 启动后先重放历史：都不是"最新那根"，一律 replay
        for ts in (T0, T0 + H4):
            self.assertEqual(sess.source_for(ts), "replay")
        # 第一次对最新根的那一问是补问
        self.assertEqual(sess.source_for(newest), "warmup")
        # 心跳跑起来之后，最新根才是 live
        sess.live_started = True
        self.assertEqual(sess.source_for(newest), "live")
        self.assertEqual(sess.source_for(T0), "replay", "往前翻的永远是回放")

    def test_no_bars_is_live_not_crash(self):
        sess = brain.BrainSession()
        self.assertEqual(sess.source_for(T0), "warmup")


class OfflineAskedTest(unittest.TestCase):
    """P3：离线快照不许出现"没问大脑"却又有回答原文的自相矛盾。"""

    def setUp(self):
        self.tpl = _src("web", "template.html")

    def test_offline_asked_flag_is_simple(self):
        self.assertIn("asked_this_beat: !!(rq.as_of != null && syms.length)", self.tpl)
        self.assertNotIn("Math.max.apply(null, syms.map(", self.tpl,
                         "as_of 与 close_ts 不是同一个时间轴，硬比永远对不上")

    def test_offline_view_says_raw_log_stays_realtime(self):
        self.assertIn("只在实时实例里有", self.tpl)

    def test_offline_notes_are_filled(self):
        self.assertIn("notes: notes, recent_bar_ts: []", self.tpl)


class BlockedStillExplainsTest(unittest.TestCase):
    """被拦单也要能回答"本来能买多少、规则只允许多少"（leader seq 524）。"""

    def _pipe(self):
        p = dict(policy.DEFAULTS)
        p.update({"min_order_pct": 5.0, "max_open_risk_pct": 0.5})
        # 只借它的算式，不跑行情：给一根占位 K 线让构造器不抱怨空标的
        bars = {"AAAUSDT": [{"ts": T0, "open": 100.0, "high": 101.0,
                             "low": 99.0, "close": 100.0}]}
        pipe = engine.PortfolioPipeline(bars, lambda: strategies.load("donchian_atr"),
                                        sizing="risk", policy=p)
        pipe._last_eq, pipe._last_expo, pipe.pos = 10000.0, 0.0, {}
        return pipe

    def test_blocked_order_keeps_breakdown_and_both_numbers(self):
        spend, _note, blk, _sd = self._pipe()._plan_spend(
            "AAAUSDT", 100.0, {"stop_distance": 20.0})
        self.assertEqual(spend, 0.0, "被拦就是 0 元")
        self.assertEqual(blk["code"], "open_risk_full")
        for k in ("spend_breakdown", "wanted", "allowed", "floor"):
            self.assertIn(k, blk, "拦截时要带齐：%s" % k)
        bd = blk["spend_breakdown"]
        for k in ("want", "room_pos", "room_total", "room_open", "room_cash", "spend"):
            self.assertIn(k, bd)
        self.assertAlmostEqual(blk["wanted"], 500.0, places=2)
        self.assertAlmostEqual(blk["allowed"], 250.0, places=2)
        self.assertAlmostEqual(bd["spend"], blk["allowed"], places=2)
        self.assertIn("本来能买 500.00 元", blk["text"])
        self.assertIn("只允许 250.00 元", blk["text"])

    def test_block_reason_still_reads_like_a_person(self):
        _s, _n, blk, _sd = self._pipe()._plan_spend(
            "AAAUSDT", 100.0, {"stop_distance": 20.0})
        self.assertIn("上限", blk["text"])
        self.assertNotIn("None", blk["text"])


if __name__ == "__main__":
    unittest.main()
