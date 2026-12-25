"""Binance 实时报价：买一/卖一推流，给"此刻的钱"用。

为什么单独一个模块：K 线那条线（datafeed → SQLite → 回测/运行）只认**已收盘**的 4h K 线，
策略和账本必须只按它算；而"账户此刻值多少"需要秒级的价。两条线必须分开，
否则实时价会污染信号和回测 —— 这正是纸面盘最容易自欺的地方。

纪律：
- 只连 Binance 官方公开行情（data-stream.binance.vision / data-api.binance.vision），
  不带 key、不发订单、不碰 api.binance.com 与 testnet（本机 451 不可达）。
- 断线自己退避重连；连不上就退回 REST 轮询；再不行就如实说"没有实时价"，
  **绝不把行情灯变红**（K 线灯由 datafeed 负责，两件事）。
- 报价没有交易所时间戳（bookTicker 不带时间），所以时间一律记**本地收到时刻**，
  页面上写"N 秒前收到"是诚实的；不假装是交易所时间。

只用标准库：socket / ssl / base64 / os / json / threading / time。
"""
from __future__ import annotations

import base64
import json
import math
import os
import socket
import ssl
import threading
import time
import urllib.parse

from . import proxy

BASE_URL = "https://data-api.binance.vision"
WS_HOST = "data-stream.binance.vision"
WS_PATH = "/stream?streams="
BOOK_TICKER_PATH = "/api/v3/ticker/bookTicker"

STALE_S = 20.0          # 超过这么久没更新就算旧价，页面要标"不新鲜"
REST_POLL_S = 2.5       # REST 兜底轮询间隔


class LiveError(Exception):
    def __init__(self, kind, detail=""):
        super().__init__(f"{kind}: {detail}" if detail else str(kind))
        self.kind = kind
        self.detail = detail


# ---------------------------------------------------------------- 报价板

def mid_of(bid, ask):
    if bid and ask:
        return (bid + ask) / 2.0
    return bid or ask or None


class Quotes:
    """线程安全的报价板：symbol → (bid, ask, 本地收到时刻)。

    只放"最新一笔"，不留历史 —— 页面要的是此刻多少钱，不是行情回放。
    """

    def __init__(self, stale_s=STALE_S):
        self.stale_s = float(stale_s)
        self._lock = threading.Lock()
        self._q = {}
        self.source = None
        self.last_error = None

    def update(self, symbol, bid=None, ask=None, ts=None, source=None):
        if not symbol:
            return
        with self._lock:
            self._q[symbol] = {
                "bid": float(bid) if bid not in (None, "") else None,
                "ask": float(ask) if ask not in (None, "") else None,
                "ts": int(ts if ts is not None else time.time() * 1000),
            }
            if source:
                self.source = source
            self.last_error = None

    def drop(self, keep):
        """取消订阅后把不再关注的标的从板上摘掉，别让旧价留在页面上。"""
        keep = set(keep or ())
        with self._lock:
            for sym in [s for s in self._q if s not in keep]:
                self._q.pop(sym, None)

    def note_error(self, text):
        with self._lock:
            self.last_error = text

    def snapshot(self, now=None):
        now = now if now is not None else time.time() * 1000
        with self._lock:
            items, newest = {}, None
            for sym, row in self._q.items():
                mid = mid_of(row["bid"], row["ask"])
                age = max(0.0, (now - row["ts"]) / 1000.0)
                items[sym] = {
                    "bid": row["bid"], "ask": row["ask"], "mid": mid,
                    "ts": row["ts"], "age_s": round(age, 1),
                }
                newest = row["ts"] if newest is None else max(newest, row["ts"])
            source, err = self.source, self.last_error
        age = None if newest is None else round(max(0.0, (now - newest) / 1000.0), 1)
        return {
            "source": source,             # "ws" / "rest" / None
            "at": newest,
            "age_s": age,
            "stale": (newest is None) or (age is not None and age > self.stale_s),
            "stale_s": self.stale_s,
            "items": items,
            "error": err,
        }


# ---------------------------------------------------------------- 帧解析

def parse_book_row(row, ts=None):
    """REST bookTicker 一行 → (symbol, bid, ask)。坏行返回 None。"""
    try:
        return (row["symbol"], float(row["bidPrice"]), float(row["askPrice"]))
    except (KeyError, TypeError, ValueError):
        return None


def parse_stream_message(text):
    """推流一条消息 → [(symbol, bid, ask), ...]。

    兼容两种形状：合并流 {"stream": "...", "data": {...}} 和单流 {...}。
    坏消息一律返回空列表，绝不让一条脏帧打断整条连接。
    """
    try:
        obj = json.loads(text)
    except (TypeError, ValueError):
        return []
    if isinstance(obj, dict) and "data" in obj and isinstance(obj["data"], dict):
        obj = obj["data"]
    if not isinstance(obj, dict):
        return []
    if "result" in obj and "id" in obj:      # 订阅回执
        return []
    # 推流用短名（s/b/a），REST 用长名（symbol/bidPrice/askPrice），别混着读
    if "s" in obj and "b" in obj and "a" in obj:
        try:
            return [(obj["s"], float(obj["b"]), float(obj["a"]))]
        except (TypeError, ValueError):
            return []
    row = parse_book_row(obj)
    return [row] if row else []


def stream_url(symbols):
    streams = "/".join("%s@bookTicker" % s.lower() for s in symbols)
    return "wss://%s%s%s" % (WS_HOST, WS_PATH, streams)


# ---------------------------------------------------------------- 最小 WS 客户端

class FrameReader:
    """把字节流切成帧。服务端→客户端的帧不掩码，但这里两种都吃下。"""

    def __init__(self, rest=b""):
        self.buf = bytearray(rest)
        self._frag_op = None
        self._frag = b""

    def feed(self, data):
        self.buf += data

    def frames(self):
        while True:
            one = self._one()
            if one is None:
                return
            op, fin, payload = one
            if op == 0x0:                      # 续帧
                self._frag += payload
                if fin and self._frag_op is not None:
                    out = (self._frag_op, True, self._frag)
                    self._frag_op, self._frag = None, b""
                    yield out
                continue
            if not fin:
                self._frag_op, self._frag = op, payload
                continue
            yield op, fin, payload

    def _one(self):
        b = self.buf
        if len(b) < 2:
            return None
        b0, b1 = b[0], b[1]
        op = b0 & 0x0F
        fin = bool(b0 & 0x80)
        masked = bool(b1 & 0x80)
        ln = b1 & 0x7F
        off = 2
        if ln == 126:
            if len(b) < 4:
                return None
            ln = int.from_bytes(bytes(b[2:4]), "big")
            off = 4
        elif ln == 127:
            if len(b) < 10:
                return None
            ln = int.from_bytes(bytes(b[2:10]), "big")
            off = 10
        mask = None
        if masked:
            if len(b) < off + 4:
                return None
            mask = bytes(b[off:off + 4])
            off += 4
        if len(b) < off + ln:
            return None
        payload = bytes(b[off:off + ln])
        if mask:
            payload = bytes(payload[i] ^ mask[i % 4] for i in range(len(payload)))
        del self.buf[:off + ln]
        return op, fin, payload


def client_frame(opcode, payload=b""):
    """客户端→服务端的帧必须掩码（RFC 6455）。"""
    payload = payload or b""
    mask = os.urandom(4)
    n = len(payload)
    head = bytearray([0x80 | opcode])
    if n < 126:
        head.append(0x80 | n)
    elif n < 65536:
        head.append(0x80 | 126)
        head += n.to_bytes(2, "big")
    else:
        head.append(0x80 | 127)
        head += n.to_bytes(8, "big")
    head += mask
    return bytes(head) + bytes(payload[i] ^ mask[i % 4] for i in range(n))


def _open_ws(url, timeout=10):
    parts = urllib.parse.urlsplit(url)
    host = parts.hostname
    port = parts.port or (443 if parts.scheme == "wss" else 80)
    path = parts.path + (("?" + parts.query) if parts.query else "")
    # 配了代理就先 CONNECT 打隧道（Clash 之类），再在隧道上做 TLS/WS 握手；
    # 没配代理时这行就是原来的 socket.create_connection，行为不变。
    raw = proxy.connect_tunnel(host, port, timeout=timeout)
    try:
        if parts.scheme == "wss":
            sock = ssl.create_default_context().wrap_socket(raw, server_hostname=host)
        else:
            sock = raw
        key = base64.b64encode(os.urandom(16)).decode()
        req = ("GET %s HTTP/1.1\r\nHost: %s\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
               "Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n"
               "User-Agent: TradeLoupe/paper/1.0\r\n\r\n" % (path, host, key))
        sock.sendall(req.encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                raise LiveError("handshake", "握手时连接被关掉")
            buf += chunk
            if len(buf) > 65536:
                raise LiveError("handshake", "握手响应过长")
        head, _, rest = buf.partition(b"\r\n\r\n")
        status = head.split(b"\r\n")[0].decode("latin-1", "replace")
        if " 101 " not in status + " ":
            raise LiveError("handshake", status[:80])
        return sock, rest
    except Exception:
        try:
            raw.close()
        except Exception:
            pass
        raise


def stream_once(url, quotes, stop_event, idle_timeout=90, on_frame=None):
    """连一次、读到断为止。断了抛 LiveError（或正常 return 表示该重订阅）。"""
    sock, rest = _open_ws(url)
    reader = FrameReader(rest)
    sock.settimeout(5.0)
    last_data = time.time()
    try:
        while not stop_event.is_set():
            try:
                data = sock.recv(65536)
            except socket.timeout:
                if time.time() - last_data > idle_timeout:
                    raise LiveError("idle", "%.0f 秒没收到数据" % idle_timeout)
                continue
            except OSError as exc:
                raise LiveError("network", str(exc)) from exc
            if not data:
                raise LiveError("closed", "对方断开连接")
            last_data = time.time()
            reader.feed(data)
            for op, _fin, payload in reader.frames():
                if op == 0x9:                       # ping → pong
                    sock.sendall(client_frame(0xA, payload))
                elif op == 0x8:
                    raise LiveError("closed", "对方发了 close 帧")
                elif op == 0x1:
                    text = payload.decode("utf-8", "replace")
                    if on_frame is not None:
                        on_frame(text)
                    else:
                        for sym, bid, ask in parse_stream_message(text):
                            quotes.update(sym, bid, ask, source="ws")
    finally:
        try:
            sock.close()
        except Exception:
            pass


# ---------------------------------------------------------------- REST 兜底

def poll_book_ticker(symbols, quotes, base_url=BASE_URL, get_json=None, timeout=6):
    """一次请求拿全部标的的买一/卖一。拿不到就返回 0，绝不抛。"""
    symbols = list(symbols or ())
    if not symbols:
        return 0
    get = get_json or _default_get_json
    query = urllib.parse.quote(json.dumps(symbols, separators=(",", ":")))
    url = "%s%s?symbols=%s" % (base_url, BOOK_TICKER_PATH, query)
    try:
        rows = get(url, timeout)
    except Exception as exc:               # noqa: BLE001 - 兜底路径不许把进程带崩
        quotes.note_error(str(exc))
        return 0
    if isinstance(rows, dict):
        rows = [rows]
    if not isinstance(rows, list):
        return 0
    n = 0
    for row in rows:
        one = parse_book_row(row)
        if one:
            quotes.update(one[0], one[1], one[2], source="rest")
            n += 1
    return n


def _default_get_json(url, timeout=6):
    # 和 K 线那条线共用同一个出口：配了代理就走代理，没配就直连
    return proxy.get_json(url, timeout=timeout)


# ---------------------------------------------------------------- 线程主循环

def run_quotes(symbols_fn, quotes, stop_event, base_url=BASE_URL, get_json=None,
               log=print, backoff=(1, 2, 5, 10, 20, 30), rest_after=2,
               rest_hold_s=45, idle_timeout=90, wake_s=5.0):
    """一直跑：连 WS 拿推流；连续失败就退回 REST 轮询；watchlist 变了就重订阅。

    - symbols_fn() 每次都取**当前** watchlist，所以加/删标的不用重启进程。
    - 断线退避到最多 30 秒，日志只在状态变化时打，不刷屏。
    - 任何异常都不许把线程带出去：接不上就只是"没有实时价"。
    """
    fails = 0
    last_sig = None
    announced = None
    while not stop_event.is_set():
        symbols = list(symbols_fn() or ())
        quotes.drop(symbols)
        if not symbols:
            stop_event.wait(wake_s)
            continue
        sig = tuple(symbols)
        if sig != last_sig:
            fails = 0
            last_sig = sig
        url = stream_url(symbols)
        try:
            if announced != "ws":
                log("实时行情：正在连 Binance 推流（%d 个标的）" % len(symbols))
                announced = "ws"
            _stream_watch(url, quotes, stop_event, symbols_fn, idle_timeout=idle_timeout)
            # 正常返回 = watchlist 变了要重订阅
            continue
        except LiveError as exc:
            fails += 1
            quotes.note_error(str(exc))
            if fails <= 2 or announced != "degraded":
                log("实时行情断开（%s），第 %d 次重试" % (exc, fails))
            if fails >= rest_after:
                # 退一步用 REST 轮询：把"秒级"降成"2.5 秒级"，但页面不是瞎的
                quotes.source = "rest"
                if announced != "rest":
                    log("实时行情：推流连不上，先用 REST 每 %.1f 秒拉一次" % REST_POLL_S)
                    announced = "rest"
                _rest_until(symbols_fn, quotes, stop_event, base_url=base_url,
                            get_json=get_json, hold_s=rest_hold_s)
                fails = 0
                announced = "degraded"
                continue
            wait = backoff[min(fails - 1, len(backoff) - 1)]
            stop_event.wait(wait)
        except Exception as exc:               # noqa: BLE001 - 兜底：线程不能死
            fails += 1
            quotes.note_error(str(exc))
            log("实时行情出了意外（%s），继续重试" % exc)
            stop_event.wait(backoff[min(fails - 1, len(backoff) - 1)])


def _stream_watch(url, quotes, stop_event, symbols_fn, idle_timeout=90):
    """在一条连接上读，同时盯着 watchlist —— 变了就主动断开去重订阅。"""
    sig = tuple(symbols_fn() or ())
    holder = {"sock_done": False}

    def on_frame(text):
        for sym, bid, ask in parse_stream_message(text):
            quotes.update(sym, bid, ask, source="ws")

    # stream_once 会阻塞在自己的 recv 循环里，所以用"外面看 watchlist"的办法：
    # 一个轻量监视线程发现变化就置位一个内部 stop，让 recv 尽快退出。
    inner_stop = threading.Event()

    def watch():
        while not inner_stop.is_set() and not stop_event.is_set():
            if tuple(symbols_fn() or ()) != sig:
                inner_stop.set()
                return
            inner_stop.wait(2.0)

    threading.Thread(target=watch, daemon=True, name="tl-quote-watch").start()
    try:
        stream_once(url, quotes, inner_stop, idle_timeout=idle_timeout, on_frame=on_frame)
    finally:
        inner_stop.set()


def _rest_until(symbols_fn, quotes, stop_event, base_url=BASE_URL, get_json=None,
                hold_s=REST_POLL_S * 18):
    """REST 兜底一段时间（默认约 45 秒），然后再回去试推流。"""
    end = time.time() + hold_s
    while not stop_event.is_set() and time.time() < end:
        poll_book_ticker(list(symbols_fn() or ()), quotes, base_url=base_url,
                         get_json=get_json)
        stop_event.wait(REST_POLL_S)


# ---------------------------------------------------------------- K 线推流（v1.18 第 3 步）
#
# K 线这条线以前只有 REST：每 60 秒问一次"有没有新的一根"。4h 周期下 240 次里有 239 次
# 白问，而且新 K 线最快也要等下一次轮询才被看见。这里改成推流：交易所在这根收盘的瞬间
# 把 `k.x == true` 的帧推过来，进程立刻知道"有一根收完了"。
#
# 纪律（和报价那条线一样，不许越界）：
# - 只订阅，不带 key、不下单；
# - 一条连接最多 MAX_STREAMS 条流（订阅太多会被交易所断、也难排查）；
# - 订阅是**固定**的：连上时要哪些就是哪些，不做运行中动态 SUBSCRIBE（少一类状态）；
#   watchlist 变了就整条连接重来；
# - 收到未收盘的帧只更新"此刻价"，**不进库、不决策**：策略只认已收盘的 K 线。

MAX_STREAMS = 20        # 一条连接最多几条流


def kline_streams(symbols, intervals):
    """要订阅的流名：每个标的 × 每个周期一条。"""
    return ["%s@kline_%s" % (str(s).lower(), i) for s in symbols for i in intervals]


def chunk_streams(streams, size=MAX_STREAMS):
    """把流名切成每块 ≤size 条：订阅太多会被交易所断线。"""
    streams = list(streams)
    size = max(1, int(size))
    return [streams[i:i + size] for i in range(0, len(streams), size)]


def kline_url(streams):
    return "wss://%s%s%s" % (WS_HOST, WS_PATH, "/".join(streams))


def parse_kline_message(text):
    """推流一条 K 线消息 → (symbol, interval, bar, closed) 或 None。

    bar 的键和 `datafeed.parse_rows` 一致（ts/open/high/low/close/close_ts），
    这样"推流写库"和"REST 补库"是同一张表、同一份结构，谁也喂不进第二种形状。
    """
    try:
        obj = json.loads(text)
    except (TypeError, ValueError):
        return None
    if isinstance(obj, dict) and isinstance(obj.get("data"), dict):
        obj = obj["data"]
    if not isinstance(obj, dict) or obj.get("e") != "kline":
        return None                       # 订阅回执、报价、心跳都不是 K 线
    k = obj.get("k") or {}
    try:
        bar = {"symbol": obj["s"], "ts": int(k["t"]),
               "open": float(k["o"]), "high": float(k["h"]),
               "low": float(k["l"]), "close": float(k["c"]),
               "close_ts": int(k["T"])}
        interval = str(k["i"])
    except (KeyError, TypeError, ValueError):
        return None
    # 价格必须是有限数：NaN/inf 会一路进库、进指标、最后在页面上变成 "NaN"。
    # REST 那边（datafeed.parse_rows）已经这么挡了，推流和 REST 要同口径。
    for key in ("open", "high", "low", "close"):
        if not math.isfinite(bar[key]) or bar[key] <= 0:
            return None
    # 成交量（k.v 成交量、k.q 成交额）：缺了不是错误，给 None 就行 ——
    # 老表不存这一列，量缺失时指标要能优雅降级，不能因为一个币没量就整帧丢掉。
    for key, src in (("volume", "v"), ("quote_volume", "q")):
        try:
            v = float(k.get(src))
        except (TypeError, ValueError):
            bar[key] = None
            continue
        bar[key] = v if (math.isfinite(v) and v >= 0) else None
    return (obj["s"], interval, bar, bool(k.get("x")))


def connect_stream(url, on_text, stop_event, idle_timeout=90):
    """连一次、读到断为止。和 `stream_once` 同一套帧处理，只是不碰 quotes。"""
    return stream_once(url, None, stop_event, idle_timeout=idle_timeout,
                       on_frame=on_text)


def _bridge_stop(outer, inner):
    """外层叫停（进程要退）时，也把这条连接的 sleeve_stop 置位。

    不桥这一下，`connect_stream` 只认 sleeve_stop：进程退出时正在读 socket 的
    那条连接会一直读到 idle_timeout 才放手，close() 的 join(3s) 必然超时，
    库先关了、线程还在写 —— 退出瞬间最容易出 "disk I/O error" 的就是这里。
    """
    try:
        outer.wait()
    finally:
        inner.set()


def run_klines(symbols_fn, intervals_fn, on_bar, stop_event, log=print,
               backoff=(1, 2, 5, 10, 20, 30), idle_timeout=90, wake_s=5.0):
    """一直跑：每条连接读 K 线帧，已收盘的交给 `on_bar(symbol, interval, bar)`。

    - `on_bar` 负责幂等写库（`upsert_klines` 的返回值就是"真正新写入几根"）；
    - 报价那条线（quotes）和这条线互不影响：一条断了另一条照常；
    - 任何异常都不许把线程带出去：接不上就只是"没有推流"，REST 那条兜底还在。
    """
    last_sig = None
    sleeves = {}                    # 连接编号 → (sleeve_stop, thread)
    while not stop_event.is_set():
        symbols = list(symbols_fn() or ())
        intervals = list(intervals_fn() or ())
        if not symbols or not intervals:
            stop_event.wait(wake_s)
            continue
        streams = kline_streams(symbols, intervals)
        sig = (tuple(symbols), tuple(intervals))
        if sig != last_sig:
            # watchlist / 周期变了：停掉旧连接，按新清单重建（固定订阅，不动态增删）
            _stop_sleeves(sleeves, total_timeout=12.0)
            last_sig = sig
            log("K 线推流：订阅 %d 个标的 × %d 个周期（%d 条连接）"
                % (len(symbols), len(intervals), len(chunk_streams(streams))))
            for idx, chunk in enumerate(chunk_streams(streams)):
                ev = threading.Event()
                th = threading.Thread(
                    target=_kline_sleeve,
                    args=(kline_url(chunk), on_bar, ev, stop_event, log,
                          backoff, idle_timeout),
                    name="tl-kline-%d" % idx, daemon=True)
                th.start()
                threading.Thread(target=_bridge_stop, args=(stop_event, ev),
                                 name="tl-kline-stop-%d" % idx, daemon=True).start()
                sleeves[idx] = (ev, th)
        stop_event.wait(wake_s)
    # 循环退出前必须把每条 sleeve 收干净：sock.recv 最长阻塞 5 秒，
    # 这里 return 之后 Runner.close() 就会关库，那 5 秒里来一帧就会写进已关的库。
    _stop_sleeves(sleeves, total_timeout=12.0)


def _stop_sleeves(sleeves, total_timeout=12.0, per=2.0):
    """置位所有 sleeve 的 stop 并逐个 join；总时有限，绝不为收尾无限等。"""
    items = list(sleeves.values())
    for ev, _th in items:
        ev.set()
    deadline = time.monotonic() + total_timeout
    for _ev, th in items:
        left = deadline - time.monotonic()
        if left <= 0:
            break
        th.join(timeout=min(per, left))
    sleeves.clear()


def _kline_sleeve(url, on_bar, sleeve_stop, stop_event, log,
                  backoff, idle_timeout):
    """一条连接的循环：断了自己退避重连，直到被外层叫停。"""
    fails = 0

    def on_text(text):
        parsed = parse_kline_message(text)
        if parsed is None:
            return
        symbol, interval, bar, closed = parsed
        if not closed:
            return                    # 正在走的那根：不进库、不决策
        try:
            on_bar(symbol, interval, bar)
        except Exception as exc:      # noqa: BLE001 - 一根写坏了不许断整条连接
            log("K 线推流：%s %s 这根写库失败（%s）" % (symbol, interval, exc))

    while not stop_event.is_set() and not sleeve_stop.is_set():
        try:
            connect_stream(url, on_text, sleeve_stop, idle_timeout=idle_timeout)
            fails = 0                 # 正常返回 = 被叫停（要重订阅）
            continue
        except LiveError as exc:
            fails += 1
            if fails in (1, 3):
                log("K 线推流断开（%s），第 %d 次重连" % (exc, fails))
            sleeve_stop.wait(backoff[min(fails - 1, len(backoff) - 1)])
        except Exception as exc:      # noqa: BLE001 - 线程不能死
            fails += 1
            if fails in (1, 3):
                log("K 线推流出意外（%s），重连" % exc)
            sleeve_stop.wait(backoff[min(fails - 1, len(backoff) - 1)])
