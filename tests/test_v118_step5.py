"""v1.18 第 5 步：`/api/cycle` + `/api/light` + `brain_raw.jsonl`（leader seq496 五条）。

钉住的东西：

1. 最近 12 拍在**内存**里，按 bar_ts 去重（同一根 K 线的多次心跳是同一拍）；
2. 缺什么说什么：没有这一拍 → `found=false` + 「这一拍没发生」；没问大脑 → 那段不出现；
   请求 as_of 对不上这一拍 → 不冒充，回答原文也不挂过去；
3. `brain_raw.jsonl`：0600、约 200 行轮转、不落 key、回答原文截 2000；
4. `/api/light` 不带标的明细与原文，24 标的也远低于 200 KB；
5. HTTP：`/api/cycle?bar_ts=&symbol=` 的解析（乱给的 bar_ts 当没给）。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))

from tradeloupe import brain, cycle, live                        # noqa: E402

TS0 = 1735732800000          # 2024-01-01T12:00:00Z（4h 边界）
FOUR_H = 4 * 3600 * 1000


def dec(action="不动手", reason="没突破"):
    return {"action": action, "reason": reason, "stop": None, "close": 100.0,
            "signal": False, "has_position": False, "risk_state": "idle",
            "risk_code": None, "risk_note": None}


def brain_block(bar_ts, **kw):
    req = {"symbols": 2, "chars": 3210, "version": 2, "bytes": 2870, "truncated": None,
           "request_id": "brain-%d" % bar_ts, "as_of": bar_ts}
    blk = {"enabled": True, "name": "brain_echo", "kind": "internal", "mode": "cmd",
           "state": "ok", "status": "ok", "request_id": req["request_id"],
           "latency_ms": 812, "decisions_n": 2, "rejects": [], "error": None,
           "request": req, "answer": '{"decisions":{}}'}
    blk.update(kw)
    return blk


class CycleBookTest(unittest.TestCase):
    def test_same_bar_replaces_and_keeps_last_n(self):
        book = cycle.CycleBook(keep=3)
        for i in range(5):
            book.put({"bar_ts": TS0 + i * FOUR_H, "cycle": i})
        self.assertEqual(book.bar_ts_list(), [TS0 + 2 * FOUR_H, TS0 + 3 * FOUR_H,
                                              TS0 + 4 * FOUR_H])
        # 同一根 K 线上的第二次心跳：覆盖，不新增一条
        book.put({"bar_ts": TS0 + 4 * FOUR_H, "cycle": 99})
        self.assertEqual(len(book), 3)
        self.assertEqual(book.get()["cycle"], 99)
        self.assertEqual(book.get(TS0 + 3 * FOUR_H)["cycle"], 3)
        self.assertIsNone(book.get(TS0))                 # 被挤掉的拍：找不到就是找不到

    def test_no_items(self):
        book = cycle.CycleBook()
        self.assertIsNone(book.get())
        self.assertIsNone(book.get(TS0))
        self.assertEqual(book.bar_ts_list(), [])


class RawLogTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.path = os.path.join(self.tmp, "brain_raw.jsonl")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_mode_0600_and_rotation(self):
        for i in range(12):
            cycle.append_raw(self.path, {"bar_ts": TS0 + i, "answer_raw": "x"}, keep=5)
        self.assertEqual(oct(os.stat(self.path).st_mode & 0o777), "0o600")
        rows = cycle.read_raw(self.path)
        self.assertEqual(len(rows), 5)                   # 老的被挤掉
        self.assertEqual(rows[-1]["bar_ts"], TS0 + 11)

    def test_filter_by_bar_ts_and_truncate(self):
        cycle.append_raw(self.path, {"bar_ts": TS0, "answer_raw": "a"})
        cycle.append_raw(self.path, {"bar_ts": TS0 + FOUR_H, "answer_raw": "b"})
        self.assertEqual([r["answer_raw"] for r in cycle.read_raw(self.path, TS0)], ["a"])
        self.assertIsNone(cycle.latest_raw(self.path, TS0 + 2 * FOUR_H))
        long_rec = {"bar_ts": TS0, "answer_raw": "z" * 9000}
        cycle.append_raw(self.path, long_rec)
        got = cycle.latest_raw(self.path, TS0)
        self.assertTrue(got["answer_truncated"])
        self.assertEqual(len(got["answer_raw"]), cycle.ANSWER_MAX)

    def test_unreadable_path_is_silent(self):
        self.assertFalse(cycle.append_raw("/proc/nope/x.jsonl", {"a": 1}))
        self.assertEqual(cycle.read_raw("/proc/nope/x.jsonl"), [])


class CycleViewTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.path = os.path.join(self.tmp, "brain_raw.jsonl")
        self.book = cycle.CycleBook()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _put(self, bar_ts, block=None, decisions=None, notes=None, account=None):
        entry = cycle.build_entry(bar_ts, 3, TS0, 1, block, decisions or {"BTCUSDT": dec()},
                                  {}, account or {"cash": 2000.0, "final": 2000.0,
                                                  "open_risk_parts": {"total": 0.0},
                                                  "open_risk_cap": 503.1},
                                  notes)
        self.book.put(entry)
        return entry

    def test_missing_beat_says_so(self):
        view = cycle.cycle_view(self.book, bar_ts=TS0, raw_path=self.path)
        self.assertFalse(view["found"])
        self.assertEqual(view["notes"], [cycle.MISSING_BEAT])
        self.assertEqual(view["symbols"], [])

    def test_symbol_filter_and_unknown_symbol(self):
        self._put(TS0, brain_block(TS0),
                  {"BTCUSDT": dec(), "ETHUSDT": dec("买入", "突破")})
        view = cycle.cycle_view(self.book, symbol="ethusdt", raw_path=self.path)
        self.assertTrue(view["found"])
        self.assertEqual([s["symbol"] for s in view["symbols"]], ["ETHUSDT"])
        self.assertEqual(view["symbols"][0]["action"], "买入")
        miss = cycle.cycle_view(self.book, symbol="SOLUSDT", raw_path=self.path)
        self.assertEqual(miss["symbols"], [])
        self.assertTrue(any("SOLUSDT" in n for n in miss["notes"]))

    def test_answer_comes_from_raw_log(self):
        self._put(TS0, brain_block(TS0))
        cycle.append_raw(self.path, {"bar_ts": TS0, "request_id": "brain-%d" % TS0,
                                     "ts": TS0 + 5, "answer_raw": '{"ok":true}'})
        view = cycle.cycle_view(self.book, raw_path=self.path)
        b = view["brain"]
        self.assertEqual(b["answer"], '{"ok":true}')
        self.assertEqual(b["answer_source"], "brain_raw.jsonl")
        self.assertNotIn(cycle.MISSING_DOC, view["notes"])

    def test_no_raw_note(self):
        self._put(TS0, brain_block(TS0, answer=None))
        view = cycle.cycle_view(self.book, raw_path=self.path)
        self.assertIn(cycle.MISSING_DOC, view["notes"])

    def test_other_beat_request_is_not_passed_off(self):
        # 请求是上一拍的（as_of 对不上）：不许把它挂到这一拍上，也不许放原文
        self._put(TS0, brain_block(TS0 - FOUR_H, answer="上一拍的原文"))
        cycle.append_raw(self.path, {"bar_ts": TS0 - FOUR_H, "answer_raw": "上一拍的原文"})
        view = cycle.cycle_view(self.book, raw_path=self.path)
        self.assertFalse(view["brain"]["asked_this_beat"])
        self.assertIsNone(view["brain"]["answer"])
        self.assertTrue(any("没问" in n for n in view["notes"]))

    def test_superseded_and_replay_notes(self):
        self._put(TS0, brain_block(TS0, state="superseded", answer=None))
        self.assertTrue(any("顶掉" in n for n in
                            cycle.cycle_view(self.book, raw_path=self.path)["notes"]))
        self.book = cycle.CycleBook()
        self._put(TS0, brain_block(TS0, state="replay", answer=None))
        self.assertTrue(any("回放" in n for n in
                            cycle.cycle_view(self.book, raw_path=self.path)["notes"]))

    def test_builtin_strategy_has_no_brain(self):
        self._put(TS0, {"enabled": False, "name": "内置策略", "state": "idle"}, {"BTCUSDT": dec()})
        view = cycle.cycle_view(self.book, raw_path=self.path)
        self.assertIsNone(view["brain"])
        self.assertTrue(any("内置策略" in n for n in view["notes"]))

    def test_symbol_cap(self):
        many = {"S%02dUSDT" % i: dec() for i in range(30)}
        self._put(TS0, None, many)
        view = cycle.cycle_view(self.book, raw_path=self.path)
        self.assertEqual(len(view["symbols"]), cycle.SYMBOLS_MAX)
        self.assertTrue(any("只回前" in n for n in view["notes"]))

    def test_view_is_a_copy(self):
        self._put(TS0, brain_block(TS0), {"BTCUSDT": dec()})
        view = cycle.cycle_view(self.book, raw_path=self.path)
        view["symbols"].clear()
        again = cycle.cycle_view(self.book, raw_path=self.path)
        self.assertEqual(len(again["symbols"]), 1)

    def test_executed_comes_from_events(self):
        entry = cycle.build_entry(TS0, 1, TS0, 1, None,
                                  {"BTCUSDT": dec("已买入", "刚成交")},
                                  {"BTCUSDT": {"kind": "fill", "text": "BTC/USDT 模拟买入成交 @ 100"}},
                                  {})
        self.book.put(entry)
        row = cycle.cycle_view(self.book)["symbols"][0]
        self.assertEqual(row["executed"]["kind"], "fill")


class LightViewTest(unittest.TestCase):
    def test_shape_and_size(self):
        acc = {"final": 2000.0, "equity_now": 2041.2, "cash": 1200.0,
               "realized_pnl": 12.0, "unrealized_pnl": 29.2,
               "open_positions": [{"symbol": "BTCUSDT"}],
               "open_risk_parts": {"total": 358.81}}
        view = cycle.light_view(now=TS0, cycles=7, new_bars=1, poll_seconds=60,
                               next_cycle_in_s=42, beat={"bar_ts": TS0, "cycle": 7,
                                                         "new_bars": 1},
                               brain_block=brain_block(TS0), account=acc,
                               scan={"text": "第 7 拍：新增 1 根 K 线，检查 24 个标的"},
                               seq=99)
        self.assertEqual(view["money"]["positions"], 1)
        self.assertAlmostEqual(view["money"]["equity"], 2041.2, places=2)
        self.assertAlmostEqual(view["money"]["realized"], 12.0, places=2)
        self.assertAlmostEqual(view["money"]["open_risk"], 358.81, places=2)
        self.assertEqual(view["brain"]["request_version"], 2)
        self.assertNotIn("symbols", view)             # 轻量：不带标的明细
        self.assertNotIn("answer", json.dumps(view))  # 轻量：不带原文
        self.assertLess(cycle.light_bytes(view), cycle.LIGHT_MAX_BYTES)

    def test_nan_money_is_null_not_nan(self):
        view = cycle.light_view(now=TS0, cycles=1, new_bars=0, poll_seconds=60,
                               next_cycle_in_s=1, beat=None, brain_block=None,
                               account={"final": float("nan"), "cash": None}, scan=None, seq=0)
        self.assertIsNone(view["money"]["equity"])
        self.assertEqual(view["brain"]["enabled"], False)


class BrainRawHookTest(unittest.TestCase):
    """Brain 真问一次就写一行 —— 包括 push 模式交上来的那份 body。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.path = os.path.join(self.tmp, "brain_raw.jsonl")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _ctx(self, bar_ts=TS0):
        return {"as_of": bar_ts, "request_id": "brain-%d" % bar_ts,
                "symbols": ["BTCUSDT", "ETHUSDT"], "context_version": 2,
                "context_tfs": ["1h", "15m"], "ctx_bytes": 2870,
                "per_symbol": {}}

    def test_cmd_style_record(self):
        b = brain.Brain(mode="cmd", cmd="true", raw_path=self.path)
        res = {"status": "ok", "latency_ms": 120, "raw": '{"decisions":{}}',
               "req_chars": 3210, "rejects": [], "request_id": "brain-%d" % TS0}
        b._append_raw(res, self._ctx())
        rec = cycle.latest_raw(self.path, TS0)
        self.assertEqual(rec["source"], "live")
        self.assertEqual(rec["request"]["chars"], 3210)
        self.assertEqual(rec["request"]["intervals"], ["1h", "15m"])
        self.assertEqual(rec["request"]["prompt_source"], "default")
        self.assertEqual(rec["answer_raw"], '{"decisions":{}}')
        self.assertFalse(rec["answer_truncated"])
        # 绝不落 key / prompt 原文
        blob = json.dumps(rec, ensure_ascii=False)
        self.assertNotIn("api_key", blob)

    def test_replay_source(self):
        b = brain.Brain(mode="cmd", cmd="true", raw_path=self.path)
        b._append_raw({"status": "ok", "raw": "x"}, self._ctx(), source="replay")
        self.assertEqual(cycle.latest_raw(self.path, TS0)["source"], "replay")

    def test_push_submit_records_the_body(self):
        b = brain.Brain(mode="push", raw_path=self.path, timeout_ms=4000)
        got = {}

        def ask():
            got["res"] = b.ask(self._ctx(), positions={})

        import threading
        th = threading.Thread(target=ask)
        th.start()
        for _ in range(200):
            if b.has_pending():
                break
            import time
            time.sleep(0.01)
        body = {"request_id": "brain-%d" % TS0,
                "decisions": [{"symbol": "BTCUSDT", "enter": True,
                                "stop_distance": 2.5, "reason": "突破"}]}
        code, out, _ = b.submit(body)
        th.join(5.0)
        self.assertEqual(code, 200)
        self.assertEqual(out["status"], "ok")
        rec = cycle.latest_raw(self.path, TS0)
        self.assertIn("BTCUSDT", rec["answer_raw"])       # push 模式的"原文"就是这份 body
        self.assertIn("BTCUSDT", b.block()["answer"])

    def test_raw_write_failure_never_breaks_ask(self):
        b = brain.Brain(mode="cmd", cmd="true", raw_path="/proc/nope/x.jsonl")
        b._append_raw({"status": "ok", "raw": "x"}, self._ctx())   # 不抛 = 通过


class HttpRouteTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.path = os.path.join(self.tmp, "brain_raw.jsonl")
        book = cycle.CycleBook()
        book.put(cycle.build_entry(TS0, 2, TS0, 1, brain_block(TS0),
                                   {"BTCUSDT": dec(), "ETHUSDT": dec("买入")}, {}, {}))
        self.book = book
        self.calls = []

        def cycle_fn(bar_ts=None, symbol=None):
            self.calls.append((bar_ts, symbol))
            return cycle.cycle_view(book, bar_ts=bar_ts, symbol=symbol, raw_path=self.path)

        self.server = live.LiveServer(
            host="127.0.0.1", port=0,
            page_fn=lambda: "<html>ok</html>",
            cycle_fn=cycle_fn,
            light_fn=lambda: cycle.light_view(
                now=TS0, cycles=2, new_bars=1, poll_seconds=60, next_cycle_in_s=5,
                beat={"bar_ts": TS0, "cycle": 2, "new_bars": 1},
                brain_block=brain_block(TS0), account={}, scan=None, seq=1))
        self.server.start()

    def tearDown(self):
        self.server.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _get(self, path):
        with urllib.request.urlopen(self.server.url + path, timeout=5) as r:
            return json.loads(r.read().decode("utf-8"))

    def test_cycle_latest(self):
        body = self._get("api/cycle")
        self.assertTrue(body["found"])
        self.assertEqual(len(body["symbols"]), 2)
        self.assertEqual(self.calls[-1], (None, None))

    def test_cycle_with_params(self):
        body = self._get("api/cycle?bar_ts=%d&symbol=BTCUSDT" % TS0)
        self.assertEqual(self.calls[-1], (TS0, "BTCUSDT"))
        self.assertEqual([s["symbol"] for s in body["symbols"]], ["BTCUSDT"])

    def test_bad_bar_ts_falls_back_to_latest(self):
        body = self._get("api/cycle?bar_ts=abc")
        self.assertTrue(body["found"])
        self.assertEqual(self.calls[-1][0], None)

    def test_unknown_beat_says_missing(self):
        body = self._get("api/cycle?bar_ts=%d" % (TS0 + 9 * FOUR_H))
        self.assertFalse(body["found"])
        self.assertEqual(body["notes"], [cycle.MISSING_BEAT])

    def test_light(self):
        body = self._get("api/light")
        self.assertEqual(body["cycles"], 2)
        self.assertNotIn("symbols", body)


if __name__ == "__main__":
    unittest.main()


class ResidualSmallItemsTest(unittest.TestCase):
    """leader seq499 顺手并进这一批的三个小残留。"""

    def test_recent_closed_zero_returns_empty(self):
        from tradeloupe import engine

        class P(engine.PortfolioPipeline):
            def __init__(self):                      # 绕开真行情，只喂 trades
                self.trades = [
                    {"symbol": "A", "exit_ts": 1, "net": 1.0, "reason": "stop"},
                    {"symbol": "B", "exit_ts": 2, "net": 2.0, "reason": "open_at_end"},
                    {"symbol": "C", "exit_ts": 3, "net": 3.0, "reason": "signal"},
                ]

        p = P()
        self.assertEqual(p.recent_closed(0), [])      # `closed[-0:]` 会返回整份，不能这么写
        self.assertEqual(p.recent_closed(-1), [])
        self.assertEqual([r["symbol"] for r in p.recent_closed(5)], ["C", "A"])

    def test_backfill_dry_run_counts_only_real_rows(self):
        """dry-run 的预计值 = 真跑一遍 UPDATE 再回滚的行数，不是 API 回了多少行。"""
        sys.path.insert(0, os.path.join(ROOT, "scripts"))
        import sqlite3

        import backfill_volume as bf
        from tradeloupe import datafeed, store

        tmp = tempfile.mkdtemp()
        db = os.path.join(tmp, "b.db")
        conn = sqlite3.connect(db)
        try:
            conn.execute(store.KLINE_V2_SCHEMA)
            rows = [("BTCUSDT", "4h", 1000 + i * 100, 1, 1, 1, 1, 1000 + i * 100, None, None)
                    for i in range(3)]
            conn.executemany("INSERT INTO klines_v2 (symbol, interval, open_time,"
                             " open, high, low, close, close_time, volume, quote_volume)"
                             " VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
            conn.commit()
            # API 多回一根本库没有的 K 线（边界那根）：不能算进预计值
            page = [{"ts": 1000 + i * 100, "volume": 5.0, "quote_volume": 50.0}
                    for i in range(4)]
            old = datafeed.fetch_page
            try:
                datafeed.fetch_page = lambda *a, **k: page
                got = bf.backfill(conn, "BTCUSDT", log=lambda *_: None, dry_run=True)
            finally:
                datafeed.fetch_page = old
            self.assertEqual(got["candidates"], 4)     # API 给了 4 行
            self.assertEqual(got["updated"], 3)        # 本库真有 3 行缺量
            left = conn.execute("SELECT COUNT(*) FROM klines_v2 WHERE volume IS NULL"
                                ).fetchone()[0]
            self.assertEqual(left, 3)                  # dry-run 一行都没写
        finally:
            conn.close()
            shutil.rmtree(tmp, ignore_errors=True)

    def test_store_invalidate_schema(self):
        from tradeloupe import store

        tmp = tempfile.mkdtemp()
        try:
            st = store.Store(os.path.join(tmp, "s.db"))
            try:
                first = st.kline_schema()
                self.assertEqual(st._schema, first)    # 缓存住了
                st.invalidate_schema()
                self.assertIsNone(st._schema)
                self.assertEqual(st.kline_schema(), first)
            finally:
                st.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
