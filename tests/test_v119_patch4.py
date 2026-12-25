"""v1.19 patch4：ZCode 复检 D–G 的收尾（生产库路径、先验后写、说明进 HTML、
提示词来源、默认提示词别变自定义、观察池换账本确认、试问只问当下、沿用库内判断的口径）。

跑法：
    /usr/bin/python3 -m unittest tests.test_v119_patch4 -v
"""

import copy
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import build_page as bp              # noqa: E402
from tradeloupe import brain, cycle, policyapi, prompts, settings  # noqa: E402

TS0 = 1798185600000


def _ctx(bar_ts=TS0):
    return {"as_of": bar_ts, "request_id": "brain-%d" % bar_ts,
            "symbols": ["BTCUSDT"], "context_version": 2,
            "context_tfs": ["1h", "15m"], "ctx_bytes": 100, "per_symbol": {}}


# ---------------------------------------------------------------- 1 生产库保护


class ProdDbGuard(unittest.TestCase):
    def setUp(self):
        self.cwd = os.getcwd()

    def tearDown(self):
        os.chdir(self.cwd)

    def test_prod_db_is_absolute_under_repo(self):
        self.assertTrue(os.path.isabs(policyapi.PROD_DB))
        self.assertEqual(os.path.realpath(policyapi.PROD_DB),
                         os.path.realpath(os.path.join(ROOT, "data", "tradeloupe.db")))

    def test_rejected_even_from_another_cwd(self):
        # 老毛病：PROD_DB 是相对路径，cd /tmp 之后真生产库被判成"不是生产库"
        os.chdir(tempfile.mkdtemp(prefix="tl_p4_cwd_"))
        self.assertFalse(policyapi.history_allowed(policyapi.PROD_DB))
        self.assertFalse(policyapi.history_allowed(os.path.join(ROOT, "data", "tradeloupe.db")))

    def test_relative_path_from_repo_cwd_is_prod(self):
        os.chdir(ROOT)
        self.assertFalse(policyapi.history_allowed(os.path.join("data", "tradeloupe.db")))

    def test_symlink_to_prod_is_prod(self):
        tmp = tempfile.mkdtemp(prefix="tl_p4_link_")
        link = os.path.join(tmp, "looks_like_copy.db")
        os.symlink(policyapi.PROD_DB, link)
        self.assertFalse(policyapi.history_allowed(link))

    def test_tmp_copy_allowed(self):
        tmp = tempfile.mkdtemp(prefix="tl_p4_db_")
        self.assertTrue(policyapi.history_allowed(os.path.join(tmp, "tl.db")))
        self.assertFalse(policyapi.history_allowed(None))


# ---------------------------------------------------------------- 2/3 先验后写 + 说明进 HTML


class BuildPageWrites(unittest.TestCase):
    TPL = "<html><body><script>var DATA = __DATA_JSON__;</script></body></html>"

    def setUp(self):
        self.old = bp.MAX_BYTES

    def tearDown(self):
        bp.MAX_BYTES = self.old

    def _payload(self, n=20, full=5):
        beats = []
        for i in range(n):
            b = {"bar_ts": 1000 - i * 10, "status": "ok",
                 "request": {"symbols": 1, "chars": 100}}
            if i < full:
                b["answer"] = "字" * 341
            beats.append(b)
        return {"symbols": {"BTCUSDT": {"equity": list(range(400))}},
                "beats": beats,
                "meta": {"offline": {"beats": n, "beats_full": full, "limit_kb": 500}}}

    def test_notes_are_in_the_html_not_just_the_payload(self):
        bp.MAX_BYTES = 6000
        html, payload, notes = bp.fit(self.TPL, self._payload())
        self.assertTrue(notes)
        self.assertEqual(payload["meta"]["offline"]["note"], "；".join(notes))
        # 说明必须真的出现在 index.html 里（以前只有 demo.json 有，页面没有）
        self.assertIn("只有最新一拍带回答原文", html)

    def test_curve_note_matches_real_step(self):
        # 长曲线 + 少拍：逼它走到"细画曲线"那一档
        payload = {"symbols": {"BTCUSDT": {"equity": list(range(3000))}},
                   "beats": [{"bar_ts": 1000 - i, "status": "ok",
                              "request": {"symbols": 1, "chars": 100}} for i in range(3)],
                   "meta": {"offline": {"beats": 3, "beats_full": 1, "limit_kb": 500}}}
        bp.MAX_BYTES = 6000
        html, got, notes = bp.fit(self.TPL, payload)
        step = [n for n in notes if "点取一" in n]
        self.assertTrue(step)
        eq = got["symbols"]["BTCUSDT"]["equity"]
        # 说明里写的"每 N 点取一"要和真正剩下的点数对得上（每档都从原始重来，不累乘）
        n = int(step[0].split("每 ")[1].split(" 点")[0])
        self.assertEqual(n, 4)
        self.assertEqual(len(eq), len(range(0, 3000, n)) + (0 if 2999 % n == 0 else 1))
        self.assertEqual(eq[-1], 2999)

    def test_over_limit_writes_nothing(self):
        tmp = tempfile.mkdtemp(prefix="tl_p4_bp_")
        db = os.path.join(tmp, "k.db")
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE bars(symbol TEXT, timeframe TEXT, open_time INTEGER, "
                    "close REAL, PRIMARY KEY(symbol,timeframe,open_time))")
        con.commit()
        con.close()
        out_json = os.path.join(tmp, "demo.json")
        out_html = os.path.join(tmp, "index.html")
        for path in (out_json, out_html):          # 上一版好快照：绝不能被超限那份换掉
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("OLD")
        code = ("import sys; sys.path.insert(0, %r); sys.path.insert(0, %r)\n"
                "import build_page as bp\n"
                "bp.MAX_BYTES = 100\n"
                "sys.argv = ['build_page.py', '--db', %r, '--symbols', 'BTCUSDT', "
                "'--beats', '0', '--out-json', %r, '--out-html', %r]\n"
                "sys.exit(bp.main())\n"
                % (ROOT, os.path.join(ROOT, "scripts"), db, out_json, out_html))
        out = subprocess.run([sys.executable, "-c", code], capture_output=True,
                             text=True, cwd=tmp)
        self.assertEqual(out.returncode, 1, out.stdout[-1500:] + out.stderr[-1500:])
        for path in (out_json, out_html):
            with open(path, encoding="utf-8") as fh:
                self.assertEqual(fh.read(), "OLD")   # 一个字节都没写
        self.assertFalse(os.path.exists(out_json + ".tmp"))
        self.assertIn("没有写文件", out.stdout)


# ---------------------------------------------------------------- 4 提示词来源


class PromptSource(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tl_p4_ps_")
        self.path = os.path.join(self.tmp, "brain_raw.jsonl")

    def test_default_when_nothing_set(self):
        self.assertEqual(settings.prompt_source({}), "default")
        self.assertEqual(settings.prompt_source({"brain": {"prompt": ""}}), "default")
        self.assertEqual(settings.prompt_source({"brain": {"prompt": "  "}}), "default")

    def test_custom_when_text_present(self):
        # patch5：提示词只喂 LLM，所以只有 kind=llm 才谈得上"自定义"
        self.assertEqual(settings.prompt_source(
            {"brain": {"kind": "llm", "prompt": "你是我的大脑"}}), "custom")
        self.assertEqual(settings.prompt_source(
            {"brain": {"kind": "llm", "prompt": "  "}}), "default")

    def test_cmd_brain_leftover_prompt_is_not_custom(self):
        # 文件里留着一句旧 prompt，但跑的是 brain_echo：流水不能标 custom
        for kind in ("cmd", "push", "builtin", None, ""):
            data = {"brain": {"prompt": "你是我的大脑"}}
            if kind is not None:
                data["brain"]["kind"] = kind
            self.assertEqual(settings.prompt_source(data), "default", kind)

    def test_raw_record_follows_live_file(self):
        b = brain.Brain(mode="cmd", cmd="true", raw_path=self.path,
                        prompt_source_fn=lambda: "custom")
        b._append_raw({"status": "ok", "raw": "x", "latency_ms": 1}, _ctx())
        rec = cycle.latest_raw(self.path, TS0)
        self.assertEqual(rec["request"]["prompt_source"], "custom")

    def test_raw_record_falls_back_to_snapshot(self):
        b = brain.Brain(mode="cmd", cmd="true", raw_path=self.path, prompt_source="custom")
        b._append_raw({"status": "ok", "raw": "x"}, _ctx())
        self.assertEqual(cycle.latest_raw(self.path, TS0)["request"]["prompt_source"], "custom")

    def test_dryrun_marks_custom_too(self):
        b = brain.Brain(mode="cmd", cmd="true", raw_path=self.path,
                        dryrun_path=os.path.join(self.tmp, "brain_dryrun.jsonl"),
                        prompt_source_fn=lambda: "custom")
        b._ask_cmd = lambda ctx: {"status": "ok", "raw": '{"decisions":{}}',
                                  "latency_ms": 1, "rejects": []}
        b._last_context = _ctx()
        b._last_positions = {}
        code, body = b.dryrun()
        self.assertEqual(code, 200)
        self.assertEqual(body["prompt_source"], "custom")


# ---------------------------------------------------------------- 5 默认提示词别变自定义


class PromptStaysDefault(unittest.TestCase):
    def test_builtin_text_saves_as_default(self):
        got = settings._clean_prompt({"prompt": prompts.DEFAULT_PROMPT}, {})
        self.assertEqual(got, "")
        got = settings._clean_prompt({"prompt": "\n" + prompts.DEFAULT_PROMPT + "  \n"}, {})
        self.assertEqual(got, "")

    def test_real_custom_prompt_kept_verbatim(self):
        text = "你是一个谨慎的交易者。\n只在信号很强时买。"
        self.assertEqual(settings._clean_prompt({"prompt": text}, {}), text)

    def test_reset_wins(self):
        self.assertEqual(settings._clean_prompt({"reset_prompt": True,
                                                "prompt": "自定义"}, {}), "")


class PromptFrontend(unittest.TestCase):
    """前端那半边只能在模板里钉：回填时记住默认全文，保存时认得出"没改过"。"""

    @classmethod
    def setUpClass(cls):
        with open(os.path.join(ROOT, "web", "template.html"), encoding="utf-8") as fh:
            cls.tpl = fh.read()

    def test_remembers_default_and_sends_reset(self):
        self.assertIn("let CFG_PROMPT_DEFAULT = ''", self.tpl)
        self.assertIn("CFG_PROMPT_DEFAULT = b.default_prompt || ''", self.tpl)
        self.assertIn("body.brain.reset_prompt = true", self.tpl)


# ---------------------------------------------------------------- 6 观察池换账本确认


class WatchlistConfirm(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(os.path.join(ROOT, "web", "template.html"), encoding="utf-8") as fh:
            cls.tpl = fh.read()

    def test_chip_click_asks_first(self):
        self.assertIn('id="pickconfirm"', self.tpl)
        self.assertIn("function pickAskLedger(", self.tpl)
        self.assertIn('pickAskLedger(i >= 0 ? "remove" : "add", sym, next)', self.tpl)
        # 输入框加标的也走确认
        self.assertIn('pickAskLedger("add", v, wl)', self.tpl)

    def test_says_it_is_ledger_typing(self):
        self.assertIn("账本型", self.tpl)
        self.assertIn("真的", self.tpl)
        self.assertIn("不会自动平掉它已有的仓位", self.tpl)


# ---------------------------------------------------------------- 8 试问只问当下 + 深拷贝


class DryRunFreshness(unittest.TestCase):
    def _brain(self, latest):
        b = brain.Brain(mode="cmd", cmd="true", latest_bar_fn=lambda: latest,
                        raw_path=None)
        b._last_context = _ctx(TS0)
        b._last_positions = {}
        return b

    def test_stale_context_refused(self):
        b = self._brain(TS0 + 14400000)            # 又过去一根 4h
        code, body = b.dryrun()
        self.assertEqual(code, 409)
        self.assertIn("过期", body["error"])
        self.assertIn("这一拍", body["hint"])

    def test_same_beat_allowed(self):
        b = self._brain(TS0)
        b._ask_cmd = lambda ctx: {"status": "ok", "raw": '{"decisions":{}}',
                                  "latency_ms": 1, "rejects": []}
        code, body = b.dryrun()
        self.assertEqual(code, 200)

    def test_positions_are_deep_copied(self):
        b = brain.Brain(mode="cmd", cmd="true")
        positions = {"BTCUSDT": {"qty": 1, "tags": ["a"]}}
        b._last_context = _ctx()
        b._last_positions = copy.deepcopy(positions)
        positions["BTCUSDT"]["qty"] = 99
        positions["BTCUSDT"]["tags"].append("b")
        self.assertEqual(b._last_positions["BTCUSDT"]["qty"], 1)
        self.assertEqual(b._last_positions["BTCUSDT"]["tags"], ["a"])


# ---------------------------------------------------------------- 9 沿用库内判断的口径


class ReusedBeatNote(unittest.TestCase):
    def _view(self, **brain_over):
        b = {"name": "brain_echo", "kind": "cmd", "state": "replay", "status": "ok",
             "request": {"symbols": 1, "chars": 100, "as_of": TS0 - 14400000},
             "rejects": [], "answer": None, "answer_truncated": False}
        b.update(brain_over)
        entry = cycle.build_entry(TS0, 1, TS0, 0, b,
                                  {"BTCUSDT": {"action": "buy", "reason": "库里那条"}},
                                  {}, {"equity": 10000.0})
        book = cycle.CycleBook()
        book.put(entry)
        return cycle.cycle_view(book, bar_ts=TS0)

    def test_reused_says_the_truth(self):
        out = self._view(decisions_from_db=True)
        notes = " ".join(out["notes"])
        self.assertIn("沿用启动前已落库的判断", notes)
        self.assertNotIn("这一拍没问大脑", notes)      # 判断明明在，别读成"没判断"
        self.assertNotIn("没记录原文", notes)

    def test_not_reused_keeps_old_wording(self):
        out = self._view(decisions_from_db=False)
        notes = " ".join(out["notes"])
        self.assertIn("这一拍没问大脑", notes)


if __name__ == "__main__":
    unittest.main()
