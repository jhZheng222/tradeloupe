"""v1.19 D 档测试：`/api/policy` 的读、写、校验、留痕、恢复默认。

口径来自 docs/v1.19-透明与设置.md 第四节。这里盯五件事：

1. 表单的每一格都来自 `policy.RANGES / DEFAULTS / LEDGER_KEYS`，页面不写死数字；
2. 越界一次全列出来、一条都不保存，原文**不动**；
3. 账本型改动要说"换账本"，展示型要说"不换"；
4. `settings_history` 只在副本库建与写，生产库一行不动；
5. 恢复默认也是一条历史记录，不是"清空历史"。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from tradeloupe import live, policy, policyapi, store  # noqa: E402


def _read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as fh:
        return fh.read()


class PolicyViewTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.cfg = os.path.join(self.tmp, "system_settings.json")
        self.db = os.path.join(self.tmp, "t.db")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_form_has_every_param_and_comes_from_policy(self):
        v = policyapi.view(self.cfg, self.db, watchlist_n=5)
        keys = [p["key"] for p in v["params"]]
        self.assertEqual(keys[0], "sizing")
        self.assertEqual(sorted(keys[1:]), sorted(policy.RANGES))
        for p in v["params"]:
            self.assertIn("range", p)
            self.assertIn("default", p)
            self.assertEqual(p["ledger"], p["key"] in policy.LEDGER_KEYS,
                             "%s 的账本标记必须和 LEDGER_KEYS 一致" % p["key"])
        self.assertEqual(v["watchlist_n"], 5)
        self.assertEqual(v["defaults"], policy.DEFAULTS)

    def test_defaults_when_file_missing(self):
        v = policyapi.view(self.cfg, self.db)
        self.assertEqual(v["problems"], [])
        self.assertEqual(v["now_raw"], policy.DEFAULTS)
        self.assertFalse(os.path.exists(self.cfg), "只是看一眼，不该顺手建文件")

    def test_broken_file_says_so_but_still_shows_defaults(self):
        with open(self.cfg, "w", encoding="utf-8") as fh:
            fh.write("{ this is not json")
        v = policyapi.view(self.cfg, self.db)
        self.assertTrue(v["problems"], "文件坏了必须说，而不是静默按默认值跑")
        self.assertEqual(v["now_raw"], policy.DEFAULTS)

    def test_out_of_range_in_file_is_reported(self):
        with open(self.cfg, "w", encoding="utf-8") as fh:
            json.dump({"risk_pct": 99}, fh)
        v = policyapi.view(self.cfg, self.db)
        self.assertTrue(any("risk_pct" in s for s in v["problems"]))


class PolicySaveTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.cfg = os.path.join(self.tmp, "system_settings.json")
        self.db = os.path.join(self.tmp, "t.db")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _save(self, body, **kw):
        return policyapi.save(body, self.cfg, self.db, **kw)

    def test_out_of_range_lists_everything_and_writes_nothing(self):
        code, out = self._save({"params": {"risk_pct": 99, "max_position_pct": 0}})
        self.assertEqual(code, 400)
        self.assertFalse(out["ok"])
        self.assertEqual(len(out["problems"]), 2, "一次把问题全说出来，别改一项撞一次")
        self.assertFalse(os.path.exists(self.cfg), "校验没过就不该碰文件")

    def test_non_number_is_rejected_in_chinese(self):
        code, out = self._save({"params": {"risk_pct": "很多"}})
        self.assertEqual(code, 400)
        self.assertIn("要写数字", out["problems"][0])

    def test_display_only_change_does_not_switch_ledger(self):
        code, out = self._save({"params": {"max_symbols": 8}})
        self.assertEqual(code, 200)
        self.assertTrue(out["saved"])
        self.assertFalse(out["ledger_changed"])
        self.assertIn("不换账本", out["message"])
        self.assertEqual(policy.load(self.cfg)["max_symbols"], 8)

    def test_ledger_change_names_the_keys(self):
        code, out = self._save({"params": {"risk_pct": 2.0}})
        self.assertEqual(code, 200)
        self.assertTrue(out["ledger_changed"])
        self.assertEqual(out["ledger_keys"], ["risk_pct"])
        self.assertIn("重新起算", out["message"])
        self.assertNotEqual(out["fingerprint_before"], out["fingerprint_after"])

    def test_watchlist_bigger_than_cap_is_refused(self):
        code, out = self._save({"params": {"max_symbols": 3}}, watchlist_n=5)
        self.assertEqual(code, 400)
        self.assertIn("观察池现在有 5 个标的", out["problems"][0])
        self.assertFalse(os.path.exists(self.cfg))

    def test_no_change_is_not_a_write(self):
        self._save({"params": {"risk_pct": 2.0}})      # 先真的改一次，文件才存在
        before = os.path.getmtime(self.cfg)
        code, out = self._save({"params": {"risk_pct": 2.0}})
        self.assertEqual(code, 200)
        self.assertFalse(out["saved"])
        self.assertEqual(os.path.getmtime(self.cfg), before, "没改动就别改文件时间")

    def test_reset_writes_defaults_and_counts_as_a_change(self):
        self._save({"params": {"risk_pct": 3.0, "max_symbols": 6}})
        code, out = self._save({"reset": True})
        self.assertEqual(code, 200)
        self.assertTrue(out["reset"])
        self.assertEqual(policy.load(self.cfg), policy.DEFAULTS)
        self.assertEqual(set(out["changed"]), {"risk_pct", "max_symbols"})

    def test_reset_when_already_default_says_so(self):
        code, out = self._save({"reset": True})
        self.assertEqual(code, 200)
        self.assertFalse(out["saved"])
        self.assertIn("已经是默认值", out["message"])

    def test_saved_file_is_0600(self):
        self._save({"params": {"risk_pct": 2.0}})
        mode = os.stat(self.cfg).st_mode & 0o777
        self.assertEqual(mode, 0o600)

    def test_junk_body_is_refused(self):
        code, out = self._save(["risk_pct"])
        self.assertEqual(code, 400)
        self.assertIn("看不懂", out["error"])


class HistoryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.cfg = os.path.join(self.tmp, "system_settings.json")
        self.db = os.path.join(self.tmp, "t.db")
        self.store = store.Store(self.db)

    def tearDown(self):
        self.store.conn.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _writer(self, box):
        def _w(before, after, changed, ledger_keys):
            store.record_settings_change(self.store.conn, before, after,
                                         changed, ledger_keys, 1700000000000)
            box.append(True)
        return _w

    def test_copy_db_records_history(self):
        box = []
        code, out = policyapi.save({"params": {"risk_pct": 2.0}}, self.cfg, self.db,
                                   history_writer=self._writer(box))
        self.assertEqual(code, 200)
        self.assertTrue(box, "副本库要留痕")
        self.assertTrue(out["history"]["saved"])
        rows = store.settings_history(self.store.conn)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["actor"], "local")
        self.assertEqual(rows[0]["changed"], {"risk_pct": {"from": 1.0, "to": 2.0}})
        self.assertTrue(rows[0]["ledger"], "账本型改动要标出来")

    def test_history_rows_are_what_the_page_shows(self):
        box = []
        policyapi.save({"params": {"max_symbols": 8}}, self.cfg, self.db,
                       history_writer=self._writer(box))
        v = policyapi.view(self.cfg, self.db,
                           history_reader=lambda: store.settings_history(self.store.conn))
        self.assertTrue(v["history"]["allowed"])
        self.assertEqual(len(v["history"]["rows"]), 1)
        self.assertFalse(v["history"]["rows"][0]["ledger"])

    def test_prod_db_is_never_written(self):
        box = []
        code, out = policyapi.save({"params": {"risk_pct": 2.0}}, self.cfg,
                                   policyapi.PROD_DB, history_writer=self._writer(box))
        self.assertEqual(code, 200)
        self.assertFalse(box, "生产库 12-31 前不许留痕")
        self.assertFalse(out["history"]["saved"])
        self.assertIn("不留痕", out["history"]["note"])

    def test_prod_gate_is_path_based(self):
        self.assertFalse(policyapi.history_allowed(policyapi.PROD_DB))
        self.assertFalse(policyapi.history_allowed(os.path.abspath(policyapi.PROD_DB)))
        self.assertTrue(policyapi.history_allowed(self.db))

    def test_history_table_is_not_in_the_shared_schema(self):
        # SCHEMA 每次 connect 都跑：写进去就等于"生产库一重启就多一张表"
        self.assertNotIn("settings_history", store.SCHEMA)
        self.assertIn("settings_history", store.SETTINGS_HISTORY_SCHEMA)
        fresh = store.Store(os.path.join(self.tmp, "fresh.db"))
        try:
            self.assertEqual(store.settings_history(fresh.conn), [],
                             "没建表时应返回空列表，而不是抛异常")
            from tradeloupe.store import has_table
            self.assertFalse(has_table(fresh.conn, "settings_history"))
        finally:
            fresh.conn.close()


class HttpPolicyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.cfg = os.path.join(self.tmp, "system_settings.json")
        self.db = os.path.join(self.tmp, "t.db")
        self.server = live.LiveServer(
            host="127.0.0.1", port=0, page_fn=lambda: "<html>ok</html>",
            policy_fn=lambda: (200, policyapi.view(self.cfg, self.db, watchlist_n=2)),
            set_policy_fn=lambda body: policyapi.save(body, self.cfg, self.db,
                                                      watchlist_n=2))
        self.server.start()

    def tearDown(self):
        self.server.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _get(self, path):
        import urllib.request
        with urllib.request.urlopen(self.server.url + path, timeout=5) as r:
            return json.loads(r.read().decode("utf-8"))

    def _post(self, path, body, ctype="application/json"):
        import urllib.request
        req = urllib.request.Request(
            self.server.url + path, data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": ctype}, method="POST")
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read().decode("utf-8"))

    def test_get_policy(self):
        body = self._get("api/policy")
        self.assertTrue(body["ok"])
        self.assertEqual(body["watchlist_n"], 2)

    def test_post_policy_saves(self):
        status, body = self._post("api/policy", {"params": {"risk_pct": 2.0}})
        self.assertEqual(status, 200)
        self.assertTrue(body["saved"])
        self.assertEqual(policy.load(self.cfg)["risk_pct"], 2.0)

    def test_post_bad_value_returns_400_with_problems(self):
        import urllib.error
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._post("api/policy", {"params": {"risk_pct": 99}})
        self.assertEqual(ctx.exception.code, 400)
        body = json.loads(ctx.exception.read().decode("utf-8"))
        self.assertTrue(body["problems"])

    def test_post_requires_json_content_type(self):
        import urllib.error
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._post("api/policy", {"reset": True}, ctype="text/plain")
        self.assertEqual(ctx.exception.code, 415)

    def test_404_hint_lists_policy(self):
        import urllib.error
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._get("api/nope")
        self.assertIn("/api/policy", ctx.exception.read().decode("utf-8"))


class TemplatePolicyTest(unittest.TestCase):
    def setUp(self):
        self.tpl = _read("web", "template.html")

    def test_button_and_modal_exist(self):
        for s in ('id="policyBtn"', 'id="policyModal"', 'id="policyBody"',
                  'id="policySave"', 'id="policyReset"'):
            self.assertIn(s, self.tpl)

    def test_two_step_confirm(self):
        self.assertIn("function polShowConfirm", self.tpl)
        self.assertIn("确认改动", self.tpl)
        self.assertIn("真的保存", self.tpl)
        self.assertIn("真的恢复默认", self.tpl)

    def test_page_does_not_hardcode_numbers(self):
        # 范围/默认只从接口来：模板里不许出现"0.05% ~ 5%"这类写死的范围串
        self.assertNotIn("0.05% ~ 5%", self.tpl)
        self.assertIn("p.range", self.tpl)

    def test_offline_says_no_policy_api(self):
        self.assertIn("离线快照没有参数接口", self.tpl)

    def test_warns_before_switching_ledger(self):
        self.assertIn("polLedgerWarn", self.tpl)
        self.assertIn("重新起算", self.tpl)

    def test_watchlist_editing_points_at_chips(self):
        self.assertIn("观察池", self.tpl)


class WiringTest(unittest.TestCase):
    def test_live_server_exposes_api_policy(self):
        src = _read("tradeloupe", "live.py")
        self.assertIn('"/api/policy"', src)
        self.assertIn("self.policy_fn = policy_fn or", src)
        self.assertIn("self.set_policy_fn = set_policy_fn or", src)

    def test_run_wires_runner_policy(self):
        src = _read("run.py")
        self.assertIn("policy_fn=runner.policy_view", src)
        self.assertIn("set_policy_fn=runner.policy_save", src)
        self.assertIn('"--settings"', src, "要有办法把参数文件指到 /tmp，别动仓库那份")


if __name__ == "__main__":
    unittest.main()
