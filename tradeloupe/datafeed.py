"""行情数据：从 Binance 公开接口取 4h K 线，只用已收盘的那一根。

只用标准库（urllib）。接口实测：
  https://data-api.binance.vision/api/v3/klines?symbol=BTCUSDT&interval=4h&limit=1000
无代理直连可用（约 0.4~1.5s）。`api.binance.com` 在国内常被拦，所以默认不碰它。

设计原则（新手友好优先）：
- 失败不崩：网络错误只把状态标成 retrying，页面转黄灯，不清空已有数据
- 只用收盘 K 线：正在走的那根数据会变，进回测会污染结果
- 幂等：同一根 K 线重复拿到只按主键覆盖一次，不产生重复记账
"""
from __future__ import annotations


import json
import math
import time
import urllib.error
import urllib.parse
import urllib.request

from . import proxy

BASE_URL = "https://data-api.binance.vision"
TICKER_PATH = "/api/v3/ticker/24hr"
KLINES_PATH = "/api/v3/klines"

# 一根 K 线收盘后等这么久再去问：交易所落库有几十秒延迟，
# 卡着 00:00:00 去拉容易拿到上一根，白等一整拍。
CLOSE_GRACE_MS = 90 * 1000

INTERVAL_MS = {
    "1m": 60 * 1000,
    "5m": 5 * 60 * 1000,
    "15m": 15 * 60 * 1000,
    "30m": 30 * 60 * 1000,
    "1h": 60 * 60 * 1000,
    "4h": 4 * 60 * 60 * 1000,
    "1d": 24 * 60 * 60 * 1000,
}

# 对账一次最多追多少根：缺得比这还多就说明"停了很久/库是残的"，
# 交给首次下载或手动补数据，不在一拍里硬拉（每根一次写库，一拍几千根会把心跳拖死）。
RECONCILE_MAX_BARS = 20

# 2025-01-01T00:00:00Z，和回测文档的样本窗口对齐
SEED_MS = 1735689600000

HUMAN_ERRORS = {
    "network": "连不上行情服务器（可能断网，或这台机器访问不了 Binance）。已缓存的历史数据还能看，程序会自动重试。",
    "http": "行情服务器返回了错误，程序会自动重试；已缓存的历史数据不受影响。",
    "parse": "行情返回的格式和预期不一样，程序会自动重试。",
}


class FeedError(Exception):
    def __init__(self, kind, detail=""):
        self.kind = kind
        self.detail = detail
        super().__init__(f"{kind}: {detail}")


def _default_get_json(url, timeout=10):
    # 走 proxy 模块：没配代理就是直连，行为和以前一样；
    # 配了（本机 Clash 之类）就让请求从那个出口出去 —— 451 是"地区受限"，换出口才有用。
    return proxy.get_json(url, timeout=timeout,
                          headers={"User-Agent": "tradeloupe/0.3 (+paper)"})


def build_url(symbol, interval="4h", start_ms=None, limit=1000, base_url=BASE_URL):
    q = {"symbol": symbol, "interval": interval, "limit": str(limit)}
    if start_ms is not None:
        q["startTime"] = str(int(start_ms))
    return base_url.rstrip("/") + KLINES_PATH + "?" + urllib.parse.urlencode(q)


def parse_rows(rows, symbol):
    """把 Binance 原始数组转成内部结构。坏数据直接跳过，不让整个同步失败。"""
    out = []
    for r in rows:
        try:
            vol = _opt_num(r[5] if len(r) > 5 else None)
            qvol = _opt_num(r[7] if len(r) > 7 else None)
            out.append({
                "symbol": symbol,
                "ts": int(r[0]),
                "open": float(r[1]),
                "high": float(r[2]),
                "low": float(r[3]),
                "close": float(r[4]),
                "close_ts": int(r[6]),
                # Binance 返回 12 列：索引 5 是成交量、7 是成交额（计价货币）。
                # 拿不到就是 None —— "没有量"必须和"零成交"分开，0 会被指标当真。
                "volume": vol,
                "quote_volume": qvol,
            })
        except (IndexError, TypeError, ValueError):
            continue
    return out


def _opt_num(v):
    """可选数字：缺失/坏值/NaN/inf/负数一律 None（成交量不会是负的）。"""
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f) or f < 0:
        return None
    return f


def is_closed(bar, now_ms):
    """收盘时间早于现在，才算这根 K 线走完了。"""
    return int(bar["close_ts"]) < int(now_ms)


def only_closed(bars, now_ms):
    return [b for b in bars if is_closed(b, now_ms)]


def fetch_page(symbol, interval="4h", start_ms=None, limit=1000,
               base_url=BASE_URL, timeout=10, get_json=None):
    get_json = get_json or _default_get_json
    url = build_url(symbol, interval, start_ms, limit, base_url)
    try:
        raw = get_json(url, timeout=timeout)
    except urllib.error.HTTPError as exc:
        raise FeedError("http", f"HTTP {exc.code}") from exc
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        raise FeedError("network", str(getattr(exc, "reason", exc))) from exc
    except json.JSONDecodeError as exc:
        raise FeedError("parse", str(exc)) from exc
    if not isinstance(raw, list):
        raise FeedError("parse", "返回的不是 K 线数组")
    return parse_rows(raw, symbol)


def fetch_ticker(symbols, base_url=BASE_URL, timeout=10, get_json=None):
    """一次请求拿到全部标的的 24h 快照（公开、免 key、8 标的约 4KB）。

    这是"此刻多少钱"，和 K 线状态机是两条独立的线：
    拿不到就返回空 dict，绝不抛异常 —— 它失败了不该让行情灯变红，
    也不该拖慢一拍。页面看到空就直接不显示这一行，而不是显示 0。
    """
    if not symbols:
        return {}
    get = get_json or _default_get_json
    query = urllib.parse.quote(json.dumps(list(symbols), separators=(",", ":")))
    url = f"{base_url}{TICKER_PATH}?symbols={query}"
    try:
        rows = get(url, timeout)
    except Exception:
        return {}
    if isinstance(rows, dict):
        rows = [rows]
    if not isinstance(rows, list):
        return {}
    out = {}
    for r in rows:
        try:
            out[r["symbol"]] = {
                "last": float(r["lastPrice"]),
                "chg_pct": float(r["priceChangePercent"]),
                "high": float(r["highPrice"]),
                "low": float(r["lowPrice"]),
                "quote_volume": float(r["quoteVolume"]),
                "ts": int(r["closeTime"]),
            }
        except (KeyError, TypeError, ValueError):
            continue          # 单行坏了就丢这一行，别的照样给
    return out


def fetch_since(symbol, start_ms, now_ms, interval="4h", base_url=BASE_URL,
                timeout=10, get_json=None, max_pages=50, limit=1000):
    """从 start_ms 往后一直翻页，直到追上现在。只返回已收盘的 K 线。"""
    bars, cursor, pages = [], int(start_ms), 0
    while pages < max_pages:
        page = fetch_page(symbol, interval, cursor, limit, base_url, timeout, get_json)
        pages += 1
        if not page:
            break
        bars.extend(page)
        last_ts = max(b["ts"] for b in page)
        if len(page) < limit or last_ts <= cursor:
            break
        cursor = last_ts + INTERVAL_MS.get(interval, INTERVAL_MS["4h"])
        if cursor > now_ms:
            break
    # 去掉重复（翻页边界可能重叠）与未收盘的
    seen, clean = set(), []
    for b in sorted(bars, key=lambda x: x["ts"]):
        if b["ts"] in seen:
            continue
        seen.add(b["ts"])
        clean.append(b)
    return only_closed(clean, now_ms)


class Feed:
    """一次进程内共享的行情状态机：ok → retrying/offline，页面读它来点灯。"""

    def __init__(self, store, symbols, interval="4h", base_url=BASE_URL,
                 seed_ms=SEED_MS, timeout=10, get_json=None, clock=time.time,
                 poll_hint_s=0):
        self.store = store
        self.symbols = list(symbols)
        self.interval = interval
        self.base_url = base_url
        self.seed_ms = seed_ms
        self.timeout = timeout
        self.get_json = get_json
        self.clock = clock
        # 主循环真正多久来一次。页面要写"几秒后再试"，就得按这个数说，
        # 不能自己编一个 —— 编错了就是"说人话"里最伤人的那种：说得具体但不对。
        self.poll_hint_s = int(poll_hint_s or 0)
        self.state = "ok"          # ok / retrying / offline
        self.fail_count = 0
        self.last_error = ""
        self.last_success_at = None
        self.next_retry_s = 0
        self.inserted_last_cycle = 0
        self.failed_symbols = []
        self.skipped_last_cycle = []      # 这拍因为"下一根还没收盘"而没有发请求的标的

    # ---- 状态 ----
    def _retry_hint_s(self):
        """下一拍什么时候来。主循环就是按 poll 间隔重来的，不做指数退避，
        所以这里报真实轮询间隔；拿不到 poll 值（离线脚本/测试）才退回 30 秒的说法。"""
        return self.poll_hint_s or 30

    def _mark_ok(self, inserted):
        self.state = "ok"
        self.fail_count = 0
        self.last_error = ""
        self.next_retry_s = 0
        self.last_success_at = int(self.clock() * 1000)
        self.inserted_last_cycle = inserted

    def _mark_fail(self, exc):
        self.fail_count += 1
        # 一次失败先当"正在重试"，连续失败 3 次算这一轮"取不到"
        self.state = "retrying" if self.fail_count < 3 or self.last_success_at else "offline"
        self.last_error = HUMAN_ERRORS.get(getattr(exc, "kind", "network"), HUMAN_ERRORS["network"])
        self.next_retry_s = self._retry_hint_s()

    # ---- REST 兜底对账（v1.18 第 3 步）----
    def last_closed_open_time(self, now_ms=None, interval=None):
        """最近一根**已经收盘**的 K 线，它的 open_time 是多少（毫秒）。"""
        name = interval or self.interval
        step = INTERVAL_MS.get(name, INTERVAL_MS["4h"])
        now_ms = int(now_ms if now_ms is not None else self.clock() * 1000)
        # 正在走的那根 open 在 floor(now/step)*step；它还没收盘，所以上一根才算数
        return (now_ms // step) * step - step

    def reconcile_recent(self, count=None, now_ms=None, symbols=None, interval=None,
                         max_bars=RECONCILE_MAX_BARS):
        """对账：本地缺几根就补几根（按最后一根的差值算），最多 `max_bars` 根。

        为什么推流之外还要这一步：WS 活着不代表每根 K 线都送到了 ——
        某标的的收盘帧丢一次，没有兜底它就**永远**不会再决策（页面还会显示"推流正常"）。

        为什么不是"固定补 2 根"：断网两小时缺两根、断一天就缺六根，
        固定 2 根一拍只能追两根，越追越远；而"缺多少补多少"一次就追平。
        上限 `max_bars` 是防"库里只有半年前的尾巴"时一次拉几百根：
        缺得太多就交给首次下载/手动补数据，不在这里硬追。

        `count` 只为兼容老调用点（等于给 max_bars），新代码传 `max_bars`。
        这里和推流共用 `upsert_klines`：`inserted == 0` 表示这根本来就在，
        上层因此不会因为"对账"再决策第二次。
        """
        if count is not None:
            max_bars = int(count)
        name = interval or self.interval
        step = INTERVAL_MS.get(name, INTERVAL_MS["4h"])
        now_ms = int(now_ms if now_ms is not None else self.clock() * 1000)
        # 判据是"最新那根已收盘的有没有"：只到上一根也算落后（4h 周期下就是漏了 4 小时）。
        # count 只决定"一次补几根"，不决定"缺到哪一根算缺"。
        target = self.last_closed_open_time(now_ms, name)
        out = {"checked": 0, "inserted": 0, "behind": [], "failed": []}
        for sym in (list(symbols) if symbols is not None else list(self.symbols)):
            last = self.store.last_open_time(sym, name)
            if last is None:
                continue                       # 一根都没有：交给首次下载，不在这里补
            out["checked"] += 1
            if last >= target:
                continue
            out["behind"].append(sym)
            gap = (target - last) // step          # 缺了几根
            want = max(1, min(int(max_bars), int(gap)))
            # 一页最多 1000 根，want 一般远小于它；页数按 want 算，别固定 2 页慢慢爬
            pages = max(1, min(2, (want + 999) // 1000 + 1))
            try:
                bars = fetch_since(sym, last + step, now_ms, name, self.base_url,
                                   self.timeout, self.get_json, max_pages=pages,
                                   limit=want)
                if bars:
                    out["inserted"] += self.store.upsert_klines(sym, bars, name)
            except Exception:                  # 对账失败不许拖垮这一拍
                out["failed"].append(sym)
        return out

    # ---- 同步 ----
    def next_start(self, symbol):
        # 必须按**本实例的周期**读最后一根：15m 实例去读 4h 的最后一根，
        # 起点会落在几天前，拉回来的 15m 又被当 4h 写 —— 表的周期一乱全乱。
        last = self.store.last_open_time(symbol, self.interval)
        if last is None:
            return self.seed_ms
        return last + INTERVAL_MS.get(self.interval, INTERVAL_MS["4h"])

    def sync_once(self, now_ms=None):
        """一个标的取不到，不许把这一轮里别的标的也拖停。

        以前是外面一个大 try：8 个标的里第 3 个抛错，整轮就返回 inserted=0，
        前面两个已经写进库的 K 线等于白拿；更糟的是一个长期坏的标的会
        一直占在循环前面，后面的标的永远轮不到，数据无声停更。
        """
        now_ms = int(now_ms if now_ms is not None else self.clock() * 1000)
        inserted = 0
        failed = []
        skipped = []
        first_exc = None
        symbols = list(self.symbols)
        interval_ms = INTERVAL_MS.get(self.interval, INTERVAL_MS["4h"])
        for sym in symbols:
            # 下一根还没收盘就别问交易所：4h 周期下 240 拍里只有 1 拍真的有新 K 线，
            # 其余 239 拍都会拉回一根未收盘的、再被 only_closed 丢掉 —— 纯浪费，
            # 而且是对公开 API 的不礼貌。只有"本地已经落后一根以上"才会到这里。
            last = self.store.last_open_time(sym, self.interval)
            # 我们要拉的是"本地最后一根的下一个"：它 open 在 last+1 根，收盘在 last+2 根。
            # 所以等到 last + 2×interval + 宽限 才动手。少算这一根会把"刚收盘的那根"
            # 当成"已经在库里"，于是每一拍都去问、每一拍都拿回 unrclosed 的那根 —— 白拉。
            if last is not None and now_ms < last + 2 * interval_ms + CLOSE_GRACE_MS:
                skipped.append(sym)
                continue
            try:
                bars = fetch_since(sym, self.next_start(sym), now_ms, self.interval,
                                   self.base_url, self.timeout, self.get_json)
                if bars:
                    # 周期必须显式传：不传就按 4h 落库，15m 的数据会被写成 4h 的 K 线
                    inserted += self.store.upsert_klines(sym, bars, self.interval)
            except FeedError as exc:
                failed.append(sym)
                if first_exc is None:
                    first_exc = exc
            except Exception as exc:            # 单个标的的意外同样只影响它自己
                failed.append(sym)
                if first_exc is None:
                    first_exc = exc
        self.failed_symbols = failed
        self.skipped_last_cycle = skipped

        if failed and len(failed) == len(symbols):
            # 一个都没取到才算是"这一轮行情失败"
            self._mark_fail(first_exc)
            return {"ok": False, "inserted": 0, "error": self.last_error, "failed": failed}
        if failed:
            # 部分失败：数据照收，但面板要如实说"有几个标的这拍没取到"
            self.fail_count = 0
            self.state = "retrying"
            self.next_retry_s = self._retry_hint_s()
            self.last_success_at = int(self.clock() * 1000)
            self.inserted_last_cycle = inserted
            self.last_error = ("%d/%d 个标的这拍没取到行情（%s），其余照常"
                               % (len(failed), len(symbols), "、".join(failed)))
            return {"ok": True, "inserted": inserted, "error": self.last_error, "failed": failed}
        self._mark_ok(inserted)
        return {"ok": True, "inserted": inserted, "error": "", "failed": []}
