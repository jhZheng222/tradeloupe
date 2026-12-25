"""最小 CDP 客户端（只用标准库）：给 TradeLoupe 做真手机宽度体检。

headless Chrome 的 --window-size 有 485px 下限，测不了 390 宽；这里用
Emulation.setDeviceMetricsOverride 真把视口设成手机宽度，再截图 + 量溢出。

用法：
    /usr/bin/python3 scripts/page_probe.py --url http://127.0.0.1:18099/ \
        --widths 390,430,768,1024,1280,1500 --out /tmp/probe
输出：每个宽度一张 png + 一行 JSON（横向溢出、console 报错、坏文本）。
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import socket
import struct
import subprocess
import sys
import time
import urllib.request

CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
PORT = 9333


class WS:
    def __init__(self, url):
        _, rest = url.split("://", 1)
        hostport, path = rest.split("/", 1)
        host, port = hostport.split(":")
        self.sock = socket.create_connection((host, int(port)), timeout=30)
        key = base64.b64encode(os.urandom(16)).decode()
        req = ("GET /%s HTTP/1.1\r\nHost: %s:%s\r\nUpgrade: websocket\r\n"
               "Connection: Upgrade\r\nSec-WebSocket-Key: %s\r\n"
               "Sec-WebSocket-Version: 13\r\n\r\n" % (path, host, port, key))
        self.sock.sendall(req.encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            buf += self.sock.recv(4096)
        if b"101" not in buf.split(b"\r\n")[0]:
            raise RuntimeError("websocket 握手失败: %r" % buf[:120])

    def send(self, obj):
        data = json.dumps(obj).encode()
        header = bytearray([0x81])
        n = len(data)
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header += struct.pack(">H", n)
        else:
            header.append(0x80 | 127)
            header += struct.pack(">Q", n)
        mask = os.urandom(4)
        header += mask
        self.sock.sendall(bytes(header) + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def _read(self, n):
        out = b""
        while len(out) < n:
            chunk = self.sock.recv(n - len(out))
            if not chunk:
                raise ConnectionError("连接断了")
            out += chunk
        return out

    def recv(self):
        payload = b""
        while True:
            b1, b2 = self._read(2)
            fin, opcode = b1 & 0x80, b1 & 0x0F
            n = b2 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._read(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._read(8))[0]
            payload += self._read(n)
            if fin:
                break
        if opcode == 9:                      # ping
            return self.recv()
        return json.loads(payload.decode())


class Page:
    def __init__(self, url, width, height=1000):
        self.ws = WS(url)
        self.id = 0
        self.call("Page.enable")
        self.call("Runtime.enable")
        self.call("Log.enable")
        self.call("Emulation.setDeviceMetricsOverride", width=width, height=height,
                  deviceScaleFactor=1, mobile=False)

    def call(self, method, **params):
        self.id += 1
        self.ws.send({"id": self.id, "method": method, "params": params})
        while True:
            msg = self.ws.recv()
            if msg.get("id") == self.id:
                if "error" in msg:
                    raise RuntimeError("%s: %s" % (method, msg["error"]))
                return msg.get("result", {})

    def goto(self, url, settle=2.5):
        self.call("Page.navigate", url=url)
        time.sleep(settle)

    def js(self, expr):
        r = self.call("Runtime.evaluate", expression=expr, returnByValue=True,
                      awaitPromise=True)
        return r.get("result", {}).get("value")

    def shot(self, path):
        r = self.call("Page.captureScreenshot", format="png", captureBeyondViewport=False)
        with open(path, "wb") as fh:
            fh.write(base64.b64decode(r["data"]))

    def close(self):
        try:
            self.ws.sock.close()
        except OSError:
            pass


PROBE_JS = r"""
(function(){
  const W = document.documentElement.clientWidth;
  const bad = [];
  // 只报"真的把页面撑出滚动条"的元素：祖先已经 overflow:hidden/auto 的算正常裁切
  function clipped(el){
    let p = el.parentElement;
    while(p && p !== document.documentElement){
      const st = getComputedStyle(p);
      if(/(hidden|auto|scroll|clip)/.test(st.overflowX)) return true;
      p = p.parentElement;
    }
    return false;
  }
  document.querySelectorAll('*').forEach(function(el){
    const r = el.getBoundingClientRect();
    // 表宽 > 视口是正常的（它自己横滑），只要祖先能裁切就不算页面溢出
    if((r.width > W + 1 || r.right > W + 1) && !clipped(el)){
      bad.push(el.tagName + '#' + (el.id||'-') + '.' + String(el.className||'').slice(0,26)
               + ' w=' + Math.round(r.width) + ' right=' + Math.round(r.right));
    }
  });
  const text = document.body ? document.body.innerText : '';
  const junk = (text.match(/NaN|Infinity|undefined|null/g) || []);
  return JSON.stringify({
    vw: W, scrollW: document.documentElement.scrollWidth,
    overflow: bad.slice(0, 10), overflowN: bad.length,
    junk: junk.slice(0, 6),
    money: (function(){
      const g = function(id){ const el = document.getElementById(id); return el ? el.textContent.trim() : null; };
      return {net: g('topBalance'), cash: g('topCash'), pos: g('topPos'),
              float: g('topFloat'), real: g('topReal')};
    })(),
    moneyVisible: (function(){
      const el = document.getElementById('topBalance');
      if(!el) return false;
      const r = el.getBoundingClientRect();
      return r.top >= 0 && r.bottom <= window.innerHeight && r.width > 0;
    })()
  });
})()
"""

# 粘顶顶栏判据：滚到 1500px 后，视口中心点下最上层的东西不能还是 header.top。
# 窄屏 header 会折成一整屏（390 宽实测 866px），只要还 sticky，正文就永远被盖着 ——
# 溢出量不出来，只有"点一下中心是谁"能抓住。
OCCLUDE_JS = """
(async function(){
  const W = document.documentElement.clientWidth;
  const H = window.innerHeight;
  window.scrollTo(0, 1500);
  /* 滚完要让 scroll 事件跑一拍再量：粘顶顶栏会按滚动状态收成只有资金条 */
  await new Promise(r => requestAnimationFrame(() => setTimeout(r, 150)));
  const y = Math.round(H / 2), x = Math.round(W / 2);
  const hit = document.elementFromPoint(x, y);
  const hdr = document.querySelector('header.top');
  const inHeader = !!(hit && hdr && hdr.contains(hit));
  const hdrH = hdr ? Math.round(hdr.getBoundingClientRect().height) : 0;
  const sticky = hdr ? getComputedStyle(hdr).position === 'sticky' : false;
  const money = document.querySelector('.money');
  const moneyH = money ? Math.round(money.getBoundingClientRect().height) : 0;
  const scrolled = Math.round(window.scrollY);
  const collapsed = document.body.classList.contains('scrolled');
  window.scrollTo(0, 0);
  return JSON.stringify({
    scrolled: scrolled, headerH: hdrH, headerSticky: sticky,
    moneyH: moneyH, headerCollapsed: collapsed,
    centerHit: hit ? (hit.tagName + '#' + (hit.id || '-') + '.' + String(hit.className||'').slice(0,24)) : null,
    occluded: inHeader && scrolled > 0
  });
})()
"""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:18099/")
    ap.add_argument("--widths", default="390,430,768,1024,1280,1500")
    ap.add_argument("--out", default="/tmp/page_probe")
    ap.add_argument("--height", type=int, default=1000)
    args = ap.parse_args()

    proc = subprocess.Popen([CHROME, "--headless=new", "--disable-gpu",
                             "--remote-debugging-port=%d" % PORT,
                             "--user-data-dir=/tmp/cdp-profile", "about:blank"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        target = None
        for _ in range(40):
            try:
                with urllib.request.urlopen("http://127.0.0.1:%d/json" % PORT, timeout=1) as fh:
                    for t in json.load(fh):
                        if t.get("type") == "page":
                            target = t["webSocketDebuggerUrl"]
                            break
                if target:
                    break
            except Exception:
                pass
            time.sleep(0.25)
        if not target:
            print("拿不到调试目标", file=sys.stderr)
            return 2

        rows = []
        for w in [int(x) for x in args.widths.split(",")]:
            pg = Page(target, w, args.height)
            pg.goto(args.url)
            info = json.loads(pg.js(PROBE_JS) or "{}")
            info.update(json.loads(pg.js(OCCLUDE_JS) or "{}"))
            png = "%s_%d.png" % (args.out, w)
            pg.shot(png)
            info["width"] = w
            info["png"] = png
            rows.append(info)
            pg.close()
            print(json.dumps(info, ensure_ascii=False))

        bad = [r["width"] for r in rows
               if r.get("overflowN") or r.get("junk") or r.get("occluded")
               or (r.get("headerSticky") and (r.get("headerH") or 0) > 200)]
        print("---")
        print("有问题的宽度：%s" % (bad or "无"))
        for r in rows:
            if r.get("occluded"):
                print("  %s 宽：粘顶顶栏盖住视口中心（header %spx，中心命中 %s）"
                      % (r["width"], r.get("headerH"), r.get("centerHit")))
        return 0 if not bad else 1
    finally:
        proc.terminate()


if __name__ == "__main__":
    sys.exit(main())
