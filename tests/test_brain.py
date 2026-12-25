"""大脑（Brain）：判断可以来自外部，但钱必须由系统管。

这些测试盯的是「接进来以后不会乱」：
  1. 正常回话 → 判断进得了决策链，reason 传得下去
  2. 超时 / 坏 JSON / 空输出 / 校验不过 → 一笔都不下，且原因写得出来
  3. 同一根 K 线只问一次（否则重算一次就是 8×4338 次外部调用）
  4. 推送式：过期、重复的 request_id 一律不认
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tradeloupe import brain, engine, store, strategies       # noqa: E402


def _bars(n=12, start=100.0, step=1.0):
    return [{"ts": i * 1000, "open": start + i * step, "high": start + i * step + 0.6,
             "low": start + i * step - 0.6, "close": start + i * step + 0.2}
            for i in range(n)]


def _write(tmpdir, name, body):
    path = os.path.join(tmpdir, name)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(body)
    return path


class BrainContractTest(unittest.TestCase):
    def test_context_shape(self):
        """请求里必须有这些东西 —— 少一个，外部 brain 就没法做判断。"""
        ctx = brain.build_context(5000, {"AAAUSDT": _bars()},
                                  account={"cash": 1000.0, "equity": 1000.0})
        for k in ("request_id", "as_of", "timeframe", "symbols", "account",
                  "rules", "costs", "deadline_ms"):
            self.assertIn(k, ctx)
        one = ctx["symbols"]["AAAUSDT"]
        for k in ("close", "atr14", "has_position", "position", "stop_line",
                  "recent_bars"):
            self.assertIn(k, one)
        self.assertEqual(ctx["request_id"], "brain-5000")
        self.assertEqual(ctx["timeframe"], "4h")
        # 规则要能看懂，不是字段堆
        self.assertTrue(any("stop_distance" in r for r in ctx["rules"]))

    def test_parse_ok(self):
        payload = {"request_id": "brain-1", "decisions": [
            {"symbol": "AAAUSDT", "enter": True, "stop_distance": 2.5,
             "reason": "突破了", "diag": {"upper": 99.0}},
            {"symbol": "BBBUSDT", "reason": "不动"},
        ]}
        d, errs = brain.parse_answer(payload, "brain-1", {"AAAUSDT", "BBBUSDT"})
        self.assertEqual(errs, [])
        self.assertTrue(d["AAAUSDT"].enter)
        self.assertEqual(d["AAAUSDT"].stop_distance, 2.5)
        self.assertEqual(d["AAAUSDT"].reason, "突破了")
        self.assertFalse(d["BBBUSDT"].enter)

    def test_parse_rejects(self):
        """每条拒绝都要有原因 —— 页面要能说清"这条为什么没用"。"""
        payload = {"request_id": "wrong", "decisions": []}
        d, errs = brain.parse_answer(payload, "brain-1", {"AAAUSDT"})
        self.assertEqual(d, {})
        self.assertIn("request_id", errs[0]["why"])

        payload = {"request_id": "brain-1", "decisions": [
            {"symbol": "ZZZUSDT", "reason": "不在名单"},
            {"symbol": "AAAUSDT", "enter": True, "reason": "没说止损"},
            {"symbol": "AAAUSDT", "enter": False, "reason": "  "},
            "not a dict",
        ]}
        d, errs = brain.parse_answer(payload, "brain-1", {"AAAUSDT"})
        self.assertEqual(d, {})
        whys = " | ".join(e["why"] for e in errs)
        self.assertIn("不在扫描清单里", whys)
        self.assertIn("stop_distance", whys)
        self.assertIn("理由", whys)
        self.assertIn("不是对象", whys)


class BrainCmdTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.log = os.path.join(self.tmp, "decisions.jsonl")

    def _brain(self, body, timeout_ms=8000, name=None):
        path = _write(self.tmp, "b_%d.py" % int(time.time() * 1000 % 1e9), body)
        return brain.Brain(mode="cmd", cmd="%s %s" % (sys.executable, path),
                           timeout_ms=timeout_ms, log_path=self.log)

    def test_ok_path(self):
        b = self._brain(
            "import json,sys\n"
            "c=json.load(sys.stdin)\n"
            "out=[{'symbol':s,'enter':True,'stop_distance':1.0,"
            "'reason':'我说要买'} for s in c['symbols']]\n"
            "json.dump({'request_id':c['request_id'],'decisions':out},sys.stdout)\n")
        ctx = brain.build_context(1000, {"AAAUSDT": _bars()})
        res = b.ask(ctx)
        self.assertEqual(res["status"], "ok")
        self.assertTrue(res["decisions"]["AAAUSDT"].enter)
        self.assertEqual(res["decisions"]["AAAUSDT"].reason, "我说要买")
        self.assertIsNotNone(res["latency_ms"])
        # 留痕必须写下来
        with open(self.log, encoding="utf-8") as fh:
            row = json.loads(fh.readline())
        self.assertEqual(row["status"], "ok")
        self.assertEqual(row["decisions_n"], 1)

    def test_timeout_does_nothing(self):
        b = self._brain("import time\ntime.sleep(3)\n", timeout_ms=300)
        res = b.ask(brain.build_context(1000, {"AAAUSDT": _bars()}))
        self.assertEqual(res["status"], "timeout")
        self.assertEqual(res["decisions"], {})
        self.assertIn("秒", res["error"])

    def test_bad_json(self):
        b = self._brain("print('我不是 JSON')\n")
        res = b.ask(brain.build_context(1000, {"AAAUSDT": _bars()}))
        self.assertEqual(res["status"], "invalid")
        self.assertEqual(res["decisions"], {})

    def test_empty_output(self):
        b = self._brain("pass\n")
        res = b.ask(brain.build_context(1000, {"AAAUSDT": _bars()}))
        self.assertEqual(res["status"], "no_response")
        self.assertEqual(res["decisions"], {})

    def test_nonzero_exit(self):
        b = self._brain("import sys\nsys.stderr.write('我崩了\\n')\nsys.exit(3)\n")
        res = b.ask(brain.build_context(1000, {"AAAUSDT": _bars()}))
        self.assertEqual(res["status"], "error")
        self.assertIn("3", res["error"])

    def test_all_invalid_becomes_invalid(self):
        """回了一堆但没有一条能用 —— 状态要是 invalid，不能假装成功。"""
        b = self._brain(
            "import json,sys\n"
            "c=json.load(sys.stdin)\n"
            "json.dump({'request_id':c['request_id'],"
            "'decisions':[{'symbol':'AAAUSDT','enter':True,'reason':'没给止损'}]},sys.stdout)\n")
        res = b.ask(brain.build_context(1000, {"AAAUSDT": _bars()}))
        self.assertEqual(res["status"], "invalid")
        self.assertEqual(res["decisions"], {})
        self.assertTrue(res["errors"])

    def test_block_shape(self):
        b = self._brain(
            "import json,sys\n"
            "c=json.load(sys.stdin)\n"
            "json.dump({'request_id':c['request_id'],'decisions':["
            "{'symbol':'AAAUSDT','enter':True,'stop_distance':1,'reason':'买'}]},sys.stdout)\n")
        b.ask(brain.build_context(1000, {"AAAUSDT": _bars()}))
        blk = b.block()
        for k in ("enabled", "name", "mode", "status", "request_id", "as_of",
                  "latency_ms", "decisions_n", "last_symbol", "last_reason",
                  "last_action", "error", "errors", "calls", "timeout_ms", "log_path"):
            self.assertIn(k, blk)
        self.assertEqual(blk["last_action"], "进场")
        self.assertEqual(blk["last_reason"], "买")


class BrainPushTest(unittest.TestCase):
    def test_submit_and_duplicate(self):
        b = brain.Brain(mode="push", timeout_ms=3000)
        got = {}
        t = threading.Thread(target=lambda: got.update(b.ask(
            brain.build_context(2000, {"AAAUSDT": _bars()}))))
        t.start()
        time.sleep(0.25)                      # 等它把请求挂上
        ctx = b.context()
        self.assertIsNotNone(ctx)
        rid = ctx["request_id"]
        ok, why = b.submit({"request_id": "brain-错", "decisions": []})
        self.assertFalse(ok)
        self.assertIn("对不上", why)
        ok, why = b.submit({"request_id": rid, "decisions": [
            {"symbol": "AAAUSDT", "enter": True, "stop_distance": 1.0, "reason": "买"}]})
        self.assertTrue(ok, why)
        ok2, why2 = b.submit({"request_id": rid, "decisions": []})   # 重复
        self.assertFalse(ok2)
        t.join(timeout=5)
        self.assertEqual(got.get("status"), "ok")
        self.assertTrue(got["decisions"]["AAAUSDT"].enter)

    def test_no_pending(self):
        b = brain.Brain(mode="push", timeout_ms=100)
        ok, why = b.submit({"request_id": "brain-1", "decisions": []})
        self.assertFalse(ok)
        self.assertIn("没有等着", why)

    def test_timeout_when_nobody_submits(self):
        b = brain.Brain(mode="push", timeout_ms=250)
        res = b.ask(brain.build_context(3000, {"AAAUSDT": _bars()}))
        self.assertEqual(res["status"], "timeout")
        self.assertEqual(res["decisions"], {})


class BrainInPipelineTest(unittest.TestCase):
    """接进真正的 pipeline：判断要能变成信号，而且一拍只问一次。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def _session(self, body, n=12):
        path = _write(self.tmp, "p_%d.py" % int(time.time() * 1000 % 1e9), body)
        b = brain.Brain(mode="cmd", cmd="%s %s" % (sys.executable, path),
                        timeout_ms=8000)
        cache = brain.DecisionCache(os.path.join(self.tmp, "cache.jsonl"))
        ses = brain.BrainSession(b, cache)
        brain.install(ses)
        return b, ses, cache

    def test_one_call_per_bar_not_per_symbol(self):
        """8 个标的、12 根 K 线：外部调用次数 = K 线根数，不是 8 倍。"""
        body = ("import json,sys\n"
                "c=json.load(sys.stdin)\n"
                "out=[{'symbol':s,'enter':True,'stop_distance':0.5,'reason':'买'}"
                " for s in c['symbols']]\n"
                "json.dump({'request_id':c['request_id'],'decisions':out},sys.stdout)\n")
        b, ses, _ = self._session(body)
        syms = ["S%dUSDT" % i for i in range(4)]
        data = {s: _bars(12) for s in syms}
        ses.ask_from_ts = 0                      # 这一段全问（等价于 warmup）
        p = engine.PortfolioPipeline(data, lambda: strategies.load("brain"),
                                     sizing="equal")
        ses.bind(data, account={"cash": 10000.0, "equity": 10000.0})
        res = p.run()
        self.assertEqual(b.calls, 12)             # 12 根，不是 12×4
        self.assertTrue(res["account"]["signals"])
        reasons = {s["reason"] for s in res["account"]["signals"]}
        self.assertEqual(reasons, {"买"})

    def test_cache_means_ask_once_across_rebuilds(self):
        """同一根 K 线第二次重建不再问外部 —— 这就是"重算不重复调 AI"。"""
        body = ("import json,sys\n"
                "c=json.load(sys.stdin)\n"
                "out=[{'symbol':s,'enter':True,'stop_distance':0.5,'reason':'买'}"
                " for s in c['symbols']]\n"
                "json.dump({'request_id':c['request_id'],'decisions':out},sys.stdout)\n")
        b, ses, cache = self._session(body)
        data = {"AAAUSDT": _bars(6)}
        ses.ask_from_ts = 0
        for _ in range(2):
            p = engine.PortfolioPipeline(data, lambda: strategies.load("brain"),
                                         sizing="equal")
            ses.bind(data, account={"cash": 10000.0, "equity": 10000.0})
            p.run()
        self.assertEqual(b.calls, 6)              # 两轮重建，还是 6 次
        self.assertGreaterEqual(len(cache), 4)

    def test_only_latest_bar_when_no_warmup(self):
        """默认只问最新一拍：12 根 K 线只调 1 次，历史那 11 根不动手。"""
        body = ("import json,sys\n"
                "c=json.load(sys.stdin)\n"
                "out=[{'symbol':s,'enter':True,'stop_distance':0.5,'reason':'买'}"
                " for s in c['symbols']]\n"
                "json.dump({'request_id':c['request_id'],'decisions':out},sys.stdout)\n")
        b, ses, _ = self._session(body)
        data = {"AAAUSDT": _bars(12)}
        ses.bind(data, account={"cash": 10000.0, "equity": 10000.0})
        p = engine.PortfolioPipeline(data, lambda: strategies.load("brain"),
                                     sizing="equal")
        res = p.run()
        self.assertEqual(b.calls, 1)
        # 只在最后一拍出过信号 —— 下一拍没有 K 线，所以是 pending_at_end
        self.assertEqual(len(res["account"]["signals"]), 1)
        self.assertEqual(res["account"]["blocks"][0]["code"], "pending_at_end")

    def test_timeout_means_no_trade(self):
        """大脑超时 → 一笔都不下，账户还是起点。"""
        body = "import time\ntime.sleep(2)\n"
        path = _write(self.tmp, "slow.py", body)
        b = brain.Brain(mode="cmd", cmd="%s %s" % (sys.executable, path),
                        timeout_ms=200)
        ses = brain.BrainSession(b, brain.DecisionCache(
            os.path.join(self.tmp, "c2.jsonl")))
        brain.install(ses)
        data = {"AAAUSDT": _bars(8)}
        ses.ask_from_ts = 0
        ses.bind(data, account={"cash": 10000.0, "equity": 10000.0})
        p = engine.PortfolioPipeline(data, lambda: strategies.load("brain"),
                                     sizing="equal")
        res = p.run()
        self.assertEqual(res["account"]["trades"], [])
        self.assertAlmostEqual(res["account"]["final"], 10000.0, places=6)

    def test_signal_keeps_brain_reason(self):
        """信号里的 reason 必须原样是大脑那句话 —— 页面要拿它解释这一笔。"""
        body = ("import json,sys\n"
                "c=json.load(sys.stdin)\n"
                "json.dump({'request_id':c['request_id'],'decisions':["
                "{'symbol':'AAAUSDT','enter':True,'stop_distance':0.5,"
                "'reason':'20 根均线之上，且成交量放大'}]},sys.stdout)\n")
        b, ses, _ = self._session(body)
        data = {"AAAUSDT": _bars(6)}
        ses.bind(data, account={"cash": 10000.0, "equity": 10000.0})
        p = engine.PortfolioPipeline(data, lambda: strategies.load("brain"),
                                     sizing="equal")
        res = p.run()
        self.assertEqual(res["account"]["signals"][0]["reason"],
                         "20 根均线之上，且成交量放大")


if __name__ == "__main__":
    unittest.main()
