"""可选代理：配了就走代理，没配就直连；账号密码不许进日志和接口。

为什么要它：Binance 对受限地区返回 451（不是网络不通），只能换出口。
代理只影响出网请求，不碰账目；这一版仍然只做纸面模拟，不向交易所发订单。
"""
from __future__ import annotations

import json
import os
import socket
import sys
import tempfile
import threading
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from tradeloupe import livefeed, proxy  # noqa: E402


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


PROXY_ENV = ("TL_PROXY", "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy",
             "ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy")


class clean_proxy_env:
    """把外壳里的代理变量清干净：这些测试要自己决定走不走代理。"""

    def __enter__(self):
        self.saved = {k: os.environ.get(k) for k in PROXY_ENV}
        for k in PROXY_ENV:
            os.environ.pop(k, None)
        return self

    def __exit__(self, *exc):
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        return False


class TunnelProxy:
    """最小 HTTP 代理：只实现 CONNECT，把字节原样转给对方。"""

    def __init__(self):
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(4)
        self.port = self.sock.getsockname()[1]
        self.seen = []
        self.headers = []
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._one, args=(conn,), daemon=True).start()

    def _one(self, conn):
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = conn.recv(4096)
            if not chunk:
                conn.close()
                return
            buf += chunk
        head, rest = buf.split(b"\r\n\r\n", 1)
        line = head.split(b"\r\n")[0].decode()
        self.seen.append(line)
        self.headers.append([h.decode("latin-1") for h in head.split(b"\r\n")[1:]])
        if line.startswith("CONNECT "):
            target = line.split()[1]
        elif line.split(" ")[1:2] and line.split(" ")[1].startswith("http://"):
            # 明文 http 走代理是"绝对 URI"请求：拆出目标，把请求行改回路径再转发
            import urllib.parse as up
            parts = up.urlsplit(line.split(" ")[1])
            target = "%s:%d" % (parts.hostname, parts.port or 80)
            path = parts.path or "/"
            if parts.query:
                path += "?" + parts.query
            rest_of_head = b"\r\n".join(head.split(b"\r\n")[1:])
            rest = (b" ".join([line.split(" ")[0].encode(), path.encode(),
                               line.split(" ")[2].encode()]) + b"\r\n" + rest_of_head
                    + b"\r\n\r\n" + rest)
        else:
            conn.sendall(b"HTTP/1.1 405 Method Not Allowed\r\n\r\n")
            conn.close()
            return
        host, _, port = target.rpartition(":")
        try:
            up = socket.create_connection((host, int(port)), timeout=5)
        except OSError:
            conn.sendall(b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
            conn.close()
            return
        if line.startswith("CONNECT "):
            conn.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        if rest:
            up.sendall(rest)

        def pipe(a, b):
            try:
                while True:
                    data = a.recv(4096)
                    if not data:
                        break
                    b.sendall(data)
            except OSError:
                pass
            finally:
                for s in (a, b):
                    try:
                        s.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass

        threading.Thread(target=pipe, args=(conn, up), daemon=True).start()
        threading.Thread(target=pipe, args=(up, conn), daemon=True).start()


class NormalizeTest(unittest.TestCase):
    def test_accepts_the_forms_a_human_types(self):
        self.assertEqual(proxy.normalize("127.0.0.1:7897"), "http://127.0.0.1:7897")
        self.assertEqual(proxy.normalize(" http://127.0.0.1:7897 "), "http://127.0.0.1:7897")
        # 带账号密码要保留（有些本机代理面板要求认证），否则 _auth_header 是死代码
        self.assertEqual(proxy.normalize("http://u:p@127.0.0.1:7897"),
                         "http://u:p@127.0.0.1:7897")
        self.assertEqual(proxy.normalize("u:p@127.0.0.1:7897"),
                         "http://u:p@127.0.0.1:7897")

    def test_empty_or_off_means_direct(self):
        for v in (None, "", "  ", "off", "none", "0"):
            self.assertIsNone(proxy.normalize(v))

    def test_socks_is_refused_instead_of_faked(self):
        with self.assertRaises(ValueError):
            proxy.normalize("socks5://127.0.0.1:7897")
        with self.assertRaises(ValueError):
            proxy.normalize("http://127.0.0.1")          # 没端口


class CredentialTest(unittest.TestCase):
    def test_credentials_are_kept_but_never_described(self):
        url = proxy.normalize("http://alice:s3cret@127.0.0.1:7897")
        self.assertEqual(url, "http://alice:s3cret@127.0.0.1:7897")
        # 对外文案只有 host:port，页脚 / 日志 / /api/status 都走 describe
        self.assertEqual(proxy.describe(url), "127.0.0.1:7897")
        self.assertNotIn("s3cret", proxy.describe(url))

    def test_auth_header_only_when_credentials(self):
        self.assertEqual(proxy._auth_header("http://127.0.0.1:7897"), {})
        hdr = proxy._auth_header("http://alice:s3cret@127.0.0.1:7897")
        self.assertEqual(hdr["Proxy-Authorization"], "Basic YWxpY2U6czNjcmV0")

    def test_tunnel_carries_proxy_authorization(self):
        """CONNECT 隧道要把 Proxy-Authorization 发给代理，否则认证代理会 407。"""
        srv = socket.socket()
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        got = {}

        def serve():
            conn, _ = srv.accept()
            buf = b""
            while b"\r\n\r\n" not in buf:
                buf += conn.recv(4096)
            got["head"] = buf.decode("latin-1")
            conn.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            conn.close()

        threading.Thread(target=serve, daemon=True).start()
        sock = proxy.connect_tunnel("data-stream.binance.vision", 443, timeout=5,
                                    url="http://alice:s3cret@127.0.0.1:%d" % port)
        sock.close()
        self.assertIn("CONNECT data-stream.binance.vision:443", got["head"])
        self.assertIn("Proxy-Authorization: Basic YWxpY2U6czNjcmV0", got["head"])

    def test_ambient_env_reports_names_not_values(self):
        with clean_proxy_env() as env:
            os.environ["HTTPS_PROXY"] = "http://alice:s3cret@127.0.0.1:7897"
            os.environ["ALL_PROXY"] = "socks5://127.0.0.1:7897"
            names = proxy.ambient_env()
        self.assertIn("HTTPS_PROXY", names)
        self.assertIn("ALL_PROXY", names)
        self.assertNotIn("TL_PROXY", names)
        self.assertFalse([n for n in names if "s3cret" in n])

    def test_ambient_env_is_quiet_when_tl_proxy_is_used(self):
        with clean_proxy_env():
            os.environ["TL_PROXY"] = "127.0.0.1:7897"
            self.assertIsNone(proxy.from_env() and None)   # 只是确认能读出来
            self.assertEqual(proxy.from_env(), "http://127.0.0.1:7897")
            self.assertEqual(proxy.ambient_env(), [])


class ErrorRedactionTest(unittest.TestCase):
    """报错也会打到终端和日志：代理 URL 里的密码绝不能跟着报错一起出去。"""

    def test_bad_proxy_errors_never_echo_the_password(self):
        for bad in ("socks5://alice:s3cret@127.0.0.1:1080",
                    "http://alice:s3cret@127.0.0.1",
                    "ftp://alice:s3cret@proxy.local:21"):
            with self.assertRaises(ValueError) as cm:
                proxy.normalize(bad)
            self.assertNotIn("s3cret", str(cm.exception), bad)
            self.assertNotIn("alice", str(cm.exception), bad)


class ResolveTest(unittest.TestCase):
    def setUp(self):
        self.env = clean_proxy_env().__enter__()
        self.tmp = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
        self.tmp.write(json.dumps({"http": "http://127.0.0.1:7001"}))
        self.tmp.close()
        self.saved = {k: os.environ.get(k) for k in proxy.ENV_KEYS}

    def tearDown(self):
        os.unlink(self.tmp.name)
        self.env.__exit__()

    def test_command_line_wins(self):
        self.assertEqual(proxy.resolve("127.0.0.1:7897", self.tmp.name), "http://127.0.0.1:7897")

    def test_env_beats_file(self):
        for k in proxy.ENV_KEYS:
            os.environ.pop(k, None)
        os.environ["TL_PROXY"] = "127.0.0.1:7002"
        self.assertEqual(proxy.resolve(None, self.tmp.name), "http://127.0.0.1:7002")

    def test_file_is_the_last_resort(self):
        for k in proxy.ENV_KEYS:
            os.environ.pop(k, None)
        self.assertEqual(proxy.resolve(None, self.tmp.name), "http://127.0.0.1:7001")

    def test_nothing_configured_means_direct(self):
        for k in proxy.ENV_KEYS:
            os.environ.pop(k, None)
        self.assertIsNone(proxy.resolve(None, "/nonexistent/proxy.json"))


class DescribeTest(unittest.TestCase):
    def test_credentials_never_leak(self):
        self.assertEqual(proxy.describe("http://alice:s3cret@127.0.0.1:7897"), "127.0.0.1:7897")
        self.assertIsNone(proxy.describe(None))


class ThroughProxyTest(unittest.TestCase):
    """配了代理：REST 和实时流都必须真的从代理那条隧道出去。"""

    def setUp(self):
        self.env = clean_proxy_env().__enter__()
        self.proxy = TunnelProxy()
        self.saved = proxy.current()
        proxy.configure("http://127.0.0.1:%d" % self.proxy.port)

    def tearDown(self):
        proxy._proxy = self.saved
        self.env.__exit__()

    def test_get_json_goes_through_the_proxy(self):
        # 假"目标服务器"：一个只回 JSON 的 HTTP 服务
        srv = socket.socket()
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(2)
        port = srv.getsockname()[1]

        def serve():
            conn, _ = srv.accept()
            buf = b""
            while b"\r\n\r\n" not in buf:
                buf += conn.recv(4096)
            body = b'{"ok":1}'
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                         b"Content-Length: %d\r\nConnection: close\r\n\r\n%s" % (len(body), body))
            conn.close()

        threading.Thread(target=serve, daemon=True).start()
        got = proxy.get_json("http://127.0.0.1:%d/api/v3/ping" % port, timeout=5)
        self.assertEqual(got, {"ok": 1})
        # 明文 http 走代理是"绝对 URI"请求（https 才会先 CONNECT），只要代理看到目标就算走通了
        self.assertTrue(any("127.0.0.1:%d" % port in line for line in self.proxy.seen),
                        "请求没走代理：%r" % (self.proxy.seen,))

    def test_websocket_handshake_through_the_proxy(self):
        """真连一次：WS 握手要能穿过 CONNECT 隧道（代理只转发字节）。"""
        ws = livefeed  # 复用 livefeed 里的假服务器风格：这里自己起一个极简 WS 服务端
        srv = socket.socket()
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(2)
        port = srv.getsockname()[1]
        import base64 as b64
        import hashlib
        guid = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

        def serve():
            conn, _ = srv.accept()
            buf = b""
            while b"\r\n\r\n" not in buf:
                buf += conn.recv(4096)
            key = ""
            for line in buf.decode("latin-1").split("\r\n"):
                if line.lower().startswith("sec-websocket-key:"):
                    key = line.split(":", 1)[1].strip()
            accept = b64.b64encode(hashlib.sha1((key + guid).encode()).digest()).decode()
            conn.sendall(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                          "Connection: Upgrade\r\nSec-WebSocket-Accept: %s\r\n\r\n" % accept).encode())
            conn.recv(4096)     # 等客户端发点东西（ping 或关闭帧）再收工
            conn.close()

        threading.Thread(target=serve, daemon=True).start()
        sock, rest = ws._open_ws("ws://127.0.0.1:%d/stream?streams=x" % port, timeout=5)
        self.assertIsNotNone(sock)
        sock.close()
        self.assertTrue(any("CONNECT 127.0.0.1:%d" % port in line for line in self.proxy.seen))

    def test_tunnel_refusal_is_an_error_not_a_hang(self):
        dead = free_port()
        with self.assertRaises(OSError):
            proxy.connect_tunnel("127.0.0.1", dead, timeout=2,
                                 url="http://127.0.0.1:%d" % self.proxy.port)


class DirectTest(unittest.TestCase):
    def test_no_proxy_still_connects_directly(self):
        with clean_proxy_env():
            self.assertIsNone(proxy.configure(None, "/nonexistent/proxy.json"))
            srv = socket.socket()
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            srv.bind(("127.0.0.1", 0))
            srv.listen(2)
            port = srv.getsockname()[1]
            threading.Thread(target=lambda: srv.accept(), daemon=True).start()
            sock = proxy.connect_tunnel("127.0.0.1", port, timeout=2)
            self.assertIsNotNone(sock)
            sock.close()


class StatusFieldTest(unittest.TestCase):
    def test_status_reports_proxy_without_credentials(self):
        import run
        r = run.Runner.__new__(run.Runner)
        src = open(os.path.join(ROOT, "run.py"), encoding="utf-8").read()
        self.assertIn('"proxy": proxy.describe(proxy.current())', src,
                      "状态里必须只说 host:port，不能把整个代理 URL 抛出去")


if __name__ == "__main__":
    unittest.main()
