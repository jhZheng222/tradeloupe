"""一拍一档：`/api/cycle` 与 `/api/light` 的数据层（v1.18 第 5 步）。

为什么要在内存里留一份"最近 12 拍"：
页面的「这一拍」原来是从 `/api/state` 的 `account.last_eval + brain` 拼出来的 ——
那是**账户视角的最后一拍**，问不了"上一拍"、"前三拍"，也没法区分"这一拍没问过大脑"
和"这一拍没记录原文"。而 `brain_decisions` 表是账本，读取它的时刻是"重算/对账"，
不该拿来当展示缓存（12-31 后还要对它做空表对账）。所以：

- 最近 12 拍放 **Runner 内存环形缓冲**（不落库、不占磁盘）；
- 每一拍一行：`bar_ts` 为键，同一根 K 线上的多次心跳**覆盖**同一条（拍是 K 线，不是心跳）；
- 缺什么就如实说缺什么：`found=false` / `brain.asked=false` / `answer=null`，
  绝不用别的拍的数字填这一拍，也绝不冒充 `brain_decisions` 表。

`brain_raw.jsonl` 是另一件事：每次**真问**大脑（cmd / push 收到判断）一行原始往返，
0600、约 200 行轮转、不进 SQLite。`/api/cycle` 的回答原文取自这里，
所以"回答原文"这一栏的生命周期跟内存环解耦（重启后内存空了，原文还在）。
"""
from __future__ import annotations

import json
import os

CYCLE_KEEP = 12                # 内存里留几拍
RAW_KEEP_LINES = 200           # brain_raw.jsonl 留多少行
DRYRUN_KEEP_LINES = 200        # brain_dryrun.jsonl 留多少行
ANSWER_MAX = 2000              # 页面能看到的回答原文上限（字符）
SYMBOLS_MAX = 24               # 一拍最多回多少个标的（观察池上限就是 24）
LIGHT_MAX_BYTES = 200 * 1024   # /api/light 的体积红线（24 标的也要远低于它）

MISSING_DOC = "这一拍没记录原文"
MISSING_BEAT = "这一拍没发生（不在最近 12 拍里，或者那时系统没在跑）"


def _now_ms():
    import time
    return int(time.time() * 1000)


def _merge_same_bar(old, new):
    """同一根 K 线的第二次心跳只是刷新数字，别把已经记下的成交擦掉。

    心跳是 60 秒一次、拍是 4 小时一根：成交只发生在换拍那一刻的事件里，
    下一次心跳再装这一拍时桶已经空了 —— 直接覆盖会让第 6 段"这一拍成交"
    在页面上闪一下就消失（ZCode 复检 P1）。
    """
    out = dict(new)
    if not out.get("executed") and old.get("executed"):
        out["executed"] = old["executed"]
    # 真实档案件的成交挂在 symbols[符号]["executed"] 上（build_entry 装的），
    # 顶层那个是早先测试用的假形状 —— 两层都要看，否则第二次心跳一样会把成交擦掉。
    old_syms = old.get("symbols") or {}
    new_syms = dict(out.get("symbols") or {})
    for sym, row in new_syms.items():
        if not isinstance(row, dict) or row.get("executed"):
            continue
        prev = (old_syms.get(sym) or {}).get("executed")
        if prev:
            new_syms[sym] = dict(row, executed=prev)
    if new_syms:
        out["symbols"] = new_syms
    return out


class CycleBook:
    """最近 N 拍的只读档：按 bar_ts 去重，满了挤掉最旧的一条。"""

    def __init__(self, keep=CYCLE_KEEP):
        self.keep = int(keep)
        self._items = []          # 按写入顺序，旧的在前
        # 写的人在跑批线程（_record_beat），读的人在 HTTP 线程（/api/cycle）。
        # list 本身不是线程安全的：一边重建列表、一边遍历，轻则读到半份，重则
        # "list changed size during iteration"。这里加锁，读者拿到的是快照。
        import threading as _threading
        self._lock = _threading.Lock()

    def put(self, entry):
        """写一拍。同一 bar_ts 覆盖（心跳多次，拍只有一次）。"""
        bar_ts = entry.get("bar_ts")
        if bar_ts is None:
            return entry
        with self._lock:
            old = next((e for e in self._items if e.get("bar_ts") == bar_ts), None)
            if old is not None:
                entry = _merge_same_bar(old, entry)
            self._items = [e for e in self._items if e.get("bar_ts") != bar_ts]
            self._items.append(entry)
            if len(self._items) > self.keep:
                self._items = self._items[-self.keep:]
        return entry

    def bar_ts_list(self):
        with self._lock:
            return [e.get("bar_ts") for e in self._items]

    def get(self, bar_ts=None):
        """不给 bar_ts 就是最新一拍；给了就精确定位，找不到返回 None。"""
        with self._lock:
            items = list(self._items)
        if not items:
            return None
        if bar_ts is None:
            return items[-1]
        try:
            want = int(bar_ts)
        except (TypeError, ValueError):
            return None
        for e in reversed(items):
            if e.get("bar_ts") == want:
                return e
        return None

    def __len__(self):
        with self._lock:
            return len(self._items)


# ---------- brain_raw.jsonl ----------

def raw_path_for(data_dir):
    return os.path.join(data_dir, "brain_raw.jsonl")


def dryrun_path_for(data_dir):
    """试问一拍的流水（`data/brain_dryrun.jsonl`）。

    单独一个文件、不写库、不占 run_id：它记的是"我想看看它会怎么答"，
    和"这一拍真的问了、真的下了单"是两件事，混在 brain_raw.jsonl 里会让
    「这一拍」把一次试问当成真实往返念出来。
    """
    return os.path.join(data_dir, "brain_dryrun.jsonl")


def append_raw(path, rec, keep=RAW_KEEP_LINES):
    """写一行原始往返，0600，超过 keep 行就把老的挤掉。

    轮转用"读-写临时文件-换名"：一次最多 200 行、几十 KB，代价可以忽略，
    换来的是这个文件永远不会长大（用户不需要关心日志清理）。
    """
    if not path:
        return False
    # 回答原文一律截到 ANSWER_MAX：页面只显示这么多，留全份没有意义（还会把文件撑大）
    rec = dict(rec)
    raw = rec.get("answer_raw") or ""
    if len(raw) > ANSWER_MAX:
        rec["answer_raw"] = raw[:ANSWER_MAX]
        rec["answer_truncated"] = True
    line = json.dumps(rec, ensure_ascii=False, separators=(",", ":"))
    try:
        d = os.path.dirname(path) or "."
        os.makedirs(d, exist_ok=True)
        old = []
        if os.path.exists(path):
            with open(path, encoding="utf-8") as fh:
                old = fh.read().splitlines()
        old = [x for x in old if x.strip()]
        old = old[-(keep - 1):] if keep > 0 else []
        tmp = path + ".tmp"
        # 临时文件从创建那一刻就是 0600：先 open 再 chmod 的那一瞬间，
        # 里面的回答原文是全机器可读的（哪怕只有毫秒）。
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            for x in old:
                fh.write(x + "\n")
            fh.write(line + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        return True
    except OSError:
        return False


def read_raw(path, bar_ts=None, limit=200):
    """读回原始往返（新的在后）。给了 bar_ts 就只留同一拍的。"""
    if not path or not os.path.exists(path):
        return []
    out = []
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if bar_ts is not None:
                    try:
                        if int(rec.get("bar_ts")) != int(bar_ts):
                            continue
                    except (TypeError, ValueError):
                        continue
                out.append(rec)
    except OSError:
        return []
    return out[-limit:]


def latest_raw(path, bar_ts, request_id=None):
    """同一拍可能有多条原始往返（启动补问、重试、回放）。挑哪一条：

    1. 先按 `request_id` 认（同一拍的补问/重试 request_id 相同，回放的不一定）；
    2. 同样匹配时**优先 live**（真心跳那一拍问的），再 warmup，最后 replay；
    3. 还是没有就取最后一条。
    """
    got = read_raw(path, bar_ts=bar_ts)
    if not got:
        return None
    if request_id:
        same = [r for r in got if r.get("request_id") == request_id]
        if same:
            got = same
    # 口径与离线页（build_page.load_beats）一致：**live 优先，其余取更晚那条**。
    # 以前 warmup 永远压 replay，同一拍里"回放更晚"时两边会挑出不同的那句原文。
    live = [r for r in got if r.get("source") == "live"]
    if live:
        return live[-1]
    return got[-1]


# ---------- 组装 ----------

def _num(v, n=2):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if f != f or f in (float("inf"), float("-inf")):
        return None
    return round(f, n)


def build_entry(bar_ts, cycle, at, new_bars, brain_block, decisions, executed,
                account=None, notes=None):
    """把一拍装成一条档案件。

    `brain_block`：`runner.brain_block()` 的形状（enabled/state/request/rejects/answer）。
    `decisions`：{symbol: last_decision}（snapshot 里那块，含 action/risk_state/reason）。
    `executed`：{symbol: {"kind": "fill"/"exit", "text": ...}} 本拍真成交/真平仓。
    """
    brain = None
    if brain_block and brain_block.get("enabled") is not False:
        req = brain_block.get("request") or {}
        brain = {
            "name": brain_block.get("name"),
            "kind": brain_block.get("kind"),
            "state": brain_block.get("state") or brain_block.get("status") or "idle",
            "status": brain_block.get("status") or brain_block.get("state") or "idle",
            "request_id": brain_block.get("request_id"),
            "latency_ms": brain_block.get("latency_ms"),
            "decisions_n": brain_block.get("decisions_n"),
            "rejects": brain_block.get("rejects") or [],
            "error": brain_block.get("error"),
            "request": {"symbols": req.get("symbols"), "chars": req.get("chars"),
                        "version": req.get("version"), "bytes": req.get("bytes"),
                        "truncated": req.get("truncated"),
                        "request_id": req.get("request_id"),
                        "as_of": req.get("as_of")},
            "answer": (brain_block.get("answer") or "")[:ANSWER_MAX] or None,
            "answer_truncated": bool(brain_block.get("answer_truncated")),
            # 判断是"启动前问过、现在从库里沿用"的：展示口径要靠它说一句实话
            "decisions_from_db": bool(brain_block.get("decisions_from_db")),
        }
        # 请求的 as_of 跟这一拍对不上 = 这份上下文不是给这一拍问的。
        # 那种时候宁可说"没问过"，也不能把上一拍的判断挂到这一拍上。
        if brain["request"].get("as_of") is not None:
            try:
                if int(brain["request"]["as_of"]) != int(bar_ts):
                    brain["asked_this_beat"] = False
                else:
                    brain["asked_this_beat"] = True
            except (TypeError, ValueError):
                brain["asked_this_beat"] = False
        else:
            brain["asked_this_beat"] = brain["state"] not in ("idle", "replay")
        # 三态（leader seq 557/558 采纳）：这一拍的判断是哪来的。
        #   live        = 本进程真问了这一拍
        #   db_replay   = 沿用启动前已落库的判断（同 4h 内重启，本进程未重问）
        #   none        = 真没判断
        # 二态的 asked_this_beat 会把 db_replay 说成"没问过"，页面容易读成"没判断"。
        brain["judgment_source"] = (
            "live" if brain.get("asked_this_beat")
            else ("db_replay" if brain.get("decisions_from_db") else "none"))

    syms = {}
    for sym in sorted(decisions):
        d = decisions.get(sym) or {}
        ex = executed.get(sym) if executed else None
        syms[sym] = {
            "action": d.get("action"),
            "reason": d.get("reason"),
            "stop": d.get("stop"),
            "close": _num(d.get("close"), 8),
            "signal": bool(d.get("signal")),
            "has_position": bool(d.get("has_position")),
            "risk_state": d.get("risk_state"),
            "risk_code": d.get("risk_code"),
            "risk_note": d.get("risk_note"),
            # 这一单的钱怎么算出来的（六项数值 + 瓶颈项）。没有排单就是 None，
            # 页面照实写"这一拍没排单"，不编一个算式出来。
            "spend_breakdown": d.get("spend_breakdown"),
            "executed": ex,
        }
    return {"bar_ts": int(bar_ts) if bar_ts is not None else None,
            "cycle": cycle, "at": at, "new_bars": new_bars,
            "brain": brain, "symbols": syms,
            "account": account or {},
            "notes": list(notes or [])}


def cycle_view(book, bar_ts=None, symbol=None, raw_path=None):
    """`/api/cycle` 的响应体。缺什么就写缺什么，不拿别的拍凑。"""
    entry = book.get(bar_ts)
    if entry is None:
        return {"found": False, "bar_ts": bar_ts, "notes": [MISSING_BEAT],
                "recent_bar_ts": book.bar_ts_list(), "symbols": []}
    out = json.loads(json.dumps(entry))       # 深拷贝：调用方随便改，不污染内存档
    out["found"] = True
    out["recent_bar_ts"] = book.bar_ts_list()

    b = out.get("brain")
    if b is None:
        out.setdefault("notes", []).append("这一拍由内置策略判断，没有问外部大脑")
    else:
        rc = latest_raw(raw_path, out.get("bar_ts"),
                        request_id=(b.get("request") or {}).get("request_id"))
        if rc is not None:
            text = (rc.get("answer_raw") or "")[:ANSWER_MAX] or None
            b["answer"] = text
            b["answer_truncated"] = bool(rc.get("answer_truncated"))
            b["answer_at"] = rc.get("ts")
            # 没有原文就别写"取自哪里"：否则页面上会出现"取自 brain_raw.jsonl"+空白
            b["answer_source"] = "brain_raw.jsonl" if text else None
            # 来源照实说：warmup 是"启动时对最新根补问的一次"，不是心跳那一拍。
            # （以前 ts == 最新根一律写 live，重启那一次会被当成"今晚这一拍真问过"。）
            if rc.get("source"):
                b["answer_call"] = rc.get("source")
            # 重启沿用的那一拍：brain_block 只有顶层 as_of/request_id，request 子对象是空的，
            # 页面第 2 段会念"标的 — 个 · 发出 — 字符"。这里用同一拍的原始往返把**展示字段**
            # 补回去（as_of 不动 —— asked_this_beat 已经在装配时算过，不能事后改口）。
            rq_rc = rc.get("request") or {}
            req = b.get("request")
            if isinstance(req, dict):
                for key in ("symbols", "chars", "version", "bytes", "truncated",
                            "intervals", "prompt_source"):
                    if req.get(key) is None and rq_rc.get(key) is not None:
                        req[key] = rq_rc[key]
                if not req.get("request_id") and rc.get("request_id"):
                    req["request_id"] = rc.get("request_id")
            elif req is None:
                b["request"] = {k: rq_rc.get(k) for k in
                                ("symbols", "chars", "version", "bytes", "truncated",
                                 "intervals", "prompt_source") if rq_rc.get(k) is not None}
                b["request"]["request_id"] = rc.get("request_id")
        reused = bool(b.get("decisions_from_db"))
        b["judgment_source"] = ("live" if b.get("asked_this_beat")
                                else ("db_replay" if reused else "none"))
        if not b.get("asked_this_beat"):
            if reused:
                # 同一根 4h 内重启过：这一拍不重问（对），判断直接沿用库里的。
                # 以前这里写"没问大脑 / 回放 / 没记录原文"，读起来像"这一拍没判断"。
                if b.get("answer"):
                    out.setdefault("notes", []).append(
                        "这一拍沿用启动前已落库的判断（本进程未重问）；"
                        "上面那句原文是当初那次问的，不是这次新问的")
                    b["answer_from_earlier_ask"] = True
                else:
                    out.setdefault("notes", []).append(
                        "这一拍沿用启动前已落库的判断（本进程未重问）：没有新的回答原文")
            else:
                out.setdefault("notes", []).append(
                    "这一拍没问大脑（请求号属于另一拍），下面各标的的判断不是这一拍问出来的")
                # 原文是有，但不是给这一拍问的：连"取自哪里/截没截断"一起清掉，
                # 否则页面会同时写"这一拍没问大脑"和"答案取自 brain_raw.jsonl"。
                b["answer"] = None
                b["answer_source"] = None
                b["answer_truncated"] = False
                b["answer_at"] = None
                b.pop("answer_call", None)
        if b.get("state") == "superseded":
            out.setdefault("notes", []).append("这一拍被下一拍顶掉了：没等到回答，按不动手处理")
        if b.get("state") == "replay" and not reused:
            out.setdefault("notes", []).append("这一拍是回放/预热问的，不是实时心跳")
        # 启动补问：只有"这一拍真问过"时才提 —— 否则同时说"没问大脑"和
        # "这一拍的回答是补问的"是自相矛盾（第 4 段那些判断根本不是这拍的）。
        if b.get("answer_call") == "warmup" and b.get("asked_this_beat"):
            out.setdefault("notes", []).append(
                "这一拍的回答是启动时补问的（不是心跳那一拍问的），原始往返里标 warmup")
        if not b.get("answer") and not reused:
            out.setdefault("notes", []).append(MISSING_DOC)

    syms = out.get("symbols") or {}
    if symbol:
        want = str(symbol).upper()
        syms = {s: v for s, v in syms.items() if s == want}
        if not syms:
            out.setdefault("notes", []).append("这一拍没有 %s 的判断" % want)
    items = [dict(v, symbol=s) for s, v in sorted(syms.items())]
    if len(items) > SYMBOLS_MAX:
        items = items[:SYMBOLS_MAX]
        out.setdefault("notes", []).append(
            "标的太多，只回前 %d 个（用 &symbol= 看指定标的）" % SYMBOLS_MAX)
    out["symbols"] = items
    if not items:
        out.setdefault("notes", []).append("这一拍没有标的判断")
    return out


def light_view(*, now, cycles, new_bars, poll_seconds, next_cycle_in_s, beat,
               brain_block, account, scan, seq, interval=None, rebuilding=None,
               last_rebuild_ms=None):
    """`/api/light`：5 秒轮询用的轻量形状。**不带**标的明细、不带原文。

    它只回答"现在什么状况、下一拍什么时候、大脑刚才答上没有"。
    要看一拍到底发生了什么，去 `/api/cycle`。
    """
    acc = account or {}
    b = brain_block or {}
    c = beat or {}
    return {
        "now": now, "cycles": cycles, "new_bars": new_bars,
        "poll_seconds": poll_seconds, "next_cycle_in_s": next_cycle_in_s,
        "seq": seq,
        # v1.21：页面要知道"决策周期是什么"和"现在是不是正在重算"。
        # 重算期间 _state_json 还是上一拍的（宁可用旧的，也不给半截的），
        # 不给这个字段，用户只会以为页面卡死了。
        "interval": interval,
        "rebuilding": rebuilding,
        "last_rebuild_ms": last_rebuild_ms,
        "beat": {"bar_ts": c.get("bar_ts"), "cycle": c.get("cycle"),
                 "new_bars": c.get("new_bars")},
        "brain": {"enabled": b.get("enabled", False),
                  "state": b.get("state") or b.get("status"),
                  "request_bytes": (b.get("request") or {}).get("bytes"),
                  "request_version": (b.get("request") or {}).get("version"),
                  "latency_ms": b.get("latency_ms"),
                  "decisions_n": b.get("decisions_n"),
                  "error": b.get("error")},
        # 账户字段沿用 /api/state 的口径（equity_now = 此刻净值，final = 回放末值）。
        # 顶栏那几个数要能被 5 秒轮询刷新，所以这里把**页面要显示的每一个数**
        # 都由服务端给全 —— 页面只念不算（净值和现金一减得持仓市值，那就是页面在算账）。
        "money": {"equity": _num(acc.get("equity_now", acc.get("final"))),
                  "cash": _num(acc.get("cash")),
                  "positions": len(acc.get("open_positions") or []),
                  "positions_value": _num(acc.get("positions_value")),
                  "unrealized": _num(acc.get("unrealized_pnl")),
                  "unrealized_pct": _num(acc.get("unrealized_pct")),
                  "realized": _num(acc.get("realized_pnl")),
                  "realized_count": acc.get("realized_count"),
                  "realized_wins": acc.get("realized_wins"),
                  "realized_losses": acc.get("realized_losses"),
                  "initial": _num(acc.get("initial")),
                  "open_risk": _num((acc.get("open_risk_parts") or {}).get("total")),
                  "open_risk_held": _num((acc.get("open_risk_parts") or {}).get("held")),
                  "open_risk_pending": _num((acc.get("open_risk_parts") or {}).get("pending")),
                  "open_risk_cap": _num(acc.get("open_risk_cap")),
                  # 上限是怎么算的（"持仓 X + 排队 Y · 上限按最近净值算"）：页面照念
                  "open_risk_cap_note": acc.get("open_risk_cap_note")},
        "scan": {"text": (scan or {}).get("text"), "bars": (scan or {}).get("bars")},
    }


def light_bytes(view):
    return len(json.dumps(view, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
