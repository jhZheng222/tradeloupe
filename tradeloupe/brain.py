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
一次请求就覆盖全部 watchlist，Brain 能看到整张牌桌（谁的仓位、还剩多少钱）。

为什么判断要落库：
pipeline 每一拍都会把历史从头重算一遍（见 docs/流程设计-v2）。如果每拍都去调一次
外部 AI，那就是 8 × 4338 次调用 —— 既不可能，也不会得到一致的账。
所以判断按 (bar_ts, symbol) 存进 SQLite（表 brain_decisions），是 append-only 的事件源：
**同一根 K 线只问一次，之后无论重算多少次，读到的都是同一条判断。**
库里没有记录的历史拍 = 那一拍没问过 = 不动手，绝不偷偷换成内置策略。

契约以 docs/大脑接口-可插拔-brain-v1.md 为准（含 §8 的 v1.1 修订）。
"""

from __future__ import annotations

import copy
import json
import os
import shlex
import signal
import subprocess
import re
import threading
import time

from . import context


def _bar_text(ms):
    """毫秒时间戳 → “2026-12-25 20:00”（本地时区）。只为把话说清楚，不参与任何判断。"""
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(int(ms) / 1000.0))
    except (TypeError, ValueError, OverflowError):
        return str(ms)
from . import costs, indicators
from .strategies.base import Decision, Strategy

# 一次请求里带几根最近的 K 线给 Brain 看。48 根 4h = 8 天，
# 够它算通道、看趋势，又不会把 context 撑到几十 KB。
RECENT_BARS = 48
DEFAULT_TIMEOUT_MS = 60_000

MAX_REASON = 500           # 一句话，不是一篇作文
MAX_DIAG_BYTES = 4096      # 数字可以给，但不能拿它当数据库
MAX_STDOUT = 1024 * 1024   # 子进程输出上限：超过就不是判断了
MAX_STDERR = 4096          # stderr 只留尾巴，进日志

# 落库时给"被拒条目"打的记号。刻意用双下划线名字：
# 大脑自己的 diag 里几乎不可能出现它，于是"拒因留痕"和"合法判断恰好带了 rejected 键"
# 这两件事不会撞在一起 —— 后者绝不能被当成被拒条目跳过。
REJECT_KEY = "__tl_reject__"

# "要加仓"这个标志也得落库，但 12-31 前不动 brain_decisions 的表结构（生产库正在跑），
# 所以把它塞进 diag 的保留键，读库时再还原成 Decision.add；对外展示前剥掉。
ADD_KEY = "__tl_add__"

# 每条拒绝都带 code + 人话。页面要能说清"这条为什么没用"。
REJECT_TEXT = {
    "not_object": "这一条不是对象",
    "no_symbol": "没写 symbol",
    "symbol_not_str": "symbol 不是字符串",
    "not_in_watchlist": "不在扫描清单里（这一拍之后被移除了）",
    "not_in_context": "这一拍没问这个标的（GET 之后才加进来的不算）",
    "bad_trailing": "trailing_stop 不是有限数字",
    "enter_not_bool": "enter 不是 true/false（写成字符串或数字不认）",
    "exit_not_bool": "exit 不是 true/false（写成字符串或数字不认）",
    "enter_and_exit": "同一条里既说进又说出",
    "exit_while_flat": "这个标的没有仓位，却说要出",
    "add_not_bool": "add 不是 true/false（写成字符串或数字不认）",
    "add_while_flat": "这个标的没有仓位，却说要加仓（要开新仓请说 enter）",
    "add_and_exit": "同一条里既说加仓又说出，说不清要哪个",
    "add_and_enter": "同一条里既说开新仓又说加仓，说不清要哪个",
    "bad_stop": "说进场，却没给一个大于 0 的止损距离",
    "reason_not_str": "理由不是字符串",
    "reason_empty": "没给理由（每笔都要说人话）",
    "reason_too_long": "理由太长了（最多 %d 字）" % MAX_REASON,
    "bad_diag": "diag 不是对象",
    "diag_too_big": "diag 太大了（最多 4KB）",
    "duplicate_symbol": "同一个标的有两条判断",
}
WHOLE_TEXT = {
    "not_dict": "回答不是一个 JSON 对象",
    "bad_request_id": "request_id 对不上",
    "decisions_not_list": "decisions 不是数组",
    "too_many": "判断条数比标的还多",
}


def _clean_diag(diag):
    """合法判断的 diag 原样留着，只把保留键剥掉。

    大脑可能自己带个 rejected 字段（比如"我刚拒了什么"），那是它的诊断信息，
    不是我们打的被拒记号 —— 混在一起，重放会把它当被拒条目整行跳过。
    """
    if not isinstance(diag, dict) or REJECT_KEY not in diag:
        return diag or {}
    out = dict(diag)
    out.pop(REJECT_KEY, None)
    return out


# 落盘/落库前要摘掉的键：key、token、secret、密码这类。
# 判断本身（enter / stop_distance / reason）不动 —— 用户要看的就是它。
_SECRET_KEY = re.compile(r"(api[_-]?key|apikey|access[_-]?key|accesskey|"
                         r"private[_-]?key|secret[_-]?key|secretkey|secret|token|"
                         r"session[_-]?id|sessionid|password|passwd|authorization|"
                         r"cookie|credential)", re.I)


def _redact(obj, depth=0):
    """递归把敏感键的值换成 "***"。只用于"给人看的留痕"，不参与任何判断。"""
    if depth > 8:
        return obj
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if isinstance(k, str) and _SECRET_KEY.search(k):
                out[k] = "***"
            else:
                out[k] = _redact(v, depth + 1)
        return out
    if isinstance(obj, (list, tuple)):
        return [_redact(v, depth + 1) for v in obj]
    return obj


def _with_add(diag, add):
    """要加仓就把记号塞进 diag 再落库（不改表结构）；不加就原样返回。"""
    if not add:
        return diag or {}
    out = dict(diag or {})
    out[ADD_KEY] = True
    return out


def _split_add(diag):
    """从 diag 里取出加仓记号并从展示用的 diag 里剥掉 —— 页面不该看到内部键。"""
    if not isinstance(diag, dict) or ADD_KEY not in diag:
        return diag or {}, False
    out = dict(diag)
    add = bool(out.pop(ADD_KEY, False))
    return out, add


def request_id_for(as_of):
    """request_id 绑的是这根 K 线的 **open_time**（不是收盘时间）。

    选 open_time 是因为它本来就是 K 线表里的唯一标识（主键的一部分）；
    用收盘时间还得再加一个 interval，多一处可能算错的地方。
    """
    return "brain-%d" % int(as_of)


def _bad_const(name):
    """json.loads 默认接受 NaN / Infinity —— 那不是数字，直接判死。"""
    raise ValueError("不接受 %s" % name)


def loads_strict(text):
    return json.loads(text, parse_constant=_bad_const)


def _strict_num(v):
    """只收真正的有限数字：bool、字符串、NaN、Inf 一律不认。"""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    f = float(v)
    if f != f or f in (float("inf"), float("-inf")):
        return None
    return f


def build_context(as_of, bars_by_symbol, positions=None, account=None,
                  timeframe="4h", timeout_ms=DEFAULT_TIMEOUT_MS,
                  context_bars=None, params=None):
    """给 Brain 看的这一拍（context v2）。一次覆盖全部标的 —— 它该看到整张牌桌。

    只放 **bar_ts == as_of** 的标的：这一拍没有 K 线的标的，问了也没意义；
    给它一根旧价格，等于让它拿上一根的收盘价做这一拍的决定。

    v2 相比 v1 多了什么（用户 12-25 seq449/451 / leader seq452）：
    - 每个标的长窗口摘要：MA20/60/120/200、20/60 根通道、1/7/30 天涨跌、
      ATR 占比、RSI14、30 天高低点、量比、制度标签、它自己上一拍的结论；
    - 上下文周期（1h/15m）紧凑摘要：只看方向，1m 永不进来；
    - 账户块带上风控约束与最近 5 笔已平仓 —— 不让大脑算钱，只让它知道边界；
    - 体积硬顶与 `ctx_truncated`：超了先裁最近 K 线再降级摘要，并如实标注。

    `context_bars`：{symbol: {interval: bars}}，只放**已收盘**的上下文周期 K 线。
    `params`：{"context_tfs", "risk", "recent_trades", "my_last"}，缺省全为空。
    """
    positions = positions or {}
    account = dict(account or {})
    params = dict(params or {})
    context_bars = context_bars or {}
    tfs = [t for t in (params.get("context_tfs") or context.CONTEXT_TFS)
           if t != timeframe]          # 决策周期不重复放进上下文
    my_last = params.get("my_last") or {}
    symbols = {}
    for sym, bars in bars_by_symbol.items():
        if not bars:
            continue
        i = len(bars) - 1
        if bars[i]["ts"] != as_of:
            continue                     # 掉队的标的不进这一拍
        b = bars[i]
        pos = positions.get(sym)
        tail = bars[max(0, i - context.RECENT_BARS + 1):i + 1]
        blk = context.long_summary(bars, i)
        blk.update({
            "has_position": bool(pos),
            "position": ({"qty": round(pos["qty"], 8),
                          "entry_px": pos["entry_px"],
                          "entry_ts": pos["entry_ts"],
                          "stop": pos.get("stop")} if pos else None),
            "stop_line": pos.get("stop") if pos else None,
            # 裸 K 线一律按"人看得懂的位数"取整：浮点噪音（20.200000000000003）
            # 白占体积，24 标的 × 48 根能吃掉好几 KB —— 而且是大脑根本不需要的精度。
            "recent_bars": [{"ts": x["ts"], "open": context._num(x["open"], 8),
                             "high": context._num(x["high"], 8),
                             "low": context._num(x["low"], 8),
                             "close": context._num(x["close"], 8),
                             "volume": context._num(x.get("volume"), 4)} for x in tail],
        })
        if tfs:
            # 上下文周期必须按**这一拍**截断：库里的 1h/15m 是最新那 400 根，
            # 直接交给摘要等于每一拍都拿"现在"冒充"当时"——回放/预热时严重泄漏未来。
            # 截止线用决策根的 close_ts（as_of + timeframe - 1ms），
            # 只留收盘不晚于它的上下文根。
            cut = b.get("close_ts")
            if cut is None:
                cut = as_of
            per = {}
            for tf in tfs:
                rows = (context_bars.get(sym) or {}).get(tf)
                sub = [x for x in (rows or [])
                       if x.get("close_ts") is not None and x["close_ts"] <= cut]
                if not sub:
                    # 缺数据就说缺，不拿 4h 的数冒充 1h —— 那比不给更糟
                    per[tf] = {"missing": True, "note": "这个周期在 as_of 之前还没有收盘数据（或还没切到 klines_v2）"}
                    continue
                s = context.tf_summary(sub, level=1)   # 默认给全档；体积超了由 pack 降级
                if s:
                    s["as_of_close_ts"] = sub[-1].get("close_ts")
                    per[tf] = s
            if per:
                blk["context"] = per
        last = my_last.get(sym)
        blk["my_last"] = ({"action": last.get("action"),
                           "reason": (last.get("reason") or "")[:120]} if last else None)
        symbols[sym] = blk

    account.setdefault("positions", [{"symbol": s, "qty": round(p["qty"], 8),
                                      "entry_px": p["entry_px"]}
                                     for s, p in positions.items()])
    risk = params.get("risk") or {}
    if risk:
        # 只报数字和上限，不让大脑自己算"能买多少"——下单金额由系统按风控算
        account["risk_limits"] = risk
    if params.get("recent_trades"):
        account["recent_trades"] = params["recent_trades"]

    c = costs.describe()            # 成本只有一个来源，这里不写字面量
    ctx = {
        "request_id": request_id_for(as_of),
        "as_of": int(as_of),
        "timeframe": timeframe,
        # 默认提示词里那句「4 小时 K 线」是文本、不随 --interval 变；
        # 换周期时在这儿补一句机器可读的更正，别让大脑按 4h 的节奏想 15m 的图
        "timeframe_note": (None if timeframe == "4h" else
                           "本次决策周期是 %s（提示词里写的 4 小时以 timeframe 字段为准）"
                           % timeframe),
        "context_version": context.CONTEXT_VERSION,
        "context_tfs": list(tfs),
        "symbols": symbols,
        "account": account,
        "rules": ["只做多 1x（现货，不杠杆）",
                  "下一根开盘价成交，不在当根追",
                  "enter 必须给 stop_distance > 0",
                  "reason 必填：给不出人话就别下单",
                  "一次请求覆盖全部标的，缺的标的视为不动手"],
        "costs": {"fee_rate": c["fee_rate"],
                  "slippage_bps": round(c["slippage_rate"] * 10_000, 6)},
        "deadline_ms": int(timeout_ms),
        "units": {"price": "计价货币（USDT）", "pct": "百分比数字（-1.5 表示 -1.5%）",
                  "volume": "标的数量（base 币）"},
    }
    return context.pack(ctx)


def parse_answer(payload, request_id, symbols, positions=None, watchlist=None):
    """把 Brain 的回答校验成 Decision。

    返回 (decisions, rejects, status)：
      decisions = {symbol: Decision}，只含通过校验的
      rejects   = [{"symbol", "code", "text"}]，一条都不吞
      status    = ok / partial / invalid

    「不动手」才是默认：任何一处说不清，这一条就不作数，但原因必须留下。

    `symbols` 是**这一拍问过哪些标的**（context 里的那张牌桌），
    `watchlist` 是**此刻**的扫描清单 —— 两个都要过：
    GET 之后被移除的标的必须拒（P0：POST 时按当时 watchlist 重校验），
    GET 之后才加进来的标的这一拍根本没问，也不许它替这一拍做决定。
    """
    positions = positions or {}
    if not isinstance(payload, dict):
        return {}, [{"symbol": None, "code": "not_dict",
                     "text": WHOLE_TEXT["not_dict"]}], "invalid"
    rid = payload.get("request_id")
    if not isinstance(rid, str) or rid != request_id:
        return {}, [{"symbol": None, "code": "bad_request_id",
                     "text": "%s（给的是 %r，这一拍是 %r）"
                             % (WHOLE_TEXT["bad_request_id"], rid, request_id)}], "invalid"
    items = payload.get("decisions")
    if not isinstance(items, list):
        return {}, [{"symbol": None, "code": "decisions_not_list",
                     "text": WHOLE_TEXT["decisions_not_list"]}], "invalid"
    if not items:
        # 一个字不说也是一种回答：这一拍全部不动手。不是"格式错"。
        return {}, [], "ok"
    if len(items) > len(symbols):
        return {}, [{"symbol": None, "code": "too_many",
                     "text": "%s（%d > %d）" % (WHOLE_TEXT["too_many"], len(items),
                                               len(symbols))}], "invalid"

    decisions, rejects = {}, []
    seen = set()
    for it in items:
        if not isinstance(it, dict):
            rejects.append({"symbol": None, "code": "not_object",
                            "text": REJECT_TEXT["not_object"]})
            continue
        sym = it.get("symbol")
        if sym is None or sym == "":
            rejects.append({"symbol": None, "code": "no_symbol",
                            "text": REJECT_TEXT["no_symbol"]})
            continue
        if not isinstance(sym, str):
            rejects.append({"symbol": None, "code": "symbol_not_str",
                            "text": REJECT_TEXT["symbol_not_str"]})
            continue
        if sym not in symbols:
            rejects.append({"symbol": sym, "code": "not_in_context",
                            "text": REJECT_TEXT["not_in_context"]})
            continue
        if watchlist is not None and sym not in watchlist:
            rejects.append({"symbol": sym, "code": "not_in_watchlist",
                            "text": REJECT_TEXT["not_in_watchlist"]})
            continue
        if sym in seen:
            # 同一个标的两条 = 自相矛盾，两条都不作数
            decisions.pop(sym, None)
            rejects.append({"symbol": sym, "code": "duplicate_symbol",
                            "text": REJECT_TEXT["duplicate_symbol"]})
            continue
        seen.add(sym)

        if "enter" in it and not isinstance(it["enter"], bool):
            rejects.append({"symbol": sym, "code": "enter_not_bool",
                            "text": REJECT_TEXT["enter_not_bool"]})
            continue
        if "exit" in it and not isinstance(it["exit"], bool):
            rejects.append({"symbol": sym, "code": "exit_not_bool",
                            "text": REJECT_TEXT["exit_not_bool"]})
            continue
        enter = it.get("enter", False)
        exit_ = it.get("exit", False)
        if enter and exit_:
            rejects.append({"symbol": sym, "code": "enter_and_exit",
                            "text": REJECT_TEXT["enter_and_exit"]})
            continue
        if exit_ and not positions.get(sym):
            rejects.append({"symbol": sym, "code": "exit_while_flat",
                            "text": REJECT_TEXT["exit_while_flat"]})
            continue
        if "add" in it and not isinstance(it.get("add"), bool):
            rejects.append({"symbol": sym, "code": "add_not_bool",
                            "text": REJECT_TEXT["add_not_bool"]})
            continue
        add = bool(it.get("add"))
        if add and exit_:
            rejects.append({"symbol": sym, "code": "add_and_exit",
                            "text": REJECT_TEXT["add_and_exit"]})
            continue
        if add and enter:
            rejects.append({"symbol": sym, "code": "add_and_enter",
                            "text": REJECT_TEXT["add_and_enter"]})
            continue
        if add and not positions.get(sym):
            rejects.append({"symbol": sym, "code": "add_while_flat",
                            "text": REJECT_TEXT["add_while_flat"]})
            continue
        stop = None
        if enter:
            stop = _strict_num(it.get("stop_distance"))
            if stop is None or stop <= 0:
                rejects.append({"symbol": sym, "code": "bad_stop",
                                "text": REJECT_TEXT["bad_stop"]})
                continue
        reason = it.get("reason")
        if not isinstance(reason, str):
            rejects.append({"symbol": sym, "code": "reason_not_str",
                            "text": REJECT_TEXT["reason_not_str"]})
            continue
        reason = reason.strip()
        if not reason:
            rejects.append({"symbol": sym, "code": "reason_empty",
                            "text": REJECT_TEXT["reason_empty"]})
            continue
        if len(reason) > MAX_REASON:
            rejects.append({"symbol": sym, "code": "reason_too_long",
                            "text": REJECT_TEXT["reason_too_long"]})
            continue
        diag = it.get("diag")
        if diag is None:
            diag = {}
        if not isinstance(diag, dict):
            rejects.append({"symbol": sym, "code": "bad_diag",
                            "text": REJECT_TEXT["bad_diag"]})
            continue
        try:
            size = len(json.dumps(diag, ensure_ascii=False).encode("utf-8"))
        except (TypeError, ValueError):
            size = MAX_DIAG_BYTES + 1
        if size > MAX_DIAG_BYTES:
            rejects.append({"symbol": sym, "code": "diag_too_big",
                            "text": REJECT_TEXT["diag_too_big"]})
            continue
        trail = None
        if "trailing_stop" in it and it["trailing_stop"] is not None:
            trail = _strict_num(it["trailing_stop"])
            if trail is None or trail <= 0:
                rejects.append({"symbol": sym, "code": "bad_trailing",
                                "text": REJECT_TEXT["bad_trailing"]})
                continue
        decisions[sym] = Decision(enter=enter, exit=exit_, add=add, stop_distance=stop,
                                  trailing_stop=trail, reason=reason, diag=diag)
    if not decisions:
        return {}, rejects, "invalid"
    return decisions, rejects, ("ok" if not rejects else "partial")

class Brain:
    """一个可插拔的判断来源。mode = "cmd" | "push"。

    push 模式是一个小状态机（§8.1）：

        pending --POST--> claimed --校验/落库--> applied
           |                  |
           |-- 超时 --> timeout（记一笔，这一拍不动手）
           |-- 新 bar 先到 --> superseded
           |-- 全不合法 --> invalid

    GET 不消费 pending（幂等）；没有请求时回 idle。
    """

    def __init__(self, mode="cmd", cmd=None, timeout_ms=DEFAULT_TIMEOUT_MS,
                 name=None, log_path=None, store=None, run_id_fn=None,
                 watchlist_fn=None, stop_event=None, extra_env=None, fp_suffix=None,
                 raw_path=None, prompt_source=None, dryrun_path=None,
                 prompt_source_fn=None, latest_bar_fn=None):
        self.mode = mode
        self.cmd = cmd
        # 只给这个子进程的环境变量（LLM 的 key / base_url / model 从这里进去）。
        # 不写进命令行：命令行会挂在 ps 里被同机任何人看到，也会写进 run_id 指纹。
        self.extra_env = dict(extra_env or {})
        # 指纹补充：LLM 的 model/base_url 在这里，key 不在（换 key 不该重开账户）
        self.fp_suffix = fp_suffix
        self.timeout_ms = int(timeout_ms)
        self.name = name or (cmd if cmd else "外部大脑（推送式）")
        self.log_path = log_path
        # 每次真问一次的原始往返（0600、约 200 行轮转、不进 SQLite）。
        # 页面「这一拍」的回答原文从这里取 —— push 模式原来恒为空就是因为没有这一层。
        self.raw_path = raw_path
        # prompt 是人写的还是默认的：只记来源，绝不记 prompt 原文。
        # 优先级：现读文件的 prompt_source_fn（用户刚改过就算 custom）> 启动时的快照 > default
        self.prompt_source = prompt_source
        self.prompt_source_fn = prompt_source_fn
        self.store = store                 # 判断落库（SQLite）
        self.run_id_fn = run_id_fn         # 写进哪一本账
        # 此刻的扫描清单。POST 到达时按它重校验 —— 建请求时的那份可能已经变了。
        self.watchlist_fn = watchlist_fn
        # 进程要退时置位：等待必须能被它打断，否则 SIGTERM 要等满一个超时
        self._stop = stop_event or threading.Event()
        self._lock = threading.Lock()
        self._log_lock = threading.Lock()  # jsonl 单写者：主循环和 POST 线程会同时来
        self._pending = None               # push：当前这一拍
        self._known = {}                   # request_id -> 结局（给 404/410 用）
        self._last = None
        # 上一拍真正发出去的上下文 + 当时的持仓：试问一拍要复用**同一份问题**，
        # 否则"改完提示词再问"跟原来那一拍比的不是同一个东西，等于白问。
        self._last_context = None
        self._last_positions = None
        # 最新一根 K 线的时间（拍的边界）。试问只认"当下这一拍"，历史拍不给试问。
        self.latest_bar_fn = latest_bar_fn
        # 试问流水（data/brain_dryrun.jsonl，0600、200 行轮转）；不进库、不占 run_id
        self.dryrun_path = dryrun_path
        self._source_hint = "live"   # live / replay：只决定原始往返日志怎么标来源
        self._procs = set()
        self.calls = 0

    def fingerprint(self):
        """这本账属于哪个大脑。换 brain 就是换账本，别让旧成交跟新判断对账。"""
        if self.mode == "push":
            base = "push:" + (self.name or "")
        else:
            base = "cmd:%s" % (self.cmd or "")
        return base + ("|" + self.fp_suffix if self.fp_suffix else "")

    def stop(self):
        """叫停：正在等的请求立刻放行，不再等满超时。"""
        self._stop.set()

    def has_pending(self):
        with self._lock:
            p = self._pending
            return bool(p is not None and p["status"] == "pending")

    def _watchlist(self):
        """此刻的扫描清单；没接就返回 None（= 不额外校验）。"""
        fn = self.watchlist_fn
        if fn is None:
            return None
        try:
            return set(fn() or ())
        except Exception:
            return None

    # ---------- 命令式 ----------
    def _ask_cmd(self, context):
        started = time.time()
        payload = json.dumps(context, ensure_ascii=False).encode("utf-8")
        try:
            argv = shlex.split(self.cmd or "")
        except ValueError as exc:
            return {"status": "invalid", "latency_ms": 0,
                    "error": "命令解析不了：%s" % exc, "raw": ""}
        if not argv:
            return {"status": "invalid", "latency_ms": 0, "error": "命令是空的", "raw": ""}
        try:
            # 不用 shell=True：命令行里一个引号就可能变成另一条命令。
            # start_new_session 让它自成一个进程组，超时时整组杀掉，不留孤儿。
            env = None
            if self.extra_env:
                env = dict(os.environ)
                env.update(self.extra_env)
            proc = subprocess.Popen(argv, stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    start_new_session=True, env=env)
        except Exception as exc:
            return {"status": "invalid", "latency_ms": 0,
                    "error": "起不来：%s: %s" % (type(exc).__name__, exc), "raw": ""}
        self._procs.add(proc)
        box = {"out": b"", "err": b"", "too_big": False, "eof": False}
        workers = [
            threading.Thread(target=self._feed, args=(proc, payload), daemon=True),
            threading.Thread(target=self._read_stdout, args=(proc, box), daemon=True),
            threading.Thread(target=self._read_stderr, args=(proc, box), daemon=True),
        ]
        for t in workers:
            t.start()
        deadline = started + self.timeout_ms / 1000.0
        try:
            while True:
                if box["eof"] or box["too_big"]:
                    break
                if self._stop.wait(0.05):        # 期间被叫停：立刻收手
                    self._kill(proc)
                    return {"status": "stopped",
                            "latency_ms": int((time.time() - started) * 1000),
                            "error": "进程要退，这一拍不等了", "raw": ""}
                if time.time() >= deadline:
                    self._kill(proc)
                    return {"status": "timeout",
                            "latency_ms": int((time.time() - started) * 1000),
                            "error": "超过 %.1f 秒没回话" % (self.timeout_ms / 1000.0),
                            "raw": ""}
            if box["too_big"]:
                # 边读边判：超过 1MB 立刻杀，不是等它说完再判断
                self._kill(proc)
                return {"status": "invalid",
                        "latency_ms": int((time.time() - started) * 1000),
                        "error": "输出超过 1MB，这不像是判断", "raw": ""}
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self._kill(proc)
        finally:
            self._procs.discard(proc)
            # 管道是我们开的，就得我们关：超时/叫停的那条路上读线程可能还挂着
            for f in (proc.stdin, proc.stdout, proc.stderr):
                try:
                    f.close()
                except (OSError, ValueError, AttributeError):
                    pass
        ms = int((time.time() - started) * 1000)
        err = (box["err"] or b"").decode("utf-8", "replace").strip()
        if proc.returncode != 0:
            # 子进程自己把原因说了，就直接用它的最后一行 ——
            # 用户在页面上要看到"key 无效"，不是"退出码 3"。
            tail = err.splitlines()[-1] if err else ""
            return {"status": "invalid", "latency_ms": ms,
                    "error": tail or ("大脑进程退出码 %d，没留一句话" % proc.returncode),
                    "raw": ""}
        out = (box["out"] or b"").decode("utf-8", "replace").strip()
        if not out:
            return {"status": "invalid", "latency_ms": ms,
                    "error": "什么都没输出%s" % (("（stderr: %s）" % err) if err else ""),
                    "raw": ""}
        try:
            return {"status": "ok", "latency_ms": ms, "error": None,
                    "raw": out[:MAX_STDERR], "payload": loads_strict(out)}
        except ValueError as exc:
            return {"status": "invalid", "latency_ms": ms,
                    "error": "输出的不是合法 JSON：%s" % exc, "raw": out[:MAX_STDERR]}

    @staticmethod
    def _feed(proc, payload):
        """把 context 写进 stdin 再关掉 —— 关流是对面子进程"我讲完了"的唯一信号。

        单独一个线程：子进程不读 stdin 时，写会堵在管道里，不能拖住主线程。
        """
        try:
            proc.stdin.write(payload)
            proc.stdin.flush()
        except (OSError, ValueError):
            pass
        finally:
            try:
                proc.stdin.close()
            except (OSError, ValueError):
                pass

    @staticmethod
    def _read_stdout(proc, box):
        """边读边数：超过上限就停手，不给它把内存写爆的机会。"""
        buf = []
        total = 0
        try:
            while True:
                chunk = proc.stdout.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                buf.append(chunk)
                if total > MAX_STDOUT:
                    box["too_big"] = True
                    break
        except (OSError, ValueError):
            pass
        box["out"] = b"".join(buf)
        box["eof"] = True

    @staticmethod
    def _read_stderr(proc, box):
        """stderr 只留尾巴：它是给人看的线索，不是数据。"""
        buf = b""
        try:
            while True:
                chunk = proc.stderr.read(4096)
                if not chunk:
                    break
                buf = (buf + chunk)[-MAX_STDERR:]
        except (OSError, ValueError):
            pass
        box["err"] = buf

    def _kill(self, proc):
        """先礼后兵：SIGTERM 整组，2 秒不走就 SIGKILL。"""
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except OSError:
            try:
                proc.kill()
            except OSError:
                pass
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except OSError:
                try:
                    proc.kill()
                except OSError:
                    pass
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
        except OSError:
            pass

    def close(self):
        """进程要退时把还活着的子进程收掉，别留孤儿。"""
        self._stop.set()
        with self._lock:
            procs = list(self._procs)
            p = self._pending
            if p is not None and p["status"] == "pending":
                p["status"] = "expired"
                p["event"].set()
        for proc in procs:
            self._kill(proc)

    # ---------- 推送式 ----------
    def context(self):
        """长驻 agent 来取：当前这一拍要它判断什么。幂等 —— 取多少次都是同一份。"""
        with self._lock:
            p = self._pending
            if p is None or p["status"] != "pending":
                return None
            return p["context"]

    def idle_block(self):
        """没有请求时的形状。GET 要能明确告诉对方"现在没事"。"""
        with self._lock:
            p = self._pending
            if p is not None and p["status"] == "pending":
                return {"request_id": p["request_id"], "status": "pending",
                        "deadline_ms": max(0, int(p["deadline"] - time.time() * 1000))}
        return {"request_id": None, "status": "idle"}

    def _expire_locked(self, p, why="timeout"):
        """锁内把这一拍判死：置终态 + 叫醒等待者。"""
        if p["status"] == "pending":
            p["status"] = "expired"
            self._known[p["request_id"]] = why
            p["event"].set()

    def submit(self, payload):
        """长驻 agent 来交判断。返回 (http_code, body, decisions)。

        第一个合法 POST 在锁内 claim + 校验 + 落库标记；同一个 request_id 之后：
        内容相同 200 duplicate、内容不同 409、过期 410、不认识 404。
        过期在入口就判（§8.4）：卡点交上来的判断不能先落库再装作过期。
        """
        rid = payload.get("request_id") if isinstance(payload, dict) else None
        with self._lock:
            p = self._pending
            if p is None:
                if rid in self._known:
                    return 410, {"status": "expired", "error": "这一拍已经结束了"}, {}
                return 404, {"status": "unknown", "error": "没有这个 request_id"}, {}
            if rid != p["request_id"]:
                if rid in self._known:
                    return 410, {"status": "expired",
                                 "error": "这一拍已经结束了（现在等的是 %s）"
                                          % p["request_id"]}, {}
                return 404, {"status": "unknown",
                             "error": "不认识的 request_id（现在等的是 %s）"
                                      % p["request_id"]}, {}
            if p["status"] == "pending" and time.time() * 1000 > p["deadline"]:
                # 入口判过期：即便等待线程还没醒，也一律不收
                self._expire_locked(p)
                return 410, {"status": "expired",
                             "error": "这一拍已经过期了（等了 %.1f 秒）"
                                      % (self.timeout_ms / 1000.0)}, {}
            if p["status"] == "applied":
                same = (json.dumps(payload, sort_keys=True, ensure_ascii=False)
                        == p.get("fingerprint"))
                if same:
                    return 200, {"status": "duplicate",
                                 "why": "这一拍已经收过同样的判断"}, p["decisions"]
                return 409, {"status": "conflict",
                             "error": "这一拍已经用过另一份判断了"}, {}
            if p["status"] != "pending":
                return 410, {"status": "expired",
                             "error": "这一拍已经结束（%s）" % p["status"]}, {}
            # 校验发生在锁里：并发两个 POST，只有一个能走到这里。
            # 用的是**此刻**的 watchlist，不是建请求时那份。
            decisions, rejects, status = parse_answer(
                payload, rid, set(p["context"]["symbols"]), p.get("positions") or {},
                watchlist=self._watchlist())
            p["status"] = "applied"
            p["decisions"], p["rejects"], p["result"] = decisions, rejects, status
            # push 模式的"回答原文"就是交上来的这份 body（cmd 模式是子进程的 stdout）。
            # 页面"这一拍"要能给人看原文，靠的就是这一句 + brain_raw.jsonl。
            try:
                # 交上来的 body 原样落盘会带 api_key 明文（ZCode 复检 P1）：
                # 先脱敏再序列化，落盘的只有"规范化后的判断"。
                p["submitted_raw"] = json.dumps(_redact(payload), ensure_ascii=False)
            except (TypeError, ValueError):
                p["submitted_raw"] = ""
            p["fingerprint"] = json.dumps(payload, sort_keys=True, ensure_ascii=False)
            p["latency_ms"] = int(time.time() * 1000 - p["created_ms"])
            self._known[rid] = status
            as_of, ms = p["context"]["as_of"], p["latency_ms"]
            event = p["event"]
        # 落库放到锁外：HTTP 线程不该在持 Brain 锁的同时去等数据库的锁
        persisted, persist_err = self._persist(as_of, decisions, rejects, status, ms, None)
        if not persisted:
            # 落不了库 = 重算时读不到 = 这一拍必须不动手，否则"看到的下单"和"重放的账"对不上
            with self._lock:
                p["decisions"], p["result"] = {}, "invalid"
                p["error"] = persist_err
                decisions, status = {}, "invalid"
        event.set()
        body = {"status": status, "decisions_n": len(decisions),
                "rejects_n": len(rejects or []), "rejects": rejects or []}
        if not persisted:
            body["error"] = persist_err
        return 200, body, decisions

    def _ask_push(self, context, positions=None):
        event = threading.Event()
        now = time.time() * 1000
        req = {"context": context, "request_id": context["request_id"],
               "status": "pending", "event": event, "decisions": {},
               "rejects": [], "created_ms": now,
               "deadline": now + self.timeout_ms, "positions": positions or {},
               "result": "timeout", "latency_ms": 0}
        with self._lock:
            old = self._pending
            if old is not None and old["status"] == "pending":
                # 上一拍没等到回答，新 bar 就来了：上一拍作废，不能拖住这一拍
                old["status"] = "superseded"
                self._known[old["request_id"]] = "superseded"
                old["event"].set()
            self._known.setdefault(context["request_id"], "pending")
            self._pending = req
        # 分片等待：一秒看一次，进程要退就立刻走，不陪着这个请求等满超时
        stopped = False
        while True:
            if event.wait(0.05):
                break
            if self._stop.is_set():
                stopped = True
                break
            if time.time() * 1000 > req["deadline"]:
                break
        ms = int(time.time() * 1000 - now)
        with self._lock:
            status = req["status"]
            if stopped and status == "pending":
                self._expire_locked(req, why="stopped")
                status = "stopped"
            elif not event.is_set() and status == "pending":
                self._expire_locked(req)
                status = "expired"
            if status == "expired":
                status = "timeout"
        base = {"request_id": req["request_id"], "as_of": context["as_of"],
                "decisions": {}, "rejects": []}
        if status == "applied":
            out = dict(base, status=req["result"], latency_ms=ms,
                       decisions=req["decisions"], rejects=req["rejects"],
                       error=req.get("error"),
                       submitted_raw=req.get("submitted_raw") or "")
            return out
        if status == "superseded":
            return dict(base, status="superseded", latency_ms=ms,
                        error="这一拍还没等到回答，就被下一拍顶掉了")
        if status == "stopped":
            return dict(base, status="stopped", latency_ms=ms,
                        error="进程要退，这一拍不等了")
        return dict(base, status="timeout", latency_ms=ms,
                    error="超过 %.1f 秒没人来交判断" % (self.timeout_ms / 1000.0))

    # ---------- 对外 ----------
    def ask(self, context, positions=None):
        """问一次。永远返回一个结果字典，不抛异常 —— 判断失败不能拖垮系统。

        原始往返日志里的来源标记来自 `self._source_hint`（`live` 实时心跳 /
        `replay` 预热重放），由 BrainSession 在调用前写好 —— 回放问的问题不该
        冒充"今晚那一拍真问过"。签名不改，第三方实现的 Brain 形状不用跟着动。
        """
        self.calls += 1
        self._last_context = context
        # 深拷贝：仓位是按拍算出来的临时字典，别让后面改账本时连带改掉"这一拍问的是什么"
        self._last_positions = copy.deepcopy(positions or {})
        if self.mode == "push":
            res = self._ask_push(context, positions)   # 校验/落库在 submit 里做完了
            res.setdefault("request_id", context["request_id"])
            res.setdefault("as_of", context["as_of"])
        else:
            res = self._ask_cmd(context)
            if res["status"] == "ok":
                decisions, rejects, status = parse_answer(
                    res.get("payload"), context["request_id"],
                    set(context["symbols"]), positions or {},
                    watchlist=self._watchlist())
                persisted = True
                if decisions or rejects or status != "ok":
                    persisted, persist_err = self._persist(
                        context["as_of"], decisions, rejects, status,
                        res["latency_ms"], None)
                res["decisions"], res["rejects"] = decisions, rejects
                res["status"] = status
                res["request_id"] = context["request_id"]
                res["as_of"] = context["as_of"]
                if status == "invalid":
                    res["error"] = rejects[0]["text"] if rejects else "没有一条能用"
                if not persisted:
                    res["decisions"], res["status"] = {}, "invalid"
                    res["error"] = persist_err
                res.pop("payload", None)
            else:
                res["decisions"], res["rejects"] = {}, []
                res["request_id"] = context["request_id"]
                res["as_of"] = context["as_of"]
                if res["status"] != "stopped":
                    self._persist(context["as_of"], {}, [], res["status"],
                                  res.get("latency_ms") or 0, res.get("error"))
        # 页面"这一拍大脑往返"要能说清"发出去多少东西"：只给条数不够，
        # 用户看不出"是不是把整份行情都塞过去了"。字数在这里量，不额外算。
        try:
            res["req_chars"] = len(json.dumps(context, ensure_ascii=False))
        except (TypeError, ValueError):
            res["req_chars"] = None
        res["req_symbols"] = len(context.get("symbols") or [])
        # 上下文 v2 的三个人话字段：大脑看到的是第几版、这一份多大、有没有被裁
        res["req_version"] = context.get("context_version")
        res["req_bytes"] = context.get("ctx_bytes")
        res["req_truncated"] = context.get("ctx_truncated")
        self._last = res
        self._append_raw(res, context, source=getattr(self, "_source_hint", "live"))
        return res

    def _prompt_source_now(self):
        """这一笔流水该标的提示词来源：能现读就现读，读不出来退回启动时的快照。"""
        fn = getattr(self, "prompt_source_fn", None)
        if callable(fn):
            try:
                got = fn()
                if got in ("default", "custom"):
                    return got
            except Exception:       # 读文件失败不该影响判断，退回快照
                pass
        return self.prompt_source or "default"

    # ---------- 试问一拍（dry-run） ----------

    @staticmethod
    def _act_of(d, held=False):
        """一句人话：这条判断是买、加、卖，还是"看过了不动手"。"""
        if getattr(d, "exit", False):
            return "卖出"
        if getattr(d, "add", False):
            return "加仓"
        if getattr(d, "enter", False):
            return "加仓" if held else "买入"
        return "不动手"

    def dryrun(self):
        """拿刚才那一拍的**同一份问题**再问一次，只看它怎么答。返回 (code, body)。

        边界（v1.19 §5.4）：只发一次请求；不下单、不写账本、不占 `run_id`、
        不写 `brain_decisions`；只写 `data/brain_dryrun.jsonl`。
        这样"我改了提示词，它会怎么答"可以在不动账的前提下问清楚。
        """
        if self.mode == "push":
            return 409, {"ok": False,
                         "error": "推送式大脑没法在这里试问",
                         "hint": "推送式的判断由你自己交回来；要试问就先用命令式或 LLM 大脑"}
        ctx = self._last_context
        if not isinstance(ctx, dict):
            return 409, {"ok": False,
                         "error": "这一拍还没问过大脑，没有可以复用的问题",
                         "hint": "等这一根 K 线跑完一拍（收盘后会自己问一次）再点"}
        # 只拿当下这一拍问：库里存的上一拍上下文如果已经过期，试问出来的答案
        # 回答的不是"现在"，容易误导 —— 摆明拒绝，别拿历史问题冒充此刻。
        want = None
        fn = getattr(self, "latest_bar_fn", None)
        if callable(fn):
            try:
                want = fn()
            except Exception:            # 拿不到就当没有这层检查
                want = None
        got = ctx.get("as_of")
        if want is not None and got is not None and got != want:
            return 409, {"ok": False,
                         "error": "手上这份问题已经过期（问的是 %s 那一拍，现在最新是 %s）"
                                  % (_bar_text(got), _bar_text(want)),
                         "hint": "试问只问当下这一拍：等这根 K 线收盘、系统重新问过一次再来"}
        from . import cycle as cycle_mod          # 局部导入：cycle 也会 import 本模块的常量
        try:
            asked = json.loads(json.dumps(ctx, ensure_ascii=False))
        except (TypeError, ValueError):
            return 500, {"ok": False, "error": "这一拍的上下文读不出来",
                         "hint": "重启后再试；账本没动"}
        base = asked.get("request_id") or request_id_for(asked.get("as_of"))
        # 换一个 request_id：试问绝不能冒充真实那一拍，否则日志里两个"同一拍"分不开
        asked["request_id"] = "%s-dry" % base
        positions = self._last_positions or {}
        res = self._ask_cmd(asked)
        status = res.get("status")
        decisions, rejects = {}, []
        if status == "ok":
            decisions, rejects, status = parse_answer(
                res.get("payload"), asked["request_id"],
                set(asked.get("symbols") or []), positions,
                watchlist=self._watchlist())
        answer = str(res.get("raw") or "")
        # 状态之外还得给一句人话：用户看到的不能是"没用，原因自己猜"。
        err = res.get("error")
        if status in ("ok", "partial"):
            err = None
        elif err is None:
            err = (rejects[0]["text"] if rejects
                   else "这一拍它没给出能用的判断（原因没写）")
        body = {"ok": True, "dry": True,
                "as_of": asked.get("as_of"),
                "request_id": asked["request_id"],
                "status": status,
                "latency_ms": res.get("latency_ms"),
                "error": err,
                "answer_raw": answer[:cycle_mod.ANSWER_MAX],
                "answer_truncated": len(answer) > cycle_mod.ANSWER_MAX,
                "usable": [{"symbol": sym, "action": self._act_of(d, sym in positions),
                            "reason": (getattr(d, "reason", "") or "")[:200]}
                           for sym, d in sorted(decisions.items())],
                "rejects": rejects,
                "prompt_source": self._prompt_source_now(),
                "req_symbols": len(asked.get("symbols") or []),
                "req_bytes": asked.get("ctx_bytes"),
                "req_chars": len(json.dumps(asked, ensure_ascii=False))}
        self._append_dryrun(body)
        return 200, body

    def _append_dryrun(self, body):
        """试问的留痕。写失败只吞掉自己 —— 试问失败也不该影响交易。"""
        from . import cycle as cycle_mod
        path = self.dryrun_path
        if not path and self.raw_path:
            path = os.path.join(os.path.dirname(self.raw_path) or ".", "brain_dryrun.jsonl")
        if not path:
            return
        try:
            cycle_mod.append_raw(path, {
                "bar_ts": body.get("as_of"),
                "request_id": body.get("request_id"),
                "ts": int(time.time() * 1000),
                "status": body.get("status"),
                "latency_ms": body.get("latency_ms"),
                "source": "dryrun",
                "request": {"symbols": body.get("req_symbols"),
                            "chars": body.get("req_chars"),
                            "prompt_source": body.get("prompt_source")},
                "answer_raw": body.get("answer_raw"),
                "answer_truncated": body.get("answer_truncated"),
                "rejects": body.get("rejects") or [],
                "error": body.get("error"),
            }, keep=cycle_mod.DRYRUN_KEEP_LINES)
        except Exception:
            pass

    def _append_raw(self, res, context, source="live"):
        """每次真问一次，落一行原始往返（`data/brain_raw.jsonl`）。

        只记"问的是什么形状、答的是什么原文、结局是什么"：
        - 不记 key、不记 base_url、不记 prompt 原文（只记 prompt 是自定义还是默认）；
        - `answer_raw` 截 2000 字符，页面够看；
        - push 模式下 `raw` 本来为空，`submit` 收到的那份 body 就是"原文"（见 submit）。
        写失败只吞掉自己 —— 留痕不能拖垮交易。
        """
        if not self.raw_path:
            return
        from . import cycle as cycle_mod
        try:
            bar_ts = int(context.get("as_of"))
        except (TypeError, ValueError):
            return
        answer = res.get("raw") or res.get("submitted_raw") or ""
        answer = str(answer)
        try:
            cycle_mod.append_raw(self.raw_path, {
                "bar_ts": bar_ts,
                "request_id": res.get("request_id") or context.get("request_id"),
                "ts": int(time.time() * 1000),
                "status": res.get("status"),
                "latency_ms": res.get("latency_ms"),
                "source": source,
                "request": {
                    "symbols": len(context.get("symbols") or []),
                    "n_symbols": len(context.get("symbols") or []),
                    "chars": res.get("req_chars"),
                    "context_version": context.get("context_version"),
                    "intervals": list(context.get("context_tfs") or []),
                    "prompt_source": self._prompt_source_now(),
                },
                "answer_raw": answer[:cycle_mod.ANSWER_MAX],
                "answer_truncated": len(answer) > cycle_mod.ANSWER_MAX,
                "rejects": res.get("rejects") or [],
                "error": res.get("error"),
            })
        except Exception:            # 留痕是旁路，任何异常都不能冒到判断链上
            pass

    def _persist(self, as_of, decisions, rejects, status, latency_ms, error):
        """判断按 (bar_ts, symbol) 落库 —— 重算时只读这里。留痕写 jsonl。

        返回 (ok, error)：写不进去必须让调用方知道，那一拍按不动手处理。
        被拒的条目也落一行（diag[REJECT_KEY] = code），重放时能看到"这条为什么没生效"，
        但读库时会跳过它们 —— 拒掉的判断永远不能变成决策。
        合法判断的 diag 里就算带 rejected 字段也照常存、照常重放（那个键不是我们的记号）。
        """
        ok = True
        if self.store is not None and self.run_id_fn is not None:
            rows = [{"bar_ts": int(as_of), "symbol": sym,
                     "enter": d.enter, "exit": d.exit,
                     "stop_distance": d.stop_distance,
                     "trailing_stop": d.trailing_stop,
                     # diag 是大脑自己写的，可能顺手把 key 塞进去（"我用的是这把"）：
                     # 落库前按同一套敏感键脱敏，口径是**脱敏优先**——库里不留明文，
                     # 也不另存一份未脱敏的展示字段。
                     "reason": d.reason,
                     "diag": _with_add(_redact(_clean_diag(d.diag)), d.add),
                     "request_id": request_id_for(as_of)}
                    for sym, d in (decisions or {}).items()]
            for r in rejects or []:
                if not r.get("symbol"):
                    continue           # 没有标的的拒因（整份格式错）只进 jsonl
                rows.append({"bar_ts": int(as_of), "symbol": r["symbol"],
                             "enter": False, "exit": False,
                             "stop_distance": None, "trailing_stop": None,
                             "reason": r.get("text") or "",
                             "diag": {REJECT_KEY: r.get("code") or "rejected",
                                      "text": r.get("text") or ""},
                             "request_id": request_id_for(as_of)})
            if rows:
                try:
                    self.store.put_brain_decisions(self.run_id_fn(), rows)
                except Exception as exc:      # 不许吞：这一次必须算失败
                    ok = False
                    error = ("判断没能落库（%s: %s），这一拍按不动手处理"
                             % (type(exc).__name__, exc))
        if status in ("ok", "partial") and decisions and not ok:
            status = "invalid"
        self._append_log({"request_id": request_id_for(as_of), "as_of": int(as_of),
                          "status": status, "latency_ms": latency_ms,
                          "decisions": [{"symbol": s, "enter": d.enter, "exit": d.exit,
                                         "add": bool(d.add),
                                         "stop_distance": d.stop_distance,
                                         "reason": d.reason}
                                        for s, d in (decisions or {}).items()],
                          "rejects": rejects or [], "error": error,
                          "persisted": ok,
                          "ts": int(time.time() * 1000)})
        return ok, error

    def _append_log(self, row):
        if not self.log_path:
            return
        line = json.dumps(row, ensure_ascii=False)
        with self._log_lock:               # 单写者，写完就落盘
            try:
                os.makedirs(os.path.dirname(self.log_path) or ".", exist_ok=True)
                with open(self.log_path, "a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
                    fh.flush()
                    os.fsync(fh.fileno())
            except OSError:
                pass

    def block(self):
        """给页面用的形状（payload.brain）。字段定死，前端照这个写。"""
        last = self._last or {}
        decided = last.get("decisions") or {}
        one_sym = next(iter(decided.keys()), None)
        one = decided.get(one_sym) if one_sym else None
        state = last.get("status") or "idle"
        # stopped 是内部终态：进程要退了，这一拍不等了。对外不新增第八个状态
        # （契约七值 + 页面表都不动），一律按 timeout 展示，原因留在 error 里。
        if state == "stopped":
            state = "timeout"
        return {
            "enabled": True,
            "name": self.name,
            "kind": "push" if self.mode == "push" else "cmd",
            "mode": self.mode,                 # 旧字段，留着不破坏老页面
            "state": state,
            "status": state,
            "request_id": last.get("request_id"),
            "as_of": last.get("as_of"),
            "latency_ms": last.get("latency_ms"),
            "last_decisions_n": len(decided),
            "decisions_n": len(decided),
            "rejects_n": len(last.get("rejects") or []),
            "rejects": last.get("rejects") or [],
            # 旧字段名（errors/why）：老页面在读它。新代码请用 rejects + code。
            "errors": [{"symbol": r.get("symbol"), "why": r.get("text"),
                        "code": r.get("code")}
                       for r in (last.get("rejects") or [])],
            "last_symbol": one_sym,
            "last_reason": (one.reason if one else None),
            "last_action": ("进场" if (one and one.enter) else
                            "离场" if (one and one.exit) else
                            "不动" if one else None),
            "last_error": last.get("error"),
            # 这一拍"往返"的两个只读事实（v1.18 第 4 步）：
            # 请求：问了几句标的、发了多少字符；回答：模型/命令的原文（截断）。
            # 原文只给页面看，不参与决策、不回写账本。
            "request": {"symbols": last.get("req_symbols"),
                        "chars": last.get("req_chars"),
                        "version": last.get("req_version"),
                        "bytes": last.get("req_bytes"),
                        "truncated": last.get("req_truncated"),
                        "request_id": last.get("request_id"),
                        "as_of": last.get("as_of")},
            # push 模式的"原文"是交上来的 body（`submitted_raw`），cmd 模式是 stdout（`raw`）
            "answer": (last.get("raw") or last.get("submitted_raw") or "")[:2000],
            "error": last.get("error") or (
                "进程要退，这一拍不等了" if last.get("status") == "stopped" else None),
            "calls": self.calls,
            "timeout_ms": self.timeout_ms,
            "log_path": self.log_path,
        }


class BrainSession:
    """一次重建里，所有标的的策略实例共用的那一份东西。

    pipeline 给每个标的造一个独立策略实例（策略要把状态挂在自己身上），
    但 Brain 是「一次看全部」的 —— 所以实例之间共享 session：
    这一拍谁先问，谁就触发一次批量调用，其余标的读同一份结果。
    """

    def __init__(self, brain=None, decisions=None, timeframe="4h"):
        self.brain = brain
        self.timeframe = timeframe
        self.decisions = dict(decisions or {})   # (bar_ts, symbol) -> row（库里读出来的）
        self.bars = {}
        self._by_id = {}
        self._index = {}                  # symbol -> {bar_ts: i}
        self.account = {}
        self.positions = {}
        self.context_bars = {}            # {symbol: {interval: bars}}：上下文周期（1h/15m）
        self.risk = {}                    # 账户块里的风控约束（数字来自 policy）
        self.recent_trades = []           # 最近几笔已平仓：给大脑一点记忆
        self._asked = {}                  # as_of -> {symbol: Decision}
        self.ask_from_ts = None           # None = 只问最新一拍
        self.asked_before = None          # 上次已经问过到哪一根（库里 meta）
        self.asked_as_of = set()          # 这次重建里问过哪些拍
        # v1.20：暂停的那些拍**不打扰大脑**（问了也不执行，等于白花一次 token）。
        # None = 从没暂停过。
        self.paused_at = None
        # 启动后第一次重建时对"最新那根"补问的那一次，不是心跳那一拍。
        # Runner 跑完第一拍会把它置 True，之后最新根的问才算 live（见 source_for）。
        self.live_started = False

    def set_live(self, cash=None, equity=None, positions=None,
                 max_positions=None, sizing=None, risk=None, recent_trades=None):
        """pipeline 每次问之前把**这一刻**的真实牌桌递进来。

        为什么必须这样：以前这里用的是"上一次重算出来的 payload"，而那份 payload
        里根本没有持仓（`account` 没有 `open` 字段），于是大脑看到的永远是空仓 ——
        它说要平仓，校验就回 exit_while_flat 恒拒；它也不知道手里有多少现金。
        现在仓位/现金由 pipeline 当场给，和后面真正下单的是同一份 state。
        """
        self.account = {"cash": (round(cash, 2) if cash is not None else None),
                        "equity": (round(equity, 2) if equity is not None else None),
                        "max_positions": max_positions,
                        "sizing": sizing}
        self.positions = dict(positions or {})
        if risk is not None:
            self.risk = dict(risk)
        if recent_trades is not None:
            self.recent_trades = list(recent_trades)[-5:]

    def bind_context(self, context_bars):
        """上下文周期（1h/15m）的 K 线：切到 klines_v2 之后才有，没有就空着。

        空着不是"省略"：`build_context` 会在每个标的的 context 里写
        `{"missing": true, "note": ...}` —— 大脑看到的是"这个周期没数据"，
        而不是以为 1h 和 4h 一样。
        """
        self.context_bars = dict(context_bars or {})

    def _my_last(self, ts):
        """每个标的上一次（严格早于这一拍）大脑自己说了什么。

        只读同一本账里已经落库的判断（`self.decisions`），不重新问 —— 这是记忆，
        不是又一次判断。理由截 120 字，够它认出"我上次说等回踩"。
        """
        out = {}
        for (bar_ts, sym), row in self.decisions.items():
            if bar_ts >= ts:
                continue
            prev = out.get(sym)
            if prev is not None and prev[0] >= bar_ts:
                continue
            action = ("离场" if row.get("exit") else
                      ("加仓" if (_split_add(row.get("diag"))[1] or row.get("add")) else
                       ("买入" if row.get("enter") else "不动手")))
            out[sym] = (bar_ts, {"action": action,
                                 "reason": row.get("reason") or ""})
        return {s: v[1] for s, v in out.items()}

    def bind(self, bars_by_symbol, account=None, positions=None):
        """每次重建都要重新绑：库里读出来的 bars 是新对象，id() 会变。"""
        self.bars, self._by_id, self._index = {}, {}, {}
        for sym, bars in bars_by_symbol.items():
            if not bars:
                continue
            self.bars[sym] = bars
            self._by_id[id(bars)] = sym
            self._index[sym] = {b["ts"]: i for i, b in enumerate(bars)}
        if account is not None:
            self.account = account
        if positions is not None:
            self.positions = positions
        self._asked = {}
        self.asked_as_of = set()

    def symbol_of(self, bars):
        return self._by_id.get(id(bars))

    def _latest_ts(self):
        latest = None
        for bars in self.bars.values():
            if bars:
                t = bars[-1]["ts"]
                latest = t if latest is None else max(latest, t)
        return latest

    def _may_ask(self, ts):
        """这一拍值不值得打扰外部大脑。

        触发条件是「最新已收盘 bar 比上一次问过的更新」，不是「inserted > 0」——
        后者会漏掉"重启后第一拍正好有一根新收盘 K 线"这种情况。
        """
        if self.asked_before is not None and ts <= self.asked_before:
            return False
        if self.ask_from_ts is not None and self.asked_before is None:
            return ts >= self.ask_from_ts     # warmup：把最近 N 根一次补问（只补一次）
        return ts == self._latest_ts()

    def decision(self, sym, bars, i, held):
        """这一拍这个标的的判断：先读库（重算就该读旧判断），没有再问。"""
        ts = bars[i]["ts"]
        if self.paused_at and self.paused_at(ts):
            # 暂停：这一拍不问、也不拿旧判断去下单（真去下单的拦截在 pipeline 里，
            # 这里是省掉那一次外部往返）。
            return Decision(reason="账户暂停中：这一拍不问大脑，也不下单")
        row = self.decisions.get((ts, sym))
        if row is not None:
            diag, add = _split_add(row.get("diag"))
            return Decision(enter=bool(row.get("enter")), exit=bool(row.get("exit")),
                            add=add or bool(row.get("add")),
                            stop_distance=row.get("stop_distance"),
                            trailing_stop=row.get("trailing_stop"),
                            reason=row.get("reason") or "", diag=diag)
        if self.brain is None:
            return Decision(reason="没接大脑，这一拍不动")
        if not self._may_ask(ts):
            # 库里没有 = 这一拍没问过 = 不动手。绝不偷偷换成内置策略。
            return Decision(reason="这一拍没有大脑判断（没问过），不动")
        got = self._asked.get(ts)
        if got is None:
            got = self._ask_all(ts, held, sym)
            self._asked[ts] = got
            self.asked_as_of.add(ts)
            for s, d in got.items():
                self.decisions[(ts, s)] = {
                    "bar_ts": ts, "symbol": s, "enter": d.enter, "exit": d.exit,
                    "add": bool(d.add),
                    "stop_distance": d.stop_distance, "trailing_stop": d.trailing_stop,
                    "reason": d.reason, "diag": d.diag or {}}
        d = got.get(sym)
        if d is None:
            return Decision(reason="大脑这一拍没给这个标的判断，不动")
        return d

    def _ask_all(self, ts, held=None, sym=None):
        """一次请求覆盖全部标的。谁先问谁触发，其余标的读同一份结果。

        喂进去的是**截止到 ts 为止**的 K 线，不是全部：问历史那一拍时，
        它只该看到那一拍之前发生过什么，不能提前看到未来。
        """
        upto = {}
        for s, bars in self.bars.items():
            i = self._index.get(s, {}).get(ts)
            if i is not None:
                upto[s] = bars[:i + 1]
        ctx = build_context(ts, upto, positions=self.positions,
                           account=self.account, timeframe=self.timeframe,
                           timeout_ms=self.brain.timeout_ms,
                           context_bars=self.context_bars,
                           params={"context_tfs": context.CONTEXT_TFS,
                                   "risk": self.risk,
                                   "recent_trades": self.recent_trades,
                                   "my_last": self._my_last(ts)})
        hint = getattr(self.brain, "_source_hint", None)
        if hint is not None:                 # 第三方 Brain 形状没有这个字段，就不写
            self.brain._source_hint = self.source_for(ts)
        res = self.brain.ask(ctx, positions=self.positions)
        return res.get("decisions") or {}

    def source_for(self, ts):
        """这一问是实时心跳、启动补问，还是回放。

        - `live`：心跳那一拍真问的（最新那根，且系统已经跑完过第一拍）；
        - `warmup`：启动后第一次重建时对"最新那根"补问的那一次 —— 它确实是实时数据，
          但不是心跳触发的那一拍，原始往返日志里单独标，页面也照实说；
        - `replay`：往前翻历史。

        leader seq505 的观察就出在这里：以前只要 `ts == 最新根` 就写 `live`，
        于是重启时补问的那一次被当成"今晚这一拍真问过"。
        """
        newest = max((b[-1]["ts"] for b in self.bars.values() if b), default=None)
        if newest is None or ts == newest:
            return "live" if self.live_started else "warmup"
        return "replay"


class BrainStrategy(Strategy):
    """把 Brain 伪装成一个策略插件，这样 pipeline / snapshot 一行都不用改。"""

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
