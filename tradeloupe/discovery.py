"""池外发现只读公开行情。单线程分批复核，不持有 Store、账户或下单入口。

v1.23：命中之后再用**本实例那套策略独立判断一次**（`on_bar` 的 enter/exit），
页面因此能说清"发现的机会按我们自己的规则会不会买、为什么"。这一判断只回答信号，
不碰钱、不碰账本、不进观察池——入池仍然只能由用户确认。
"""
from __future__ import annotations

import math
import threading
import time
from urllib.error import HTTPError

from . import datafeed, watchlist


EVERY_S = 180
BATCH = 12
MIN_TURNOVER = 5_000_000
MIN_SWING = 3.0
WINDOW = 20
BURST = 1.5
# 池外评估最多拉多少根 K 线：超过这个数就明说"评估不了"，而不是拉几十页替策略做全量回放。
EVAL_MAX_BARS = 300
INFO = "/api/v3/exchangeInfo?permissions=SPOT&symbolStatus=TRADING&showPermissionSets=false"
TICKERS = datafeed.TICKER_PATH + "?symbolStatus=TRADING"


def active_symbols(info):
    return {s["symbol"] for s in info["symbols"] if isinstance(s, dict)
            and s.get("status") == "TRADING" and s.get("quoteAsset") == "USDT"
            and s.get("isSpotTradingAllowed") is True
            and watchlist.PATTERN.fullmatch(str(s.get("symbol", "")))}


def shortlist(rows, active, watch, now):
    """交易所的 24h 涨跌只作背景；按振幅、成交额、代码排序，避免小成交的尖刺。"""
    valid = {}
    for row in rows:
        try:
            sym = row["symbol"]
            if sym not in active or sym in valid:
                continue
            age = now - int(row["closeTime"])
            if not -60_000 <= age <= 600_000:
                continue
            low, high, last, turnover, change = (float(row[k]) for k in
                ("lowPrice", "highPrice", "lastPrice", "quoteVolume", "priceChangePercent"))
            if not (0 < low <= last <= high and turnover > 0):
                continue
            swing = (high - low) / low * 100
            if not all(map(math.isfinite, (swing, turnover, change))):
                continue
            valid[sym] = dict(symbol=sym, change_pct=change, turnover=turnover, swing_pct=swing)
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
    if not valid:
        raise ValueError("no fresh spot tickers")
    pool = [r for s, r in valid.items() if s not in watch
            and r["turnover"] >= MIN_TURNOVER and r["swing_pct"] >= MIN_SWING]
    pool.sort(key=lambda r: (-r["swing_pct"], -r["turnover"], r["symbol"]))
    return len(valid), pool


def inspect_bars(bars, close_at, step):
    """只接受目标收盘及之前连续 20 根。None 表示无法判断，与未触发分开。"""
    closed = datafeed.only_closed(bars, close_at)[-WINDOW - 1:]
    if len(closed) != WINDOW + 1:
        return None
    for i, bar in enumerate(closed):
        if (bar["ts"] != close_at - step * (WINDOW + 1 - i)
                or bar["close_ts"] != bar["ts"] + step - 1):
            return None
        if not all(v is not None and math.isfinite(v) and v > 0
                   for v in (bar["high"], bar["close"], bar["quote_volume"])):
            return None
        if bar["high"] < bar["close"]:
            return None
    last = closed[-1]
    avg = sum(b["quote_volume"] for b in closed[:-1]) / WINDOW
    multiple = last["quote_volume"] / avg
    if not math.isfinite(multiple) or not math.isfinite(avg):
        return None
    high = max(b["high"] for b in closed[:-1])
    return dict(close=last["close"], prior_high=high, volume_ratio=multiple,
                breakout=last["close"] > high, burst=multiple >= BURST)


class Scanner(threading.Thread):
    """只有工作线程访问候选缓存。HTTP 只读上次完整发布的结果，不等待网络。"""

    def __init__(self, base_url, interval, watch_fn, get_json=None, clock=time.time,
                 strategy=None, strategy_label="", decision_source=""):
        super().__init__(name="tl-discovery", daemon=True)
        self.base = base_url.rstrip("/")
        self.interval = interval
        self.step = datafeed.INTERVAL_MS[interval]
        self.watch_fn = watch_fn
        self.get = get_json or datafeed._default_get_json
        self.clock = clock
        # 策略只在这里被"借来算一遍"，必须是独立实例：regime_portfolio 的 prepare()
        # 会把状态写进 self，共用一个实例就会污染真正在跑的那份。
        self.strategy = strategy
        self.strategy_label = strategy_label or getattr(strategy, "label", "")
        # 当前**真正**的决策源：接了外部大脑时，本地策略只是参考，不能冒充系统的判断。
        self.decision_source = decision_source or ("本地策略 %s" % (self.strategy_label or "—"))
        self.need = WINDOW + 2
        if strategy is not None:
            try:
                need = int(strategy.warmup()) + 1
            except Exception:
                need = EVAL_MAX_BARS + 1
            if need <= EVAL_MAX_BARS:
                # 交易所这一页的最后一根永远是"正在走"的那根，已收盘的少一根；
                # 要多拉一根，策略才拿得到它需要的全部收盘 K 线。
                self.need = max(self.need, need + 1)
        self.stop_event = threading.Event()
        self.active = set()
        self.refresh_info_at = 0
        self.cache = {}
        self.close_at = None
        # stage 说明"卡在哪一步"：全市场清单在这条链路上要几十秒到几分钟，
        # 页面不能一直只写"正在连接扫描器"（用户会以为挂了）。
        self.result = {"state": "loading", "stage": "universe", "items": []}

    def now(self):
        return int(self.clock() * 1000)

    def view(self, watch):
        snap = self.result
        state = snap["state"]
        if state == "ok" and (self.now() >= snap["close_at"] + self.step or
                              self.now() - snap["updated_at"] > 2 * EVERY_S * 1000):
            state = "stale"
        items = [r for r in snap["items"] if r["symbol"] not in watch]
        return dict(snap, state=state, interval=self.interval, every_s=EVERY_S,
                    matches=len(items), items=items[:24], min_turnover=MIN_TURNOVER,
                    min_swing=MIN_SWING, window=WINDOW, burst_ratio=BURST,
                    strategy=dict(label=self.strategy_label, on=self.strategy is not None,
                                  max_bars=EVAL_MAX_BARS, source=self.decision_source,
                                  # 有外部大脑在决策时，这里的信号只是参考
                                  reference=bool(self.decision_source
                                                 and not self.decision_source.startswith("本地策略"))),
                    approved=sum(1 for r in items if (r.get("eval") or {}).get("enter")))

    def _stage(self, name):
        """更新"正在做哪一步"。已经有结果时不往回退（旧结果比空话有用）。"""
        if self.stop_event.is_set() or self.result.get("state") == "ok":
            return
        self.result = dict(self.result, state="loading", stage=name, checking=True)

    def scan(self):
        self._stage("universe")
        if self.now() >= self.refresh_info_at:
            active = active_symbols(self.get(self.base + INFO, timeout=12))
            if not active:
                raise ValueError("empty spot universe")
            self.active = active
            self.refresh_info_at = self.now() + 3_600_000
        if self.stop_event.is_set():
            return
        self._stage("tickers")
        rows = self.get(self.base + TICKERS, timeout=10)
        now = self.now()
        count, pool = shortlist(rows, self.active, set(self.watch_fn()), now)
        close_at = now // self.step * self.step
        if self.close_at != close_at:
            self.cache.clear()
            self.close_at = close_at
        # 同根已核实的不用重拉。先轮完没查过的，再补失败的，不能让坏标的堵住队尾。
        todo = [r["symbol"] for r in pool if not self.cache.get(r["symbol"])]
        todo.sort(key=lambda s: s in self.cache)
        # 首次启动或换 K 线时先发布初筛进度，不让整个页面等完一批网络请求。
        if todo:
            self._publish(count, pool, now, True)
        for i, sym in enumerate(todo[:BATCH], 1):
            if self.stop_event.is_set():
                return
            try:
                # 一次请求就够：多拉的这几根只喂给策略判断，不多发一次网络请求。
                bars = datafeed.fetch_page(sym, self.interval, limit=self.need,
                                           base_url=self.base, timeout=5, get_json=self.get)
                self.cache[sym] = dict(check=inspect_bars(bars, close_at, self.step),
                                       eval=self.evaluate(bars, close_at))
            except (datafeed.FeedError, ValueError, TypeError, OverflowError) as exc:
                if isinstance(exc.__cause__, HTTPError) and exc.__cause__.code in (418, 429):
                    raise exc.__cause__
                self.cache[sym] = None
            if i < min(len(todo), BATCH):
                self._publish(count, pool, now, True)
        self._publish(count, pool, now, False)

    def _publish(self, count, pool, now, checking):
        checked, failed, hits = 0, 0, []
        for row in pool:
            sym = row["symbol"]
            if sym not in self.cache:
                continue
            entry = self.cache[sym]
            if entry is None:
                failed += 1
                continue
            check = entry["check"]
            if check is None:
                failed += 1            # 拉到了但不够/不干净：和"没命中"分开数
                continue
            checked += 1
            if check["breakout"] or check["burst"]:
                hits.append({**row, **check, "eval": entry["eval"]})
        # 策略点头的排最前：这是"按我们自己的规则真会买"，比"价格动了"高一级。
        hits.sort(key=lambda r: (-int(bool((r.get("eval") or {}).get("enter"))),
                                 -int(r["breakout"]), -r["volume_ratio"], r["symbol"]))
        if self.stop_event.is_set():
            return
        self.result = dict(state="ok", stage="checked", updated_at=now,
                           close_at=self.close_at, checking=checking,
                           scanned=count, eligible=len(pool), checked=checked, failed=failed,
                           pending=len(pool) - checked - failed, items=hits)

    def evaluate(self, bars, close_at):
        """用本实例的策略独立判断"这一根收盘会不会买"。只回信号，不碰钱。

        三种"不评估"必须分开说，不能被当成"策略说别买"：
        没接策略 / 策略要的历史太长 / 这一拍的 K 线不齐。判断本身出错也只标错，
        不许把发现服务带下来。
        """
        if self.strategy is None:
            return {"state": "off", "text": "没有接策略"}
        need = int(getattr(self, "need", WINDOW + 2))
        try:
            need = int(self.strategy.warmup()) + 1
        except Exception:
            pass
        if need > EVAL_MAX_BARS:
            return {"state": "too_short", "need": need,
                    "text": "这个策略要 %d 根历史才出判断，池外评估只拉到 %d 根" % (
                        need, EVAL_MAX_BARS)}
        closed = datafeed.only_closed(bars, close_at)
        # close_at 是**正在走**那根的开盘时刻，最后一根已收盘的是它前一根。
        if len(closed) < need or closed[-1]["ts"] != close_at - self.step:
            return {"state": "short", "need": need, "frames": len(closed),
                    "text": "这一拍只有 %d 根可用（策略要 %d 根）" % (len(closed), need)}
        try:
            cache = self.strategy.prepare(closed)
            decision = self.strategy.on_bar(closed, len(closed) - 1, False, cache)
        except Exception as exc:            # 策略里任何一个洞都不许带垮发现
            return {"state": "error", "text": "策略判断出错：%s" % exc.__class__.__name__}
        last = closed[-1]["close"]
        stop = getattr(decision, "stop_distance", None)
        stop_pct = (float(stop) / last * 100.0) if stop and last else None
        if stop_pct is not None and not math.isfinite(stop_pct):
            stop_pct = None
        return {"state": "ok", "enter": bool(decision.enter),
                "reason": decision.reason or "", "frames": len(closed), "need": need,
                "stop_pct": stop_pct}

    def run(self):
        while not self.stop_event.is_set():
            delay = EVERY_S
            try:
                self.scan()
            except Exception as exc:
                # 发现服务退化不影响交易主循环；页面标旧，不能把失败说成“没有机会”。
                self.result = dict(self.result, state="error", checking=False)
                if isinstance(exc, HTTPError) and exc.code in (418, 429):
                    retry = (exc.headers or {}).get("Retry-After", "")
                    delay = max(delay, int(retry) if retry.isdigit() else 900)
            self.stop_event.wait(delay)

    def close(self):
        self.stop_event.set()
        if self.is_alive():
            self.join(timeout=1)
