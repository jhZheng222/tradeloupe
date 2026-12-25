"""可选的 HTTP 代理：让这台机器走本机 Clash 之类的代理去取行情。

为什么需要它：Binance 对"受限地区"返回 HTTP 451（不是网络不通）。这台机器
直连出来的出口 IP 在受限地区时，只有换出口才能拿到 `api.binance.com`；
但 `data-api.binance.vision`（只读行情）通常直连就能用，所以代理是**可选**的。

三条红线：
- 只影响"出网请求"，不碰任何账目、不碰撮合；
- 日志和 `/api/status` 只说 `host:port`，**绝不打印带账号密码的代理 URL**；
- 没配代理就完全走原来的直连路径（行为零变化）。

配置优先级：命令行 `--proxy` > 环境变量 `TL_PROXY` > `data/proxy.json`
（`{"http": "http://127.0.0.1:7897"}`）。

**故意不读 `HTTPS_PROXY` / `ALL_PROXY`**：那类变量常常是别的工具（IDE、安装器、系统代理）
留下的，静默改掉出网路由之后，出了问题极难查；这一版只认自己名下那一个 `TL_PROXY`。

注意：代理**不会**让程序去交易所下单 —— 这一版仍然只做纸面模拟。
"""
from __future__ import annotations

import base64
import json
import os
import socket
import urllib.parse
import urllib.request

CONFIG_PATH = "data/proxy.json"
ENV_KEYS = ("TL_PROXY",)          # 只认自己名下的变量，见上面的说明
DEFAULT_TIMEOUT = 8.0

_proxy = None          # 当前生效的代理 URL（字符串）或 None


def normalize(value):
    """把用户写的各种形式收敛成 `scheme://[user:pw@]host:port`；空/关闭返回 None。

    带 `user:pw@` 的会**保留**（有些本机代理面板会要求认证）：REST 交给 urllib 的
    ProxyHandler，WebSocket 隧道用 `_auth_header` 自己加 Proxy-Authorization。
    但对外只有 `describe()`，永远只吐 host:port，凭证不出函数。
    """
    if value is None:
        return None
    v = str(value).strip()
    if not v or v.lower() in ("off", "none", "no", "0", "false", "-"):
        return None
    if "://" not in v:
        # 最常见的手写形式：127.0.0.1:7897
        v = "http://" + v
    parts = urllib.parse.urlsplit(v)
    if parts.scheme == "https":
        # 到代理这一跳是明文 HTTP（CONNECT 隧道也是明文的），说 https 就是骗人：
        # 目标站是 https、隧道里是 TLS，但"你到代理"这一段没有 TLS。不假装支持。
        raise ValueError("不支持 https:// 代理：本程序到代理这一段是明文 HTTP CONNECT，"
                         "请写 http://host:port（到 Binance 的那一段仍然是 TLS），收到 %s"
                         % _safe(v))
    if parts.scheme != "http":
        # socks5 需要额外实现握手，这一版不假装支持
        raise ValueError("只支持 http 代理，收到 %r" % _safe(v))
    if not parts.hostname or not parts.port:
        raise ValueError("代理要带端口，例如 http://127.0.0.1:7897，收到 %r" % _safe(v))
    if parts.username:
        # urlsplit 拆出来的用户名/密码已经解码过，重拼必须重新编码：
        # 否则密码里带 @ / : 会把 URL 拆成完全另一个意思（而且不报错）。
        user = urllib.parse.quote(urllib.parse.unquote(parts.username), safe="")
        if parts.password is None:
            userinfo = user
        else:
            userinfo = "%s:%s" % (user, urllib.parse.quote(
                urllib.parse.unquote(parts.password), safe=""))
        return "%s://%s@%s:%d" % (parts.scheme, userinfo, parts.hostname, parts.port)
    return "%s://%s:%d" % (parts.scheme, parts.hostname, parts.port)


def _safe(url):
    """报错时也只用 host:port —— 报错信息会打到终端和日志，密码绝不能跟着走。"""
    try:
        parts = urllib.parse.urlsplit(url)
        if parts.hostname:
            return "%s://%s:%s" % (parts.scheme or "http", parts.hostname, parts.port or "?")
    except ValueError:
        pass
    return "(看不懂的代理写法)"


def describe(url):
    """给日志和页面看的写法：只说 host:port，账号密码一律不出现。"""
    if not url:
        return None
    parts = urllib.parse.urlsplit(url)
    return "%s:%d" % (parts.hostname, parts.port or 0)


# 系统里那些"别人的"代理变量：我们不读，但启动时提醒一句，省得再猜。
AMBIENT_KEYS = ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy",
                "ALL_PROXY", "all_proxy")


def ambient_env():
    """返回当前存在但**没有**被采用的系统代理变量名（只出变量名，绝不出值）。"""
    return [k for k in AMBIENT_KEYS if os.environ.get(k)]


def from_env():
    for key in ENV_KEYS:
        val = os.environ.get(key)
        if val:
            try:
                one = normalize(val)
            except ValueError:
                continue
            if one:
                return one
    return None


def from_file(path=CONFIG_PATH):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            obj = json.load(fh)
    except (OSError, ValueError):
        return None
    if isinstance(obj, str):
        raw = obj
    elif isinstance(obj, dict):
        raw = obj.get("http") or obj.get("proxy") or obj.get("url")
    else:
        return None
    try:
        return normalize(raw)
    except ValueError:
        return None


def env_raw():
    """环境变量里写的原话（没写返回 None）。off 也算"写了"。"""
    for key in ENV_KEYS:
        val = os.environ.get(key)
        if val is not None and val.strip():
            return val
    return None


def resolve(explicit=None, config_path=CONFIG_PATH):
    """命令行 > 环境变量 > 配置文件。都不给就是直连（None）。

    "写了 off" 和 "没写" 不是一回事：`TL_PROXY=off` 是用户明确要求直连，
    这时候绝不能再回头去读 data/proxy.json —— 否则"我明明关了它却还在走代理"。
    """
    if explicit is not None and str(explicit).strip():
        return normalize(explicit)
    raw = env_raw()
    if raw is not None:
        return normalize(raw)
    return from_file(config_path)


def configure(value=None, config_path=CONFIG_PATH):
    """设置进程内全局代理，返回生效的 URL（None = 直连）。给 run.py 启动时调。"""
    global _proxy
    _proxy = resolve(value, config_path)
    return _proxy


def current():
    return _proxy


def _auth_header(url):
    parts = urllib.parse.urlsplit(url)
    if not parts.username:
        return {}
    raw = "%s:%s" % (urllib.parse.unquote(parts.username),
                     urllib.parse.unquote(parts.password or ""))
    return {"Proxy-Authorization": "Basic " + base64.b64encode(raw.encode()).decode()}


def opener(url=None, timeout=DEFAULT_TIMEOUT):
    """带代理的 urllib opener；url 为空就是直连（和以前完全一样）。"""
    handlers = []
    if url:
        handlers.append(urllib.request.ProxyHandler({"http": url, "https": url}))
    else:
        handlers.append(urllib.request.ProxyHandler({}))   # 忽略系统代理变量，行为可控
    return urllib.request.build_opener(*handlers, urllib.request.HTTPSHandler())


def get_json(url, timeout=DEFAULT_TIMEOUT, headers=None):
    """GET 一个 JSON。走全局代理（如果配了）。失败就抛，让调用方按原逻辑处理。"""
    req = urllib.request.Request(url, headers=headers or {"User-Agent": "tradeloupe/paper"})
    with opener(_proxy, timeout).open(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def connect_tunnel(host, port, timeout=DEFAULT_TIMEOUT, url=None):
    """给 WebSocket 用：先向代理发 CONNECT 打隧道，再把裸 socket 交回去。"""
    proxy_url = url or _proxy
    if not proxy_url:
        return socket.create_connection((host, port), timeout=timeout)
    parts = urllib.parse.urlsplit(proxy_url)
    sock = socket.create_connection((parts.hostname, parts.port or 80), timeout=timeout)
    target = "%s:%d" % (host, port)
    lines = ["CONNECT %s HTTP/1.1" % target, "Host: %s" % target]
    for k, v in _auth_header(proxy_url).items():
        lines.append("%s: %s" % (k, v))
    sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            sock.close()
            raise OSError("代理在 CONNECT 阶段关掉了连接")
        buf += chunk
        if len(buf) > 65536:
            sock.close()
            raise OSError("代理 CONNECT 响应异常")
    status = buf.split(b"\r\n", 1)[0].decode("latin-1", "replace")
    if " 200 " not in status + " ":
        sock.close()
        raise OSError("代理拒绝打隧道：%s" % status.strip())
    rest = buf.split(b"\r\n\r\n", 1)[1]
    if rest:
        # CONNECT 成功后代理不该再发数据；真发了说明对端协议不对，直接不认
        sock.close()
        raise OSError("代理 CONNECT 之后还有多余字节")
    return sock
