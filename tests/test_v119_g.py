"""v1.19 G：离线降级 —— 快照里装最近几拍，整页硬顶 500 KB。

跑法（和别的测试一样）：
    /usr/bin/python3 -m unittest tests.test_v119_g -v
"""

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

import build_page as bp  # noqa: E402


def _raw(path, rows):
    with open(path, "w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")


def _rec(bar_ts, answer="答", source="live", ts=1, symbols=5, chars=100):
    return {"bar_ts": bar_ts, "ts": ts, "status": "ok", "latency_ms": 10,
            "source": source, "request_id": "brain-%d" % bar_ts,
            "request": {"symbols": symbols, "chars": chars, "context_version": 2,
                        "intervals": ["1h", "15m"], "prompt_source": "default"},
            "answer_raw": answer, "answer_truncated": False, "rejects": [],
            "error": None}


class LoadBeats(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="tl_g_")
        self.path = os.path.join(self.dir, "brain_raw.jsonl")

    def test_missing_file_is_empty(self):
        self.assertEqual(bp.load_beats(os.path.join(self.dir, "nope.jsonl"), 5, 5), [])
        self.assertEqual(bp.load_beats(None, 5, 5), [])

    def test_newest_first_and_limit(self):
        _raw(self.path, [_rec(100 * (i + 1)) for i in range(30)])
        rows = bp.load_beats(self.path, 20, 5)
        self.assertEqual(len(rows), 20)
        self.assertEqual(rows[0]["bar_ts"], 3000)
        self.assertEqual(rows[-1]["bar_ts"], 1100)

    def test_only_newest_full_n_keep_answer(self):
        _raw(self.path, [_rec(100 * (i + 1), answer="第%d拍原文" % (i + 1)) for i in range(6)])
        rows = bp.load_beats(self.path, 20, 2)
        self.assertIn("answer", rows[0])
        self.assertIn("answer", rows[1])
        self.assertNotIn("answer", rows[2])
        self.assertNotIn("rejects", rows[2])
        self.assertEqual(rows[0]["answer"], "第6拍原文")
        # 摘要仍然要知道这一拍问的是什么
        self.assertEqual(rows[2]["request"]["symbols"], 5)
        self.assertEqual(rows[2]["request"]["version"], 2)

    def test_same_bar_keeps_live_and_counts_dups(self):
        _raw(self.path, [
            _rec(100, answer="预热", source="warmup", ts=1),
            _rec(100, answer="实时", source="live", ts=2),
            _rec(100, answer="实时更晚", source="live", ts=3),
            _rec(100, answer="回放", source="replay", ts=9),
        ])
        rows = bp.load_beats(self.path, 20, 5)
        self.assertEqual(len(rows), 1)               # 拍只算一次
        self.assertEqual(rows[0]["answer"], "实时更晚")  # 优先 live，再取更晚的
        self.assertEqual(rows[0]["dups"], 3)

    def test_bad_lines_skipped(self):
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write("不是 json\n\n")
            fh.write(json.dumps({"bar_ts": 500, "ts": 1}) + "\n")
            fh.write(json.dumps({"ts": 1}) + "\n")            # 没有 bar_ts
        rows = bp.load_beats(self.path, 5, 5)
        self.assertEqual([r["bar_ts"] for r in rows], [500])

    def test_limit_zero(self):
        _raw(self.path, [_rec(100)])
        self.assertEqual(bp.load_beats(self.path, 0, 5), [])


class Shrink(unittest.TestCase):
    def _payload(self):
        return {"symbols": {"BTCUSDT": {"equity": list(range(100)), "tape": list(range(100)),
                                        "bench": [], "drawdown": [{"x": i} for i in range(40)]}},
                "account": {"equity": list(range(64)), "cash": 1.0},
                "accounts": {"regime_portfolio": {"equity": list(range(50))}}}

    def test_every_nth_keeps_last(self):
        p = bp.shrink(self._payload(), 4)
        eq = p["symbols"]["BTCUSDT"]["equity"]
        self.assertEqual(eq[0], 0)
        self.assertEqual(eq[-1], 99)                # 末点必须在，不然曲线断在半路
        self.assertEqual(len(eq), 26)               # 0,4,...,96 加 99
        self.assertEqual(len(p["symbols"]["BTCUSDT"]["drawdown"]), 11)
        self.assertEqual(p["account"]["cash"], 1.0)  # 钱一分不改

    def test_short_series_untouched(self):
        p = bp.shrink({"symbols": {"X": {"equity": [1, 2, 3]}}}, 8)
        self.assertEqual(p["symbols"]["X"]["equity"], [1, 2, 3])

    def test_idempotent_shape(self):
        a = bp.shrink(self._payload(), 2)
        b = bp.shrink(self._payload(), 2)
        self.assertEqual(a, b)


class Fit(unittest.TestCase):
    TPL = "<html><body><script>var DATA = __DATA_JSON__;</script></body></html>"

    def setUp(self):
        self.old = bp.MAX_BYTES

    def tearDown(self):
        bp.MAX_BYTES = self.old

    def _payload(self, n_beats=20, full=5, answer_kb=1):
        beats = []
        for i in range(n_beats):
            b = {"bar_ts": 1000 - i * 10, "status": "ok", "request": {"symbols": 5, "chars": 32000}}
            if i < full:
                b["answer"] = "字" * (answer_kb * 341)   # 中文 3 字节/字 ≈ answer_kb KB
            beats.append(b)
        return {"symbols": {"BTCUSDT": {"equity": list(range(400)), "tape": list(range(400))}},
                "account": {"equity": list(range(400))},
                "beats": beats,
                "meta": {"offline": {"beats": n_beats, "beats_full": full, "limit_kb": 500}}}

    def test_under_limit_untouched(self):
        html, payload, notes = bp.fit(self.TPL, self._payload(5, 5))
        self.assertEqual(notes, [])
        self.assertEqual(len(payload["beats"]), 5)
        self.assertIn("answer", payload["beats"][4])   # 一条都没砍

    def test_over_limit_drops_old_answers_first(self):
        bp.MAX_BYTES = 6000
        html, payload, notes = bp.fit(self.TPL, self._payload(20, 5))
        self.assertLessEqual(len(html.encode("utf-8")), bp.MAX_BYTES)
        self.assertTrue(notes)
        self.assertIn("只有最新一拍带回答原文", notes[0])
        self.assertIn("answer", payload["beats"][0])
        self.assertNotIn("answer", payload["beats"][1])
        self.assertIn("answer_dropped", payload["beats"][1])
        # 页面说"最新 N 拍带原文"，N 必须跟着实际剩下的一致
        self.assertEqual(payload["meta"]["offline"]["beats_full"], 1)
        # 拍本身不能因为装不下就消失
        self.assertEqual(len(payload["beats"]), 20)

    def test_still_too_big_shrinks_curves(self):
        bp.MAX_BYTES = 4500          # 砍完原文还差一点，只能细画曲线
        html, payload, notes = bp.fit(self.TPL, self._payload(20, 5))
        self.assertLessEqual(len(html.encode("utf-8")), bp.MAX_BYTES)
        self.assertTrue(any("点取一" in n for n in notes))
        self.assertLess(len(payload["symbols"]["BTCUSDT"]["equity"]), 400)
        self.assertEqual(payload["symbols"]["BTCUSDT"]["equity"][-1], 399)

    def test_impossible_returns_and_does_not_lie(self):
        bp.MAX_BYTES = 200                      # 连骨架都塞不下
        html, payload, notes = bp.fit(self.TPL, self._payload(20, 5))
        self.assertGreater(len(html.encode("utf-8")), bp.MAX_BYTES)
        self.assertTrue(notes)                  # 让了什么必须说出来


class Cli(unittest.TestCase):
    def test_beats_zero_builds_without_beats(self):
        tmp = tempfile.mkdtemp(prefix="tl_g_cli_")
        db = os.path.join(tmp, "k.db")
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE bars(symbol TEXT, timeframe TEXT, open_time INTEGER, "
                    "close REAL, PRIMARY KEY(symbol,timeframe,open_time))")
        con.commit()
        con.close()
        out_json = os.path.join(tmp, "demo.json")
        out_html = os.path.join(tmp, "index.html")
        out = subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "build_page.py"),
                              "--db", db, "--symbols", "BTCUSDT", "--beats", "0",
                              "--out-json", out_json, "--out-html", out_html],
                             capture_output=True, text=True, cwd=ROOT)
        self.assertEqual(out.returncode, 0, out.stderr[-2000:])
        self.assertIn("上限 500 KB", out.stdout)
        # 测试只许写 /tmp：跑测试把仓库里的演示页覆盖掉，是以前那种"测试污染仓库"的老毛病
        self.assertTrue(os.path.exists(out_html))
        with open(out_json, encoding="utf-8") as fh:
            demo = json.load(fh)
        self.assertEqual(demo["meta"]["offline"]["beats"], 0)
        self.assertEqual(demo["meta"]["offline"]["limit_kb"], 500)

    def test_template_reads_beats(self):
        tpl = open(os.path.join(ROOT, "web", "template.html"), encoding="utf-8").read()
        for frag in ('const BEATS = (DATA && DATA.beats) || [];',
                     "function beatViewFromBeats()",
                     "function renderBeatsOnly(",
                     "if(v && v.beatsOnly){ renderBeatsOnly(body, v); return; }"):
            self.assertIn(frag, tpl)
        # 离线查看器必须先看快照里的拍，再退回到"只有最后一拍"的旧路子
        head = tpl[tpl.index("function beatViewOffline()"):][:200]
        self.assertIn("beatViewFromBeats()", head)


if __name__ == "__main__":
    unittest.main()
