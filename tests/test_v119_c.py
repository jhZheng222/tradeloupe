"""v1.19 C：规则手册（/api/rules）。

三条判据：
1. 手册里的数字**全部来自代码**（policy.RANGES / DEFAULTS / LEDGER_KEYS、costs、策略声明），
   页面与接口里不许另写一份 —— 否则迟早"文档写 20%、引擎按 15% 买"。
2. 红线条数与内容写死在这份代码里，改红线必须改这里（有意为之的摩擦）。
3. 路由 /api/rules 存在、离线页不编造。
"""
import re
import unittest


def _read(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()

from tradeloupe import costs, policy, rules
from tradeloupe.strategies import regime_portfolio


class ParamsFromPolicyTest(unittest.TestCase):
    def test_every_param_comes_with_range_and_ledger_flag(self):
        rows = rules.params_view(policy.defaults())
        keys = [r["key"] for r in rows]
        self.assertEqual(keys[0], "sizing")
        self.assertEqual(set(keys[1:]), set(policy.RANGES))
        for r in rows:
            self.assertIn("range", r)
            self.assertIn("ledger", r)
            self.assertEqual(r["ledger"], r["key"] in policy.LEDGER_KEYS)

    def test_max_symbols_is_not_ledger_but_others_are(self):
        rows = {r["key"]: r for r in rules.params_view(policy.defaults())}
        self.assertFalse(rows["max_symbols"]["ledger"])
        for k in ("risk_pct", "max_position_pct", "max_total_exposure_pct",
                  "max_open_risk_pct", "max_positions", "max_adds", "min_order_pct", "sizing"):
            self.assertTrue(rows[k]["ledger"], k)

    def test_now_reflects_the_given_policy(self):
        p = policy.defaults()
        p["risk_pct"] = 2.5
        rows = {r["key"]: r for r in rules.params_view(p)}
        self.assertEqual(rows["risk_pct"]["now"], 2.5)
        self.assertEqual(rows["risk_pct"]["default"], policy.DEFAULTS["risk_pct"])

    def test_ranges_are_generated_not_typed(self):
        # 区间文字必须能由 RANGES 还原（改 RANGES 页面自动跟着变，不用改模板）
        lo, hi, _ = policy.RANGES["max_position_pct"]
        rows = {r["key"]: r for r in rules.params_view(policy.defaults())}
        self.assertEqual(rows["max_position_pct"]["range"], "%g%% ~ %g%%" % (lo, hi))
        lo, hi, _ = policy.RANGES["max_positions"]
        self.assertEqual(rows["max_positions"]["range"], "%d ~ %d" % (lo, hi))


class HandbookContentTest(unittest.TestCase):
    def setUp(self):
        self.v = rules.rules_view(policy.defaults(), regime_portfolio.STRATEGY_CLASS())

    def test_redlines_six_and_explained(self):
        self.assertEqual(len(self.v["redlines"]), 6)
        for r in self.v["redlines"]:
            self.assertTrue(r["title"] and r["concretely"] and r["why"])

    def test_cost_text_matches_costs_module(self):
        self.assertEqual(self.v["cost"]["fee_rate_per_side"], costs.FEE_RATE)
        self.assertEqual(self.v["cost"]["slippage_rate_per_side"], costs.SLIPPAGE_RATE)
        self.assertIn("costs.py", self.v["cost"]["source"])

    def test_cost_text_is_a_string_not_a_dict(self):
        # 实测踩过：costs.describe() 返回 dict，直接塞进 text 页面就渲染成
        # 「成本假设 [object Object]」。这里钉死：手册念的必须是字符串。
        c = self.v["cost"]
        for k in ("note", "round_trip_text", "fee_text", "slippage_text", "source"):
            self.assertIsInstance(c.get(k), str, k)
        self.assertEqual(c["note"], costs.describe()["note"])

    def test_cost_numbers_in_redline_follow_costs(self):
        line = [r for r in self.v["redlines"] if r["title"] == "成本只有一处"][0]
        self.assertIn("%.1f%%" % (costs.FEE_RATE * 100), line["concretely"])
        self.assertIn("%g bp" % (costs.SLIPPAGE_RATE * 10000), line["concretely"])

    def test_strategy_section_is_readonly_and_carries_its_own_rules(self):
        st = self.v["strategy"]
        self.assertEqual(st["slug"], "regime_portfolio")
        self.assertFalse(st["editable"])
        self.assertIn("制度", st["label"])
        self.assertTrue(st["rules"])
        self.assertTrue(st["params"])

    def test_slug_string_is_accepted_like_run_py_does(self):
        # run.py 的 self.strategy 是字符串（策略名或 "brain"），实测这里曾漏掉 ->
        # 页面第 5 段标题空着。既要能吃实例，也要能吃 slug。
        v = rules.rules_view(policy.defaults(), "regime_portfolio")
        self.assertEqual(v["strategy"]["slug"], "regime_portfolio")
        self.assertIn("制度", v["strategy"]["label"])
        brain = rules.rules_view(policy.defaults(), "brain")["strategy"]
        self.assertEqual(brain["slug"], "brain")
        self.assertIn("归大脑", brain["rules"])
        unknown = rules.rules_view(policy.defaults(), "nope")["strategy"]
        self.assertEqual(unknown["rules"], "")      # 认不出来就说认不出来，不编规则

    def test_pacing_states_4h_decision_and_context_only(self):
        # v1.21：节奏文案按实例周期走。默认（v 里没给 interval）仍是 4h 那套。
        txt = " ".join(p["when"] + p["note"] for p in self.v["pacing"])
        self.assertIn("4h", txt)
        self.assertIn("永不触发决策", txt)
        # 换 15m 就照 15m 说，不许任何一处还留着 4h
        v15 = rules.rules_view(policy.defaults(), None, poll_seconds=5, interval="15m")
        txt15 = " ".join(p["when"] + p["note"] for p in v15["pacing"])
        self.assertIn("15m", txt15)
        self.assertNotIn("4h", txt15)

    def test_fingerprint_is_ledger_keys_only(self):
        p = policy.defaults()
        self.assertEqual(self.v["fingerprint"], policy.fingerprint(p))
        p2 = dict(p, max_symbols=7)
        self.assertEqual(rules.rules_view(p2, None)["fingerprint"],
                         policy.fingerprint(p))


class HttpRouteTest(unittest.TestCase):
    """真起一个 LiveServer，确认 /api/rules 能取到、404 hint 里也列了它。"""

    def setUp(self):
        import urllib.request  # noqa: F401
        from tradeloupe import live
        self.live = live
        self.server = live.LiveServer(
            host="127.0.0.1", port=0, page_fn=lambda: "<html>ok</html>",
            rules_fn=lambda: rules.rules_view(policy.defaults(),
                                              regime_portfolio.STRATEGY_CLASS()))
        self.server.start()

    def tearDown(self):
        self.server.stop()

    def _get(self, path):
        import json as _json
        import urllib.request
        with urllib.request.urlopen(self.server.url + path, timeout=5) as r:
            return _json.loads(r.read().decode("utf-8"))

    def test_rules_endpoint(self):
        body = self._get("api/rules")
        self.assertIn("redlines", body)
        self.assertEqual(len(body["redlines"]), 6)
        self.assertTrue(any(p["key"] == "risk_pct" for p in body["params"]))
        self.assertEqual(body["strategy"]["slug"], "regime_portfolio")

    def test_404_hint_lists_rules(self):
        import urllib.error
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._get("api/nope")
        body = ctx.exception.read().decode("utf-8")
        self.assertIn("/api/rules", body)


class RouteTest(unittest.TestCase):
    def test_live_server_exposes_api_rules(self):
        from tradeloupe import live
        src = _read(live.__file__)
        self.assertIn('"/api/rules"', src)
        self.assertIn("self.rules_fn = rules_fn or", src)
        self.assertIn("/api/rules", src)  # 404 hint 里也列出来

    def test_run_wires_runner_rules(self):
        src = _read("run.py")
        self.assertIn("rules_fn=runner.rules", src)
        self.assertIn("def rules(self)", src)
        self.assertIn("rules_mod.rules_view", src)

    def test_offline_page_does_not_invent_rules(self):
        tpl = _read("web/template.html")
        self.assertIn('id="rulesBtn"', tpl)
        self.assertIn("离线快照没有规则接口", tpl)
        # 页面不写死参数数字：区间与当前值只能从 /api/rules 来
        self.assertNotIn('"risk_pct": 1.0', tpl)
        self.assertNotIn("risk_pct 1.0", tpl)

    def test_rules_modal_reuses_one_scope_and_no_dup_declaration(self):
        tpl = _read("web/template.html")
        seen = {}
        for m in re.finditer(r"^(?:const|let|var)\s+([A-Za-z_$][\w$]*)", tpl, re.M):
            seen.setdefault(m.group(1), 0)
            seen[m.group(1)] += 1
        dups = [k for k, n in seen.items() if n > 1]
        self.assertEqual(dups, [])


if __name__ == "__main__":
    unittest.main()
