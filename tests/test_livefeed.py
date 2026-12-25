"""实时行情（Binance 推流 / REST 兜底）与"此刻值多少钱"。

这一组测试钉住四件事：
1. 帧解析（合并流 / 单流 / 脏帧 / 续帧 / 掩码）不能把连接搞崩；
2. 报价板只留最新一笔，旧了要能看出 stale；
3. 真能连（本地假 WS 服务器，不联网）、断了能退到 REST；
4. 实时估值由**服务端**算，页面只显示 —— 没实时价就回落收盘价并点名。

全部不联网：假 WS 服务器跑在 127.0.0.1 的临时端口，REST 用假 get_json。
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import sys
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import run  # noqa: E402
from tradeloupe import livefeed, store, watchlist  # noqa: E402

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def frame(text, opcode=0x1, fin=True):
    """服务端→客户端：不掩码。"""
    payload = text.encode() if isinstance(text, str) else text
    head = bytearray([(0x80 if fin else 0) | opcode])
    n = len(payload)
    if n < 126:
        head.append(n)
    elif n < 65536:
        head.append(126)
        head += n.to_bytes(2, "big")
    else:
        head.append(127)
        head += n.to_bytes(8, "big")
    return bytes(head) + payload


class FakeWs:
    """最小 WS 服务端：握完手就按脚本发帧，够测客户端。"""

    def __init__(self, messages, close_after=True):
        self.messages = messages
        self.close_after = close_after
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(2)
        self.port = self.sock.getsockname()[1]
        self.seen_request = b""
        self._stop = threading.Event()
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        try:
            conn, _ = self.sock.accept()
        except OSError:
            return
        try:
            buf = b""
            while b"\r\n\r\n" not in buf:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                buf += chunk
            self.seen_request = buf
            key = ""
            for line in buf.decode("latin-1").split("\r\n"):
                if line.lower().startswith("sec-websocket-key:"):
                    key = line.split(":", 1)[1].strip()
            accept = base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode()
            conn.sendall(("HTTP/1.1 101 Switching Protocols\r\n"
                          "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                          "Sec-WebSocket-Accept: %s\r\n\r\n" % accept).encode())
            for m in self.messages:
                if self._stop.is_set():
                    return
                conn.sendall(frame(m))
                time.sleep(0.02)
            if self.close_after:
                conn.sendall(frame(b"", opcode=0x8))
            else:
                time.sleep(0.6)
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def close(self):
        self._stop.set()
        try:
            self.sock.close()
        except Exception:
            pass


class ParseTest(unittest.TestCase):
    def test_combined_stream_uses_short_keys(self):
        msg = ('{"stream":"btcusdt@bookTicker",'
               '"data":{"u":1,"s":"BTCUSDT","b":"87000.10","a":"87001.20"}}')
        self.assertEqual(livefeed.parse_stream_message(msg), [("BTCUSDT", 87000.1, 87001.2)])

    def test_single_stream_also_works(self):
        msg = '{"u":2,"s":"ETHUSDT","b":"1575.63","a":"1575.64"}'
        self.assertEqual(livefeed.parse_stream_message(msg), [("ETHUSDT", 1575.63, 1575.64)])

    def test_garbage_and_receipt_are_ignored(self):
        for bad in ("", "not json", "[]", '{"result":null,"id":1}', '{"s":"X"}'):
            self.assertEqual(livefeed.parse_stream_message(bad), [], bad)

    def test_rest_row_shape(self):
        row = {"symbol": "BTCUSDT", "bidPrice": "1.5", "askPrice": "1.6"}
        self.assertEqual(livefeed.parse_book_row(row), ("BTCUSDT", 1.5, 1.6))
        self.assertIsNone(livefeed.parse_book_row({"symbol": "X"}))
        self.assertIsNone(livefeed.parse_book_row({"symbol": "X", "bidPrice": "a", "askPrice": "b"}))

    def test_stream_url_lists_every_symbol_lowercase(self):
        url = livefeed.stream_url(["BTCUSDT", "ethusdt"])
        self.assertTrue(url.startswith("wss://data-stream.binance.vision/stream?streams="))
        self.assertIn("btcusdt@bookTicker/ethusdt@bookTicker", url)


class FrameTest(unittest.TestCase):
    def _read(self, raw):
        r = livefeed.FrameReader()
        r.feed(raw)
        return list(r.frames())

    def test_small_text_frame(self):
        out = self._read(frame("hello"))
        self.assertEqual(out, [(0x1, True, b"hello")])

    def test_medium_frame_uses_16bit_length(self):
        payload = "x" * 300
        out = self._read(frame(payload))
        self.assertEqual(out[0][2], payload.encode())

    def test_masked_client_frame_is_decoded(self):
        out = self._read(livefeed.client_frame(0x1, b"ping-me"))
        self.assertEqual(out, [(0x1, True, b"ping-me")])

    def test_fragmented_frame_is_joined(self):
        r = livefeed.FrameReader()
        r.feed(frame("hel", fin=False))
        r.feed(frame("lo", opcode=0x0))
        self.assertEqual(list(r.frames()), [(0x1, True, b"hello")])

    def test_partial_bytes_are_buffered_not_lost(self):
        raw = frame('{"s":"BTCUSDT","b":"1","a":"2"}')
        r = livefeed.FrameReader()
        r.feed(raw[:5])
        self.assertEqual(list(r.frames()), [])
        r.feed(raw[5:])
        self.assertEqual(len(list(r.frames())), 1)


class QuotesTest(unittest.TestCase):
    def test_mid_and_age(self):
        q = livefeed.Quotes(stale_s=5)
        q.update("BTCUSDT", 100, 102, ts=1_000_000, source="ws")
        snap = q.snapshot(now=1_002_000)
        self.assertEqual(snap["source"], "ws")
        self.assertAlmostEqual(snap["items"]["BTCUSDT"]["mid"], 101.0)
        self.assertEqual(snap["items"]["BTCUSDT"]["age_s"], 2.0)
        self.assertFalse(snap["stale"])

    def test_stale_when_old(self):
        q = livefeed.Quotes(stale_s=5)
        q.update("BTCUSDT", 100, 102, ts=1_000_000)
        self.assertTrue(q.snapshot(now=1_030_000)["stale"])

    def test_empty_board_is_stale_not_zero(self):
        snap = livefeed.Quotes().snapshot()
        self.assertTrue(snap["stale"])
        self.assertEqual(snap["items"], {})
        self.assertIsNone(snap["at"])

    def test_drop_only_keeps_watched(self):
        q = livefeed.Quotes()
        q.update("BTCUSDT", 1, 2)
        q.update("ETHUSDT", 3, 4)
        q.drop(["ETHUSDT"])
        self.assertEqual(list(q.snapshot()["items"]), ["ETHUSDT"])

    def test_bid_only_still_gives_a_price(self):
        q = livefeed.Quotes()
        q.update("BTCUSDT", 100, None)
        self.assertAlmostEqual(q.snapshot()["items"]["BTCUSDT"]["mid"], 100.0)


class StreamTest(unittest.TestCase):
    def test_stream_once_updates_quotes_then_reports_close(self):
        srv = FakeWs(['{"s":"BTCUSDT","b":"100","a":"102"}',
                      '{"s":"ETHUSDT","b":"10","a":"11"}'])
        q = livefeed.Quotes()
        stop = threading.Event()

        def run_it():
            try:
                livefeed.stream_once("ws://127.0.0.1:%d/stream?streams=x" % srv.port, q, stop)
            except livefeed.LiveError as exc:
                self.assertIn(exc.kind, ("closed", "network", "idle"))

        t = threading.Thread(target=run_it)
        t.start()
        deadline = time.time() + 5
        while time.time() < deadline and len(q.snapshot()["items"]) < 2:
            time.sleep(0.05)
        t.join(timeout=5)
        snap = q.snapshot()
        srv.close()
        self.assertEqual(sorted(snap["items"]), ["BTCUSDT", "ETHUSDT"])
        self.assertEqual(snap["source"], "ws")
        self.assertIn(b"Upgrade: websocket", srv.seen_request)

    def test_bad_handshake_raises_not_hangs(self):
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]

        def serve():
            conn, _ = srv.accept()
            conn.recv(4096)
            conn.sendall(b"HTTP/1.1 451 Unavailable\r\n\r\n")
            conn.close()
            srv.close()

        threading.Thread(target=serve, daemon=True).start()
        with self.assertRaises(livefeed.LiveError) as ctx:
            livefeed.stream_once("ws://127.0.0.1:%d/x" % port, livefeed.Quotes(),
                                 threading.Event())
        self.assertEqual(ctx.exception.kind, "handshake")

    def test_rest_poll_updates_and_counts(self):
        seen = {}

        def fake_get(url, timeout=6):
            seen["url"] = url
            return [{"symbol": "BTCUSDT", "bidPrice": "100", "askPrice": "102"}]

        q = livefeed.Quotes()
        n = livefeed.poll_book_ticker(["BTCUSDT"], q, get_json=fake_get)
        self.assertEqual(n, 1)
        self.assertIn("bookTicker", seen["url"])
        snap = q.snapshot()
        self.assertEqual(snap["source"], "rest")
        self.assertAlmostEqual(snap["items"]["BTCUSDT"]["mid"], 101.0)

    def test_rest_poll_failure_is_silent_zero(self):
        def boom(url, timeout=6):
            raise OSError("no network")

        q = livefeed.Quotes()
        self.assertEqual(livefeed.poll_book_ticker(["BTCUSDT"], q, get_json=boom), 0)
        self.assertIn("no network", q.snapshot()["error"])
        self.assertEqual(q.snapshot()["items"], {})


class _Runner:
    """造一个真 Runner（临时库），用来验服务端估值口径。"""

    def __init__(self):
        import tempfile
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        # offline=False 才会算实时块；但它不会自己联网（quote_stream 默认关），
        # 报价板是我们手动喂的 —— 这条测试不碰网络。
        self.r = run.Runner(self.tmp.name, ["BTCUSDT"], "donchian_atr",
                            "https://example.invalid", offline=False, log=lambda *a: None)
        self.r._state_json = json.dumps({"account": {
            "cash": 1000.0,
            "equity_now": 1100.0,
            "positions_value": 100.0,
            "open_positions": [{"symbol": "BTCUSDT", "qty": 0.01, "entry_px": 90_000.0,
                                "cost": 900.5, "close": 95_000.0, "stop": 80_000.0}],
        }})

    def close(self):
        self.r.close()
        try:
            os.unlink(self.tmp.name)
        except OSError:
            pass


class LiveValuationTest(unittest.TestCase):
    def setUp(self):
        self.h = _Runner()

    def tearDown(self):
        self.h.close()

    def test_uses_live_mid_when_available(self):
        self.h.r.quotes.update("BTCUSDT", 100_000.0, 100_000.0)
        L = self.h.r.live_valuation()
        v = L["valuation"]
        self.assertAlmostEqual(v["equity"], 2000.0)          # 1000 现金 + 0.01×100000
        self.assertAlmostEqual(v["positions_value"], 1000.0)
        # 市值 − 成本（cost=900.5 含买入费）：1000 − 900.5 = 99.5，和 snapshot 同一式子
        self.assertAlmostEqual(v["unrealized"], 99.5)
        self.assertEqual(v["using_close_n"], 0)
        self.assertFalse(L["stale"])
        self.assertEqual(L["items"]["BTCUSDT"]["mid"], 100_000.0)
        # 比率与权重也是服务端算的，页面不用乘除
        self.assertAlmostEqual(v["unrealized_pct"], 99.5 / 900.5, places=3)
        self.assertAlmostEqual(v["unrealized_pct"], v["positions"][0]["unrealized_pct"], places=5)
        self.assertAlmostEqual(v["positions"][0]["weight_pct"], 1.0)

    def test_falls_back_to_close_and_names_the_symbol(self):
        L = self.h.r.live_valuation()      # 板是空的
        v = L["valuation"]
        self.assertEqual(v["missing"], ["BTCUSDT"])
        self.assertEqual(v["using_close_n"], 1)
        self.assertAlmostEqual(v["positions_value"], 950.0)  # 0.01×95000
        self.assertTrue(L["stale"])       # 没实时价就得说"不新鲜"
        self.assertEqual(L["source"], None)

    def test_no_account_yet_says_why(self):
        self.h.r._state_json = None
        L = self.h.r.live_valuation()
        self.assertIsNone(L["valuation"])
        self.assertIn("why", L)

    def test_status_carries_live_now(self):
        self.h.r.quotes.update("BTCUSDT", 100_000.0, 100_000.0)
        st = self.h.r.status()
        self.assertIn("live_now", st)
        self.assertAlmostEqual(st["live_now"]["valuation"]["equity"], 2000.0)


class OfflineQuietTest(unittest.TestCase):
    """离线实例不该报"行情已旧"：它本来就不连网，这是定位不是故障。"""

    def test_offline_has_no_valuation(self):
        import tempfile
        tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        tmp.close()
        r = run.Runner(tmp.name, ["BTCUSDT"], "donchian_atr", "https://example.invalid",
                       offline=True, log=lambda *a: None)
        try:
            L = r.live_valuation()
            self.assertIsNone(L["valuation"])
            self.assertIn("离线", L["why"])
        finally:
            r.close()
            os.unlink(tmp.name)


class PageWiringTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        page = os.path.join(ROOT, "web", "template.html")
        with open(page, encoding="utf-8") as fh:
            cls.html = fh.read()

    def test_page_only_displays_server_numbers(self):
        """页面不许自己拿价乘：实时市值/浮盈必须来自 payload 的 valuation。"""
        self.assertIn("live_now.valuation", self.html)
        self.assertIn("v.positions_value", self.html)
        self.assertIn("liveAccount()", self.html)
        # 反例：页面自己算持仓市值
        self.assertNotIn("qty * lv", self.html)
        self.assertNotIn("p.qty * q.price", self.html)

    def test_no_live_stays_quiet(self):
        """没有实时价（离线页 / 断网）时三个数字保持快照口径，不写 0、不装新鲜。"""
        self.assertIn("if(!v || !DATA){ return; }", self.html)
        self.assertIn('id="livechip" hidden', self.html)

    def test_offline_page_has_no_live_chip_text(self):
        idx = os.path.join(ROOT, "web", "index.html")
        if not os.path.exists(idx):
            self.skipTest("离线页还没生成")
        with open(idx, encoding="utf-8") as fh:
            html = fh.read()
        self.assertNotIn("实时·", html)


if __name__ == "__main__":
    unittest.main()
