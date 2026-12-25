#!/usr/bin/env python3
"""看这台机器到底能不能连 Binance：直连一次、走代理一次，把结论摊开。

为什么要有它：Binance 对"受限地区"回的是 HTTP **451**，不是网络不通。
451 只能靠换出口解决，改代码没用。所以排查第一步永远是：

    /usr/bin/python3 scripts/check_endpoints.py
    /usr/bin/python3 scripts/check_endpoints.py --proxy http://127.0.0.1:7897

输出三段：
1. 每条线现在是通的 / 被地区拒了 / 连不上；
2. 出口 IP 和它登记的国家（判断"换没换出口"）；
3. 给结论的一句话：能用哪条线、还要不要换节点。

发的东西全在这里，没有别的：对上面三个 Binance 路径各发一次 GET（ping / 根路径，只为看
能不能连到），再加一次出口 IP 查询（api.ipify.org，失败才退到 ip-api.com）。
不带任何 key、不带签名、不下单、不改任何本机状态。出口查询会把你当前出口 IP 打到屏幕上 ——
它本来就是这个脚本要回答的问题。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from tradeloupe import proxy  # noqa: E402

ENDPOINTS = [
    ("K 线（现用）", "https://data-api.binance.vision/api/v3/ping"),
    ("实时流域名", "https://data-stream.binance.vision/"),          # 握手会 404，但能证明可达
    ("主站 api.binance.com", "https://api.binance.com/api/v3/ping"),
    ("测试网 testnet", "https://testnet.binance.vision/api/v3/ping"),
]


def probe(url, proxy_url, timeout=10):
    """返回 (结论, 细节)。结论只有三种：ok / region / down。"""
    op = proxy.opener(proxy_url, timeout)
    req = urllib.request.Request(url, headers={"User-Agent": "tradeloupe/check"})
    try:
        with op.open(req, timeout=timeout) as resp:
            code = resp.status
            resp.read(200)
    except urllib.error.HTTPError as exc:
        code = exc.code
        body = ""
        try:
            body = exc.read(200).decode("utf-8", "replace")
        except Exception:
            pass
        if code == 451:
            return "region", "451 地区受限（换出口才有用，不是网络问题）"
        if code in (403, 404):
            # 域名可达就够了：404 说明 TLS+HTTP 都通了
            return "ok", "%d 可达（这个路径本来就没有内容）" % code
        return "down", "%d %s" % (code, body[:80].replace("\n", " "))
    except Exception as exc:                     # noqa: BLE001 - 排查脚本，什么都得兜住
        return "down", "%s: %s" % (type(exc).__name__, exc)
    if code == 200:
        return "ok", "200 正常"
    return "down", "HTTP %d" % code


def exit_ip(proxy_url, timeout=12):
    """出口 IP + 国家。判断换没换出口就看这一行。"""
    for url, keys in (("https://api.ipify.org", ("ip",)),
                      ("http://ip-api.com/json/?fields=query,country,countryCode",
                       ("country", "countryCode", "query"))):
        try:
            op = proxy.opener(proxy_url, timeout)
            with op.open(urllib.request.Request(url, headers={"User-Agent": "tradeloupe/check"}),
                         timeout=timeout) as resp:
                text = resp.read(400).decode("utf-8", "replace").strip()
        except Exception:
            continue
        if url.endswith("ipify.org"):
            ip = text
            return ip, ""
        try:
            obj = json.loads(text)
        except ValueError:
            continue
        return obj.get("query") or "?", "%s (%s)" % (obj.get("country"), obj.get("countryCode"))
    return None, ""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--proxy", default=None,
                    help="例如 http://127.0.0.1:7897；不填则直连（不读环境变量，排查要干净）")
    args = ap.parse_args()

    proxy_url = None
    if args.proxy:
        proxy_url = proxy.normalize(args.proxy)

    mode = ("经代理 " + proxy.describe(proxy_url)) if proxy_url else "直连"
    print("=" * 62)
    print("Binance 连通性体检 · %s" % mode)
    print("=" * 62)

    ip, where = exit_ip(proxy_url)
    print("出口 IP：%s %s" % (ip or "拿不到", where))
    print("")

    results = []
    for name, url in ENDPOINTS:
        verdict, detail = probe(url, proxy_url)
        results.append((name, verdict, detail))
        mark = {"ok": "✓ 通", "region": "✗ 地区受限", "down": "✗ 连不上"}[verdict]
        print("%-22s %-10s %s" % (name, mark, detail))

    print("")
    by_name = {n: v for n, v, _ in results}
    kline_ok = by_name["K 线（现用）"] == "ok"
    main_ok = by_name["主站 api.binance.com"] == "ok"
    testnet_ok = by_name["测试网 testnet"] == "ok"
    if main_ok or testnet_ok:
        print("结论：这台机器能到主站/测试网 —— 想让程序用上，启动时加 --proxy（如果是靠代理才通的）。")
    elif kline_ok:
        print("结论：只有公开行情线通。程序照常跑（纸面模拟），真单/测试网还是发不出去。")
        print("      451 是地区判定：把 Clash 节点换到不受限地区（如日本/新加坡）再跑一次这条命令。")
    else:
        print("结论：连公开行情线都不通 —— 先看网络本身（DNS / 代理端口对不对）。")
    return 0 if kline_ok else 1


if __name__ == "__main__":
    sys.exit(main())
