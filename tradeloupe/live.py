"""Live 部分：状态机、端口选择、HTTP 服务。

三条新手友好的硬要求写在这一层：
- 灯只有三档，文案只有一种人话写法，不出现 traceback
- 端口被占自动顺延，不甩错误给用户
- 页面永远有东西可看：接口出错也返回结构化 JSON，不是 500 白页
"""
from __future__ import annotations


import errno
import json
import socket
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

INTERVAL_MS = 4 * 60 * 60 * 1000          # 4h
STALE_TOLERANCE_MS = 6 * 60 * 1000        # 收盘到落库之间的正常延迟余量

GREEN, YELLOW, RED = "green", "yellow", "red"


def _clean(err):
    """去掉句末标点，好接后续短语，避免出现"重试。，120 秒后再试"。"""
    return err.rstrip("。．. ").rstrip()


def human_age(ms):
    minutes = max(0, int(ms // 60000))
    if minutes < 60:
        return f"{minutes} 分钟"
    hours = minutes / 60
    if hours < 48:
        return f"{hours:.1f} 小时"
    return f"{hours / 24:.1f} 天"


def evaluate_status(feed_state, last_bar_ts, now_ms, feed_error="", next_retry_s=0,
                    heartbeat_at=None, interval_ms=INTERVAL_MS, stale_tolerance_ms=STALE_TOLERANCE_MS):
    """把"行情状态 + 最后一根 K 线时间"翻译成页面能直接用的三档状态。

    绿：数据新鲜且最近一次拉取成功
    黄：进程活着，但数据超期或拉取失败（页面文案统一走这里）
    红：这里不返回 —— 红是"进程已停/页面连不上接口"，由前端判定
    """
    heartbeat_at = heartbeat_at if heartbeat_at is not None else now_ms
    if last_bar_ts is None:
        # 一个数据都还没拿到：如果这次是拉取失败，必须把真实原因说出来，
        # 不能一直挂"正在第一次下载"让人干等（首次启动断网就是这种情况）。
        if feed_error:
            state = "offline" if feed_state == "offline" else "retrying"
            message = _clean(feed_error)
            if next_retry_s:
                message += f"，{int(next_retry_s)} 秒后再试"
        else:
            state = feed_state if feed_state in ("ok", "retrying", "offline") else "offline"
            message = "还没拿到任何行情数据，正在第一次下载（首次启动大约需要几秒到一分钟）。"
            if next_retry_s:
                message += f"，{int(next_retry_s)} 秒后再试"
        return {
            "state": state, "light": YELLOW, "fresh": False, "message": message,
            "last_bar_ts": None, "stale_minutes": None, "next_retry_s": int(next_retry_s),
            "heartbeat_at": int(heartbeat_at),
        }

    # last_bar_ts 是"开盘时间"，一根 4h K 线的收盘时间是 开盘 + 4h。
    # 数据是否新鲜，要看"离最后一根收盘过了多久"，否则每次都在最后一小时误报黄灯。
    last_close_ts = int(last_bar_ts) + interval_ms
    stale_ms = max(0, now_ms - last_close_ts)
    fresh = stale_ms <= interval_ms + stale_tolerance_ms and feed_state == "ok"

    if fresh:
        return {
            "state": "ok", "light": GREEN, "fresh": True, "message": "",
            "last_bar_ts": int(last_bar_ts),
            "stale_minutes": round(stale_ms / 60000, 1), "next_retry_s": 0,
            "heartbeat_at": int(heartbeat_at),
        }

    if feed_error:
        message = _clean(feed_error) + f"（最后一次数据 {human_age(stale_ms)}前）"
    else:
        message = f"行情断了，正在重试，最后一次数据 {human_age(stale_ms)}前"
    if next_retry_s:
        message += f"，{int(next_retry_s)} 秒后再试"

    return {
        "state": feed_state if feed_state in ("ok", "retrying", "offline") else "retrying",
        "light": YELLOW, "fresh": False, "message": message,
        "last_bar_ts": int(last_bar_ts),
        "stale_minutes": round(stale_ms / 60000, 1), "next_retry_s": int(next_retry_s),
        "heartbeat_at": int(heartbeat_at),
    }


def port_is_free(host, port):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((host, port))
        except OSError:
            return False
    return True


def pick_port(host="127.0.0.1", start=8080, tries=20):
    """从 start 开始找一个能用的端口。全被占就返回 None（上层给人话提示）。"""
    for port in range(start, start + tries):
        if port_is_free(host, port):
            return port
    return None


def _no_const(name):
    """json.loads 默认接受 NaN / Infinity。判断里出现它们就不是数字，直接拒。"""
    raise ValueError("%s 不是合法 JSON 数字" % name)


class LiveServer:
    """把 status / state / 页面 三个路由架在一个 ThreadingHTTPServer 上。"""

    def __init__(self, host="127.0.0.1", port=8080, status_fn=None, state_fn=None,
                 page_fn=None, symbols_fn=None, set_symbols_fn=None,
                 activity_fn=None, brain_context_fn=None, brain_decision_fn=None,
                 settings_fn=None, set_settings_fn=None, cycle_fn=None,
                 policy_fn=None, set_policy_fn=None, dryrun_fn=None,
                 light_fn=None, rules_fn=None,
                 manual_fn=None, trade_fn=None, log=print):
        self.host = host
        self.port = port
        self.status_fn = status_fn or (lambda: {})
        self.state_fn = state_fn or (lambda: {})
        self.page_fn = page_fn or (lambda: "<h1>TradeLoupe</h1>")
        self.symbols_fn = symbols_fn or (lambda: {"error": "这个版本不支持改标的"})
        self.set_symbols_fn = set_symbols_fn or (lambda body: (
            400, {"error": "这个版本不支持改标的", "hint": "用 python3 run.py 启动后再试"}))
        # /api/activity：轻量、只读内存，页面 1~2 秒轮询一次靠它
        self.activity_fn = activity_fn or (lambda limit=80, since=0: {
            "events": [], "cycles": 0, "hint": "这个版本没有活动流"})
        # 大脑（Brain）：长驻 agent 主动来取这一拍要它判断什么、再把判断交回来
        self.brain_context_fn = brain_context_fn or (lambda: {
            "pending": False, "hint": "这个版本没接外部大脑，用 --brain-cmd 启动"})
        self.brain_decision_fn = brain_decision_fn or (lambda body: (
            400, {"error": "这个版本没接外部大脑", "hint": "用 --brain-cmd 启动后再试"}))
        # 大脑设置：页面里配供应商 / 模型 / key。响应永远不含 key 原文（见 settings.public）
        # /api/cycle：一拍一档（最近 12 拍，内存）。页面「这一拍」只读这个。
        self.cycle_fn = cycle_fn or (lambda bar_ts=None, symbol=None: {
            "found": False, "symbols": [],
            "notes": ["这个版本没有一拍一档（用 python3 run.py 启动后再试）"]})
        # /api/light：5 秒轮询的轻量形状（不带标的明细、不带原文）
        self.light_fn = light_fn or (lambda: {"hint": "这个版本没有轻量轮询"})
        # /api/rules：规则手册（只读，数字全部来自 policy / costs / 策略声明）
        self.rules_fn = rules_fn or (lambda: {
            "hint": "这个版本没有规则手册（用 python3 run.py 启动后再试）"})
        # 手动控制（v1.20）：GET /api/manual 读状态；POST /api/trade/<action> 写动作。
        # 只有 pause / resume（v1.20a）；close / preview 在 b 批接上时复用同一个 trade_fn。
        self.manual_fn = manual_fn or (lambda: {
            "paused": False, "since": None, "events": [],
            "hint": "这个版本没有手动控制（用 python3 run.py 启动后再试）"})
        self.trade_fn = trade_fn or (lambda body, action=None: (
            501, {"ok": False, "error": "这个实例不能手动下单", "hint": "重启 run.py 再试"}))
        # 风控参数（v1.19 D）：GET 只读，POST 保存。和上面「大脑设置」是两回事：
        # 那个改的是供应商/key，这个改的是账户级风控参数（换不换账本由参数自己说）。
        self.policy_fn = policy_fn or (lambda: (
            200, {"ok": False, "error": "这个实例没接参数读写", "hint": "重启 run.py 再试"}))
        self.set_policy_fn = set_policy_fn or (lambda body: (
            501, {"ok": False, "error": "这个实例还不能改参数", "hint": "重启 run.py 再试"}))
        # 试问一拍（v1.19 F）：只问一次，不下单、不动账、不占 run_id
        self.dryrun_fn = dryrun_fn or (lambda: (
            501, {"ok": False, "error": "这个实例不能试问一拍", "hint": "重启 run.py 再试"}))
        self.settings_fn = settings_fn or (lambda: (
            200, {"brain": {"kind": "builtin"}, "effective": None,
                  "restart_required": False,
                  "hint": "这个版本不支持在页面里配置大脑"}))
        self.set_settings_fn = set_settings_fn or (lambda body: (
            400, {"error": "这个版本不支持在页面里配置大脑",
                  "hint": "用 python3 run.py 启动后再试"}))
        self.log = log
        self.httpd = None
        self.thread = None

    # ---- 生命周期 ----
    def start(self):
        server = self

        class Handler(BaseHTTPRequestHandler):
            server_version = "TradeLoupe/1.2"

            def log_message(self, fmt, *args):  # 静默默认日志，避免刷屏
                return

            def _send(self, code, body, ctype):
                data = body.encode("utf-8") if isinstance(body, str) else body
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                try:
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def _json(self, code, obj):
                # state_fn 可能已经返回序列化好的字符串（缓存好的大 JSON），别再包一层引号
                body = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False)
                self._send(code, body, "application/json; charset=utf-8")

            def do_GET(self):
                path = self.path.split("?")[0].rstrip("/") or "/"
                try:
                    if path == "/":
                        self._send(200, server.page_fn(), "text/html; charset=utf-8")
                    elif path == "/api/status":
                        self._json(200, server.status_fn())
                    elif path == "/api/state":
                        self._json(200, server.state_fn())
                    elif path == "/api/symbols":
                        self._json(200, server.symbols_fn())
                    elif path == "/api/activity":
                        q = self.path.split("?", 1)[1] if "?" in self.path else ""
                        limit, since = 80, 0
                        for part in q.split("&"):
                            if "=" not in part:
                                continue
                            k, v = part.split("=", 1)
                            try:
                                if k == "limit":
                                    limit = max(1, min(200, int(v)))
                                elif k == "since":
                                    since = max(0, int(v))
                            except ValueError:
                                pass
                        self._json(200, server.activity_fn(limit=limit, since=since))
                    elif path == "/api/cycle":
                        q = self.path.split("?", 1)[1] if "?" in self.path else ""
                        bar_ts, symbol = None, None
                        for part in q.split("&"):
                            if "=" not in part:
                                continue
                            k, v = part.split("=", 1)
                            k = k.strip()
                            v = urllib.parse.unquote(v.strip())
                            if k == "bar_ts":
                                try:
                                    bar_ts = int(v)
                                except ValueError:
                                    bar_ts = None       # 乱给就当没给（回最新一拍）
                            elif k == "symbol" and v:
                                symbol = v
                        self._json(200, server.cycle_fn(bar_ts=bar_ts, symbol=symbol))
                    elif path == "/api/light":
                        self._json(200, server.light_fn())
                    elif path == "/api/rules":
                        self._json(200, server.rules_fn())
                    elif path == "/api/manual":
                        self._json(200, server.manual_fn())
                    elif path == "/api/policy":
                        code, obj = server.policy_fn()
                        self._json(code, obj)
                    elif path == "/api/brain/context":
                        self._json(200, server.brain_context_fn())
                    elif path == "/api/settings":
                        code, obj = server.settings_fn()
                        self._json(code, obj)
                    elif path == "/favicon.ico":
                        self._send(204, b"", "image/x-icon")
                    else:
                        self._json(404, {"error": "没有这个地址",
                                         "hint": ("首页是 /，接口是 /api/status、/api/state、"
                                     "/api/cycle、/api/light、/api/rules、/api/policy、"
                                     "/api/manual、/api/activity、/api/symbols、"
                                     "/api/brain/context；手动控制是 POST /api/trade/"
                                     "pause|resume（close / preview 在 v1.20b 接上）")})
                except Exception as exc:  # 任何内部错误都翻译成人话，绝不给白页
                    self._json(500, {"error": "页面这里出了点问题", "detail": f"{type(exc).__name__}",
                                     "hint": "数据没丢，重启 python3 run.py 通常就好"})

            def do_POST(self):
                path = self.path.split("?")[0].rstrip("/") or "/"
                try:
                    if path not in ("/api/symbols", "/api/brain/decision",
                                    "/api/settings", "/api/policy",
                                    "/api/brain/dryrun",
                                    "/api/trade/pause", "/api/trade/resume",
                                    "/api/trade/close", "/api/trade/preview"):
                        self._json(404, {"error": "没有这个地址",
                                         "hint": ("只有 POST /api/symbols、"
                                                  "POST /api/brain/decision、POST /api/settings、"
                                                  "POST /api/policy、POST /api/brain/dryrun "
                                                  "和 POST /api/trade/pause|resume|close|preview")})
                        return
                    # 只收 JSON：text/plain 这类"简单请求"不触发预检，任何网页都能跨站
                    # 打到 127.0.0.1 改本机列表；要求 application/json 会先发预检，挡在外面。
                    ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                    if ctype != "application/json":
                        self._json(415, {
                            "error": "只接受 JSON 格式的请求",
                            "hint": ("页面自己发的就是 JSON，不用管这条；用命令行试的话加 "
                                     "-H 'Content-Type: application/json'。原来的列表没动。"),
                        })
                        return
                    try:
                        length = int(self.headers.get("Content-Length") or 0)
                    except (TypeError, ValueError):
                        length = 0
                    cap = 64 * 1024
                    if length > cap:
                        # 判断是一张表，不是一批数据。8 个标的 × 每条几百字，64KB 绰绰有余；
                        # 放开到几 MB 只是给"往本地端口灌垃圾"留口子。
                        self._json(413, {"error": "发上来的内容太大了",
                                         "hint": "标的列表最多 8 个；一次判断别超过 64KB"})
                        return
                    raw = self.rfile.read(length) if length > 0 else b""
                    try:
                        body = json.loads(raw.decode("utf-8") or "{}",
                                          parse_constant=_no_const)
                    except (UnicodeDecodeError, ValueError):
                        self._json(400, {"error": "发上来的内容看不懂",
                                         "hint": "刷新页面再试一次；如果一直这样，重启 python3 run.py"})
                        return
                    if path == "/api/brain/dryrun":
                        # 试问不带参数：它问的就是"刚才那一拍"，body 只用来占位
                        code, obj = server.dryrun_fn()
                        self._json(code, obj)
                        return
                    if path.startswith("/api/trade/"):
                        # 手动动作（v1.20a：pause / resume）：body 目前不用，但守卫照旧 ——
                        # 只收 JSON 是为了挡住跨站网页偷偷打本机端口。
                        code, obj = server.trade_fn(body, action=path.rsplit("/", 1)[-1])
                        self._json(code, obj)
                        return
                    if path == "/api/brain/decision":
                        fn = server.brain_decision_fn
                    elif path == "/api/settings":
                        fn = server.set_settings_fn
                    elif path == "/api/policy":
                        fn = server.set_policy_fn
                    else:
                        fn = server.set_symbols_fn
                    code, obj = fn(body)
                    self._json(code, obj)
                except Exception as exc:
                    self._json(500, {"error": "这个操作出了点问题", "detail": f"{type(exc).__name__}",
                                     "hint": "原来的设置没动，刷新页面再试一次"})

        self.httpd = ThreadingHTTPServer((self.host, self.port), Handler)
        if self.port == 0:            # 测试用：让系统分配一个空闲端口
            self.port = self.httpd.server_address[1]
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        return self

    @property
    def url(self):
        return f"http://{self.host}:{self.port}/"

    def stop(self):
        if self.httpd:
            self.httpd.shutdown()
            self.httpd.server_close()
            self.httpd = None


def bind_or_explain(host="127.0.0.1", start=8080, tries=20, log=print):
    """返回 (port, warning)。找不到端口时返回 (None, 人话)。"""
    port = pick_port(host, start, tries)
    if port is None:
        return None, (f"从 {start} 到 {start + tries - 1} 的端口都被占用了。\n"
                      f"换个端口再试：python3 run.py --port 9000")
    if port != start:
        log(f"端口 {start} 已被占用，自动改用 {port}。")
    return port, ""
