"""大脑设置：页面里配"判断从哪来"，但 key 只能待在一个地方。

这组用例盯五件事（每一条都对应一个真实会翻车的地方）：
  1. key 不出门：接口响应、公开形状、日志都不含原文，只给"有没有 + 尾号"
  2. key 不换账：换 key 不该让账户从 10000 重开，换模型/换地址才该
  3. 写不坏：原子写 + 0600；文件坏了退回默认值，不让程序起不来
  4. 说得清：类型/地址/模型/超时哪里不对，回 400 + 人话，原来的设置不动
  5. 优先级：命令行 > 文件 > 内置，并且命令行覆盖时明说一句
"""

from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tradeloupe import live, settings     # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class SettingsFileTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.path = os.path.join(self.tmp, "brain_settings.json")

    def test_missing_file_means_builtin(self):
        self.assertEqual(settings.load(self.path)["brain"]["kind"], "builtin")
        self.assertEqual(settings.load(self.path)["brain"]["timeout_ms"], 60000)

    def test_save_then_load_roundtrip_and_mode_0600(self):
        data = settings.normalize({"brain": {
            "kind": "llm", "timeout_ms": 30000,
            "llm": {"base_url": "https://api.deepseek.com/v1", "model": "deepseek-chat",
                    "api_key": "sk-test-abcdefgh"}}})
        settings.save(data, self.path)
        got = settings.load(self.path)
        self.assertEqual(got["brain"]["kind"], "llm")
        self.assertEqual(got["brain"]["llm"]["model"], "deepseek-chat")
        self.assertEqual(got["brain"]["llm"]["api_key"], "sk-test-abcdefgh")
        mode = stat.S_IMODE(os.stat(self.path).st_mode)
        self.assertEqual(mode, 0o600, "配置文件里有 key，权限必须是 0600")

    def test_broken_file_falls_back_to_defaults(self):
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write("{ 这不是 JSON")
        self.assertEqual(settings.load(self.path)["brain"]["kind"], "builtin")
        with open(self.path, "w", encoding="utf-8") as fh:
            json.dump({"brain": {"kind": "外星大脑"}}, fh)
        self.assertEqual(settings.load(self.path)["brain"]["kind"], "builtin")

    def test_gitignored(self):
        with open(os.path.join(ROOT, ".gitignore"), encoding="utf-8") as fh:
            self.assertIn("data/brain_settings.json", fh.read(),
                          "配置文件里有 key，绝不能进 git")


class NormalizeTest(unittest.TestCase):
    def test_kind_whitelist(self):
        with self.assertRaises(settings.SettingsError):
            settings.normalize({"brain": {"kind": "gpt5"}})

    def test_cmd_kind_needs_a_command(self):
        with self.assertRaises(settings.SettingsError) as cm:
            settings.normalize({"brain": {"kind": "cmd", "cmd": "  "}})
        self.assertIn("命令", str(cm.exception))

    def test_llm_needs_url_and_model(self):
        with self.assertRaises(settings.SettingsError):
            settings.normalize({"brain": {"kind": "llm", "llm": {"model": "m"}}})
        with self.assertRaises(settings.SettingsError) as cm:
            settings.normalize({"brain": {"kind": "llm",
                                          "llm": {"base_url": "api.deepseek.com", "model": "m"}}})
        self.assertIn("http", str(cm.exception))
        with self.assertRaises(settings.SettingsError):
            settings.normalize({"brain": {"kind": "llm",
                                          "llm": {"base_url": "https://x/v1", "model": ""}}})

    def test_timeout_range(self):
        for bad in (0, 999, 600001, "abc", None):
            with self.assertRaises(settings.SettingsError):
                settings.normalize({"brain": {"kind": "builtin", "timeout_ms": bad}})
        ok = settings.normalize({"brain": {"kind": "builtin", "timeout_ms": 9000}})
        self.assertEqual(ok["brain"]["timeout_ms"], 9000)

    def test_empty_key_keeps_previous_one(self):
        prev = {"brain": {"kind": "llm",
                          "llm": {"base_url": "https://x/v1", "model": "m", "api_key": "sk-old"}}}
        out = settings.normalize({"brain": {"kind": "llm", "llm": {"model": "m2"}}}, previous=prev)
        self.assertEqual(out["brain"]["llm"]["api_key"], "sk-old")
        self.assertEqual(out["brain"]["llm"]["base_url"], "https://x/v1")
        self.assertEqual(out["brain"]["llm"]["model"], "m2")

    def test_clear_key_really_clears(self):
        prev = {"brain": {"kind": "llm",
                          "llm": {"base_url": "https://x/v1", "model": "m", "api_key": "sk-old"}}}
        out = settings.normalize({"brain": {"kind": "llm", "llm": {"clear_key": True}}},
                                 previous=prev)
        self.assertEqual(out["brain"]["llm"]["api_key"], "")

    def test_switching_away_from_llm_drops_the_key(self):
        prev = {"brain": {"kind": "llm",
                          "llm": {"base_url": "https://x/v1", "model": "m", "api_key": "sk-old"}}}
        out = settings.normalize({"brain": {"kind": "builtin"}}, previous=prev)
        self.assertEqual(out["brain"]["llm"]["api_key"], "",
                         "不接 LLM 了还留着 key，只会变成一个没人看的秘密")


class PublicShapeTest(unittest.TestCase):
    def test_public_never_leaks_the_key(self):
        data = {"brain": {"kind": "llm", "timeout_ms": 60000,
                          "llm": {"base_url": "https://api.deepseek.com/v1",
                                  "model": "deepseek-chat",
                                  "api_key": "sk-very-secret-9876"}}}
        blob = json.dumps(settings.public(data), ensure_ascii=False)
        self.assertNotIn("sk-very-secret", blob)
        self.assertNotIn("api_key", blob)
        pub = settings.public(data)["brain"]["llm"]
        self.assertTrue(pub["has_key"])
        self.assertEqual(pub["key_tail"], "9876")

    def test_restart_required_only_when_different(self):
        data = {"brain": {"kind": "builtin", "timeout_ms": 60000}}
        same = settings.public(data, effective_fp=settings.fingerprint(data))
        self.assertFalse(same["restart_required"])
        other = settings.public(data, effective_fp="llm:deepseek-chat@https://x/v1")
        self.assertTrue(other["restart_required"])


class FingerprintTest(unittest.TestCase):
    def _llm(self, key="sk-a", model="deepseek-chat", url="https://api.deepseek.com/v1"):
        return {"brain": {"kind": "llm",
                          "llm": {"base_url": url, "model": model, "api_key": key}}}

    def test_key_does_not_change_the_account(self):
        self.assertEqual(settings.fingerprint(self._llm(key="sk-a")),
                         settings.fingerprint(self._llm(key="sk-b")))

    def test_model_or_url_does_change_it(self):
        base = settings.fingerprint(self._llm())
        self.assertNotEqual(base, settings.fingerprint(self._llm(model="deepseek-reasoner")))
        self.assertNotEqual(base, settings.fingerprint(self._llm(url="https://api.openai.com/v1")))

    def test_kinds(self):
        self.assertEqual(settings.fingerprint({"brain": {"kind": "builtin"}}), "builtin")
        self.assertEqual(settings.fingerprint({"brain": {"kind": "cmd", "cmd": "python3 x.py"}}),
                         "cmd:python3 x.py")


class ResolveTest(unittest.TestCase):
    def test_cli_beats_file_and_says_so(self):
        data = {"brain": {"kind": "llm",
                          "llm": {"base_url": "https://x/v1", "model": "m", "api_key": "sk"}}}
        r = settings.resolve(cli_cmd="python3 mine.py", data=data)
        self.assertEqual(r["kind"], "cmd")
        self.assertEqual(r["cmd"], "python3 mine.py")
        self.assertEqual(r["source"], "cli")
        self.assertIn("忽略", r["note"])

    def test_no_note_when_the_file_is_also_builtin(self):
        r = settings.resolve(cli_cmd="python3 mine.py", data=settings.defaults())
        self.assertIsNone(r["note"])

    def test_llm_from_file_builds_cmd_and_env(self):
        data = {"brain": {"kind": "llm", "timeout_ms": 30000,
                          "llm": {"base_url": "https://api.deepseek.com/v1",
                                  "model": "deepseek-chat", "api_key": "sk-123"}}}
        r = settings.resolve(data=data)
        self.assertEqual(r["kind"], "llm")
        self.assertIn("brain_llm.py", r["cmd"])
        self.assertEqual(r["env"]["BRAIN_MODEL"], "deepseek-chat")
        self.assertEqual(r["env"]["BRAIN_API_KEY"], "sk-123")
        self.assertEqual(r["env"]["BRAIN_BASE_URL"], "https://api.deepseek.com/v1")
        # 子进程自己的超时要留余量，否则永远等不到它那句"我超时了"
        self.assertLess(float(r["env"]["BRAIN_TIMEOUT"]), 30.0)
        self.assertNotIn("sk-123", r["cmd"], "key 绝不能进命令行（ps 里人人可见）")
        self.assertNotIn("sk-123", r["fp"], "key 绝不能进 run_id 指纹")

    def test_timeout_precedence(self):
        data = {"brain": {"kind": "cmd", "cmd": "x", "timeout_ms": 20000}}
        self.assertEqual(settings.resolve(data=data)["timeout_ms"], 20000)
        self.assertEqual(settings.resolve(cli_timeout_ms=5000, data=data)["timeout_ms"], 5000)

    def test_builtin_has_no_brain(self):
        r = settings.resolve(data=settings.defaults())
        self.assertEqual(r["kind"], "builtin")
        self.assertIsNone(r["cmd"])
        self.assertFalse(r["push"])


class ExtraEnvTest(unittest.TestCase):
    def test_env_reaches_the_child_process(self):
        tmp = tempfile.mkdtemp()
        script = os.path.join(tmp, "echoenv.py")
        with open(script, "w", encoding="utf-8") as fh:
            fh.write("import json,os,sys\n"
                     "ctx=json.load(sys.stdin)\n"
                     "json.dump({'request_id':ctx['request_id'],'decisions':["
                     "{'symbol':s,'enter':False,'exit':False,'reason':"
                     "'model='+os.environ.get('BRAIN_MODEL','')}"
                     " for s in ctx['symbols']]},sys.stdout)\n")
        from tradeloupe import brain
        b = brain.Brain(mode="cmd", cmd="%s %s" % (sys.executable, script),
                        timeout_ms=20000, extra_env={"BRAIN_MODEL": "deepseek-chat"})
        res = b.ask({"request_id": "brain-1", "as_of": 1, "symbols": {"AAAUSDT": {}},
                     "account": {}, "rules": [], "costs": {}, "deadline_ms": 20000})
        self.assertEqual(res["status"], "ok", res)
        self.assertIn("deepseek-chat", res["decisions"]["AAAUSDT"].reason)


class ApiAndHttpTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.path = os.path.join(self.tmp, "brain_settings.json")

    def test_api_post_rejects_bad_input_with_human_words(self):
        code, obj = settings.api_post({"brain": {"kind": "llm"}}, path=self.path)
        self.assertEqual(code, 400)
        self.assertIn("地址", obj["error"])
        self.assertFalse(os.path.exists(self.path), "说不过去就不该动文件")

    def test_api_post_then_get_never_leaks_key(self):
        code, obj = settings.api_post({"brain": {
            "kind": "llm", "timeout_ms": 45000,
            "llm": {"base_url": "https://api.deepseek.com/v1", "model": "deepseek-chat",
                    "api_key": "sk-abc-9999"}}}, path=self.path)
        self.assertEqual(code, 200)
        self.assertIn("重启", obj["message"])
        self.assertNotIn("sk-abc-9999", json.dumps(obj, ensure_ascii=False))
        code, got = settings.api_get(path=self.path)
        self.assertEqual(code, 200)
        self.assertEqual(got["brain"]["llm"]["key_tail"], "9999")
        self.assertNotIn("sk-abc-9999", json.dumps(got, ensure_ascii=False))

    def _serve(self):
        srv = live.LiveServer(host="127.0.0.1", port=0,
                              settings_fn=lambda: settings.api_get(path=self.path),
                              set_settings_fn=lambda body: settings.api_post(body, path=self.path))
        srv.start()
        self.addCleanup(srv.stop)
        return "http://127.0.0.1:%d" % srv.port

    def test_http_roundtrip(self):
        base = self._serve()
        body = json.dumps({"brain": {"kind": "cmd", "cmd": "python3 x.py"}}).encode()
        req = urllib.request.Request(base + "/api/settings", data=body, method="POST",
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=5) as r:
            obj = json.loads(r.read().decode())
        self.assertEqual(obj["brain"]["kind"], "cmd")
        with urllib.request.urlopen(base + "/api/settings", timeout=5) as r:
            got = json.loads(r.read().decode())
        self.assertEqual(got["brain"]["cmd"], "python3 x.py")

    def test_http_needs_json(self):
        base = self._serve()
        req = urllib.request.Request(base + "/api/settings", data=b"kind=cmd", method="POST",
                                     headers={"Content-Type": "text/plain"})
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(cm.exception.code, 415)

    def test_http_rejects_oversized_body(self):
        base = self._serve()
        body = json.dumps({"brain": {"kind": "cmd", "cmd": "x" * 70000}}).encode()
        req = urllib.request.Request(base + "/api/settings", data=body, method="POST",
                                     headers={"Content-Type": "application/json"})
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(cm.exception.code, 413)


class RunnerWiringTest(unittest.TestCase):
    """run.py 把 resolve() 的结果交给 Runner：账本指纹与子进程环境要真的接上。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = os.path.join(self.tmp, "w.db")
        from tradeloupe import store
        st = store.Store(self.db)
        st.upsert_klines("AAAUSDT", [{"ts": 1_700_000_000_000 + i * 14_400_000,
                                      "open": 100.0, "high": 100.5, "low": 99.5,
                                      "close": 100.0,
                                      "close_ts": 1_700_000_000_000 + i * 14_400_000 + 14_399_999}
                                     for i in range(3)])
        st.close()

    def test_fingerprint_changes_with_model_not_with_key(self):
        import run as runner_mod
        def make(key):
            data = {"brain": {"kind": "llm", "timeout_ms": 20000,
                              "llm": {"base_url": "https://api.deepseek.com/v1",
                                      "model": "deepseek-chat", "api_key": key}}}
            r = settings.resolve(data=data)
            return runner_mod.Runner(self.db, ["AAAUSDT"], "donchian_atr", "http://fake.local",
                                     offline=True, log=lambda *a, **k: None,
                                     brain_cmd=r["cmd"], brain_timeout=r["timeout_ms"],
                                     brain_name=r["name"], brain_env=r["env"],
                                     brain_fp=r["fp"])
        a, b = make("sk-one"), make("sk-two")
        try:
            self.assertEqual(a._config_run_id(), b._config_run_id(),
                             "换个 key 就把账户重开，用户会以为钱丢了")
            self.assertIn("deepseek-chat", a.brain.fingerprint())
            self.assertNotIn("sk-one", a.brain.fingerprint())
            self.assertNotIn("sk-one", json.dumps(a.brain.block(), ensure_ascii=False))
        finally:
            a.close()
            b.close()


class PageHasSettingsUiTest(unittest.TestCase):
    def test_button_and_modal_are_in_the_template(self):
        with open(os.path.join(ROOT, "web", "template.html"), encoding="utf-8") as fh:
            html = fh.read()
        for needle in ("id=\"brainCfg\"", "id=\"cfgModal\"", "cfgBaseUrl", "cfgModel",
                       "cfgKey", "cfgClearKey", "API Key"):
            self.assertIn(needle, html, "页面上少了 %s" % needle)
        self.assertIn("body.can-cfg #brainCfg", html, "没连后台时不该露出设置入口")


if __name__ == "__main__":
    unittest.main()


class LlmAdapterFailureTest(unittest.TestCase):
    """贴错 key / 没给 key 时，页面必须看到原因，不能显示成"已回话 0 条"。"""

    def test_missing_key_is_reported(self):
        from tradeloupe import brain as brain_mod
        data = {"brain": {"kind": "llm", "timeout_ms": 20000,
                          "llm": {"base_url": "https://api.deepseek.com/v1",
                                  "model": "deepseek-chat", "api_key": ""}}}
        b = brain_mod.Brain(mode="cmd", cmd=settings.llm_cmd(), timeout_ms=20000,
                            extra_env=settings.llm_env(data, 20000))
        res = b.ask({"request_id": "brain-1", "as_of": 1, "symbols": {"AAAUSDT": {}},
                     "account": {}, "rules": [], "costs": {}, "deadline_ms": 20000})
        self.assertEqual(res["status"], "invalid", res)
        self.assertIn("BRAIN_API_KEY", res["error"] or "",
                      "适配器失败必须带原因回来，不能被当成'看过了不动手'")


class AskedMetaTest(unittest.TestCase):
    """问失败了不能把这一拍钉死：改好 key 重启，必须能重问。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = os.path.join(self.tmp, "a.db")
        from tradeloupe import store
        st = store.Store(self.db)
        st.upsert_klines("AAAUSDT", [{"ts": 1_700_000_000_000 + i * 14_400_000,
                                      "open": 100.0 + i, "high": 100.5 + i, "low": 99.5 + i,
                                      "close": 100.0 + i,
                                      "close_ts": 1_700_000_000_000 + i * 14_400_000 + 14_399_999}
                                     for i in range(3)])
        st.close()

    def _run_once(self, cmd):
        import run as runner_mod
        from tradeloupe import store
        r = runner_mod.Runner(self.db, ["AAAUSDT"], "donchian_atr", "http://fake.local",
                              offline=True, log=lambda *a, **k: None,
                              brain_cmd=cmd, brain_timeout=20000)
        try:
            r.rebuild_state()
            asked = r.store.get_meta("brain_asked:" + r._config_run_id())
            return asked, r.brain.block()
        finally:
            r.close()

    def test_failed_ask_does_not_burn_the_bar(self):
        boom = ('"%s" -c "import sys; sys.stdin.read(); '
                'print(\'401 假的\', file=sys.stderr); sys.exit(3)"' % sys.executable)
        asked, blk = self._run_once(boom)
        self.assertEqual(blk["state"], "invalid", blk)
        self.assertIsNone(asked, "问失败了还记'这拍问过'，用户改好 key 重启只会干等下一根 K 线")

    def test_good_ask_records_the_bar(self):
        echo = '"%s" "%s"' % (sys.executable,
                              os.path.join(ROOT, "examples", "brain_echo.py"))
        asked, blk = self._run_once(echo)
        self.assertEqual(blk["state"], "ok", blk)
        self.assertIsNotNone(asked, "答上话了就该记住，别每次重建都问一遍")


class HumanHttpErrorTest(unittest.TestCase):
    """供应商的错误码要翻成人话：页面上不能出现一坨 JSON。"""

    def test_401_becomes_a_sentence(self):
        import importlib.util
        import io
        import urllib.error
        spec = importlib.util.spec_from_file_location(
            "brain_llm", os.path.join(ROOT, "examples", "brain_llm.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        body = io.BytesIO(json.dumps({"error": {
            "message": "Authentication Fails, Your api key: ****fake is invalid "
                       "(request_id: b9308ad5-9afe-4124-a5fb-7012fb385ca0)",
            "type": "authentication_error"}}).encode())
        exc = urllib.error.HTTPError("https://x/v1/chat/completions", 401, "Unauthorized",
                                     {}, body)
        msg = mod._human_http_error(exc)
        self.assertIn("HTTP 401", msg)
        self.assertIn("key 无效", msg)
        self.assertNotIn("request_id", msg, "request_id 对用户没意义，别占一整行")

    def test_unknown_code_still_human(self):
        import importlib.util
        import io
        import urllib.error
        spec = importlib.util.spec_from_file_location(
            "brain_llm", os.path.join(ROOT, "examples", "brain_llm.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        exc = urllib.error.HTTPError("https://x", 502, "Bad Gateway", {},
                                     io.BytesIO(b"<html>bad gateway</html>"))
        msg = mod._human_http_error(exc)
        self.assertIn("HTTP 502", msg)
        self.assertIn("供应商那边", msg)
