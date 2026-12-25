"""v1.19 patch5：ZCode 对 patch4 三连（`686f1d0`）复检（seq 569）后留的 1 P1 + 1 P2 + 3 P3。

- P1 页面没接三态：`cycle_view` 早就给了 `judgment_source`，模板还按 `asked_this_beat=false`
  说"这一拍没问大脑"，与 notes 自相矛盾。→ 模板加三态分支（`jscase`/`jsrcOf`）。
- P2 `db_replay` 时 `/api/cycle` 的 `brain.request` 全空：`brain_block()` 只补了顶层
  `as_of/request_id`。→ `cycle_view` 用同拍原始往返回填**展示字段**，`asked_this_beat` 不动。
- P3 `_beat_decisions_from_db` 每 60 秒全表读 `brain_decisions` → `brain_decision_at()`。
- P3 `_prompt_source_now` 对 cmd 大脑也因遗留 prompt 标 custom → 只有 `kind=llm` 才算。
- P3 `build_page.fit` 全档失败时 payload 与 html 不是同一份 → 返回同一份。

跑法：`/usr/bin/python3 -m unittest tests.test_v119_patch5 -v`
"""

import json
import os
import re
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import build_page as bp                       # noqa: E402
from tradeloupe import cycle, settings, store  # noqa: E402

TS0 = 1798185600000
TPL = os.path.join(ROOT, "web", "template.html")


def _tpl():
    with open(TPL, encoding="utf-8") as fh:
        return fh.read()


def _brain(request=None, request_id="brain-1", **over):
    b = {"name": "brain_echo", "kind": "cmd", "state": "ok", "status": "ok",
         "request_id": request_id, "rejects": [], "answer": None,
         "answer_truncated": False,
         "request": request if request is not None else
         {"symbols": 1, "chars": 100, "as_of": TS0, "request_id": request_id}}
    b.update(over)
    return b


def _entry(brain):
    return cycle.build_entry(TS0, 1, TS0, 0, brain,
                             {"AAAUSDT": {"action": "buy", "reason": "库里的判断"}},
                             {})


class TemplateWiring(unittest.TestCase):
    """P1：模板必须真的读 `judgment_source`，不能只凭 `asked_this_beat` 说事。"""

    def test_template_reads_judgment_source(self):
        tpl = _tpl()
        self.assertIn("b.judgment_source", tpl)          # 三态取值
        self.assertIn("function jscase(", tpl)
        self.assertIn("function jsrcOf(", tpl)
        for word in ("'db_replay'", "'none'", "'live'"):
            self.assertIn(word, tpl)

    def test_db_replay_says_reused_not_never_asked(self):
        tpl = _tpl()
        self.assertIn("沿用启动前已落库的判断", tpl)
        # renderBeat 里那句"这一拍没问大脑"必须挂在 none 档（不能凭 asked_this_beat 就下结论）
        # 取 renderBeat 里那一处（文件里另一处是离线视图的注释）
        self.assertEqual(tpl.count("这一拍没问大脑"), 2)
        idx = tpl.rindex("这一拍没问大脑")
        before = tpl[max(0, idx - 700):idx]
        self.assertIn("=== 'db_replay'", before)          # 紧挨着的上一档是 db_replay
        self.assertIn("沿用启动前已落库的判断", before)     # 再上一档说的是沿用

    def test_answer_from_earlier_ask_is_labelled(self):
        tpl = _tpl()
        self.assertIn("answer_from_earlier_ask", tpl)
        self.assertIn("来自此前那次问", tpl)

    def test_no_duplicate_top_level_decl(self):
        # 整页 JS 一个作用域：jscase/jsrcOf 各只能声明一次
        tpl = _tpl()
        self.assertEqual(tpl.count("function jscase("), 1)
        self.assertEqual(tpl.count("function jsrcOf("), 1)


class RequestBackfill(unittest.TestCase):
    """P2：db_replay 那一拍，第 2 段要能念出标的数/字符数/请求号。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tl_p5_req_")
        self.raw = os.path.join(self.tmp, "brain_raw.jsonl")

    def _write_raw(self):
        rec = {"bar_ts": TS0, "ts": 1, "source": "warmup", "status": "ok",
               "request_id": "brain-%d-warm" % TS0,
               "answer_raw": "当初那句原文", "answer_truncated": False,
               "request": {"symbols": 5, "chars": 4321, "version": 2,
                           "bytes": 28017, "truncated": None, "intervals": ["4h"],
                           "prompt_source": "default"}}
        with open(self.raw, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(rec) + "\n")

    def test_fills_request_from_same_bar_raw(self):
        self._write_raw()
        book = cycle.CycleBook()
        # 真实重启形状：脑子块只有顶层 request_id，request 子对象是空的
        book.put(_entry({"name": "brain_echo", "kind": "cmd", "state": "replay",
                         "status": "replay", "request_id": "brain-1",
                         "request": {}, "rejects": [], "answer": None,
                         "answer_truncated": False}))
        out = cycle.cycle_view(book, bar_ts=TS0, raw_path=self.raw)
        b = out["brain"]
        self.assertEqual(b["judgment_source"], "none")   # 装配时没有 decisions_from_db
        rq = b["request"]
        self.assertEqual(rq["symbols"], 5)
        self.assertEqual(rq["chars"], 4321)
        self.assertEqual(rq["version"], 2)
        self.assertEqual(rq["bytes"], 28017)
        self.assertEqual(rq["intervals"], ["4h"])
        self.assertEqual(rq["request_id"], "brain-%d-warm" % TS0)

    def test_backfill_does_not_flip_asked_this_beat(self):
        self._write_raw()
        book = cycle.CycleBook()
        book.put(_entry({"name": "brain_echo", "kind": "cmd", "state": "replay",
                         "status": "replay", "request_id": "brain-1",
                         "request": {"as_of": TS0 - 1}, "rejects": [],
                         "answer": None, "answer_truncated": False}))
        out = cycle.cycle_view(book, bar_ts=TS0, raw_path=self.raw)
        self.assertFalse(out["brain"]["asked_this_beat"])
        # as_of 保持原样（不能事后把"这一拍问过"改成 True）
        self.assertEqual(out["brain"]["request"]["as_of"], TS0 - 1)

    def test_db_replay_says_reused_and_fills(self):
        self._write_raw()
        book = cycle.CycleBook()
        book.put(_entry({"name": "brain_echo", "kind": "cmd", "state": "replay",
                         "status": "replay", "request_id": "brain-1",
                         "request": {}, "rejects": [], "answer": None,
                         "answer_truncated": False, "decisions_from_db": True}))
        out = cycle.cycle_view(book, bar_ts=TS0, raw_path=self.raw)
        self.assertEqual(out["brain"]["judgment_source"], "db_replay")
        self.assertEqual(out["brain"]["request"]["symbols"], 5)
        self.assertIn("沿用启动前已落库的判断", " ".join(out["notes"]))

    def test_no_raw_means_request_stays_empty(self):
        book = cycle.CycleBook()
        book.put(_entry({"name": "brain_echo", "kind": "cmd", "state": "replay",
                         "status": "replay", "request_id": "brain-1",
                         "request": {}, "rejects": [], "answer": None,
                         "answer_truncated": False}))
        out = cycle.cycle_view(book, bar_ts=TS0,
                               raw_path=os.path.join(self.tmp, "nope.jsonl"))
        self.assertTrue(all(v is None for v in out["brain"]["request"].values()))


class DecisionsProbe(unittest.TestCase):
    """P3：心跳只要知道"这一拍有没有落库的判断"，不该把整张表读成字典。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tl_p5_dec_")
        self.store = store.Store(os.path.join(self.tmp, "t.db"))

    def tearDown(self):
        self.store.close()

    def test_head_query_matches_full_read(self):
        self.assertFalse(self.store.brain_decision_at("run-a", TS0))
        self.store.put_brain_decisions("run-a", [
            {"bar_ts": TS0, "symbol": "AAAUSDT", "enter": True, "reason": "x",
             "request_id": "b1"}])
        self.assertTrue(self.store.brain_decision_at("run-a", TS0))
        self.assertFalse(self.store.brain_decision_at("run-a", TS0 + 1))    # 别的拍
        self.assertFalse(self.store.brain_decision_at("run-b", TS0))        # 别的 run
        # 与全表口径一致
        self.assertTrue(bool(self.store.brain_decisions("run-a")))

    def test_runner_uses_the_head_query(self):
        # 跑批那一层只调 brain_decision_at：别再回退成全表读
        with open(os.path.join(ROOT, "run.py"), encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn("brain_decision_at(", src)
        seg = src[src.index("def _beat_decisions_from_db"):]
        seg = seg[:seg.index("\n    def ", 10)] if "\n    def " in seg[10:] else seg
        self.assertNotIn("store.brain_decisions(", seg)


class FitContract(unittest.TestCase):
    """P3：全档退让都失败时，返回的 payload 必须就是那份 html 用的 payload。"""

    def setUp(self):
        self.old_bytes = bp.MAX_BYTES
        self.old_steps = bp.SHRINK_STEPS

    def tearDown(self):
        bp.MAX_BYTES = self.old_bytes
        bp.SHRINK_STEPS = self.old_steps

    def _payload(self):
        return {"symbols": {"AAAUSDT": {"equity": list(range(400)), "tape": []}},
                "account": {"equity": list(range(400))},
                "beats": [{"bar_ts": TS0, "answer": "原文"}],
                "meta": {"offline": {}}}

    def test_returns_the_same_pair_when_nothing_fits(self):
        bp.SHRINK_STEPS = (2, 4)
        bp.MAX_BYTES = 10                     # 永远压不下去
        html, payload, notes = bp.fit("<html>__DATA_JSON__</html>", self._payload())
        self.assertGreater(len(html.encode("utf-8")), bp.MAX_BYTES)
        # 契约：把这份 payload 再渲染一次，得到的就是返回的 html（同一份）
        again, _ = bp.render("<html>__DATA_JSON__</html>", payload)
        self.assertEqual(again, html)
        self.assertIn("每 4 点取一", " ".join(notes))     # 最后一档的说明跟着 payload 走

    def test_early_return_still_consistent(self):
        bp.SHRINK_STEPS = (2,)
        bp.MAX_BYTES = 10 ** 7
        html, payload, notes = bp.fit("<html>__DATA_JSON__</html>", self._payload())
        self.assertEqual(bp.render("<html>__DATA_JSON__</html>", payload)[0], html)
        self.assertLessEqual(len(html.encode("utf-8")), bp.MAX_BYTES)


class PromptSourceCmd(unittest.TestCase):
    """P3：cmd 大脑不该因遗留提示词被标成 custom（跨文件确认一次）。"""

    def test_cmd_kind_ignores_prompt(self):
        self.assertEqual(settings.prompt_source(
            {"brain": {"kind": "cmd", "prompt": "你是我的大脑"}}), "default")

    def test_llm_kind_honours_prompt(self):
        self.assertEqual(settings.prompt_source(
            {"brain": {"kind": "llm", "prompt": "你是我的大脑"}}), "custom")

    def test_settings_file_shape_passes_through(self):
        # 盘上真实的形状：brain 下面带 kind，没有 prompt 就是默认
        tmp = tempfile.mkdtemp(prefix="tl_p5_ps_")
        path = os.path.join(tmp, "brain_settings.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"brain": {"kind": "cmd", "cmd": "true",
                                 "prompt": "旧的一句"}}, fh)
        self.assertEqual(settings.prompt_source(settings.load(path)), "default")


if __name__ == "__main__":
    unittest.main()
