"""大脑（Brain）：把「判断」这一件事从系统里拿出去，交给外部 AI / agent / 脚本。

红线不变 —— **策略不碰钱**：
Brain 只输出一个 Decision（进 / 出 / 不动 + 止损距离 + 一句人话 reason + 数字），
数据、风控、仓位、成本、撮合、账本、日志、页面全部仍由系统负责。

三种 Brain 是同一种东西：

| 来源 | 谁触发 | 怎么接 |
|---|---|---|
| 内置策略 | 系统同步 | `--strategy donchian_atr`（不走本模块） |
| 外部 · 命令式 | 系统每根新 K 线调一次 | `--brain-cmd '<命令>'`，context 走 stdin |
| 外部 · 推送式 | 长驻 agent 主动取/交 | `GET /api/brain/context` + `POST /api/brain/decision` |

为什么不是「每标的问一次」：
一次请求就覆盖全部 watchlist，Brain 能看到整张牌桌（谁的仓位、还剩多少钱），
而不是被蒙着眼睛逐个问。这也是它和内置策略的区别 —— 内置策略只看自己那一个标的。

为什么决策要落盘：
pipeline 每一拍都会把历史从头重算一遍（见 docs/流程设计-v2）。如果每拍都去调一次
外部 AI，那就是 8 × 4338 次调用 —— 既不可能，也不会得到一致的账。
所以 brain 的判断按 (symbol, bar_ts) 存成 append-only 的事件源：
**同一根 K 线只问一次，之后无论重算多少次，读到的都是同一条判断。**
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time

from . import costs, indicators
from .strategies.base import Decision, Strategy

# 一次请求里带几根最近的 K 线给 Brain 看。48 根 4h = 8 天，
# 够它算通道、看趋势，又不会把 context 撑到几十 KB。
RECENT_BARS = 48
DEFAULT_TIMEOUT_MS = 60_000

# 校验不通过时，这条判断就不作数。写清原因，页面要能直接展示。
ERR_NOT_DICT = "这一条不是对象"
ERR_NO_SYMBOL = "没写 symbol"
ERR_UNKNOWN_SYMBOL = "不在扫描清单里"
ERR_NO_STOP = "说进场，却没给 stop_distance"
ERR_EMPTY_REASON = "没给理由（每笔都要说人话）"


def request_id_for(as_of):
    return "brain-%d" % int(as_of)


def build_context(as_of, bars_by_symbol, positions=None, account=None,
                  timeframe="4h", timeout_ms=DEFAULT_TIMEOUT_MS):
    """给 Brain 看的这一拍。一次覆盖全部标的 —— 它该看到整张牌桌。"""
    positions = positions or {}
    account = dict(account or {})
    symbols = {}
    for sym, bars in bars_by_symbol.items():
        if not bars:
            continue
        i = len(bars) - 1
        b = bars[i]
        pos = positions.get(sym)
        tail = bars[max(0, i - RECENT_BARS + 1):i + 1]
        a = indicators.atr(bars, 14)[i]
        symbols[sym] = {
            "close": b["close"],
            "atr14": round(a, 6) if a is not None else None,
            "has_position": pos is not None,
            "position": ({"qty": round(pos["qty"], 8),
                          "entry_px": pos["entry_px"],
                          "entry_ts": pos["entry_ts"],
                          "stop": pos.get("stop")} if pos else None),
            "stop_line": pos.get("stop") if pos else None,
            "recent_bars": [{"ts": x["ts"], "open": x["open"], "high": x["high"],
                             "low": x["low"], "close": x["close"]} for x in tail],
        }
    account.setdefault("positions", [{"symbol": s, "qty": round(p["qty"], 8),
                                      "entry_px": p["entry_px"]}
                                     for s, p in positions.items()])
    return {
        "request_id": request_id_for(as_of),
        "as_of": int(as_of),
        "timeframe": timeframe,
        "symbols": symbols,
        "account": account,
        "rules": ["只做多 1x（现货，不杠杆）",
                  "下一根开盘价成交，不在当根追",
                  "enter 必须给 stop_distance > 0",
                  "reason 必填：给不出人话就别下单",
                  "一次请求覆盖全部标的，缺的标的视为不动手"],
        "costs": {"fee_rate": costs.FEE_RATE, "slippage_bps": costs.SLIPPAGE_RATE * 10_000},
        "deadline_ms": int(timeout_ms),
    }


def parse_answer(payload, request_id, symbols):
    """把 Brain 的回答校验成 Decision。

    返回 (decisions, errors)：
      decisions = {symbol: Decision}，只含通过校验的；
      errors    = [{"symbol":…, "why":…}]，一条都不能吞 —— 页面要能说清哪条为什么没用。
    """
    decisions, errors = {}, []
    if not isinstance(payload, dict):
        return {}, [{"symbol": None, "why": "回答不是一个 JSON 对象"}]
    rid = payload.get("request_id")
    if rid != request_id:
        return {}, [{"symbol": None,
                     "why": "request_id 对不上（给的是 %r，这一拍是 %r）" % (rid, request_id)}]
    items = payload.get("decisions")
    if not isinstance(items, list):
        return {}, [{"symbol": None, "why": "decisions 不是数组"}]
    for it in items:
        if not isinstance(it, dict):
            errors.append({"symbol": None, "why": ERR_NOT_DICT})
            continue
        sym = it.get("symbol")
        if not sym:
            errors.append({"symbol": None, "why": ERR_NO_SYMBOL})
            continue
        if sym not in symbols:
            errors.append({"symbol": sym, "why": ERR_UNKNOWN_SYMBOL})
            continue
        enter = bool(it.get("enter"))
        exit_ = bool(it.get("exit"))
        reason = (it.get("reason") or "").strip()
        stop = it.get("stop_distance")
        if enter:
            try:
                stop = float(stop)
            except (TypeError, ValueError):
                stop = None
            if stop is None or stop <= 0:
                errors.append({"symbol": sym, "why": ERR_NO_STOP})
                continue
        if not reason:
            errors.append({"symbol": sym, "why": ERR_EMPTY_REASON})
            continue
        diag = it.get("diag")
        if not isinstance(diag, dict):
            diag = {}
        ts = it.get("trailing_stop")
        try:
            ts = float(ts) if ts is not None else None
        except (TypeError, ValueError):
            ts = None
        decisions[sym] = Decision(enter=enter, exit=exit_,
                                  stop_distance=(stop if enter else None),
                                  trailing_stop=ts, reason=reason, diag=diag)
    return decisions, errors


class Brain:
    """一个可插拔的判断来源。mode = "cmd" | "push"。"""

    def __init__(self, mode="cmd", cmd=None, timeout_ms=DEFAULT_TIMEOUT_MS,
                 name=None, log_path=None):
        self.mode = mode
        self.cmd = cmd
        self.timeout_ms = int(timeout_ms)
        self.name = name or (("%s" % cmd) if cmd else "外部大脑")
        self.log_path = log_path
        self._lock = threading.Lock()
        self._pending = None          # push 模式：当前这一拍的请求
        self._done = set()            # 已经回过的 request_id（幂等）
        self._last = None             # 最近一次结果（页面用）
        self.calls = 0

    # ---------- 命令式 ----------
    def _ask_cmd(self, context):
        started = time.time()
        try:
            proc = subprocess.run(
                self.cmd, shell=True, input=json.dumps(context, ensure_ascii=False),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                timeout=self.timeout_ms / 1000.0, text=True)
        except subprocess.TimeoutExpired:
            return {"status": "timeout", "latency_ms": int((time.time() - started) * 1000),
                    "error": "超过 %.0f 秒没回话" % (self.timeout_ms / 1000.0),
                    "raw": ""}
        except Exception as exc:
            return {"status": "error", "latency_ms": int((time.time() - started) * 1000),
                    "error": "%s: %s" % (type(exc).__name__, exc), "raw": ""}
        ms = int((time.time() - started) * 1000)
        out = (proc.stdout or "").strip()
        if proc.returncode != 0:
            err = (proc.stderr or "").strip().splitlines()
            return {"status": "error", "latency_ms": ms,
                    "error": "退出码 %d%s" % (proc.returncode,
                                             ("：" + err[-1]) if err else ""),
                    "raw": out}
        if not out:
            return {"status": "no_response", "latency_ms": ms,
                    "error": "什么都没输出", "raw": ""}
        try:
            return {"status": "ok", "latency_ms": ms, "error": None,
                    "raw": out, "payload": json.loads(out)}
        except ValueError:
            return {"status": "invalid", "latency_ms": ms,
                    "error": "输出的不是 JSON", "raw": out[:400]}

    # ---------- 推送式 ----------
    def context(self):
        """长驻 agent 来取：当前这一拍要它判断什么。没有就返回 None。"""
        with self._lock:
            p = self._pending
        if not p:
            return None
        return p["context"]

    def submit(self, payload):
        """长驻 agent 来交：把判断写回来。返回 (ok, why)。

        只认当前这一拍的 request_id —— 过期的不认、重复的不认。
        """
        rid = payload.get("request_id") if isinstance(payload, dict) else None
        with self._lock:
            p = self._pending
            if not p:
                return False, "现在没有等着的请求（可能已经超时了）"
            if rid != p["context"]["request_id"]:
                return False, ("request_id 对不上（给的是 %r，当前是 %r）"
                               % (rid, p["context"]["request_id"]))
            if rid in self._done:
                return False, "这一拍已经收过回答了，不重复收"
            self._done.add(rid)
            p["answer"] = payload
            p["event"].set()
        return True, "收到"

    def _ask_push(self, context):
        event = threading.Event()
        req = {"context": context, "event": event, "answer": None}
        with self._lock:
            if self._pending and not self._pending["event"].is_set():
                # 上一拍还挂着：它已经过期了，让它超时退出，别把这一拍也堵住
                self._pending["event"].set()
            self._pending = req
        started = time.time()
        got = event.wait(self.timeout_ms / 1000.0)
        ms = int((time.time() - started) * 1000)
        with self._lock:
            if self._pending is req:
                self._pending = None
        if not got:
            return {"status": "timeout", "latency_ms": ms,
                    "error": "超过 %.0f 秒没人来交判断" % (self.timeout_ms / 1000.0),
                    "raw": ""}
        ans = req.get("answer")
        if not ans:
            # 被下一拍顶掉的那种：那一拍没回，这一拍也就不算
            return {"status": "no_response", "latency_ms": ms,
                    "error": "这一拍被后一拍顶掉了", "raw": ""}
        return {"status": "ok", "latency_ms": ms, "error": None,
                "raw": json.dumps(ans, ensure_ascii=False), "payload": ans}

    # ---------- 对外 ----------
    def ask(self, context):
        """问一次。永远返回一个结果字典，不抛异常 —— 判断失败不能拖垮系统。"""
        self.calls += 1
        res = self._ask_push(context) if self.mode == "push" else self._ask_cmd(context)
        res["request_id"] = context["request_id"]
        res["as_of"] = context["as_of"]
        if res["status"] == "ok":
            decisions, errors = parse_answer(res.get("payload"), context["request_id"],
                                             set(context["symbols"]))
            res["decisions"], res["errors"] = decisions, errors
            res.pop("payload", None)
            if errors and not decisions:
                res["status"] = "invalid"
                res["error"] = errors[0]["why"]
        else:
            res["decisions"], res["errors"] = {}, []
        self._last = res
        self._append_log(res)
        return res

    def _append_log(self, res):
        if not self.log_path:
            return
        row = {"request_id": res.get("request_id"), "as_of": res.get("as_of"),
               "status": res["status"], "latency_ms": res.get("latency_ms"),
               "decisions_n": len(res.get("decisions") or {}),
               "error": res.get("error"),
               "errors": res.get("errors") or [],
               "decisions": [{"symbol": s, "enter": d.enter, "exit": d.exit,
                              "stop_distance": d.stop_distance, "reason": d.reason}
                             for s, d in (res.get("decisions") or {}).items()],
               "ts": int(time.time() * 1000)}
        try:
            os.makedirs(os.path.dirname(self.log_path) or ".", exist_ok=True)
            with open(self.log_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        except OSError:
            pass          # 留痕写不进去不能连累判断

    def block(self):
        """给页面用的形状（payload.brain）。字段定死，前端照这个写。"""
        last = self._last or {}
        decided = last.get("decisions") or {}
        one = next(iter(decided.values()), None)
        one_sym = next(iter(decided.keys()), None)
        return {
            "enabled": True,
            "name": self.name,
            "mode": self.mode,
            "status": last.get("status") or "idle",
            "request_id": last.get("request_id"),
            "as_of": last.get("as_of"),
            "latency_ms": last.get("latency_ms"),
            "decisions_n": len(decided),
            "last_symbol": one_sym,
            "last_reason": (one.reason if one else None),
            "last_action": ("进场" if (one and one.enter) else
                            "离场" if (one and one.exit) else
                            "不动" if one else None),
            "error": last.get("error"),
            "errors": last.get("errors") or [],
            "calls": self.calls,
            "timeout_ms": self.timeout_ms,
            "log_path": self.log_path,
        }


class DecisionCache:
    """按 (symbol, bar_ts) 存 Brain 的判断。同一根 K 线只问一次。

    pipeline 每一拍都把历史从头重算，如果每次都问外部 AI：
    既付不起那个钱，也拿不到两次一致的账。所以判断是 append-only 事件源，
    重算时读缓存 —— 和 fills 是同一个道理。
    """

    def __init__(self, path=None):
        self.path = path
        self._by_key = {}
        self._lock = threading.Lock()
        if path and os.path.exists(path):
            self._load()

    def _load(self):
        try:
            with open(self.path, encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue          # 坏行跳过：留痕不是真相，缺了大不了再问一次
                    self._put(row, persist=False)
        except OSError:
            pass

    def _put(self, row, persist=True):
        key = (row.get("symbol"), row.get("bar_ts"))
        if not key[0] or key[1] is None:
            return
        self._by_key[key] = row
        if persist and self.path:
            try:
                os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
                with open(self.path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            except OSError:
                pass

    def get(self, symbol, bar_ts):
        return self._by_key.get((symbol, bar_ts))

    def put(self, symbol, bar_ts, decision, request_id=None):
        row = {"symbol": symbol, "bar_ts": int(bar_ts),
               "enter": bool(decision.enter), "exit": bool(decision.exit),
               "stop_distance": decision.stop_distance,
               "trailing_stop": decision.trailing_stop,
               "reason": decision.reason, "diag": decision.diag or {},
               "request_id": request_id}
        with self._lock:
            self._put(row, persist=True)

    def __len__(self):
        return len(self._by_key)


class BrainSession:
    """一次重建里，所有标的的策略实例共用的那一份东西。

    pipeline 给每个标的造一个独立策略实例（策略要把状态挂在自己身上），
    但 Brain 是「一次看全部」的 —— 所以实例之间共享 session：
    这一拍谁先问，谁就触发一次批量调用，其余标的读同一份缓存。
    """

    def __init__(self, brain, cache=None, timeframe="4h"):
        self.brain = brain
        self.cache = cache
        self.timeframe = timeframe
        self.bars = {}                 # symbol -> bars（同一个列表对象）
        self._by_id = {}               # id(bars) -> symbol
        self.account = {}
        self.positions = {}
        self._asked = {}               # (as_of) -> {symbol: Decision}
        # 只有"最近这段"才值得打扰外部大脑。默认 None = 只问最新那一拍。
        # pipeline 每一拍都会把历史从头重算（docs/流程设计-v2 第一节），
        # 如果每拍都去调一次外部 AI，一次重启就是 8×4338 次调用。
        self.ask_from_ts = None
        self.block_errors = []

    def bind(self, bars_by_symbol, account=None, positions=None):
        """每次重建都要重新绑：库里读出来的 bars 是新对象。"""
        self.bars, self._by_id = {}, {}
        for sym, bars in bars_by_symbol.items():
            if not bars:
                continue
            self.bars[sym] = bars
            self._by_id[id(bars)] = sym
        if account is not None:
            self.account = account
        if positions is not None:
            self.positions = positions
        self._asked = {}

    def symbol_of(self, bars):
        return self._by_id.get(id(bars))

    def decision(self, sym, bars, i, held):
        """这一拍这个标的的判断。缓存优先，没有再问（一拍只问一次）。"""
        b = bars[i]
        ts = b["ts"]
        if self.cache is not None:
            row = self.cache.get(sym, ts)
            if row is not None:
                return Decision(enter=row.get("enter", False),
                                exit=row.get("exit", False),
                                stop_distance=row.get("stop_distance"),
                                trailing_stop=row.get("trailing_stop"),
                                reason=row.get("reason") or "",
                                diag=row.get("diag") or {})
        if self.brain is None:
            return Decision(reason="没接大脑，这一拍不动")
        if not self._may_ask(ts):
            return Decision(reason="这段历史没问过大脑（也不该问），不动")
        got = self._asked.get(ts)
        if got is None:
            got = self._ask_all(ts, held, sym)
            self._asked[ts] = got
        d = got.get(sym)
        if d is None:
            return Decision(reason="大脑这一拍没给这个标的判断，不动")
        if self.cache is not None and (d.enter or d.exit):
            self.cache.put(sym, ts, d, self._last_rid)
        return d

    def _latest_ts(self):
        latest = None
        for bars in self.bars.values():
            if bars:
                t = bars[-1]["ts"]
                latest = t if latest is None else max(latest, t)
        return latest

    def _may_ask(self, ts):
        """这一拍值不值得问外部大脑。默认只有最新一拍；warmup 时放开到某条线。"""
        if self.ask_from_ts is not None:
            return ts >= self.ask_from_ts
        return ts == self._latest_ts()

    def _ask_all(self, ts, held=None, sym=None):
        """一次请求覆盖全部标的。谁先问谁触发，其余标的读同一份结果。"""
        """一次请求覆盖全部标的。谁先问谁触发，其余标的读同一份结果。"""
        ctx = build_context(ts, self.bars, positions=self.positions,
                            account=self.account, timeframe=self.timeframe,
                            timeout_ms=self.brain.timeout_ms)
        if sym is not None:
            # 当前这个标的的持仓状态是 pipeline 当场给的（最新的），
            # 其余标的用上一次重算结束时的那份 —— 差一拍，4h 周期下可以接受，
            # 而且风控和仓位本来就由系统自己把关，brain 看错自己的仓位不会导致乱下单。
            ctx["symbols"].setdefault(sym, {})["has_position"] = bool(held)
        res = self.brain.ask(ctx)
        self._last_rid = ctx["request_id"]
        if res.get("errors"):
            self.block_errors.extend(res["errors"])
        return res.get("decisions") or {}


class BrainStrategy(Strategy):
    """把 Brain 伪装成一个策略插件，这样 pipeline / snapshot 一行都不用改。

    pipeline 对每个标的造一个实例、各自调 on_bar；这里靠 session 共享，
    保证"一拍只调一次外部 AI"。
    """

    name = "brain"
    label = "大脑（外部）"
    rules = "判断来自外部 AI / agent / 脚本；它只出意见，钱由系统管"
    scan_note = "每个周期把整张牌桌交给大脑，它回一张判断表"
    params = {}

    default_session = None      # run.py 启动时挂上来

    def __init__(self, **kw):
        super().__init__(**kw)
        self.session = kw.get("session") or type(self).default_session
        self._sym = None

    def prepare(self, bars):
        if self.session is not None:
            self._sym = self.session.symbol_of(bars)
        return {}

    def warmup(self):
        return 0

    def on_bar(self, bars, i, has_position, cache):
        if self.session is None:
            return Decision(reason="没接大脑，这一拍不动")
        sym = self._sym or self.session.symbol_of(bars)
        if sym is None:
            return Decision(reason="认不出这个标的，不动")
        return self.session.decision(sym, bars, i, has_position)


def install(session):
    """把 brain 注册进策略表，名字就叫 brain —— run.py 只改一个 --strategy 参数。"""
    from . import strategies
    BrainStrategy.default_session = session
    strategies.registry()["brain"] = BrainStrategy
    return BrainStrategy
