"""v1.19 patch4b：ZCode 对 `cfc58ab` 的复检（seq 556）后补的几条。

- P1 同 bar 二次心跳仍会擦成交：`_merge_same_bar` 读错了层（成交挂在 `symbols[*].executed`）
- P2 保存文案不再无脑说"会开始新的 run_id"
- P3 `latest_raw` 与离线页 `load_beats` 同口径（live 优先，其余取更晚那条）
- P3 沿用库内判断时，如果原始往返里还有同一拍的原文，保留并标"当初那次问的"

跑法：`/usr/bin/python3 -m unittest tests.test_v119_patch4b -v`
"""

import json
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import build_page as bp                       # noqa: E402
from tradeloupe import cycle, settings        # noqa: E402

TS0 = 1798185600000


def _brain_block(as_of=TS0, state="ok", request_id="brain-%d" % TS0):
    return {"name": "brain_echo", "kind": "cmd", "state": state, "status": state,
            "request_id": request_id,
            "request": {"symbols": 1, "chars": 100, "as_of": as_of,
                        "request_id": request_id},
            "rejects": [], "answer": None, "answer_truncated": False}


def _entry(bar_ts=TS0, executed=None, action="buy", **brain_over):
    b = _brain_block()
    b.update(brain_over)
    return cycle.build_entry(bar_ts, 1, bar_ts, 0, b,
                             {"AAAUSDT": {"action": action, "reason": "库里的判断"}},
                             {"AAAUSDT": executed} if executed else {},
                             {"equity": 10000.0})


def _sym(out, name):
    """`/api/cycle` 的 symbols 是"带 symbol 字段的列表"，不是字典。"""
    for row in out["symbols"] or []:
        if row.get("symbol") == name:
            return row
    raise AssertionError("这一拍没有 %s" % name)


class MergeSameBar(unittest.TestCase):
    """真实档案件形状：成交在 symbols[符号]["executed"]，不在顶层。"""

    def test_second_heartbeat_keeps_symbol_executed(self):
        fill = {"kind": "fill", "text": "AAAUSDT 模拟买入成交 @ 1.00"}
        book = cycle.CycleBook()
        book.put(_entry(executed=fill))
        book.put(_entry())                       # 同一根 4h 的第二次心跳：桶是空的
        out = cycle.cycle_view(book, bar_ts=TS0)
        row = _sym(out, "AAAUSDT")
        self.assertEqual((row["executed"] or {}).get("text"), fill["text"])

    def test_new_beat_does_not_inherit(self):
        fill = {"kind": "fill", "text": "第一拍成交"}
        book = cycle.CycleBook()
        book.put(_entry(executed=fill))
        book.put(_entry(bar_ts=TS0 + 14400000))   # 换拍：不许继承上一拍
        out = cycle.cycle_view(book, bar_ts=TS0 + 14400000)
        self.assertIsNone(_sym(out, "AAAUSDT")["executed"])

    def test_top_level_shape_still_works(self):
        # 老测试用的假形状照样兼容，别把已有调用方弄坏
        merged = cycle._merge_same_bar({"executed": {"X": 1}}, {"executed": {}})
        self.assertEqual(merged["executed"], {"X": 1})


class LatestRawWording(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tl_p4b_raw_")
        self.path = os.path.join(self.tmp, "brain_raw.jsonl")

    def _write(self, rows):
        with open(self.path, "w", encoding="utf-8") as fh:
            for r in rows:
                fh.write(json.dumps(r, ensure_ascii=False) + "\n")

    def _rec(self, source, answer, ts=1):
        return {"bar_ts": TS0, "ts": ts, "source": source, "status": "ok",
                "request_id": "brain-%d" % TS0, "answer_raw": answer,
                "answer_truncated": False, "request": {"prompt_source": "default"}}

    def test_live_wins_even_if_earlier(self):
        self._write([self._rec("live", "实时", ts=1), self._rec("warmup", "补问", ts=5)])
        self.assertEqual(cycle.latest_raw(self.path, TS0)["answer_raw"], "实时")

    def test_without_live_takes_the_later_one(self):
        # 以前 warmup 永远压 replay；现在两边都按"更晚那条"，与离线页一致
        self._write([self._rec("replay", "回放", ts=1), self._rec("warmup", "补问", ts=9)])
        self.assertEqual(cycle.latest_raw(self.path, TS0)["answer_raw"], "补问")

    def test_same_rule_as_offline_page(self):
        self._write([self._rec("warmup", "补问", ts=1), self._rec("replay", "回放更晚", ts=9)])
        live_view = cycle.latest_raw(self.path, TS0)["answer_raw"]
        offline = bp.load_beats(self.path, 5, 5)[0]["answer"]
        self.assertEqual(live_view, offline)
        self.assertEqual(live_view, "回放更晚")


class SaveMessage(unittest.TestCase):
    def setUp(self):
        self.path = os.path.join(tempfile.mkdtemp(prefix="tl_p4b_set_"), "brain.json")

    def test_prompt_only_keeps_same_ledger(self):
        settings.api_post({"brain": {"kind": "cmd", "cmd": "echo hi"}}, path=self.path)
        code, out = settings.api_post({"brain": {"kind": "cmd", "cmd": "echo hi",
                                                 "prompt": "自定义一句"}}, path=self.path)
        self.assertEqual(code, 200)
        self.assertIn("同一本账", out["message"])
        self.assertNotIn("新的 run_id", out["message"])

    def test_new_brain_says_new_ledger(self):
        settings.api_post({"brain": {"kind": "cmd", "cmd": "echo hi"}}, path=self.path)
        code, out = settings.api_post({"brain": {"kind": "cmd", "cmd": "echo bye"}},
                                      path=self.path)
        self.assertEqual(code, 200)
        self.assertIn("新的 run_id", out["message"])


class JudgmentSource(unittest.TestCase):
    """三态（leader seq 557/558 采纳）：live / db_replay / none。"""

    def test_live_when_asked_this_beat(self):
        e = _entry()
        self.assertEqual(e["brain"]["judgment_source"], "live")

    def test_db_replay_when_reused_from_db(self):
        e = _entry(request_id="brain-1", decisions_from_db=True,
                   request={"symbols": 1, "chars": 1, "as_of": TS0 - 1,
                            "request_id": "brain-1"})
        self.assertEqual(e["brain"]["judgment_source"], "db_replay")
        self.assertFalse(e["brain"]["asked_this_beat"])

    def test_none_when_nothing(self):
        e = _entry(request_id="brain-1",
                   request={"symbols": 1, "chars": 1, "as_of": TS0 - 1,
                            "request_id": "brain-1"})
        self.assertEqual(e["brain"]["judgment_source"], "none")

    def test_cycle_view_keeps_the_three_state(self):
        book = cycle.CycleBook()
        book.put(_entry(request_id="brain-1", decisions_from_db=True,
                        request={"symbols": 1, "chars": 1, "as_of": TS0 - 1,
                                 "request_id": "brain-1"}))
        out = cycle.cycle_view(book, bar_ts=TS0)
        self.assertEqual(out["brain"]["judgment_source"], "db_replay")
        self.assertIn("沿用启动前已落库的判断", " ".join(out["notes"]))


class ReusedWithAnswer(unittest.TestCase):
    def test_keeps_old_answer_and_says_so(self):
        tmp = tempfile.mkdtemp(prefix="tl_p4b_ans_")
        raw = os.path.join(tmp, "brain_raw.jsonl")
        with open(raw, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"bar_ts": TS0, "ts": 1, "source": "warmup",
                                 "status": "ok", "request_id": "brain-%d-dry" % TS0,
                                 "answer_raw": "当初那句原文", "answer_truncated": False,
                                 "request": {"prompt_source": "custom"}}) + "\n")
        book = cycle.CycleBook()
        # 请求号对不上（另一拍问的）+ 判断已在库里 = 重启沿用的那一拍
        book.put(_entry(request_id="brain-1", decisions_from_db=True,
                        request={"symbols": 1, "chars": 100, "as_of": TS0 - 1,
                                 "request_id": "brain-1"}))
        out = cycle.cycle_view(book, bar_ts=TS0, raw_path=raw)
        notes = " ".join(out["notes"])
        self.assertIn("沿用启动前已落库的判断", notes)
        self.assertIn("当初那次问的", notes)
        self.assertTrue(out["brain"].get("answer_from_earlier_ask"))


if __name__ == "__main__":
    unittest.main()
