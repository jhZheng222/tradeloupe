# -*- coding: utf-8 -*-
"""v1.19 F：试问一拍（dry-run）。

规格（docs/v1.19-透明与设置.md §5.4）：
  · 只发一次请求，展示原始回答 + 校验结果；
  · **不下单、不写账本、不占 run_id、不写 brain_decisions**；
  · 只写 `data/brain_dryrun.jsonl`（0600、约 200 行轮转）。
"""
import json
import os
import stat
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from tradeloupe import brain as brain_mod          # noqa: E402
from tradeloupe import cycle as cycle_mod          # noqa: E402
from tradeloupe import live as live_mod            # noqa: E402

echo_script = r'''
import json, sys
d = json.load(sys.stdin)
items = []
for s in d.get("symbols") or []:
    if s == "BTCUSDT":
        items.append({"symbol": s, "enter": True, "stop_distance": 100.0,
                      "reason": "突破了就买一点，止损放在下面"})
    elif s == "ETHUSDT":
        items.append({"symbol": s, "reason": "看着还行，先不动"})
    else:
        items.append({"symbol": s, "exit": True, "reason": "该走了"})
print(json.dumps({"request_id": d.get("request_id"), "decisions": items}, ensure_ascii=False))
'''

bad_script = r'''
import json, sys
json.load(sys.stdin)
print(json.dumps({"request_id": "wrong-id", "decisions": []}))
'''


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="tl119f_")
        self.raw = cycle_mod.raw_path_for(self.dir)
        self.dry = cycle_mod.dryrun_path_for(self.dir)
        self.script = os.path.join(self.dir, "brain.py")
        self.write_script(echo_script)
        self.brain = brain_mod.Brain(mode="cmd", cmd=self.cmd_for(self.script),
                                     timeout_ms=15000, raw_path=self.raw,
                                     dryrun_path=self.dry, prompt_source="custom")

    def tearDown(self):
        self.brain.close()
        for p in (self.raw, self.dry, self.script):
            try:
                os.unlink(p)
            except OSError:
                pass
        try:
            os.rmdir(self.dir)
        except OSError:
            pass

    def write_script(self, text):
        with open(self.script, "w", encoding="utf-8") as fh:
            fh.write(text)

    @staticmethod
    def cmd_for(script):
        return '"%s" "%s"' % (sys.executable, script)

    def context(self, as_of=1798185600000, symbols=("BTCUSDT", "ETHUSDT", "SOLUSDT")):
        return {"request_id": brain_mod.request_id_for(as_of), "as_of": as_of,
                "context_version": 2, "ctx_bytes": 1234, "symbols": list(symbols),
                "context_tfs": ["1h", "15m"], "symbols_ctx": {},
                "account": {"cash": 5000.0, "equity": 10000.0},
                "timeout_ms": 15000}


class TestDryRun(Base):
    def test_before_any_ask_is_409(self):
        code, body = self.brain.dryrun()
        self.assertEqual(code, 409)
        self.assertFalse(body["ok"])
        self.assertIn("还没问过", body["error"])
        self.assertIn("hint", body)
        self.assertFalse(os.path.exists(self.dry))

    def test_push_mode_refuses(self):
        b = brain_mod.Brain(mode="push", dryrun_path=self.dry)
        code, body = b.dryrun()
        self.assertEqual(code, 409)
        self.assertIn("推送式", body["error"])

    def test_reuses_last_context_and_changes_request_id(self):
        ctx = self.context()
        real = self.brain.ask(ctx, positions={"SOLUSDT": {"qty": 1.0}})
        self.assertEqual(real["status"], "ok")
        code, body = self.brain.dryrun()
        self.assertEqual(code, 200, body)
        self.assertTrue(body["dry"])
        self.assertEqual(body["as_of"], ctx["as_of"])
        self.assertEqual(body["request_id"], ctx["request_id"] + "-dry")
        # 试问不改真实那一拍的上下文与 request_id
        self.assertEqual(self.brain._last_context["request_id"], ctx["request_id"])
        self.assertEqual(self.brain._last["request_id"], ctx["request_id"])

    def test_usable_and_rejects_reported(self):
        self.brain.ask(self.context(), positions={"SOLUSDT": {"qty": 1.0}})
        code, body = self.brain.dryrun()
        self.assertEqual(code, 200, body)
        acts = {u["symbol"]: u["action"] for u in body["usable"]}
        self.assertEqual(acts["BTCUSDT"], "买入")
        self.assertEqual(acts["ETHUSDT"], "不动手")
        self.assertEqual(acts["SOLUSDT"], "卖出")       # 有仓才允许 exit
        self.assertEqual(body["rejects"], [])
        self.assertIn("BTCUSDT", body["answer_raw"])
        self.assertFalse(body["answer_truncated"])

    def test_no_ledger_or_decision_side_effect(self):
        calls = []

        class FakeStore(object):
            def brain_decisions(self, run_id):
                calls.append(run_id)
                return {}

        self.brain.store = FakeStore()
        self.brain.run_id_fn = lambda: "run-x"
        before_calls = self.brain.calls
        self.brain.ask(self.context())
        mid_calls = self.brain.calls
        last_before = self.brain._last
        code, body = self.brain.dryrun()
        self.assertEqual(code, 200, body)
        self.assertEqual(self.brain.calls, mid_calls)          # 试问不算"问了一次"
        self.assertIs(self.brain._last, last_before)           # 真实结果没被顶掉
        self.assertEqual(calls, [])                            # 一次库都没读/没写
        self.assertEqual(mid_calls, before_calls + 1)

    def test_writes_dryrun_file_only(self):
        self.brain.ask(self.context())
        raw_lines = self.count(self.raw)
        self.brain.dryrun()
        self.brain.dryrun()
        self.assertEqual(self.count(self.raw), raw_lines)      # 真实往返不变多
        self.assertEqual(self.count(self.dry), 2)
        mode = stat.S_IMODE(os.stat(self.dry).st_mode)
        self.assertEqual(mode, 0o600)
        with open(self.dry, encoding="utf-8") as fh:
            rec = json.loads(fh.readline())
        self.assertEqual(rec["source"], "dryrun")
        self.assertTrue(rec["request_id"].endswith("-dry"))
        self.assertEqual(rec["bar_ts"], 1798185600000)
        self.assertIn("answer_raw", rec)

    def test_bad_answer_reported_not_raised(self):
        self.brain.ask(self.context())
        self.write_script(bad_script)
        self.brain.cmd = self.cmd_for(self.script)
        code, body = self.brain.dryrun()
        self.assertEqual(code, 200)                 # 试问失败也是一条"结果"，不是 500
        self.assertEqual(body["status"], "invalid")
        self.assertTrue(body["error"])
        self.assertEqual(body["usable"], [])
        self.assertEqual(self.count(self.dry), 1)

    def test_timeout_is_reported(self):
        self.brain.ask(self.context())
        self.write_script("import time\ntime.sleep(9)\n")
        self.brain.cmd = self.cmd_for(self.script)
        self.brain.timeout_ms = 1200
        code, body = self.brain.dryrun()
        self.assertEqual(code, 200)
        self.assertEqual(body["status"], "timeout")
        self.assertIn("没回话", body["error"])

    @staticmethod
    def count(path):
        if not os.path.exists(path):
            return 0
        with open(path, encoding="utf-8") as fh:
            return sum(1 for line in fh if line.strip())


class TestHttp(unittest.TestCase):
    def setUp(self):
        self.server = live_mod.LiveServer(
            host="127.0.0.1", port=0,
            dryrun_fn=lambda: (200, {"ok": True, "dry": True, "status": "ok",
                                     "usable": [], "rejects": [],
                                     "answer_raw": "{}", "req_symbols": 3}),
            log=lambda *a, **k: None)
        self.server.start()
        self.base = "http://127.0.0.1:%d" % self.server.port

    def tearDown(self):
        self.server.stop()

    def post(self, path, body=b"{}", ctype="application/json"):
        req = urllib.request.Request(self.base + path, data=body, method="POST",
                                     headers={"Content-Type": ctype})
        try:
            with urllib.request.urlopen(req, timeout=10) as fh:
                return fh.status, json.loads(fh.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_post_dryrun(self):
        code, body = self.post("/api/brain/dryrun")
        self.assertEqual(code, 200)
        self.assertTrue(body["dry"])

    def test_requires_json_content_type(self):
        code, body = self.post("/api/brain/dryrun", ctype="text/plain")
        self.assertEqual(code, 415)

    def test_get_is_not_a_route(self):
        try:
            with urllib.request.urlopen(self.base + "/api/brain/dryrun", timeout=5) as fh:
                code = fh.status
        except urllib.error.HTTPError as exc:
            code = exc.code
        self.assertEqual(code, 404)


class TestRunnerGuard(unittest.TestCase):
    def test_builtin_instance_says_no_brain(self):
        import run as run_mod
        r = run_mod.Runner.__new__(run_mod.Runner)
        r.brain = None
        code, body = r.brain_dryrun()
        self.assertEqual(code, 409)
        self.assertIn("内置策略", body["error"])


if __name__ == "__main__":
    unittest.main()
