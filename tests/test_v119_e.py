# -*- coding: utf-8 -*-
"""v1.19 E：提示词外置（data/brain_settings.json 的 brain.prompt）+ key 不回显。

规格（docs/v1.19-透明与设置.md 第五节）：
  · 提示词跟着大脑设置一起存，0600、gitignore、不进日志、不进仓库；
  · 脚本优先读 brain.prompt，读不到回落内置默认，并且**明说**用的是默认那份；
  · 页面能看见、能改、能一键恢复默认；key 永远只给"有没有 + 末四位"。
"""
import io
import json
import os
import stat
import sys
import tempfile
import unittest
from contextlib import redirect_stderr

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from tradeloupe import prompts, settings          # noqa: E402


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="tl119e_")
        self.path = os.path.join(self.dir, "brain_settings.json")

    def tearDown(self):
        try:
            os.unlink(self.path)
        except OSError:
            pass
        try:
            os.rmdir(self.dir)
        except OSError:
            pass

    def write(self, obj):
        with open(self.path, "w", encoding="utf-8") as fh:
            json.dump(obj, fh)


class TestStore(Base):
    def test_defaults_carry_empty_prompt(self):
        d = settings.defaults()
        self.assertEqual(d["brain"]["prompt"], "")

    def test_save_and_load_prompt(self):
        code, out = settings.api_post({"brain": {"kind": "llm", "prompt": "  你是裁判。  \n只看 4h。",
                                                 "llm": {"base_url": "https://api.x.com/v1",
                                                         "model": "m"}}}, path=self.path)
        self.assertEqual(code, 200, out)
        got = settings.load(self.path)["brain"]["prompt"]
        self.assertEqual(got, "你是裁判。  \n只看 4h。")          # 首尾空白去掉，中间原样
        self.assertFalse(out["brain"]["prompt_is_default"])

    def test_default_prompt_served_when_empty(self):
        settings.save(settings.defaults(), self.path)
        code, out = settings.api_get(path=self.path)
        self.assertEqual(code, 200)
        b = out["brain"]
        self.assertTrue(b["prompt_is_default"])
        self.assertEqual(b["prompt"], "")
        self.assertEqual(b["default_prompt"], prompts.DEFAULT_PROMPT)
        self.assertEqual(b["prompt_chars"], len(prompts.DEFAULT_PROMPT))

    def test_reset_prompt(self):
        settings.api_post({"brain": {"kind": "cmd", "cmd": "x", "prompt": "自定义"}}, path=self.path)
        self.assertEqual(settings.load(self.path)["brain"]["prompt"], "自定义")
        code, out = settings.api_post({"brain": {"kind": "cmd", "cmd": "x", "reset_prompt": True}},
                                      path=self.path)
        self.assertEqual(code, 200, out)
        self.assertEqual(settings.load(self.path)["brain"]["prompt"], "")
        self.assertTrue(out["brain"]["prompt_is_default"])

    def test_prompt_kept_when_field_absent(self):
        settings.api_post({"brain": {"kind": "cmd", "cmd": "a", "prompt": "留着"}}, path=self.path)
        # 只改命令、没提提示词：不能把用户的提示词弄丢
        settings.api_post({"brain": {"kind": "cmd", "cmd": "b"}}, path=self.path)
        self.assertEqual(settings.load(self.path)["brain"]["prompt"], "留着")

    def test_too_long_rejected(self):
        code, out = settings.api_post({"brain": {"kind": "builtin",
                                                 "prompt": "字" * (prompts.MAX_PROMPT + 1)}},
                                      path=self.path)
        self.assertEqual(code, 400)
        self.assertIn("提示词太长", out["error"])
        self.assertFalse(os.path.exists(self.path))

    def test_not_string_rejected(self):
        code, out = settings.api_post({"brain": {"kind": "builtin", "prompt": ["x"]}}, path=self.path)
        self.assertEqual(code, 400)
        self.assertIn("提示词", out["error"])

    def test_prompt_file_is_0600(self):
        settings.api_post({"brain": {"kind": "builtin", "prompt": "秘密口径"}}, path=self.path)
        mode = stat.S_IMODE(os.stat(self.path).st_mode)
        self.assertEqual(mode, 0o600)

    def test_key_never_echoed(self):
        settings.api_post({"brain": {"kind": "llm", "prompt": "p",
                                     "llm": {"base_url": "https://api.x.com/v1",
                                             "model": "m", "api_key": "sk-abcdef123456"}}},
                          path=self.path)
        code, out = settings.api_get(path=self.path)
        blob = json.dumps(out, ensure_ascii=False)
        self.assertEqual(code, 200)
        self.assertNotIn("sk-abcdef123456", blob)
        self.assertTrue(out["brain"]["llm"]["has_key"])
        self.assertEqual(out["brain"]["llm"]["key_tail"], "3456")

    def test_prompt_does_not_change_fingerprint(self):
        a = settings.defaults()
        b = json.loads(json.dumps(a))
        b["brain"]["kind"] = "llm"
        b["brain"]["llm"] = {"base_url": "https://api.x.com/v1", "model": "m", "api_key": ""}
        a = json.loads(json.dumps(b))
        b["brain"]["prompt"] = "换了一套说法"
        self.assertEqual(settings.fingerprint(a), settings.fingerprint(b))

    def test_broken_file_falls_back_to_defaults(self):
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write("{不是 JSON")
        self.assertEqual(settings.load(self.path)["brain"]["prompt"], "")


class TestScript(unittest.TestCase):
    """examples/brain_llm.py 真的从设置文件取提示词。"""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="tl119e_llm_")
        self.path = os.path.join(self.dir, "brain_settings.json")
        self._env = os.environ.get("TRADELOUPE_BRAIN_SETTINGS")
        os.environ["TRADELOUPE_BRAIN_SETTINGS"] = self.path
        sys.path.insert(0, os.path.join(ROOT, "examples"))
        try:
            import brain_llm
        finally:
            sys.path.pop(0)
        self.mod = brain_llm
        self.mod._PROMPT = None

    def tearDown(self):
        if self._env is None:
            os.environ.pop("TRADELOUPE_BRAIN_SETTINGS", None)
        else:
            os.environ["TRADELOUPE_BRAIN_SETTINGS"] = self._env
        try:
            os.unlink(self.path)
        except OSError:
            pass
        try:
            os.rmdir(self.dir)
        except OSError:
            pass

    def test_uses_saved_prompt(self):
        with open(self.path, "w", encoding="utf-8") as fh:
            json.dump({"brain": {"kind": "llm", "prompt": "我只认 4h 收盘价"}},
                      fh, ensure_ascii=False)
        err = io.StringIO()
        with redirect_stderr(err):
            got = self.mod.system_prompt()
        self.assertEqual(got, "我只认 4h 收盘价")
        self.assertEqual(err.getvalue(), "")          # 用了自己的就不啰嗦

    def test_falls_back_to_builtin_and_says_so(self):
        err = io.StringIO()
        out = io.StringIO()
        with redirect_stderr(err):
            sys.stdout, keep = out, sys.stdout
            try:
                got = self.mod.system_prompt()
            finally:
                sys.stdout = keep
        self.assertEqual(got, prompts.DEFAULT_PROMPT)
        self.assertIn("内置默认提示词", err.getvalue())
        self.assertEqual(out.getvalue(), "")          # stdout 只能留给判断结果

    def test_missing_file_is_default_not_crash(self):
        with redirect_stderr(io.StringIO()):
            got = self.mod.system_prompt()
        self.assertEqual(got, prompts.DEFAULT_PROMPT)

    def test_prompt_importable_from_script_dir(self):
        # 从别的 cwd 起脚本也必须能找到 tradeloupe.prompts（run.py 就是这么起的）
        self.assertEqual(self.mod._prompts.DEFAULT_PROMPT, prompts.DEFAULT_PROMPT)


if __name__ == "__main__":
    unittest.main()
