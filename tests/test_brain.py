"""大脑（Brain）：判断可以来自外部，但钱必须由系统管。

这些测试盯的是「接进来以后不会乱」：
  1. 正常回话 → 判断进得了决策链，reason 传得下去
  2. 超时 / 坏 JSON / 空输出 / 校验不过 → 一笔都不下，且原因写得出来
  3. 同一根 K 线只问一次（否则重算一次就是 8×4338 次外部调用）
  4. 推送式：过期、重复、冲突的 request_id 各有明确回答，且只生效一次
  5. 判断落库后可重放：重启重建，读到的是同一批判断，历史不会换成内置策略
  6. 校验按 §8.3 收紧：bool 严格、stop 必须有限正数、NaN 直接拒

"测试全绿"不等于覆盖 —— 这些用例是照着契约一条条造出来的边界数据，不是顺路跑通的。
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


def _bars(n=12, start=100.0, step=1.0, t0=0):
    return [{"ts": t0 + i * 1000, "open": start + i * step, "high": start + i * step + 0.6,
             "low": start + i * step - 0.6, "close": start + i * step + 0.2}
            for i in range(n)]


def _write(tmpdir, name, body):
    path = os.path.join(tmpdir, name)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(body)
    return path


ECHO_ALL = ("import json,sys\n"
            "c=json.load(sys.stdin)\n"
            "out=[{'symbol':s,'enter':True,'stop_distance':0.5,'reason':'买'}"
            " for s in c['symbols']]\n"
            "json.dump({'request_id':c['request_id'],'decisions':out},sys.stdout)\n")


class BrainContractTest(unittest.TestCase):
    def test_parse_watchlist_rechecked(self):
        """POST 时按**此刻**的 watchlist 重校验：GET 之后被移除的标的必须拒。"""
        payload = {"request_id": "brain-1", "decisions": [
            {"symbol": "AAAUSDT", "enter": True, "stop_distance": 1.0, "reason": "买"},
            {"symbol": "BBBUSDT", "enter": True, "stop_distance": 1.0, "reason": "买"},
        ]}
        d, rejects, status = brain.parse_answer(
            payload, "brain-1", {"AAAUSDT", "BBBUSDT"}, watchlist={"AAAUSDT"})
        self.assertEqual(list(d), ["AAAUSDT"])
        self.assertEqual(status, "partial")
        self.assertEqual(rejects[0]["code"], "not_in_watchlist")
        self.assertEqual(rejects[0]["symbol"], "BBBUSDT")

    def test_empty_decisions_is_ok_not_invalid(self):
        """一个字不说 = 这一拍全部不动手，不是格式错（P2）。"""
        d, rejects, status = brain.parse_answer(
            {"request_id": "brain-1", "decisions": []}, "brain-1", {"AAAUSDT"})
        self.assertEqual((d, rejects, status), ({}, [], "ok"))

    def test_bad_trailing_stop_is_rejected(self):
        """trailing_stop 写成 "1" / true / 负数都要拒，不能静默变 None（P2）。"""
        for bad in ("1", True, -5, 0, float("nan")):
            payload = {"request_id": "brain-1", "decisions": [
                {"symbol": "AAAUSDT", "enter": False, "reason": "不动",
                 "trailing_stop": bad}]}
            _, rejects, status = brain.parse_answer(payload, "brain-1", {"AAAUSDT"})
            self.assertEqual(status, "invalid", bad)
            self.assertEqual(rejects[0]["code"], "bad_trailing", bad)

    def test_context_shape(self):
        """请求里必须有这些东西 —— 少一个，外部 brain 就没法做判断。"""
        ctx = brain.build_context(11000, {"AAAUSDT": _bars()},
                                  account={"cash": 1000.0, "equity": 1000.0})
        for k in ("request_id", "as_of", "timeframe", "symbols", "account",
                  "rules", "costs", "deadline_ms"):
            self.assertIn(k, ctx)
        one = ctx["symbols"]["AAAUSDT"]
        for k in ("close", "atr14", "has_position", "position", "stop_line",
                  "recent_bars"):
            self.assertIn(k, one)
        self.assertEqual(ctx["request_id"], "brain-11000")
        self.assertEqual(ctx["as_of"], 11000)
        self.assertEqual(ctx["timeframe"], "4h")
        self.assertTrue(any("stop_distance" in r for r in ctx["rules"]))

    def test_context_only_includes_symbols_on_this_bar(self):
        """掉队的标的不进这一拍：给它一根旧价格，等于让它用昨天的收盘做今天的决定。"""
        data = {"AAAUSDT": _bars(5, t0=0),                    # 最后一根 ts=4000
                "BBBUSDT": _bars(5, t0=0)[:4]}                # 最后一根 ts=3000
        ctx = brain.build_context(4000, data)
        self.assertIn("AAAUSDT", ctx["symbols"])
        self.assertNotIn("BBBUSDT", ctx["symbols"])

    def test_context_costs_from_single_source(self):
        """成本只能从 costs.describe() 派生，不许在 brain 里再写一份字面量。"""
        from tradeloupe import costs
        ctx = brain.build_context(0, {})
        self.assertEqual(ctx["costs"]["fee_rate"], costs.describe()["fee_rate"])
        self.assertAlmostEqual(ctx["costs"]["slippage_bps"], 2.0, places=6)

    def test_parse_ok(self):
        payload = {"request_id": "brain-1", "decisions": [
            {"symbol": "AAAUSDT", "enter": True, "stop_distance": 2.5,
             "reason": "突破了", "diag": {"upper": 99.0}},
            {"symbol": "BBBUSDT", "reason": "不动"},
        ]}
        d, rejects, status = brain.parse_answer(payload, "brain-1",
                                                {"AAAUSDT", "BBBUSDT"})
        self.assertEqual(rejects, [])
        self.assertEqual(status, "ok")
        self.assertTrue(d["AAAUSDT"].enter)
        self.assertEqual(d["AAAUSDT"].stop_distance, 2.5)
        self.assertEqual(d["AAAUSDT"].reason, "突破了")
        self.assertFalse(d["BBBUSDT"].enter)

    def test_partial_when_one_good_one_bad(self):
        payload = {"request_id": "brain-1", "decisions": [
            {"symbol": "AAAUSDT", "enter": True, "stop_distance": 1.0, "reason": "买"},
            {"symbol": "BBBUSDT", "enter": True, "reason": "没给止损"},
        ]}
        d, rejects, status = brain.parse_answer(payload, "brain-1",
                                                {"AAAUSDT", "BBBUSDT"})
        self.assertEqual(status, "partial")
        self.assertEqual(list(d), ["AAAUSDT"])
        self.assertEqual(rejects[0]["code"], "bad_stop")

    def test_parse_rejects_have_codes(self):
        """每条拒绝都要有 code + 人话 —— 页面要能说清"这条为什么没用"。"""
        payload = {"request_id": "wrong", "decisions": []}
        d, rejects, status = brain.parse_answer(payload, "brain-1", {"AAAUSDT"})
        self.assertEqual((d, status), ({}, "invalid"))
        self.assertEqual(rejects[0]["code"], "bad_request_id")

        payload = {"request_id": "brain-1", "decisions": [
            {"symbol": "ZZZUSDT", "reason": "不在名单"},
            {"symbol": "AAAUSDT", "enter": True, "reason": "没说止损"},
            {"symbol": "CCCUSDT", "enter": False, "reason": "  "},
            "not a dict",
        ]}
        d, rejects, status = brain.parse_answer(
            payload, "brain-1", {"AAAUSDT", "BBBUSDT", "CCCUSDT", "DDDUSDT"})
        self.assertEqual(d, {})
        codes = [r["code"] for r in rejects]
        # ZZZUSDT 这一拍根本没问过（不在 context 里）：不是"被移除"，是"没问"
        self.assertIn("not_in_context", codes)
        self.assertIn("bad_stop", codes)
        self.assertIn("reason_empty", codes)
        self.assertIn("not_object", codes)
        self.assertEqual(status, "invalid")
        for r in rejects:
            self.assertTrue(r["text"])

    def test_bool_must_be_real_bool(self):
        """`"false"` 和 `1` 都不是 false —— 语言之间对真假的理解不一样，不能猜。"""
        for bad in ("false", 0, 1, None):
            payload = {"request_id": "brain-1", "decisions": [
                {"symbol": "AAAUSDT", "enter": bad, "stop_distance": 1.0, "reason": "买"}]}
            d, rejects, status = brain.parse_answer(payload, "brain-1", {"AAAUSDT"})
            self.assertEqual(d, {}, "enter=%r 竟然被接受了" % (bad,))
            self.assertEqual(rejects[0]["code"], "enter_not_bool")
            self.assertEqual(status, "invalid")

    def test_stop_must_be_finite_positive_number(self):
        for bad in (0, -1, "1", True, None, float("inf")):
            payload = {"request_id": "brain-1", "decisions": [
                {"symbol": "AAAUSDT", "enter": True, "stop_distance": bad,
                 "reason": "买"}]}
            d, rejects, status = brain.parse_answer(payload, "brain-1", {"AAAUSDT"})
            self.assertEqual(d, {}, "stop_distance=%r 竟然被接受了" % (bad,))
            self.assertEqual(rejects[0]["code"], "bad_stop")

    def test_nan_rejected_at_json_layer(self):
        """json.loads 默认收 NaN —— 那不是数字，必须在解析这一层就死。"""
        with self.assertRaises(ValueError):
            brain.loads_strict('{"stop_distance": NaN}')
        with self.assertRaises(ValueError):
            brain.loads_strict('{"stop_distance": Infinity}')

    def test_enter_and_exit_together_rejected(self):
        payload = {"request_id": "brain-1", "decisions": [
            {"symbol": "AAAUSDT", "enter": True, "exit": True,
             "stop_distance": 1.0, "reason": "又想买又想卖"}]}
        d, rejects, _ = brain.parse_answer(payload, "brain-1", {"AAAUSDT"})
        self.assertEqual(d, {})
        self.assertEqual(rejects[0]["code"], "enter_and_exit")

    def test_exit_while_flat_rejected(self):
        payload = {"request_id": "brain-1", "decisions": [
            {"symbol": "AAAUSDT", "exit": True, "reason": "平掉"}]}
        d, rejects, _ = brain.parse_answer(payload, "brain-1", {"AAAUSDT"}, positions={})
        self.assertEqual(d, {})
        self.assertEqual(rejects[0]["code"], "exit_while_flat")
        # 有仓位时就该放行
        d2, rejects2, _ = brain.parse_answer(
            payload, "brain-1", {"AAAUSDT"},
            positions={"AAAUSDT": {"qty": 1.0, "entry_px": 100.0}})
        self.assertTrue(d2["AAAUSDT"].exit)
        self.assertEqual(rejects2, [])

    def test_duplicate_symbol_drops_both(self):
        """同一条回答里同一个标的出现两次 = 自相矛盾，两条都不能用。"""
        payload = {"request_id": "brain-1", "decisions": [
            {"symbol": "AAAUSDT", "enter": True, "stop_distance": 1.0, "reason": "买"},
            {"symbol": "AAAUSDT", "enter": False, "reason": "算了"}]}
        d, rejects, status = brain.parse_answer(payload, "brain-1",
                                                {"AAAUSDT", "BBBUSDT"})
        self.assertEqual(d, {})
        self.assertEqual(rejects[0]["code"], "duplicate_symbol")
        self.assertEqual(status, "invalid")

    def test_reason_limits(self):
        long_reason = "很" * (brain.MAX_REASON + 1)
        payload = {"request_id": "brain-1", "decisions": [
            {"symbol": "AAAUSDT", "reason": long_reason}]}
        d, rejects, _ = brain.parse_answer(payload, "brain-1", {"AAAUSDT"})
        self.assertEqual(rejects[0]["code"], "reason_too_long")

        payload = {"request_id": "brain-1", "decisions": [
            {"symbol": "AAAUSDT", "reason": 123}]}
        d, rejects, _ = brain.parse_answer(payload, "brain-1", {"AAAUSDT"})
        self.assertEqual(rejects[0]["code"], "reason_not_str")

    def test_diag_must_be_dict_and_small(self):
        payload = {"request_id": "brain-1", "decisions": [
            {"symbol": "AAAUSDT", "reason": "不动", "diag": [1, 2]}]}
        d, rejects, _ = brain.parse_answer(payload, "brain-1", {"AAAUSDT"})
        self.assertEqual(rejects[0]["code"], "bad_diag")

        payload = {"request_id": "brain-1", "decisions": [
            {"symbol": "AAAUSDT", "reason": "不动",
             "diag": {"blob": "x" * (brain.MAX_DIAG_BYTES + 10)}}]}
        d, rejects, _ = brain.parse_answer(payload, "brain-1", {"AAAUSDT"})
        self.assertEqual(rejects[0]["code"], "diag_too_big")

    def test_decisions_must_be_list_and_bounded(self):
        d, rejects, status = brain.parse_answer(
            {"request_id": "brain-1", "decisions": {"AAAUSDT": {}}},
            "brain-1", {"AAAUSDT"})
        self.assertEqual((d, status), ({}, "invalid"))
        self.assertEqual(rejects[0]["code"], "decisions_not_list")

        too_many = [{"symbol": "AAAUSDT", "reason": "不动"}] * 3
        d, rejects, status = brain.parse_answer(
            {"request_id": "brain-1", "decisions": too_many},
            "brain-1", {"AAAUSDT", "BBBUSDT"})
        self.assertEqual(rejects[0]["code"], "too_many")

    def test_request_id_must_be_exact_string(self):
        for bad in (1, None, "brain-2"):
            d, rejects, _ = brain.parse_answer(
                {"request_id": bad, "decisions": []}, "brain-1", {"AAAUSDT"})
            self.assertEqual(rejects[0]["code"], "bad_request_id")

    def test_money_fields_are_never_read(self):
        """brain 说"买 3 个、花 5000 块"也不许生效 —— 钱只由 engine 决定。"""
        payload = {"request_id": "brain-1", "decisions": [
            {"symbol": "AAAUSDT", "enter": True, "stop_distance": 1.0, "reason": "买",
             "qty": 999, "price": 1.0, "cash": 5000.0, "fee": 0.0,
             "max_positions": 8, "account": {"cash": 1e9}}]}
        d, rejects, _ = brain.parse_answer(payload, "brain-1", {"AAAUSDT"})
        self.assertEqual(rejects, [])
        dec = d["AAAUSDT"]
        for field in ("qty", "price", "cash", "fee", "max_positions", "account"):
            self.assertFalse(hasattr(dec, field),
                             "Decision 上出现了 %s，说明钱被大脑碰到了" % field)


class BrainCmdTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.log = os.path.join(self.tmp, "decisions.jsonl")

    def _brain(self, body, timeout_ms=8000):
        path = _write(self.tmp, "b_%d.py" % (int(time.time() * 1000) % 10 ** 9), body)
        return brain.Brain(mode="cmd", cmd="%s %s" % (sys.executable, path),
                           timeout_ms=timeout_ms, log_path=self.log)

    def test_ok_path(self):
        b = self._brain(
            "import json,sys\n"
            "c=json.load(sys.stdin)\n"
            "out=[{'symbol':s,'enter':True,'stop_distance':1.0,"
            "'reason':'我说要买'} for s in c['symbols']]\n"
            "json.dump({'request_id':c['request_id'],'decisions':out},sys.stdout)\n")
        ctx = brain.build_context(11000, {"AAAUSDT": _bars()})
        res = b.ask(ctx)
        self.assertEqual(res["status"], "ok")
        self.assertTrue(res["decisions"]["AAAUSDT"].enter)
        self.assertEqual(res["decisions"]["AAAUSDT"].reason, "我说要买")
        self.assertIsNotNone(res["latency_ms"])
        with open(self.log, encoding="utf-8") as fh:
            row = json.loads(fh.readline())
        self.assertEqual(row["status"], "ok")
        self.assertEqual(len(row["decisions"]), 1)
        self.assertTrue(row["request_id"].startswith("brain-"))

    def test_timeout_does_nothing(self):
        b = self._brain("import time\ntime.sleep(3)\n", timeout_ms=300)
        res = b.ask(brain.build_context(11000, {"AAAUSDT": _bars()}))
        self.assertEqual(res["status"], "timeout")
        self.assertEqual(res["decisions"], {})
        self.assertIn("秒", res["error"])

    def test_timeout_kills_child_not_orphan(self):
        """超时要把子进程收掉，不能留个还在跑的孤儿。"""
        b = self._brain("import time\ntime.sleep(30)\n", timeout_ms=200)
        b.ask(brain.build_context(11000, {"AAAUSDT": _bars()}))
        self.assertEqual(len(b._procs), 0)

    def test_bad_json(self):
        b = self._brain("print('我不是 JSON')\n")
        res = b.ask(brain.build_context(11000, {"AAAUSDT": _bars()}))
        self.assertEqual(res["status"], "invalid")
        self.assertEqual(res["decisions"], {})
        self.assertIn("JSON", res["error"])

    def test_nan_output_rejected(self):
        b = self._brain("print('{\"request_id\": \"x\", \"stop_distance\": NaN}')\n")
        res = b.ask(brain.build_context(11000, {"AAAUSDT": _bars()}))
        self.assertEqual(res["status"], "invalid")

    def test_empty_output(self):
        b = self._brain("pass\n")
        res = b.ask(brain.build_context(11000, {"AAAUSDT": _bars()}))
        self.assertEqual(res["status"], "invalid")
        self.assertEqual(res["decisions"], {})
        self.assertIn("什么都没输出", res["error"])

    def test_nonzero_exit(self):
        """子进程自己说了原因，就用它那句话：页面上要看到"为什么"，不是"退出码 3"。"""
        b = self._brain("import sys\nsys.stderr.write('我崩了\\n')\nsys.exit(3)\n")
        res = b.ask(brain.build_context(11000, {"AAAUSDT": _bars()}))
        self.assertEqual(res["status"], "invalid")
        self.assertEqual(res["error"], "我崩了")

    def test_nonzero_exit_without_a_word(self):
        b = self._brain("import sys\nsys.exit(7)\n")
        res = b.ask(brain.build_context(11000, {"AAAUSDT": _bars()}))
        self.assertEqual(res["status"], "invalid")
        self.assertIn("7", res["error"], "一句解释都没有时，退出码是唯一的线索")

    def test_command_is_argv_not_shell(self):
        """不用 shell=True：带空格的参数是一个参数，不是两条命令。"""
        path = _write(self.tmp, "argv.py",
                      "import json,sys\n"
                      "c=json.load(sys.stdin)\n"
                      "json.dump({'request_id':c['request_id'],"
                      "'decisions':[{'symbol':'AAAUSDT','reason':sys.argv[1]}]},sys.stdout)\n")
        b = brain.Brain(mode="cmd",
                        cmd="%s %s '一 句 带 空 格 的 理 由'" % (sys.executable, path),
                        timeout_ms=8000)
        res = b.ask(brain.build_context(11000, {"AAAUSDT": _bars()}))
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["decisions"]["AAAUSDT"].reason, "一 句 带 空 格 的 理 由")

    def test_all_invalid_becomes_invalid(self):
        """回了一堆但没有一条能用 —— 状态要是 invalid，不能假装成功。"""
        b = self._brain(
            "import json,sys\n"
            "c=json.load(sys.stdin)\n"
            "json.dump({'request_id':c['request_id'],"
            "'decisions':[{'symbol':'AAAUSDT','enter':True,'reason':'没给止损'}]},sys.stdout)\n")
        res = b.ask(brain.build_context(11000, {"AAAUSDT": _bars()}))
        self.assertEqual(res["status"], "invalid")
        self.assertEqual(res["decisions"], {})
        self.assertTrue(res["rejects"])
        self.assertTrue(res["rejects"][0]["code"])

    def test_block_shape(self):
        b = self._brain(
            "import json,sys\n"
            "c=json.load(sys.stdin)\n"
            "json.dump({'request_id':c['request_id'],'decisions':["
            "{'symbol':'AAAUSDT','enter':True,'stop_distance':1,'reason':'买'}]},sys.stdout)\n")
        b.ask(brain.build_context(11000, {"AAAUSDT": _bars()}))
        blk = b.block()
        for k in ("enabled", "name", "kind", "mode", "state", "status", "request_id",
                  "as_of", "latency_ms", "last_decisions_n", "decisions_n",
                  "rejects_n", "rejects", "last_symbol", "last_reason",
                  "last_action", "last_error", "error", "calls", "timeout_ms", "log_path"):
            self.assertIn(k, blk)
        self.assertEqual(blk["kind"], "cmd")
        self.assertEqual(blk["state"], "ok")
        self.assertEqual(blk["last_action"], "进场")
        self.assertEqual(blk["last_reason"], "买")
        self.assertEqual(blk["last_decisions_n"], 1)
        self.assertEqual(blk["rejects_n"], 0)


class BrainPushTest(unittest.TestCase):
    def _start(self, timeout_ms=3000, as_of=11000, positions=None):
        b = brain.Brain(mode="push", timeout_ms=timeout_ms)
        got = {}

        def run():
            got.update(b.ask(brain.build_context(as_of, {"AAAUSDT": _bars()}),
                             positions=positions))
        t = threading.Thread(target=run)
        t.start()
        for _ in range(50):                    # 等它把请求挂上
            if b.context() is not None:
                break
            time.sleep(0.02)
        return b, got, t

    def test_idle_and_get_is_idempotent(self):
        b = brain.Brain(mode="push", timeout_ms=200)
        self.assertEqual(b.idle_block(), {"request_id": None, "status": "idle"})
        b, got, t = self._start()
        ctx1, ctx2 = b.context(), b.context()
        self.assertIsNotNone(ctx1)
        self.assertEqual(ctx1["request_id"], ctx2["request_id"])   # 取不消费
        rid = ctx1["request_id"]
        code, body, _ = b.submit({"request_id": rid, "decisions": [
            {"symbol": "AAAUSDT", "enter": True, "stop_distance": 1.0, "reason": "买"}]})
        self.assertEqual(code, 200)
        t.join(timeout=5)
        self.assertEqual(got.get("status"), "ok")
        self.assertTrue(got["decisions"]["AAAUSDT"].enter)

    def test_codes_404_410_409_200(self):
        b, got, t = self._start()
        rid = b.context()["request_id"]
        good = {"request_id": rid, "decisions": [
            {"symbol": "AAAUSDT", "enter": True, "stop_distance": 1.0, "reason": "买"}]}
        self.assertEqual(b.submit({"request_id": "brain-别的", "decisions": []})[0], 404)
        self.assertEqual(b.submit(good)[0], 200)
        self.assertEqual(b.submit(good)[0], 200)                  # 同样的内容 = duplicate
        self.assertEqual(b.submit(good)[1]["status"], "duplicate")
        changed = dict(good, decisions=[])
        self.assertEqual(b.submit(changed)[0], 409)               # 内容不同 = 冲突
        t.join(timeout=5)
        self.assertEqual(b.submit({"request_id": "brain-从没出现过"})[0], 404)

        # 新的一拍挂上以后，旧的 request_id 再来就是过期
        t2 = threading.Thread(target=lambda: b.ask(
            brain.build_context(12000, {"AAAUSDT": _bars(12, t0=1000)})))
        t2.start()
        for _ in range(50):
            c = b.context()
            if c is not None and c["as_of"] == 12000:
                break
            time.sleep(0.02)
        code, body, _ = b.submit(good)
        self.assertEqual(code, 410)
        self.assertEqual(body["status"], "expired")
        b.submit({"request_id": "brain-12000", "decisions": []})
        t2.join(timeout=5)

    def test_no_pending(self):
        b = brain.Brain(mode="push", timeout_ms=100)
        code, body, _ = b.submit({"request_id": "brain-1", "decisions": []})
        self.assertEqual(code, 404)
        self.assertIn("没有这个 request_id", body["error"])

    def test_timeout_when_nobody_submits(self):
        b = brain.Brain(mode="push", timeout_ms=250)
        res = b.ask(brain.build_context(11000, {"AAAUSDT": _bars()}))
        self.assertEqual(res["status"], "timeout")
        self.assertEqual(res["decisions"], {})
        self.assertEqual(b.context(), None)                       # 超时后不再挂着

    def test_bad_decision_rejected_but_consumes_request(self):
        """交上来的判断不合法：这一拍算问过了（不能一直挂着），但一条都不生效。"""
        b, got, t = self._start()
        rid = b.context()["request_id"]
        code, body, decisions = b.submit({"request_id": rid, "decisions": [
            {"symbol": "AAAUSDT", "enter": "yes", "reason": "买了"}]})
        self.assertEqual(code, 200)
        self.assertEqual(body["status"], "invalid")
        self.assertEqual(decisions, {})
        t.join(timeout=5)
        self.assertEqual(got.get("status"), "invalid")
        self.assertEqual(got.get("decisions"), {})

    def test_watchlist_rechecked_at_submit_time(self):
        """POST 到达时按当时的 watchlist 重新校验：已经被移掉的标的不接受。"""
        b, got, t = self._start()
        rid = b.context()["request_id"]
        code, body, decisions = b.submit({"request_id": rid, "decisions": [
            {"symbol": "GONEUSDT", "enter": True, "stop_distance": 1.0, "reason": "买"}]})
        self.assertEqual(code, 200)
        self.assertEqual(decisions, {})
        self.assertEqual(body["status"], "invalid")
        t.join(timeout=5)

    def test_new_bar_supersedes_old_pending(self):
        """上一拍没人回，新 bar 来了：上一拍标 superseded，这一拍照常问。"""
        b = brain.Brain(mode="push", timeout_ms=400)
        got1 = {}
        t1 = threading.Thread(target=lambda: got1.update(
            b.ask(brain.build_context(11000, {"AAAUSDT": _bars()}),
                  positions={})))
        t1.start()
        for _ in range(50):
            if b.context() is not None:
                break
            time.sleep(0.02)
        got2 = {}
        t2 = threading.Thread(target=lambda: got2.update(
            b.ask(brain.build_context(12000, {"AAAUSDT": _bars(12, t0=1000)}),
                  positions={})))
        t2.start()
        for _ in range(50):
            c = b.context()
            if c is not None and c["as_of"] == 12000:
                break
            time.sleep(0.02)
        t1.join(timeout=3)
        self.assertEqual(got1.get("status"), "superseded")
        code, _, _ = b.submit({"request_id": "brain-12000", "decisions": [
            {"symbol": "AAAUSDT", "enter": True, "stop_distance": 1.0, "reason": "买"}]})
        self.assertEqual(code, 200)
        t2.join(timeout=5)
        self.assertEqual(got2.get("status"), "ok")


class BrainReplayTest(unittest.TestCase):
    """判断落库 + 重放：重启后重建，读到的是同一批判断。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.conn = store.connect(os.path.join(self.tmp, "t.db"))

    def tearDown(self):
        self.conn.close()

    def test_put_and_map_roundtrip(self):
        n = store.put_brain_decisions(self.conn, "r1", [
            {"bar_ts": 1000, "symbol": "AAAUSDT", "enter": True, "exit": False,
             "stop_distance": 1.5, "reason": "买", "diag": {"k": 1},
             "request_id": "brain-1000"}])
        self.assertEqual(n, 1)
        m = store.brain_decision_map(self.conn, "r1")
        row = m[(1000, "AAAUSDT")]
        self.assertTrue(row["enter"])
        self.assertEqual(row["stop_distance"], 1.5)
        self.assertEqual(row["diag"], {"k": 1})

    def test_same_bar_twice_overwrites_not_duplicates(self):
        for reason in ("第一次", "第二次"):
            store.put_brain_decisions(self.conn, "r1", [
                {"bar_ts": 1000, "symbol": "AAAUSDT", "enter": True,
                 "stop_distance": 1.0, "reason": reason}])
        rows = list(self.conn.execute("SELECT reason FROM brain_decisions"))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["reason"], "第二次")

    def test_runs_are_isolated(self):
        store.put_brain_decisions(self.conn, "r1", [
            {"bar_ts": 1000, "symbol": "AAAUSDT", "reason": "r1"}])
        store.put_brain_decisions(self.conn, "r2", [
            {"bar_ts": 1000, "symbol": "AAAUSDT", "reason": "r2"}])
        self.assertEqual(len(store.brain_decision_map(self.conn, "r1")), 1)
        self.assertEqual(
            store.brain_decision_map(self.conn, "r1")[(1000, "AAAUSDT")]["reason"], "r1")

    def test_decision_written_when_brain_answers(self):
        """cmd 模式下请求完就把判断写进库 —— 这就是重算时读的那一份。"""
        path = _write(self.tmp, "b.py", ECHO_ALL)
        b = brain.Brain(mode="cmd", cmd="%s %s" % (sys.executable, path),
                        timeout_ms=8000,
                        store=store.Store.__new__(store.Store))
        # 用真 Store 包一层，才能走 put_brain_decisions
        b.store = store.Store(os.path.join(self.tmp, "s.db"))
        b.run_id_fn = lambda: "r1"
        try:
            res = b.ask(brain.build_context(11000, {"AAAUSDT": _bars()},
                                            positions={}))
            self.assertEqual(res["status"], "ok")
            m = b.store.brain_decisions("r1")
            self.assertIn((11000, "AAAUSDT"), m)
            self.assertTrue(m[(11000, "AAAUSDT")]["enter"])
        finally:
            b.store.close()


class BrainInPipelineTest(unittest.TestCase):
    """接进真正的 pipeline：判断要能变成信号，而且一拍只问一次。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def _session(self, body, timeout_ms=8000):
        path = _write(self.tmp, "p_%d.py" % (int(time.time() * 1000) % 10 ** 9), body)
        b = brain.Brain(mode="cmd", cmd="%s %s" % (sys.executable, path),
                        timeout_ms=timeout_ms)
        ses = brain.BrainSession(b)
        brain.install(ses)
        return b, ses

    def test_one_call_per_bar_not_per_symbol(self):
        """4 个标的、12 根 K 线：外部调用次数 = K 线根数，不是 4 倍。"""
        b, ses = self._session(ECHO_ALL)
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

    def test_decisions_mean_ask_once_across_rebuilds(self):
        """同一根 K 线第二次重建不再问外部 —— 这就是"重算不重复调 AI"。"""
        b, ses = self._session(ECHO_ALL)
        data = {"AAAUSDT": _bars(6)}
        ses.ask_from_ts = 0
        for _ in range(2):
            p = engine.PortfolioPipeline(data, lambda: strategies.load("brain"),
                                         sizing="equal")
            ses.bind(data, account={"cash": 10000.0, "equity": 10000.0})
            p.run()
        self.assertEqual(b.calls, 6)              # 两轮重建，还是 6 次

    def test_replay_from_db_does_not_ask_again(self):
        """重启后从库里读判断重放：一次都不再问，账和上次一模一样。"""
        b, ses = self._session(ECHO_ALL)
        conn = store.connect(os.path.join(self.tmp, "replay.db"))
        try:
            data = {"AAAUSDT": _bars(6)}
            ses.ask_from_ts = 0
            p = engine.PortfolioPipeline(data, lambda: strategies.load("brain"),
                                         sizing="equal")
            ses.bind(data, account={"cash": 10000.0, "equity": 10000.0})
            first = p.run()
            store.put_brain_decisions(conn, "r1", [
                dict(v, request_id="brain-%d" % v["bar_ts"])
                for v in ses.decisions.values()])
            calls_before = b.calls

            # 模拟重启：新 Brain、新 session，判断只有库里那一份
            b2 = brain.Brain(mode="cmd", cmd="%s -c pass" % sys.executable,
                             timeout_ms=8000)
            ses2 = brain.BrainSession(b2, decisions=store.brain_decision_map(conn, "r1"))
            brain.install(ses2)
            p2 = engine.PortfolioPipeline(data, lambda: strategies.load("brain"),
                                          sizing="equal")
            ses2.bind(data, account={"cash": 10000.0, "equity": 10000.0})
            second = p2.run()
            self.assertEqual(b2.calls, 0)         # 一次都没问
            self.assertEqual(first["account"]["trades"], second["account"]["trades"])
            self.assertAlmostEqual(first["account"]["final"],
                                   second["account"]["final"], places=6)
            self.assertGreater(calls_before, 0)
        finally:
            conn.close()

    def test_only_latest_bar_when_no_warmup(self):
        """默认只问最新一拍：12 根 K 线只调 1 次，历史那 11 根不动手。"""
        b, ses = self._session(ECHO_ALL)
        data = {"AAAUSDT": _bars(12)}
        ses.bind(data, account={"cash": 10000.0, "equity": 10000.0})
        p = engine.PortfolioPipeline(data, lambda: strategies.load("brain"),
                                     sizing="equal")
        res = p.run()
        self.assertEqual(b.calls, 1)
        self.assertEqual(len(res["account"]["signals"]), 1)
        self.assertEqual(res["account"]["blocks"][0]["code"], "pending_at_end")

    def test_ask_only_when_bar_is_newer(self):
        """已经问过到 5000，就不该为同一根再问一次。"""
        b, ses = self._session(ECHO_ALL)
        data = {"AAAUSDT": _bars(6)}
        ses.ask_from_ts = 0
        ses.asked_before = 5000
        ses.bind(data, account={"cash": 10000.0, "equity": 10000.0})
        p = engine.PortfolioPipeline(data, lambda: strategies.load("brain"),
                                     sizing="equal")
        p.run()
        self.assertEqual(b.calls, 0)

    def test_new_bar_after_restart_asks_exactly_once(self):
        """重启后第一拍正好有一根新收盘 K 线：要问，而且只问一次（§8.6 的原始动机）。"""
        b, ses = self._session(ECHO_ALL)
        data = {"AAAUSDT": _bars(7)}              # ts 0..6000
        ses.decisions = {(t, "AAAUSDT"): {"bar_ts": t, "symbol": "AAAUSDT",
                                          "enter": False, "exit": False,
                                          "stop_distance": None, "trailing_stop": None,
                                          "reason": "以前问过", "diag": {}}
                         for t in range(0, 6000, 1000)}
        ses.asked_before = 5000                   # 上次问到 5000，库里还没有 6000
        ses.bind(data, account={"cash": 10000.0, "equity": 10000.0})
        p = engine.PortfolioPipeline(data, lambda: strategies.load("brain"),
                                     sizing="equal")
        p.run()
        self.assertEqual(b.calls, 1)
        self.assertEqual(ses.asked_as_of, {6000})

    def test_timeout_means_no_trade(self):
        """大脑超时 → 一笔都不下，账户还是起点。"""
        path = _write(self.tmp, "slow.py", "import time\ntime.sleep(2)\n")
        b = brain.Brain(mode="cmd", cmd="%s %s" % (sys.executable, path),
                        timeout_ms=200)
        ses = brain.BrainSession(b)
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
        b, ses = self._session(body)
        data = {"AAAUSDT": _bars(6)}
        ses.bind(data, account={"cash": 10000.0, "equity": 10000.0})
        p = engine.PortfolioPipeline(data, lambda: strategies.load("brain"),
                                     sizing="equal")
        res = p.run()
        self.assertEqual(res["account"]["signals"][0]["reason"],
                         "20 根均线之上，且成交量放大")

    def test_bad_decisions_change_nothing(self):
        """坏判断不产生任何成交，而且信号守恒（signals = fills + blocks）仍然成立。"""
        body = ("import json,sys\n"
                "c=json.load(sys.stdin)\n"
                "out=[{'symbol':s,'enter':'yes','reason':'假的买'}"
                " for s in c['symbols']]\n"
                "json.dump({'request_id':c['request_id'],'decisions':out},sys.stdout)\n")
        b, ses = self._session(body)
        data = {"AAAUSDT": _bars(8)}
        ses.ask_from_ts = 0
        ses.bind(data, account={"cash": 10000.0, "equity": 10000.0})
        p = engine.PortfolioPipeline(data, lambda: strategies.load("brain"),
                                     sizing="equal")
        res = p.run()
        acc = res["account"]
        self.assertEqual(acc["trades"], [])
        self.assertAlmostEqual(acc["final"], 10000.0, places=6)
        self.assertEqual(len(acc["signals"]),
                         len(acc["trades"]) + len(acc["blocks"]))
        for s in acc["signals"]:
            self.assertNotEqual(s.get("reason"), "假的买")


if __name__ == "__main__":
    unittest.main()


class StubBrain:
    """不走子进程的假大脑：只看 context 就回话，用来盯"它到底看见了什么"。

    真 bug（ZCode 复核 P0-1）就是从这里出来的：context 里永远空仓 → 大脑永远不动手。
    所以这里的重点不是"能不能回话"，而是"回话时它看到的那张牌桌是不是真的"。
    """

    def __init__(self, exit_when_held=True, enter=True):
        self.timeout_ms = 2000
        self.calls = 0
        self.seen = []
        self.exit_when_held = exit_when_held
        self.enter = enter

    def ask(self, ctx, positions=None):
        self.calls += 1
        self.seen.append((json.loads(json.dumps(ctx)), dict(positions or {})))
        items = []
        for s, v in ctx["symbols"].items():
            if v["has_position"] and self.exit_when_held:
                items.append({"symbol": s, "exit": True, "reason": "脑子说要出"})
            elif self.enter:
                items.append({"symbol": s, "enter": True, "stop_distance": 3.0,
                              "reason": "脑子说要进"})
        payload = {"request_id": ctx["request_id"], "decisions": items}
        d, rej, st = brain.parse_answer(payload, ctx["request_id"],
                                        set(ctx["symbols"]), positions)
        return {"status": st, "latency_ms": 1, "decisions": d, "rejects": rej,
                "request_id": ctx["request_id"], "as_of": ctx["as_of"]}


def _price_bars(prices, t0=0, spread=0.3, step=1000):
    return [{"ts": t0 + i * step, "open": p, "high": p + spread, "low": p - spread,
             "close": p, "close_ts": t0 + i * step + step - 1}
            for i, p in enumerate(prices)]


class BrainSeesRealDeskTest(unittest.TestCase):
    """P0：大脑必须看到真实现金与持仓，而且它说的"平仓"必须真的能成交。"""

    def _run(self, prices, session_brain=None):
        b = session_brain or StubBrain()
        ses = brain.BrainSession(b)
        brain.install(ses)
        data = {"AAAUSDT": _price_bars(prices)}
        ses.ask_from_ts = 0                    # 每一拍都问（等价于 warmup 全开）
        ses.bind(data)
        p = engine.PortfolioPipeline(data, lambda: strategies.load("brain"),
                                     sizing="equal")
        return b, ses, p.run()

    def test_context_shows_position_and_cash(self):
        prices = [100.0 + i for i in range(30)]        # 一路上涨，不会被止损打掉
        b, ses, res = self._run(prices)
        held = [(ctx, pos) for ctx, pos in b.seen
                if any(v["has_position"] for v in ctx["symbols"].values())]
        self.assertTrue(held, "大脑一次都没看到持仓 —— 它就会永远以为空仓")
        ctx, pos = held[0]
        one = ctx["symbols"]["AAAUSDT"]
        self.assertGreater(one["position"]["qty"], 0)
        self.assertIsNotNone(one["stop_line"])
        self.assertLess(ctx["account"]["cash"], 10_000.0, "手里花了钱，现金就该少了")
        self.assertTrue(ctx["account"]["positions"], "账户里必须列出这个仓")
        self.assertEqual(ctx["account"]["positions"][0]["symbol"], "AAAUSDT")
        self.assertTrue(pos, "positions 也要递进来（校验用它判断'有没有仓'）")

    def test_exit_actually_produces_a_sell(self):
        """以前 exit 恒被 exit_while_flat 拒 —— 大脑永远无法平仓。"""
        prices = [100.0 + i for i in range(30)]
        b, ses, res = self._run(prices)
        reasons = [t["reason_text"] for t in res["account"]["trades"]]
        self.assertIn("脑子说要出", reasons, "大脑说要出，就必须真的卖出去")
        sell_reasons = [t["reason"] for t in res["account"]["trades"]]
        self.assertIn("strategy_exit", sell_reasons)

    def test_stop_out_makes_context_flat_again(self):
        """盘中止损掉仓之后，同一拍的 context 必须已经变空（止损在问之前跑）。"""
        prices = [100.0 + i for i in range(30)] + [110.0, 111.0]
        b, ses, res = self._run(prices)
        crash_ts = 30 * 1000
        at_crash = [ctx for ctx, _ in b.seen if ctx["as_of"] == crash_ts]
        self.assertTrue(at_crash)
        one = at_crash[0]["symbols"]["AAAUSDT"]
        self.assertFalse(one["has_position"], "止损已经把这个仓打掉了，context 还说是持仓")
        self.assertEqual(at_crash[0]["account"]["positions"], [])


class BrainPushContractTest(unittest.TestCase):
    """推送式在真实时序下的三件事：watchlist 现查、过期入口判、等待可打断。"""

    def _pending(self, watchlist=None, timeout_ms=8000):
        wl = watchlist if watchlist is not None else ["AAAUSDT", "BBBUSDT"]
        b = brain.Brain(mode="push", timeout_ms=timeout_ms,
                        watchlist_fn=lambda: list(wl))
        ctx = brain.build_context(2000, {"AAAUSDT": _bars(3), "BBBUSDT": _bars(3)},
                                  account={"cash": 1000.0, "equity": 1000.0})
        th = threading.Thread(target=b.ask, args=(ctx,), kwargs={"positions": {}},
                              daemon=True)
        th.start()
        for _ in range(200):
            if b.context() is not None:
                break
            time.sleep(0.01)
        return b, th, ctx, wl

    def test_watchlist_rechecked_at_submit_time(self):
        """GET 之后把 BBBUSDT 移出清单，再 POST 它 —— 必须拒（不是 200 ok）。"""
        b, th, ctx, wl = self._pending()
        wl.remove("BBBUSDT")                 # 真实场景：页面把标的删了
        payload = {"request_id": ctx["request_id"], "decisions": [
            {"symbol": "BBBUSDT", "enter": True, "stop_distance": 1.0, "reason": "买"}]}
        code, body, decisions = b.submit(payload)
        self.assertEqual(code, 200)
        self.assertEqual(body["status"], "invalid")
        self.assertEqual(decisions, {})
        self.assertEqual(body["rejects"][0]["code"], "not_in_watchlist")
        th.join(timeout=5)

    def test_expired_is_judged_at_entry(self):
        """卡着 deadline 交上来：入口就判 410，不许先落库再装作过期。"""
        b, th, ctx, wl = self._pending()
        with b._lock:
            b._pending["deadline"] = time.time() * 1000 - 1     # 已经过期
        payload = {"request_id": ctx["request_id"], "decisions": []}
        code, body, _ = b.submit(payload)
        self.assertEqual(code, 410)
        self.assertEqual(body["status"], "expired")
        th.join(timeout=5)

    def test_stop_interrupts_wait(self):
        """进程要退时，等待必须立刻放行 —— 不能陪 agent 等满一个超时。"""
        b, th, ctx, wl = self._pending(timeout_ms=30000)
        t0 = time.time()
        b.stop()                              # 等价于 SIGTERM 之后的动作
        th.join(timeout=5)
        self.assertFalse(th.is_alive(), "还卡在等待里")
        self.assertLess(time.time() - t0, 3.0)


class BrainInterruptTest(unittest.TestCase):
    """P1：子进程等待要可打断，超时后要补 SIGKILL，不许留孤儿。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def _brain(self, body, timeout_ms):
        path = _write(self.tmp, "s_%d.py" % (int(time.time() * 1000) % 10 ** 9), body)
        return brain.Brain(mode="cmd", cmd="%s %s" % (sys.executable, path),
                           timeout_ms=timeout_ms)

    def test_stop_cuts_a_sleeping_child(self):
        b = self._brain("import time\ntime.sleep(30)\n", timeout_ms=60000)
        res = {}
        th = threading.Thread(target=lambda: res.update(
            b.ask(brain.build_context(2000, {"AAAUSDT": _bars(3)}))), daemon=True)
        th.start()
        time.sleep(0.5)                       # 让它真的跑起来
        t0 = time.time()
        b.stop()
        th.join(timeout=8)
        self.assertFalse(th.is_alive(), "叫停之后还卡着")
        self.assertLess(time.time() - t0, 4.0)
        self.assertEqual(res.get("status"), "stopped")

    def test_term_ignoring_child_gets_sigkill(self):
        """子进程把 SIGTERM 忽略掉：也要在超时后被 SIGKILL 收掉，不留孤儿。"""
        body = ("import signal,time\n"
                "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                "time.sleep(30)\n")
        b = self._brain(body, timeout_ms=600)
        t0 = time.time()
        res = b.ask(brain.build_context(2000, {"AAAUSDT": _bars(3)}))
        spent = time.time() - t0
        self.assertEqual(res["status"], "timeout")
        self.assertLess(spent, 8.0, "超时之后还等了很久：SIGKILL 没兜住")
        b.close()

    def test_huge_output_is_killed_while_reading(self):
        body = "import sys\nsys.stdout.write('x'*3000000)\n"
        b = self._brain(body, timeout_ms=8000)
        res = b.ask(brain.build_context(2000, {"AAAUSDT": _bars(3)}))
        self.assertEqual(res["status"], "invalid")
        self.assertIn("1MB", res["error"])


class BrainPersistTest(unittest.TestCase):
    """P2：落不了库 = 这一拍不动手；被拒的条目也要留痕，但重放时不算决策。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def test_persist_failure_means_no_action(self):
        class Boom:
            def put_brain_decisions(self, run_id, rows):
                raise RuntimeError("disk full")
        b = brain.Brain(mode="cmd", cmd="%s -c pass" % sys.executable, timeout_ms=8000,
                        store=Boom(), run_id_fn=lambda: "r1",
                        log_path=os.path.join(self.tmp, "b.jsonl"))
        ok, err = b._persist(2000, {"AAAUSDT": brain.Decision(
            enter=True, exit=False, stop_distance=1.0, reason="买")}, [], "ok", 3, None)
        self.assertFalse(ok)
        self.assertIn("没能落库", err)
        with open(os.path.join(self.tmp, "b.jsonl"), encoding="utf-8") as fh:
            row = json.loads(fh.readline())
        self.assertFalse(row["persisted"])
        self.assertIn("disk full", row["error"])

    def test_rejected_rows_are_stored_but_never_replayed(self):
        conn = store.connect(os.path.join(self.tmp, "p.db"))
        try:
            b = brain.Brain(mode="cmd", store=store.Store(os.path.join(self.tmp, "p.db")),
                            run_id_fn=lambda: "r1")
            ok, _ = b._persist(2000, {}, [{"symbol": "AAAUSDT", "code": "exit_while_flat",
                                           "text": "空仓却说平仓"}], "invalid", 5, None)
            self.assertTrue(ok)
            rows = conn.execute("SELECT symbol, diag FROM brain_decisions").fetchall()
            self.assertEqual(len(rows), 1, "拒因也要留一行，重放才看得到")
            self.assertIn("exit_while_flat", rows[0]["diag"])
            self.assertEqual(store.brain_decision_map(conn, "r1"), {},
                             "被拒的条目绝不能变成决策")
            b.store.close()
        finally:
            conn.close()

    def test_accepted_diag_that_mentions_rejected_is_still_replayed(self):
        """合法判断的 diag 里带个 rejected 字段，不能被当成"被拒条目"整行丢掉。

        那个键是大脑自己的诊断信息（"我上一拍拒过什么"），不是我们打的记号 ——
        混在一起，重放时会凭空少一条决策。
        """
        conn = store.connect(os.path.join(self.tmp, "q.db"))
        try:
            b = brain.Brain(mode="cmd", store=store.Store(os.path.join(self.tmp, "q.db")),
                            run_id_fn=lambda: "r1")
            ok, _ = b._persist(3000, {"AAAUSDT": brain.Decision(
                enter=True, exit=False, stop_distance=1.0, reason="买",
                diag={"rejected": "上一拍我自己拒了一条", "note": "留个痕"})},
                [], "ok", 4, None)
            self.assertTrue(ok)
            got = store.brain_decision_map(conn, "r1")
            self.assertIn((3000, "AAAUSDT"), got,
                          "diag 带 rejected 的合法判断被跳过了 —— 重放会凭空丢一条决策")
            self.assertEqual(got[(3000, "AAAUSDT")]["diag"]["note"], "留个痕")
            b.store.close()
        finally:
            conn.close()

    def test_reserved_key_is_stripped_from_accepted_rows(self):
        conn = store.connect(os.path.join(self.tmp, "s.db"))
        try:
            b = brain.Brain(mode="cmd", store=store.Store(os.path.join(self.tmp, "s.db")),
                            run_id_fn=lambda: "r1")
            b._persist(4000, {"AAAUSDT": brain.Decision(
                enter=True, exit=False, stop_distance=1.0, reason="买",
                diag={brain.REJECT_KEY: "冒充的", "keep": 1})}, [], "ok", 2, None)
            got = store.brain_decision_map(conn, "r1")
            self.assertIn((4000, "AAAUSDT"), got, "保留键被剥掉后这条必须照常重放")
            self.assertNotIn(brain.REJECT_KEY, got[(4000, "AAAUSDT")]["diag"])
            b.store.close()
        finally:
            conn.close()


DESK_BRAIN = (
    "import json,sys\n"
    "c=json.load(sys.stdin)\n"
    "out=[]\n"
    "for s,v in c['symbols'].items():\n"
    "    if v['has_position']:\n"
    "        out.append({'symbol':s,'exit':True,'reason':'脑子说要出'})\n"
    "    else:\n"
    "        out.append({'symbol':s,'enter':True,"
    "'stop_distance':max(v.get('atr14') or 1.0,1.0),'reason':'脑子说要进'})\n"
    "json.dump({'request_id':c['request_id'],'decisions':out},sys.stdout)\n"
)


class BrainRunnerIntegrationTest(unittest.TestCase):
    """ZCode 复核的教训：单点测试全绿不等于接进 Runner 还是对的。

    这个用例走的是真路径：Runner → snapshot.build_payload → 账户那本 → pipeline，
    盯两件事：大脑看得见持仓（context.has_position），它说的"出"真的会成交。
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = os.path.join(self.tmp, "r.db")
        self.brain_path = _write(self.tmp, "desk.py", DESK_BRAIN)

    def _runner(self, warmup=20):
        import run as runner_mod
        conn = store.connect(self.db)
        st = store.Store(self.db)
        for sym, mult in (("AAAUSDT", 1.0), ("BBBUSDT", 0.5)):
            st.upsert_klines(sym, _price_bars([(100.0 + i) * mult for i in range(60)],
                                              t0=1_700_000_000_000,
                                              step=4 * 3600 * 1000))
        st.close()
        conn.close()
        return runner_mod.Runner(
            self.db, ["AAAUSDT", "BBBUSDT"], "donchian_atr", "http://fake.local",
            poll_seconds=60, offline=True, log=lambda *a, **k: None,
            brain_cmd="%s %s" % (sys.executable, self.brain_path),
            brain_timeout=10000, brain_warmup=warmup)

    def test_runner_lets_brain_exit_positions(self):
        r = self._runner()
        try:
            r.rebuild_state()
            payload = json.loads(r.state_json())
            acc = payload["account"]
            self.assertGreater(acc["trades"], 0, "大脑一张单都没成交")
            rows = [t for blk in payload["symbols"].values() for t in blk["trades"]]
            reasons = {t["reason"] for t in rows}
            self.assertIn("strategy_exit", reasons, "大脑说要出，结果一笔都没卖出去")
            texts = {t["reason_text"] for t in rows if t.get("exit_ts")}
            self.assertIn("脑子说要出", texts, "理由没传到账本上")
            conn = store.connect(self.db)
            try:
                bad = conn.execute(
                    "SELECT COUNT(*) FROM brain_decisions WHERE diag LIKE '%exit_while_flat%'"
                ).fetchone()[0]
                self.assertEqual(bad, 0, "还在把'有仓说要出'当成空仓说平仓")
            finally:
                conn.close()
        finally:
            r.close()

    def test_runner_replay_after_restart_keeps_decisions(self):
        r = self._runner()
        try:
            r.rebuild_state()
            first = json.loads(r.state_json())["account"]["final"]
            r.close()
            r2 = self._runner()
            try:
                r2.rebuild_state()
                p2 = json.loads(r2.state_json())
                self.assertEqual(p2["brain"]["calls"], 0, "重启后又问了一遍")
                self.assertEqual(p2["brain"]["state"], "replay")
                self.assertAlmostEqual(p2["account"]["final"], first, places=6)
            finally:
                r2.close()
        finally:
            pass


class BrainShutdownIntegrationTest(unittest.TestCase):
    """真起一个进程，第一拍正在等大脑时发 SIGTERM。

    ZCode 的复核原话：handler 注册在第一拍之后，第一拍里 kill 会直接杀父进程，
    子进程因为 start_new_session 成了孤儿继续睡。这条就是钉那个场景 ——
    起来 → 等到大脑子进程真出现 → SIGTERM → 父进程带"已停止"退出、子进程不再存在。
    """

    def setUp(self):
        import socket
        self.tmp = tempfile.mkdtemp()
        self.db = os.path.join(self.tmp, "s.db")
        st = store.Store(self.db)
        st.upsert_klines("AAAUSDT", _price_bars([100.0 + i for i in range(60)],
                                                t0=1_700_000_000_000, step=4 * 3600 * 1000))
        st.close()
        self.sleepy = os.path.join(self.tmp, "sleepy.py")
        with open(self.sleepy, "w", encoding="utf-8") as fh:
            fh.write("import time, os\n"
                     "open(os.path.join(os.path.dirname(__file__), 'child.pid'), 'w')"
                     ".write(str(os.getpid()))\n"
                     "time.sleep(30)\n")
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        self.port = s.getsockname()[1]
        s.close()
        self.proc = None
        self.child = None

    def tearDown(self):
        import signal as _sig
        for pid in (self.proc.pid if self.proc else None, self.child):
            if not pid:
                continue
            try:
                os.kill(pid, _sig.SIGKILL)
            except OSError:
                pass

    def test_sigterm_during_first_cycle_leaves_no_orphan(self):
        import signal
        import subprocess
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        self.proc = subprocess.Popen(
            [sys.executable, "run.py", "--port", str(self.port), "--db", self.db,
             "--offline", "--symbols", "AAAUSDT", "--brain-warmup", "0",
             "--brain-timeout-ms", "60000",
             "--brain-cmd", "%s %s" % (sys.executable, self.sleepy)],
            cwd=root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace")

        pid_file = os.path.join(self.tmp, "child.pid")
        deadline = time.time() + 20
        while time.time() < deadline and not os.path.exists(pid_file):
            if self.proc.poll() is not None:
                self.fail("父进程提前退了：\n%s" % (self.proc.stdout.read() or ""))
            time.sleep(0.1)
        self.assertTrue(os.path.exists(pid_file), "大脑子进程一直没起来，测不了这个场景")
        with open(pid_file, encoding="utf-8") as fh:
            self.child = int(fh.read().strip())
        time.sleep(1.0)                    # 让它老老实实睡在 communicate 里

        t0 = time.time()
        self.proc.send_signal(signal.SIGTERM)
        try:
            out = self.proc.communicate(timeout=15)[0] or ""
        except Exception:
            self.proc.kill()
            out = self.proc.communicate()[0] or ""
        elapsed = time.time() - t0

        self.assertIn("已停止", out, "父进程没有走收尾就没了：\n%s" % out)
        self.assertLess(elapsed, 8, "SIGTERM 之后拖了 %.1fs 才退" % elapsed)
        gone_at = time.time() + 5
        while time.time() < gone_at:
            try:
                os.kill(self.child, 0)
            except OSError:
                break
            time.sleep(0.05)
        with self.assertRaises(OSError):
            os.kill(self.child, 0)         # 子进程必须已经不在


class BrainStoppedIsTimeoutOutsideTest(unittest.TestCase):
    """内部有 stopped，对外不新增第八个状态 —— 页面只认那七个。"""

    def test_block_maps_stopped_to_timeout(self):
        b = brain.Brain(mode="push", timeout_ms=1000)
        b._last = {"status": "stopped", "request_id": "brain-1000", "as_of": 1000,
                   "latency_ms": 40, "decisions": {}, "rejects": [], "error": None}
        blk = b.block()
        self.assertEqual(blk["state"], "timeout")
        self.assertEqual(blk["status"], "timeout")
        self.assertIn("进程要退", blk["error"] or "")

    def test_block_keeps_other_states_untouched(self):
        b = brain.Brain(mode="push", timeout_ms=1000)
        for st in ("idle", "ok", "partial", "invalid", "timeout", "superseded", "replay"):
            b._last = {"status": st, "decisions": {}, "rejects": [], "error": None}
            self.assertEqual(b.block()["state"], st)
