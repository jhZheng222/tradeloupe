#!/usr/bin/env python3
"""TradeLoupe · 一条命令跑起来。

    python3 run.py

它做四件事：
  1. 建/打开本地 SQLite（data/tradeloupe.db）
  2. 按缺口补 4h K 线（只用已收盘的那根，可断点续传、不重复）
  3. 每 60 秒问一次行情，算一次纸面账（不接真钱，不发任何交易请求）
  4. 在 127.0.0.1 上起页面，端口被占就自动顺延

只用 Python 标准库。没有 Docker、没有 pip install、没有 API Key。
"""

from __future__ import annotations

import argparse
import os
import sys
import threading
import time
from datetime import datetime

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)

MIN_PY = (3, 9)
if sys.version_info < MIN_PY:
    sys.exit(f"这个程序需要 Python 3.9 或更新版本，你现在是 {sys.version.split()[0]}。\n"
             f"去 python.org/downloads 装一个新版，然后在终端重新运行：python3 run.py")

from tradeloupe import datafeed, live, snapshot, store  # noqa: E402

BANNER = "模拟盘（paper）· 不接真钱 · 不发任何真实交易请求"


def now_ms():
    return int(time.time() * 1000)


def human_ts(ms):
    if not ms:
        return "—"
    return datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d %H:%M")


class Runner:
    """一个进程里的全部状态：行情、快照缓存、心跳。"""

    def __init__(self, db_path, symbols, strategy, base_url, poll_seconds=60,
                 offline=False, log=print):
        self.log = log
        self.symbols = symbols
        self.strategy = strategy
        self.poll_seconds = poll_seconds
        self.offline = offline
        self.store = store.Store(db_path)
        self.conn = self.store.conn
        self.db_path = db_path
        self.feed = datafeed.Feed(self.store, symbols, base_url=base_url)
        if offline:
            self.feed.state = "offline"
            self.feed.last_error = "离线模式：没有联网取行情，页面只显示已缓存的历史数据。"
        self._lock = threading.Lock()
        self._state_json = None
        self._status = self._empty_status()
        self.cycles = 0

    # ---- 状态 ----
    def _empty_status(self):
        return live.evaluate_status("offline", None, now_ms(), self.feed.last_error)

    def _last_bar_ts(self):
        stamps = [self.store.last_open_time(s) for s in self.symbols]
        stamps = [s for s in stamps if s]
        return max(stamps) if stamps else None

    def _position_summary(self):
        """给状态接口用的当前仓位与净值，从已算好的快照里取，不重复计算。"""
        if not self._state_json:
            return {}
        try:
            import json
            payload = json.loads(self._state_json)
        except Exception:
            return {}
        out = {}
        for sym, s in payload.get("symbols", {}).items():
            d = s.get("last_decision", {})
            out[sym] = {
                "has_position": bool(d.get("has_position")),
                "entry_px": d.get("entry_px"),
                "equity": s["metrics"]["final"],
                "total_return": s["metrics"]["total_return"],
            }
        return out

    def status(self):
        with self._lock:
            last_bar = self._last_bar_ts()
            base = live.evaluate_status(
                self.feed.state, last_bar, now_ms(),
                feed_error=self.feed.last_error,
                next_retry_s=self.feed.next_retry_s,
            )
            base.update({
                "process": "alive",
                "heartbeat_at": now_ms(),
                "cycles": self.cycles,
                "poll_seconds": self.poll_seconds,
                "symbols": self.symbols,
                "strategy": self.strategy,
                "positions": self._position_summary(),
                "db": self.db_path,
                "mode": "paper",
            })
            return base

    # ---- 快照 ----
    def rebuild_state(self):
        bars_by_symbol = {s: self.store.bars(s) for s in self.symbols}
        bars_by_symbol = {k: v for k, v in bars_by_symbol.items() if v}
        if not bars_by_symbol:
            with self._lock:
                self._state_json = None
            return False
        # 快照里带一份轻量 live（心跳/灯/最后一根），契约与离线页只差这一个顶层字段
        payload = snapshot.build_payload(bars_by_symbol, self.strategy,
                                         generated_at=now_ms(), live=self.live_block())
        import json
        blob = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        with self._lock:
            self._state_json = blob
        for sym, block in payload["symbols"].items():
            self.store.record_trades(sym, block["trades"])
        return True

    def live_block(self):
        """给 /api/state 用的轻量 live：只放页面判灯要用的字段，不带仓位。"""
        last_bar = self._last_bar_ts()
        if self.offline:
            base = live.evaluate_status("offline", last_bar, now_ms(), self.feed.last_error)
        else:
            base = live.evaluate_status(self.feed.state, last_bar, now_ms(),
                                        feed_error=self.feed.last_error,
                                        next_retry_s=self.feed.next_retry_s)
        keep = ("state", "light", "fresh", "last_bar_ts", "stale_minutes",
                "next_retry_s", "message")
        block = {k: base[k] for k in keep if k in base}
        block["heartbeat_at"] = now_ms()
        block["poll_seconds"] = self.poll_seconds
        return block

    def state_json(self):
        with self._lock:
            blob = self._state_json
        if blob is None:
            self.rebuild_state()
            with self._lock:
                blob = self._state_json
        return blob or '{"error":"还没有数据","hint":"等第一次行情下载完成，或检查网络"}'

    # ---- 主循环 ----
    def cycle(self):
        self.cycles += 1
        if self.offline:
            inserted, ok = 0, False
        else:
            res = self.feed.sync_once()
            inserted, ok = res["inserted"], res["ok"]
        if inserted or self._state_json is None:
            self.rebuild_state()
        last_bar = self._last_bar_ts()
        state = self.feed.state if not self.offline else "offline"
        with self._lock:
            pos = self._position_summary()
        pos_txt = "、".join(f"{k} {'持仓' if v['has_position'] else '空仓'}" for k, v in pos.items()) or "—"
        last_close = (last_bar + live.INTERVAL_MS) if last_bar else None
        self.log(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] 第 {self.cycles} 次心跳 · 行情 {state}"
                 f" · 新增 {inserted} 根 · 最后一根收盘 {human_ts(last_close)} · 仓位 {pos_txt}")
        return ok, inserted

    def close(self):
        try:
            self.store.close()
        except Exception:
            pass


def load_page_template(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def main(argv=None):
    ap = argparse.ArgumentParser(description="TradeLoupe 纸面模拟盘（paper only）")
    ap.add_argument("--host", default="127.0.0.1", help="只绑本机，默认 127.0.0.1")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--symbols", nargs="+", default=["BTCUSDT", "ETHUSDT"])
    ap.add_argument("--strategy", default="donchian_atr")
    ap.add_argument("--db", default=os.path.join(ROOT, "data", "tradeloupe.db"))
    ap.add_argument("--template", default=os.path.join(ROOT, "web", "template.html"))
    ap.add_argument("--base-url", default=datafeed.BASE_URL, help="行情地址（测试时可换成假服务）")
    ap.add_argument("--poll", type=int, default=60, help="多少秒问一次行情")
    ap.add_argument("--offline", action="store_true", help="不联网，只看已缓存的数据")
    args = ap.parse_args(argv)

    port, warning = live.bind_or_explain(args.host, args.port)
    if port is None:
        print(warning)
        return 2
    if warning:
        print(warning)

    print("=" * 62)
    print("  TradeLoupe · 交易放大镜")
    print(f"  {BANNER}")
    print("=" * 62)

    runner = Runner(args.db, args.symbols, args.strategy, args.base_url,
                    poll_seconds=args.poll, offline=args.offline)
    page_html = load_page_template(args.template).replace("__DATA_JSON__", "null")

    print(f"  数据库：{args.db}")
    print(f"  策略  ：{args.strategy}（纸面，1x 现货只做多）")
    print(f"  标的  ：{', '.join(args.symbols)} · 4h")
    if args.offline:
        print("  模式  ：离线（不联网）")
    print("  正在取第一根数据……（首次启动需要几秒到一分钟，请稍等）")

    ok, inserted = runner.cycle()
    if not ok and not args.offline:
        print(f"  提示：{runner.feed.last_error}")

    server = live.LiveServer(host=args.host, port=port,
                             status_fn=runner.status,
                             state_fn=runner.state_json,
                             page_fn=lambda: page_html)
    server.start()

    print()
    print(f"  打开页面： {server.url}")
    print("  停止程序： 按 Ctrl+C（页面关掉不影响后台继续记）")
    print("=" * 62)

    try:
        while True:
            time.sleep(runner.poll_seconds)
            try:
                runner.cycle()
            except Exception as exc:  # 单次失败不杀主循环
                print(f"  本轮同步出问题（已跳过，稍后自动重试）：{type(exc).__name__}: {exc}")
    except KeyboardInterrupt:
        print("\n  已停止。数据都在本地数据库里，下次启动接着跑。")
        server.stop()
        runner.close()
        return 0


if __name__ == "__main__":
    sys.exit(main())
