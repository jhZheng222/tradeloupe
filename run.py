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
import collections
import glob
import hashlib
import json
import os
import signal
import sqlite3
import sys
import threading
import time
from datetime import datetime

ROOT = os.path.dirname(os.path.abspath(__file__))
_BAR_UNSET = object()          # "这个桶还没标过是哪一拍"（区别于 bar_ts 恰好是 None）

# v1.21：决策周期可配。`DECISION_INTERVAL` 是"没指定时"的兜底（老调用方/测试仍是 4h），
# 命令行 `--interval` 的默认值是 auto：**跟着这本账原来用的周期走**，只有真正的新库才用
# 新实例默认的 15m（见 docs/v1.21 §3.1）。
# 为什么不是无条件 15m：`run_id` 里带周期，换个周期就是换一本账。一条 `run.py --db 老库`
# 的命令如果悄悄按 15m 起，老库里只有 4h 的 K 线 → 一拍读到 0 根 → 页面全"—"、账本空白，
# 看起来像"数据丢了"。auto 让"重启"和"换周期"这两件事分开：重启不换账，换周期必须明写。
DECISION_INTERVAL = "4h"
CLI_DEFAULT_INTERVAL = "auto"
CLI_INTERVAL_CHOICES = ("auto",) + ("15m", "30m", "1h", "4h")
DECISION_INTERVALS = ("15m", "30m", "1h", "4h")   # 首版只放这四档：5m/1m 重放跑不动（见 docs/v1.21）
# 历史上只存 4h 的老 klines 表能存多久：换周期后起点跟着变（2026-01-01 起根数少一半，重放 13.8s）
SEED_BY_INTERVAL = {"4h": 1735689600000, "1h": 1735689600000, "30m": 1735689600000,
                    "15m": 1767225600000}      # 2026-01-01T00:00:00Z


def iv_hint(obj):
    """"这个实例是什么周期"——给只读判表的调用用。

    `Feed` 永远按 `self.iv` 建，两者一致；用 feed.interval 打头是为了测试里的假
    runner（只有 feed，没有 iv）也能跑：判表是只读判断，不该因为少一个属性就整段静默关掉。
    """
    feed = getattr(obj, "feed", None)
    return (getattr(feed, "interval", None) or getattr(obj, "interval", None)
            or DECISION_INTERVAL)


def resolve_interval(db_path, requested=None):
    """--interval 到底用哪个周期。返回 (interval, why)。

    显式给了（15m/30m/1h/4h）就用它，一个字不改 —— 换周期=换账本是用户的明确动作。
    `auto`/None 则"跟着库走"：
      1. `klines_v2` 里有数据 → 有 4h 就用 4h，否则用行数最多的那档；
      2. 只有老 `klines` 表有数据 → 4h（老表只能存 4h）；
      3. 新库/空库 → 15m（v1.21 新实例默认短周期）。
    读不出来（库损坏、无权限）也退回 15m，但会带上原因，页面和启动行都会说。
    """
    # None 就是"没给"：和 "auto" 同义。以前 None 会走到下面那条三元式里，
    # 因为 `None != "auto"` 为真而返回 CLI_DEFAULT_INTERVAL（="auto"）—— "auto"
    # 不是合法周期，顺手把整个实例带崩（ZCode seq637 P3）。
    if requested not in (None, "auto", ""):
        return requested, "命令行指定"
    path = db_path
    if not path or not os.path.exists(path):
        return "15m", "新库，用默认周期"
    # 不用 mode=ro 打开：WAL 库缺 -shm 时只读连不上（会报 "unable to open database
    # file"）。这里只做 SELECT，普通连接足够，也不会改一行数据。
    try:
        conn = sqlite3.connect(path, timeout=3)
    except Exception:
        return "15m", "读不了库，按新库默认"
    try:
        names = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        if "klines_v2" in names:
            rows = conn.execute(
                "SELECT interval, COUNT(*) FROM klines_v2 GROUP BY interval"
                " ORDER BY COUNT(*) DESC").fetchall()
            if rows:
                ivs = [r[0] for r in rows]
                pick = "4h" if "4h" in ivs else ivs[0]
                return pick, "跟库里已有的 %s 数据走" % pick
        if "klines" in names:
            n = conn.execute("SELECT COUNT(*) FROM klines").fetchone()[0]
            if n:
                return "4h", "跟老表（只能存 4h）走"
    except Exception:
        return "15m", "读库出错，按新库默认"
    finally:
        conn.close()
    return "15m", "空库，用新实例默认"
DEFAULT_POLL_SECONDS = 5      # v1.21：扫描连续化（原来是 60）
DEFAULT_LOG_EVERY = 12        # 心跳日志节流：没事实发生的拍，每 N 拍才写一行（≈60 秒）
# 上下文周期：只订设计定稿的这两档（24 标的 × 3 路 = 72 流，正好在 20/连接的
# 固定订阅里排得开）。1m/5m 这种"每秒都在变"的周期对 4h 决策没有增量信息，
# 却会让每条连接都忙起来 —— 以前订五档，是设计还没收敛时的老样子。
CONTEXT_TFS = ("1h", "15m")
sys.path.insert(0, ROOT)

MIN_PY = (3, 9)
if sys.version_info < MIN_PY:
    sys.exit(f"这个程序需要 Python 3.9 或更新版本，你现在是 {sys.version.split()[0]}。\n"
             f"去 python.org/downloads 装一个新版，然后在终端重新运行：python3 run.py")

BOOKS = ["regime_portfolio", "donchian_atr"]   # 页面策略矩阵要看的几本账：主策略 + 对照组


from tradeloupe import (brain, context as context_mod, costs, cycle as cycle_mod,  # noqa: E402
                        datafeed, discovery, live, livefeed, policyapi, proxy, settings, snapshot,
                        store, watchlist)
from tradeloupe import policy as policy_mod  # noqa: E402
from tradeloupe import rules as rules_mod  # noqa: E402
from tradeloupe import strategies  # noqa: E402

# 「这一拍」的原始往返日志：0600、约 200 行轮转、不进 SQLite（见 tradeloupe/cycle.py）。
# 路径**跟着数据库走**（默认 data/tradeloupe.db → data/brain_raw.jsonl；`--db /tmp/x.db`
# → /tmp/brain_raw.jsonl）。以前写死仓库 data/：每次跑测试都往仓库里写一份，19:42 已经
# 118 KB 还在长（ZCode 复检 P2）。函数在 main 里按 --db 算，Runner 也可以直接传。

def _code_fingerprint():
    """撮合、账本、策略的源码指纹。只算会改变成交的那几个目录。"""
    h = hashlib.sha1()
    for pat in ("tradeloupe/*.py", "tradeloupe/strategies/*.py"):
        for f in sorted(glob.glob(os.path.join(ROOT, pat))):
            # 池外扫描不参与决策和撮合。保留引入它之前的账本指纹。
            if f == os.path.join(ROOT, "tradeloupe", "discovery.py"):
                continue
            try:
                with open(f, "rb") as fh:
                    h.update(fh.read())
            except OSError:
                continue
    return h.hexdigest()[:8]


BANNER = "模拟盘（paper）· 不接真钱 · 不发任何真实交易请求"

# 某个标的下载失败后，隔多久再自动试一次（秒）。
RETRY_AFTER_S = 120

# 新加的标的还没下载完时，最多让"重算"等这么久。等够了就用**有数据的标的**先算，
# 并且 run_id 也只算这些 —— 否则预算按 7 份成交、账本却按 8 个标的记，永久对不上。
HOLD_FOR_DATA_S = 180
# 手动平仓：中间价超过这么多秒就算"行情停了"，basis 记 stale_mid（不是假装实时）
MANUAL_MID_STALE_S = 20.0


def _manual_price_note(basis, age, interval="4h"):
    """把价源翻译成一句人话（三态与账本 basis 一一对应，页面直接念）。"""
    if basis == "live_mid":
        return "Binance 推流实时中间价%s" % (
            "" if age is None else "（%.0f 秒前）" % float(age))
    if basis == "stale_mid":
        return "最后那个中间价 —— 行情已经停了 %s 秒" % (
            "?" if age is None else "%.0f" % float(age))
    return "最新一根 %s 收盘价 —— 不是此刻的价（推流没给实时价）" % interval


def block_line(d):
    """一条"被拦下"的日志。原因只认账户视角那一拍给的 risk_note/risk_code。

    以前这条读的是单标的回测的持仓状态，于是账户里明明没 LTC，日志却写
    "账户里已经有这笔仓位" —— 说人话的前提是先说真话。
    """
    return f"被拦下：{d.get('risk_note') or d.get('risk_code') or '风控没放行'}"


def pass_line(d):
    """一条"通过"的日志：空仓买入、持仓加仓、持仓出场是三件不同的事。"""
    if d.get("has_position") and d.get("exit"):
        return "持仓中、出场条件成立 → 下一根开盘卖出"
    if d.get("has_position") and d.get("add"):
        return "持仓中、加仓条件成立 → 下一根开盘加仓"
    return "空仓、止损距离有值 → 通过，下一根开盘成交"


def now_ms():
    return int(time.time() * 1000)


def human_ts(ms):
    if not ms:
        return "—"
    return datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d %H:%M")


class Runner:
    """一个进程里的全部状态：行情、快照缓存、心跳、扫描标的。"""

    @property
    def iv(self):
        """本实例的决策周期（15m/30m/1h/4h）。

        测试里常用 `Runner.__new__(Runner)` 造一个"只有被测字段"的空壳，
        那种壳上没有 interval —— 退回 4h 老口径，别让文案把测试搞挂。
        """
        return getattr(self, "interval", DECISION_INTERVAL)

    def __init__(self, db_path, symbols, strategy, base_url, poll_seconds=DEFAULT_POLL_SECONDS,
                 offline=False, log=print, get_json=None, interval=None, log_every=None,
                 brain_cmd=None, brain_timeout=60_000, brain_name=None, brain_warmup=0,
                 brain_push=False, brain_env=None, brain_fp=None,
                 quote_stream=False, quotes=None, policy=None, kline_stream=False,
                 raw_path=None, policy_path=None, discover=False):
        self.log = log
        self.strategy = strategy
        if brain_cmd and brain_push:
            raise ValueError("--brain-cmd 和 --brain-push 只能二选一："
                             "一个是系统去问它，一个是它来问系统，不能同时接")
        self.poll_seconds = poll_seconds
        # v1.21：没事实发生的心跳日志每 log_every 拍才写一行（0/1 = 每拍都写，老行为）
        # 显式给 0 是"每拍都写"的意思，不能被 `or` 吞成默认 12（ZCode seq637 P3）；
        # 只有真的没给（None）才用默认。
        self.log_every = (DEFAULT_LOG_EVERY if log_every is None
                          else max(1, int(log_every)))
        self._cycle_facts = False        # 这一拍有没有"事实"（新 K 线/成交/拦截/按钮）
        self._rebuilding = None          # 正在重算就记 {since, cycle}，/api/light 念给页面
        self.last_rebuild_ms = None      # 上一次重算花了多久（页面/日志用来解释"为什么慢"）
        # 决策周期：默认 15m；--interval 4h 就是老节奏
        self.interval = interval or DECISION_INTERVAL
        if self.iv not in DECISION_INTERVALS:
            raise ValueError("决策周期只能是 %s（收到 %r）"
                             % ("/".join(DECISION_INTERVALS), self.iv))
        self.iv_ms = datafeed.INTERVAL_MS[self.iv]
        self.offline = offline
        # 风控参数：买多少由它决定；它也进 run_id —— 参数一变就是另一本账
        self.policy = policy if policy is not None else policy_mod.defaults()
        self.store = store.Store(db_path)
        self.conn = self.store.conn
        # 非 4h 的实例必须有 klines_v2 才存得下数据（老 klines 只能存 4h）。
        # 生产库 data/tradeloupe.db 的 schema 在 12-31 前冻结：这里用 history_allowed
        # 同一道闸，绝不新建表、不补列（ZCode seq637 P0-2）。
        if self.iv != "4h" and policyapi.history_allowed(db_path):
            self.store.ensure_kline_v2()
        # 大脑：判断交给外部（AI / agent / 脚本），系统只负责数据和钱。
        # 不接的时候这些全是 None，行为和以前逐字节一样。
        # 判断落在库里（brain_decisions 表），所以 brain 要在 store 之后建。
        self.brain = None
        self.brain_session = None
        self._brain_stop = threading.Event()   # 进程要退时置位：让大脑的等待立刻放行
        self._brain_warmup = int(brain_warmup or 0)
        if brain_cmd or brain_push:
            # 大脑的日志与原始往返跟数据库同目录：临时实例不该往仓库 data/ 里写东西
            data_dir = os.path.dirname(os.path.abspath(db_path)) or os.path.join(ROOT, "data")
            os.makedirs(data_dir, exist_ok=True)
            self.brain = brain.Brain(
                mode="push" if brain_push else "cmd", cmd=brain_cmd,
                timeout_ms=brain_timeout,
                name=brain_name or brain_cmd or "外部大脑（推送式）",
                log_path=os.path.join(data_dir, "brain_decisions.jsonl"),
                # 每次真问一次的原始往返：页面「这一拍」的回答原文从这里取
                raw_path=raw_path or cycle_mod.raw_path_for(data_dir),
                # 试问一拍单独一条流水：不能和真实往返混在一起
                dryrun_path=os.path.join(os.path.dirname(
                    raw_path or cycle_mod.raw_path_for(data_dir)) or ".",
                    "brain_dryrun.jsonl"),
                store=self.store, run_id_fn=self._config_run_id,
                # POST 到达时按**此刻**的 watchlist 重校验：建请求时那份可能已经变了
                watchlist_fn=lambda: list(self.watchlist),
                stop_event=self._brain_stop,
                # LLM 的 key/base_url/model 只给这个子进程（见 settings.llm_env）
                extra_env=brain_env, fp_suffix=brain_fp,
                # 提示词来源现读文件：用户刚在页面里改成自定义，下一笔流水就标 custom
                prompt_source_fn=settings.prompt_source,
                # 试问只认当下这一拍：拿最新一根 K 线的时间做"是否过期"的判据
                latest_bar_fn=self._last_bar_ts)
            # 决策周期要传进去：它决定提示词里每根 K 线多长、也决定上下文周期
            # 怎么截断（用错周期会让"当根"的截止线差出好几个小时）
            self.brain_session = brain.BrainSession(self.brain, timeframe=self.iv)
            brain.install(self.brain_session)
            self.strategy = "brain"
        self.db_path = db_path
        # 参数文件路径（页面「设置」写的就是这个文件）。测试传 /tmp，别动仓库那份。
        # 参数文件路径也锚在仓库根：从别处启动时不该写出一份 <cwd>/data/system_settings.json
        _pol = policy_path or policy_mod.CONFIG_PATH
        self.policy_path = _pol if os.path.isabs(_pol) else os.path.join(ROOT, _pol)
        self.base_url = base_url

        # 显式给了 --symbols 就用它（并写进库），否则接着上次的选择；都没有就用默认两个。
        try:
            limit = int((self.policy or {}).get("max_symbols") or watchlist.MAX_SYMBOLS)
            self.watchlist = (watchlist.normalize(symbols, limit=limit) if symbols
                              else watchlist.loads(self.store.get_meta(watchlist.META_KEY),
                                                   limit=limit))
        except watchlist.WatchlistError:
            self.store.close()
            raise
        self.store.set_meta(watchlist.META_KEY, watchlist.dumps(self.watchlist))

        # get_json 只为测试留口子：换成假的行情源，就不需要真网络
        self.feed = datafeed.Feed(self.store, list(self.watchlist), base_url=base_url,
                                  interval=self.iv,
                                  # 首次补历史的起点也要按周期：15m 从 2025-01-01 起是 6.9 万根，
                                  # 交易所单次上限 50 页，根本拿不到最新那根（ZCode seq637 P1-3）。
                                  seed_ms=SEED_BY_INTERVAL.get(self.iv, datafeed.SEED_MS),
                                  get_json=get_json, poll_hint_s=poll_seconds)
        if offline:
            self.feed.state = "offline"
            self.feed.last_error = "离线模式：没有联网取行情，页面只显示已缓存的历史数据。"

        # 实时报价（买一/卖一）：和 K 线状态机是两条独立的线 —— 它只回答"此刻值多少钱"，
        # 不参与信号、不进账本。关掉（测试 / 离线）时它就是一块空板，页面不显示实时价。
        self.quotes = quotes if quotes is not None else livefeed.Quotes()
        self._quote_stop = threading.Event()
        self._quote_thread = None
        if quote_stream and not offline:
            self._quote_thread = threading.Thread(
                target=livefeed.run_quotes,
                args=(lambda: list(self.watchlist), self.quotes, self._quote_stop),
                kwargs={"base_url": base_url, "get_json": get_json, "log": log},
                name="tl-quotes", daemon=True)
            self._quote_thread.start()

        # K 线推流（v1.18 第 3 步）：收盘帧到了就写库；写进去的是**新**一根就叫醒主循环。
        # 写库和主线程共用一个连接（sqlite3 已开 check_same_thread=False），所以要一把锁。
        self._db_lock = threading.Lock()
        self.kline_new = 0
        # 推流写进库的**决策周期**根数。cycle 只看 REST 的 inserted 时，
        # 20:00 那根 4h 明明是推流写进来的（inserted=0），账户就停在旧 K 线上不动。
        # 只算决策周期：1h/15m 上下文每收一根都算的话，会每分钟重建一次快照。
        self._kline_new_decision = 0
        self._bar_event = threading.Event()
        self._kline_stop = threading.Event()
        self._kline_thread = None
        self._lock = threading.Lock()            # 保护 watchlist / 下载进度 / 快照缓存
        self._rebuild_lock = threading.RLock()   # 同一时间只跑一次快照重算（可重入：页面线程要探它）
        self._closed = False                     # 关掉之后后台线程不许再碰库
        self._threads = []
        self._loading = set()
        self._errors = {}
        self._last_try = {}
        self._state_json = None
        self._payload_cache = None      # (signature, payload)：数据没变时复用，不重算
        self._waiting = []              # 还缺行情、正在等的标的（页面据此说"等它到位再算"）
        self._missing_since = {}        # 缺数据的标的从什么时候开始缺（等太久就不再等）
        self._quotes = {}               # 24h ticker：此刻多少钱，与 K 线状态机无关
        self._quotes_at = None
        self._ledger = None             # 账本落库与对账的结果（/api/status 里给人看）
        self._status = self._empty_status()
        self.cycles = 0

        # 每拍的生命周期与"有意义的事件"：只放内存，不进 SQLite。
        # 页面靠这些知道系统"此刻在干什么"，而不是只知道最后长什么样。
        self._events = collections.deque(maxlen=400)
        # 最近若干拍的真实耗时与新增根数：只给页面画"心跳节拍"用。
        self._cycles_hist = collections.deque(maxlen=40)
        self._event_seq = 0
        self._last_event_key = {}
        self._last_scan = None
        # 每一拍都更新的"心跳"：和 _last_scan 分开，因为 _last_scan 只在
        # 真重算快照时写（没新 K 线就不写）—— 拿它当"第几拍"会一直停在旧数字上，
        # 用户看到的就是"扫描次数不变"。
        self._beat = None
        self.last_cycle_at = None
        self.last_cycle_ms = None
        self.new_bars = 0
        # 最近 12 拍"这一拍到底发生了什么"：内存环形缓冲，不落库（见 tradeloupe/cycle.py）。
        # 页面「这一拍」只读 /api/cycle，不再从 /api/state 的最后一拍拼。
        self._cycle_book = cycle_mod.CycleBook()
        # 这一拍的成交/平仓：成交事件推出来时就按拍收进来，_record_beat 用完清空。
        # 以前 _record_beat 去 events[-40:] 里捞 —— 一次心跳里成交多、日志杂
        # （启动重放、连跑多拍）就会串拍或漏报（ZCode 复检 P1）。
        self._beat_executed = {}
        # 这个桶装的是哪一根 K 线的成交（拍 = 一根 4h 线，一次心跳不是一拍）。
        # 换拍时旧桶进 _executed_by_bar 留档，免得"同一拍第二次心跳"把成交擦掉。
        self._beat_executed_bar = None
        self._executed_by_bar = {}
        # 原始往返路径：优先用调用方给的（main 按 --db 算），否则跟数据库同目录
        self._raw_path = raw_path or cycle_mod.raw_path_for(
            os.path.dirname(os.path.abspath(db_path)) or os.path.join(ROOT, "data"))

        # K 线推流线程**最后**才起：它一跑就会调 _on_kline_closed，
        # 那条路径要用 _lock / _bar_event / store —— 上面任何一个字段没就绪，
        # 第一帧就有可能撞 AttributeError（只在启动瞬间出现，最难查）。
        if kline_stream and not offline:
            self._kline_thread = threading.Thread(
                target=livefeed.run_klines,
                args=(lambda: list(self.watchlist), self._kline_intervals,
                      self._on_kline_closed, self._kline_stop),
                kwargs={"log": self.log}, name="tl-klines", daemon=True)
            self._kline_thread.start()

        self.discovery = None
        self._discovery_key = None
        if discover and not offline:
            # 池外候选要不要买，必须用**同一套规则**回答：借一个独立的策略实例算一遍，
            # 只取信号（enter/exit + 理由），不碰钱、不碰账本。注册表里没有这个策略
            # 就不接（页面会明说"没接策略"），绝不拿别的策略冒充。
            try:
                eval_strategy = strategies.load(strategy)
            except Exception:
                eval_strategy = None
            # 页面上必须写清"谁在决策"：接了外部大脑时，下面的本地信号只是参考，
            # 不能让它冒充系统的最终判断（审计 seq647 P0-2）。
            decision_source = ("外部大脑 %s" % self.brain.name if self.brain is not None
                               else "本地策略 %s" % self.strategy)
            self.discovery = discovery.Scanner(base_url, self.iv, lambda: list(self.watchlist),
                                               get_json=get_json,
                                               strategy=eval_strategy,
                                               strategy_label=self.strategy,
                                               decision_source=decision_source)
            self.discovery.start()

    # ---- 状态 ----
    def _empty_status(self):
        return live.evaluate_status("offline", None, now_ms(), self.feed.last_error)

    def _scan_symbols(self):
        """真的有数据、能参与扫描的标的（顺序跟用户的列表一致）。

        "有数据"必须按**本实例的决策周期**查：15m 实例里 4h 那批老数据不算数，
        拿它当"有数据"会让账户按一个空序列算。
        """
        interval = getattr(self, "interval", store.DEFAULT_INTERVAL)
        return [s for s in self.watchlist if self.store.last_open_time(s, interval)]

    def _book_symbols(self):
        """账本真正用的标的 = watchlist 里已经有 K 线的那部分。

        pipeline 只喂有数据的标的，run_id 必须跟它用同一份清单：
        以前 run_id 按 watchlist 算（8 个）、pipeline 按有数据的算（7 个），
        预算就从 1250 变成 1428.57 —— 而 fills 是幂等写入，旧的 1428.57 行改不掉，
        账本从此永久"对不上"。两边同一份清单，这个洞就不可能再出现。
        """
        ready = set(self._scan_symbols())
        return [s for s in self.watchlist if s in ready]

    def _hold_for_missing(self, missing):
        """还有标的在下载时，先别重算（不成交、不记账）。返回 True 表示这一拍等一等。"""
        now = now_ms()
        with self._lock:
            for s in missing:
                self._missing_since.setdefault(s, now)
            for s in list(self._missing_since):
                if s not in missing:
                    self._missing_since.pop(s, None)       # 到位了就不再等
            waited = {s: now - t for s, t in self._missing_since.items()}
        stuck = [s for s, ms in waited.items() if ms >= HOLD_FOR_DATA_S * 1000]
        waiting = [s for s in missing if s not in stuck]
        with self._lock:
            self._waiting = waiting
        if waiting:
            return True
        # 等够了还在缺：不再拦，用有数据的先算（run_id 也只用这些，账本自洽）。
        # 通常意味着那个标的一直下载失败 —— 页面会把它列进待办。
        return False

    def _last_bar_ts(self):
        # 必须按本实例周期读（ZCode seq637 P0-3）：不传周期就是读 4h 的最后一根，
        # 15m 实例会拿到几天前的时间戳 → pause 事件挂错拍、preview 409、
        # next_bar_close_at 全错；v2-only 15m 库更是直接 None（pause 回 503）。
        stamps = [self.store.last_open_time(s, self.iv) for s in self._scan_symbols()]
        stamps = [s for s in stamps if s]
        return max(stamps) if stamps else None

    def _position_summary(self):
        """给状态接口用的当前仓位与净值，从已算好的快照里取，不重复计算。"""
        with self._lock:
            blob = self._state_json
        if not blob:
            return {}
        try:
            payload = json.loads(blob)
        except ValueError:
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

    def _decisions(self):
        """从已算好的快照里取每个标的的 last_decision，用来生成"这一拍看到了什么"。"""
        with self._lock:
            blob = self._state_json
        if not blob:
            return {}
        try:
            payload = json.loads(blob)
        except ValueError:
            return {}
        out = {}
        for sym, block in payload.get("symbols", {}).items():
            d = block.get("last_decision")
            if d:
                out[sym] = d
        return out

    def _account(self):
        """从已算好的快照里取账户那本账（现金、持仓、已落袋）。"""
        with self._lock:
            blob = self._state_json
        if not blob:
            return None
        try:
            return (json.loads(blob) or {}).get("account")
        except ValueError:
            return None

    def _push_event(self, kind, symbol, text, data=None):
        """记一条真实发生的事。kind：bar / signal / pass / block / fill / exit / position / error / brain。"""
        self._event_seq += 1
        # 只要真发生了一件事（K 线/信号/成交/拦截/按钮/出错），这一拍就算"有事实"，
        # 心跳日志不许被节流吞掉（v1.21）。
        self._cycle_facts = True
        ev = {"seq": self._event_seq, "ts": now_ms(), "kind": kind,
              "symbol": symbol or "", "text": text, "data": data or {}}
        with self._lock:
            self._events.append(ev)
            # 成交/平仓顺手收进"这一拍"：按推出来的顺序攒，_record_beat 用完清空。
            # 这样不依赖 events 的长度窗口，也不会把拍外的事件算进来。
            if kind in ("fill", "exit") and symbol:
                # 测试里用 Runner.__new__ 只摆几个属性，桶可能还没有：现用现建
                bucket = getattr(self, "_beat_executed", None)
                if bucket is None:
                    bucket = self._beat_executed = {}
                # 成交要跟着"哪一根 K 线"走：同一根线上的多次心跳（60 秒一次）
                # 都算这一拍，换到新一根才把旧桶归档、重新开桶。
                try:
                    bar = self._last_bar_ts()
                except Exception:
                    bar = None       # 只摆了几个属性的测试实例：没有拍可标，退回单桶
                cur = getattr(self, "_beat_executed_bar", _BAR_UNSET)
                if cur is _BAR_UNSET:
                    self._beat_executed_bar = bar
                elif cur != bar:
                    stash = dict(getattr(self, "_executed_by_bar", None) or {})
                    if cur is not None:
                        stash[cur] = bucket
                    self._executed_by_bar = dict(list(stash.items())[-3:])
                    self._beat_executed = bucket = {}
                    self._beat_executed_bar = bar
                lst = bucket.setdefault(symbol, [])
                lst.append({"kind": kind, "text": text, "ts": ev["ts"],
                            "data": ev.get("data") or {}})
                del lst[:-8]          # 同一标的同一拍最多留 8 条
        return ev

    @staticmethod
    def _money(v):
        return "—" if v is None else f"{v:,.2f}"

    @staticmethod
    def _pair(sym):
        """BTCUSDT → BTC/USDT：日志里写给人看的对，不写交易所符号。"""
        return (sym[:-4] + "/USDT") if sym.endswith("USDT") else sym

    @staticmethod
    def _qty(qty):
        """数量别写成 0.025831199999：最多 6 位小数，去掉尾零。"""
        return ("%.6f" % (qty or 0.0)).rstrip("0").rstrip(".") or "0"

    def _event_fill(self, sym):
        """一条买入日志：成交价、数量、花掉多少钱、手续费、止损在哪。

        数字全部来自 account 那本账（last_entry），不在日志里另算一遍 ——
        日志说 1,250、账本记 1,247，用户只信一次。
        """
        acc = self._account() or {}
        # 一拍里可能两个标的都成交：按标的各取自己最近那笔，不能只留"最后一笔"
        e = next((x for x in (acc.get("recent_entries") or [])
                  if x.get("symbol") == sym), acc.get("last_entry") or {})
        if e.get("symbol") != sym:          # 账本里不是这笔（数据滞后）就退回老写法
            d = self._decisions().get(sym) or {}
            self._push_event("fill", sym, f"模拟买入成交 @ {self._money(d.get('entry_px'))}",
                             {"entry_px": d.get("entry_px")})
            return
        px, stop = e.get("entry_px"), e.get("stop")
        stop_txt = ""
        if stop and px:
            stop_txt = f" · 止损 {self._money(stop)}（{(stop / px - 1) * 100:+.2f}%）"
        self._push_event(
            "fill", sym,
            f"模拟买入 {self._pair(sym)} @ {self._money(px)} · 数量 {self._qty(e.get('qty'))}"
            f" · 花掉 {self._money(e.get('spend'))} USDT（含手续费 {e.get('fee') or 0:,.2f}）"
            f"{stop_txt}",
            {"entry_px": px, "qty": e.get("qty"), "spend": e.get("spend"),
             "fee": e.get("fee"), "stop": stop, "ts": e.get("ts"),
             "notional": e.get("notional"), "signal_id": e.get("signal_id")})

    def _event_exit(self, sym):
        """一条平仓日志：卖出价、数量、到账、手续费、本笔净赚/净亏、持有几根、为什么走。"""
        acc = self._account() or {}
        t = next((x for x in (acc.get("recent_trades") or [])
                  if x.get("symbol") == sym), None)
        if not t:                            # 账本里没有这笔平仓（数据滞后）就只说走了
            self._push_event("exit", sym, "已平仓，落袋（亏损照实记）", {"close": None})
            return
        net = t.get("net") or 0.0
        pct = (t.get("net_pct") or 0.0) * 100
        fee = t.get("exit_fee") or 0.0
        got = (t.get("proceeds") or 0.0) - fee
        # 卖出原因用页面同一套中文：atr_stop 是止损、strategy_exit 是策略让走
        why = {"atr_stop": "触发止损", "strategy_exit": "策略离场",
               "open_at_end": "期末估值"}.get(t.get("reason"), t.get("reason_text") or t.get("reason") or "")
        word = "净赚" if net >= 0 else "净亏"
        self._push_event(
            "exit", sym,
            f"模拟卖出 {self._pair(sym)} @ {self._money(t.get('exit_px'))}"
            f" · 数量 {self._qty(t.get('qty'))} · 到账 {self._money(got)} USDT"
            f"（扣手续费 {fee:,.2f}）· 本笔{word} {net:+,.2f}（{pct:+.2f}%）"
            f" · 持有 {t.get('bars') or 0} 根 {self.iv} · {why}",
            {"exit_px": t.get("exit_px"), "qty": t.get("qty"), "proceeds": got,
             "fee": fee, "net": net, "net_pct": t.get("net_pct"),
             "bars": t.get("bars"), "reason": t.get("reason"),
             "reason_text": why, "signal_id": t.get("signal_id")})

    def _record_discovery(self):
        # 只有主循环写事件序号，不能让旁路线程和成交事件抢序号。
        if not getattr(self, "discovery", None):
            return
        result = self.discovery.view(self.watchlist)
        if result["state"] != "ok" or result.get("checking"):
            return
        key = (result["close_at"], result["checked"], result["failed"],
               tuple(row["symbol"] for row in result["items"]))
        if key == self._discovery_key:
            return
        self._discovery_key = key
        text = (f"池外 {self.iv} 已复核 {result['checked']}/{result['eligible']}，"
                f"命中 {result['matches']} 个")
        if result.get("approved"):
            # "信号通过"不是"会买"：没过风控、没过账本，更不会自动下单
            text += f"（本地策略信号通过 {result['approved']} 个，未过风控）"
        if result["items"]:
            text += " · " + "、".join(watchlist.short(s) for s in key[-1][:4])
        if result["failed"]:
            text += f" · {result['failed']} 个数据不足"
        self._push_event("discover", "", text, {"close_at": result["close_at"]})

    def _record_cycle(self, inserted):
        """每拍结束时记下"本拍扫描"摘要 + 有意义的变化。

        整拍都记一条摘要（页面顶部那行），但只有状态真的变了才追加进事件流，
        否则每 60 秒两条一模一样的"未突破"会把真正重要的事埋掉。
        """
        defs = self._decisions()
        if self.cycles == 1:
            self._push_event("boot", "",
                             f"系统启动：启动时扫描 {len(defs)} 个标的，"
                             f"每根 {getattr(self, 'interval', '4h')} K 线问一次策略；"
                             f"每 {self.poll_seconds} 秒醒一次看有没有新 K 线"
                             f"（一轮扫描本身要几秒，实际节拍看顶栏的「下一拍」）",
                             {"poll_seconds": self.poll_seconds, "symbols": sorted(defs)})
        per = []
        for sym, d in defs.items():
            close = d.get("close")
            upper = d.get("upper")
            exit_line = d.get("exit_line")
            if exit_line is None:
                exit_line = d.get("stop")      # 大脑入场时定的止损价，和持仓表同源
            gap = d.get("gap_pct")
            # 关键线不是永远有：换成大脑（brain_echo / LLM / 外部命令）时，
            # 通道的 upper / low10 是 null，硬拼就会出现"看离场线 —""冲过触发线 —"。
            if d.get("has_position"):
                if exit_line is not None and close:
                    line = (f"{sym} 持仓中，看止损线 {self._money(exit_line)}，"
                            f"收盘 {self._money(close)}"
                            f"（离跌破还有 {abs((close - exit_line) / exit_line * 100):.2f}%）")
                else:
                    line = f"{sym} 持仓中，这套判断没给止损线，收盘 {self._money(close)}"
            elif d.get("signal"):
                line = (f"{sym} 收盘 {self._money(close)} 冲过触发线 {self._money(upper)}"
                        if upper is not None
                        else f"{sym} 收盘 {self._money(close)}，大脑给了买入判断（没有通道触发线）")
                if gap is not None:
                    line += f"（超过 {abs(gap):.2f}%）"
            elif upper is not None:
                line = (f"{sym} 收盘 {self._money(close)}，触发线 {self._money(upper)}，"
                        f"还差 {abs(gap or 0):.2f}% 没突破")
            else:
                line = f"{sym} 收盘 {self._money(close)}，这套判断没有通道触发线"
            per.append({"symbol": sym, "text": line,
                        "has_position": bool(d.get("has_position")),
                        "signal": bool(d.get("signal")),
                        "risk_state": d.get("risk_state"),
                        "action": d.get("action")})
        self._last_scan = {
            "ts": now_ms(), "cycle": self.cycles, "new_bars": inserted,
            "bars": len(per), "per": per,
            "text": f"第 {self.cycles} 拍：新增 {inserted} 根 K 线，检查 {len(per)} 个标的",
        }

        for sym, d in defs.items():
            key = (d.get("bar_ts"), d.get("risk_state"), bool(d.get("has_position")),
                   bool(d.get("signal")), d.get("action"))
            prev = self._last_event_key.get(sym)
            changed = prev != key
            self._last_event_key[sym] = key
            close = d.get("close")
            # "来了新 K 线"是独立事实，跟状态有没有变无关，所以放在去重之前
            if inserted:
                self._push_event("bar", sym,
                                 f"收到 {inserted} 根新的 {self.iv} K 线，"
                                 f"最新一根收盘 {self._money(close)}",
                                 {"bar_ts": d.get("bar_ts"), "inserted": inserted})
            if not changed:
                continue

            was_pos = prev[2] if prev else None
            # 仓位翻转：只在这两拍之间真的变了才报，别的都不算"开仓/平仓"
            if was_pos is False and d.get("has_position"):
                self._event_fill(sym)
            elif was_pos is True and not d.get("has_position"):
                self._event_exit(sym)
            if d.get("signal") and not d.get("has_position"):
                # 这句话只能由策略自己给的数支撑：Donchian 有 upper（前 20 根最高），
                # 大脑/其它策略没有这个通道，就不能硬套"突破前 20 根最高 —"。
                upper = d.get("upper")
                if upper is None:
                    text = (f"收盘 {self._money(close)} 出现买入信号"
                            f"（{d.get('reason') or '策略放行'}），下一根开盘看风控")
                else:
                    text = (f"收盘 {self._money(close)} 突破前 20 根最高 "
                            f"{self._money(upper)}，条件成立")
                self._push_event("signal", sym, text,
                                 {"close": close, "upper": upper, "gap": d.get("gap_pct")})
            if d.get("risk_state") == "pass":
                self._push_event("pass", sym, pass_line(d),
                                 {"action": d.get("action")})
            elif d.get("risk_state") == "blocked":
                self._push_event("block", sym, block_line(d),
                                 {"code": d.get("risk_code")})
        if not per:
            self._push_event("error", "", "这一拍没有可用数据（还在补历史行情？）", {"inserted": inserted})

    def activity(self, limit=80, since=0):
        """给 GET /api/activity：轻量、只在内存里读，够页面每秒轮询。"""
        with self._lock:
            events = [e for e in self._events if e["seq"] > since]
        if limit and limit > 0:
            events = events[-limit:]
        now = now_ms()
        next_at = None
        next_in = None
        if self.last_cycle_at:
            # 一拍的真实周期 = 这一拍自己算的时间 + 算完之后的等待，
            # 只拿 poll_seconds 当周期会永远显示"正在扫"，因为算账那几秒被漏掉了。
            span_ms = (self.last_cycle_ms or 0) + self.poll_seconds * 1000
            next_at = self.last_cycle_at + span_ms
            next_in = max(0, int((next_at - now) / 1000))
        return {
            "now": now,
            "cycles": self.cycles,
            "poll_seconds": self.poll_seconds,
            "last_cycle_at": self.last_cycle_at,
            "cycle_ms": self.last_cycle_ms,
            "new_bars": self.new_bars,
            "next_cycle_at": next_at,
            "next_cycle_in_s": next_in,
            "seq": self._event_seq,
            "scan": self._last_scan,
            "beat": getattr(self, "_beat", None),
            "recent_cycles": list(getattr(self, "_cycles_hist", [])),
            "events": events,
        }

    # ---- 一拍一档（/api/cycle）----
    def _drain_executed(self, bar_ts=None):
        """把"这一拍"收到的成交/平仓取走并清空桶。

        `_push_event` 边推边收（按标的、按推出顺序），这里一次取完：
        同一标的同一拍先买后卖两条都留着（末条当"最新"，`all` 留最近 4 条）。
        以前是去 `events[-40:]` 里捞 —— 一次心跳里事件多（启动重放、连跑多拍、
        多标的同拍成交）就会串到上一拍、或者被挤出窗口漏报（ZCode 复检 P1）。
        """
        with self._lock:
            cur = getattr(self, "_beat_executed_bar", _BAR_UNSET)
            if bar_ts is None or cur is _BAR_UNSET or bar_ts == cur:
                bucket = getattr(self, "_beat_executed", None) or {}
                taken = {k: list(v) for k, v in bucket.items()}
                # 只清桶、不清"这是哪一拍"：同一拍的成交再冒出来仍归这一拍
                self._beat_executed = {}
            else:
                # 问的是上一拍（很少见：补记）—— 从归档里取，不碰当前桶
                stash = dict(getattr(self, "_executed_by_bar", None) or {})
                bucket = stash.pop(bar_ts, None) or {}
                self._executed_by_bar = stash
                taken = {k: list(v) for k, v in bucket.items()}
        executed = {}
        for sym, items in taken.items():
            if not items:
                continue
            last = items[-1]
            executed[sym] = {"kind": last["kind"], "text": last.get("text"),
                             "ts": last.get("ts"), "data": last.get("data") or {},
                             "all": [dict(x) for x in items[-4:]]}
        return executed

    def _record_beat(self, inserted):
        """把这一拍装进内存档（最近 12 拍）。显示用，不参与任何账。

        拍 = 一根 4h K 线，不是一次心跳：同一根 K 线上的多次心跳覆盖同一条，
        所以"第 3 拍"永远只对应一个 bar_ts，不会因为轮询快慢变出三条。
        """
        bar_ts = self._last_bar_ts()
        if bar_ts is None:
            return None
        defs = self._decisions()
        executed = self._drain_executed(bar_ts)
        acct = self._account() or {}
        money = {"final": acct.get("final"), "equity_now": acct.get("equity_now"),
                 "cash": acct.get("cash"),
                 "realized": acct.get("realized_pnl"),
                 "unrealized": acct.get("unrealized_pnl"),
                 "positions": len(acct.get("open_positions") or []),
                 "open_risk_parts": acct.get("open_risk_parts"),
                 "open_risk_cap": acct.get("open_risk_cap"),
                 # 第 5 段"上限是怎么算的"要念这句；以前只有 light_view 带，实时 /api/cycle 缺
                 "open_risk_cap_note": acct.get("open_risk_cap_note")}
        brain_block = self.brain_block()
        # 这一拍的判断是不是"启动前就问过、现在从库里接着用"的？同一根 4h 内重启时
        # 不会重问（对），但面板上会写"没问大脑/回放/没记录原文"，读起来像"这一拍没判断"。
        # 标出来，让下面能说一句实话。
        brain_block["decisions_from_db"] = self._beat_decisions_from_db(bar_ts)
        entry = cycle_mod.build_entry(
            bar_ts, self.cycles, now_ms(), inserted,
            brain_block, defs, executed, money)
        with self._lock:
            self._cycle_book.put(entry)
        return entry

    def _beat_decisions_from_db(self, bar_ts):
        """这一拍的判断是否已经在库里（= 启动前问过，重启后沿用）。"""
        if self.brain_session is None or bar_ts is None:
            return False
        try:
            # 只查一条：这个判断每 60 秒心跳都要做一次，不该把整张表读成字典
            return bool(self.store.brain_decision_at(self._config_run_id(), bar_ts))
        except Exception:              # 读不出来的话就当没有，宁可少说一句
            return False

    def cycle_view(self, bar_ts=None, symbol=None):
        """GET /api/cycle：这一拍的全部标的 + 大脑往返。缺什么说什么。"""
        return cycle_mod.cycle_view(self._cycle_book, bar_ts=bar_ts,
                                    symbol=symbol, raw_path=self._raw_path)

    def light(self):
        """GET /api/light：5 秒轮询的轻量形状（不带标的明细、不带原文）。"""
        acts = self.activity(limit=0)
        acct = self._account() or {}
        beat = self._cycle_book.get()
        with self._lock:
            rebuilding = dict(self._rebuilding) if self._rebuilding else None
        if rebuilding:
            # elapsed 由服务端算：页面不拿本地时钟跟服务端时间戳相减（时钟不同步就错了）
            rebuilding["elapsed_ms"] = max(0, now_ms() - rebuilding["since"])
        return cycle_mod.light_view(
            now=acts["now"], cycles=acts["cycles"], new_bars=acts["new_bars"],
            poll_seconds=acts["poll_seconds"],
            next_cycle_in_s=acts["next_cycle_in_s"],
            beat=beat, brain_block=self.brain_block(), account=acct,
            scan=acts.get("scan"), seq=acts["seq"],
            interval=self.iv, rebuilding=rebuilding,
            last_rebuild_ms=getattr(self, "last_rebuild_ms", None))

    def rules(self):
        """GET /api/rules：规则手册（只读）。数字全部来自 policy / costs / 策略声明。"""
        return rules_mod.rules_view(self.policy, self.strategy,
                                    poll_seconds=getattr(self, "poll_seconds", None),
                                    interval=getattr(self, "interval", "4h"))

    # ---- 手动控制（v1.20a：暂停/开始）----------------------------------------
    def _paused_at_fn(self, run_id):
        """把 manual_events 的时间线变成 pipeline 用的 `paused_at(bar_ts)`。

        规则（leader seq591）：只认 `bar_ts` **严格小于**本拍的最后一条 pause/resume。
        也就是"暂停只作用于它之后的拍"—— 已收盘那一拍里已经发生的成交，
        不能因为用户按了下按钮就在下一次重算里凭空消失。
        """
        events = self.store.manual_timeline(run_id)      # [(bar_ts, kind)] 时间正序
        if not events:
            return None

        def _paused(bar_ts):
            state = False
            for ev_bar, kind in events:
                if ev_bar >= bar_ts:
                    break
                state = kind == "pause"
            return state

        return _paused

    def _manual_close_at_fn(self, run_id):
        """把手动平仓事件变成 pipeline 用的 `manual_close_at(bar_ts)`。

        只读一次库、闭包拿着字典 —— 重算时每次都要用同一份"冻结价"，
        不能一边重放一边再问行情（那样同一个动作每次重算卖价都不一样）。
        """
        closes = self.store.manual_closes(run_id)
        if not closes:
            return None

        def _closes(bar_ts):
            return closes.get(bar_ts) or {}

        return _closes

    def manual_view(self):
        """GET /api/manual：现在是不是暂停、从哪条事件起、最近手动动作。"""
        st = self.store.manual_state(self._config_run_id())
        st["run_id"] = self._config_run_id()
        if self.offline:
            st["hint"] = "离线快照只能看，不能改：暂停/开始与手动平仓都不可用"
        return st

    def trade_action(self, body, action=None):
        """POST /api/trade/<action>：v1.20a 只支持 pause / resume。

        `close` 的实现在 b 批接上，这里先明确回 501，别让页面以为"点了没事"。
        pause/resume **不重算账本**：它们只改变之后那些拍怎么做，不改变已经算出来的历史
        （见 docs/v1.20 §4.2），所以落库 + 回状态就够，页面下一次轮询就能看到。
        """
        if action not in ("pause", "resume", "close", "preview"):
            return 404, {"ok": False, "error": "没有这个动作",
                         "hint": "只有 pause / resume（v1.20b 再接上 close / preview）"}
        if self.offline:
            return 409, {"ok": False, "error": "离线快照不能下单",
                         "hint": "这是离线页，什么都不会落到账本上"}
        if action == "preview":
            return self._manual_close_plan(body, rebuild=False)
        if action == "close":
            return self._manual_close_do(body)
        run_id = self._config_run_id()
        want_pause = action == "pause"
        before = self.store.manual_state(run_id)
        if before["paused"] == want_pause:
            return 409, {"ok": False, "error": ("已经在暂停中" if want_pause
                                                else "本来就在自动交易"),
                         "hint": "状态没变，什么都没写",
                         "paused": before["paused"], "since": before["since"]}
        bar_ts = self._last_bar_ts()
        if not bar_ts:
            return 503, {"ok": False, "error": "还没有一根收盘 K 线，没法确定从哪一拍开始",
                         "hint": f"等第一根 {self.iv} 收盘后再试"}
        ts = now_ms()
        self.store.add_manual_event(run_id, action, ts, bar_ts,
                                    note=("用户点「暂停交易」" if want_pause
                                          else "用户点「开始交易」"))
        st = self.store.manual_state(run_id)
        self._push_event("manual", None,
                         ("暂停自动交易（%s 起）" if want_pause
                          else "恢复自动交易（%s 起）") % human_ts(ts), {})
        return 200, {"ok": True, "paused": st["paused"], "since": st["since"],
                     "bar_ts": bar_ts,
                     "note": ("进程还在跑，只是不再自动买卖" if want_pause
                              else "下一根收盘起照常自动买卖")}

    # ---- 手动平仓（v1.20b）----------------------------------------------
    def _account_bar_ts(self):
        """账户快照停在哪一拍（None = 还没算出来）。"""
        try:
            acct = self._account() or {}
        except Exception:
            return None
        ts = acct.get("last_ts")
        return ts

    def _ensure_account_fresh(self):
        """点平仓前先确认"页面看到的账户"就是最新收盘拍算出来的（ZCode seq606 P2）。

        如果库里有新 K 线、账户还停在上一拍，就先补算一次；补算后仍对不上说明
        这一拍还没跑完，返回 False 让接口明说"等这一拍算完再点"，而不是拿旧快照算价。
        """
        latest = self._last_bar_ts()
        if not latest:
            return True
        if self._account_bar_ts() == latest:
            return True
        try:
            self.rebuild_state()
        except Exception:
            return False
        return self._account_bar_ts() == latest
    def _manual_price(self, symbol):
        """手动平仓用的价：优先实时中间价，没有就退回最新收盘价并**注明**。

        页面/接口都要把"这个价是哪来的"说清楚：实时价和 4h 前的收盘价差很多，
        不注明就是在拿一个旧价格替用户做决定（见 docs/v1.20 §7.3）。
        """
        items = {}
        try:
            items = (self.quotes.snapshot() or {}).get("items") or {}
        except Exception:                    # 行情还没起 / 快照坏了：退回收盘价，不报错
            items = {}
        q = items.get(symbol) or {}
        px, age = q.get("mid"), q.get("age_s")
        # 三态必须和文档/账本一致（ZCode seq606 P2）：live_mid / stale_mid / last_close。
        # stale_mid = 还有最后一次中间价，但行情已经停了（页面要写"停了多少秒"）。
        if px:
            if age is None or float(age) <= MANUAL_MID_STALE_S:
                return float(px), "live_mid", age
            return float(px), "stale_mid", age
        # 回退到"最后一根收盘价"时也要按本实例周期读：15m 实例拿 4h 的收盘价
        # 会说成"最新一根 15m 收盘价"，数量与费用都按错的价算。
        bars = self.store.bars(symbol, self.iv) or []
        if bars:
            return float(bars[-1]["close"]), "last_close", None
        return None, None, None

    def _manual_close_plan(self, body, rebuild=True):
        """算"如果现在平，大概卖多少、扣多少费、到手多少"。

        `preview` 走这条路时 `rebuild=False`：**一个字节都不许写**（ZCode seq622 P2）。
        之前 preview 调 `_ensure_account_fresh()`，账户停在上一拍时它会顺手
        `rebuild_state()` → 写账本，于是"预览"把账动了。现在预览只做只读检查：
        账户不是最新就回 409，让用户等这一拍算完 —— 比"预览偷偷写库"诚实得多。
        """
        symbol = ((body or {}).get("symbol") or "").strip().upper()
        if not symbol:
            return 400, {"ok": False, "error": "没说平哪个标的",
                         "hint": "body 里要有 {\"symbol\": \"BTCUSDT\"}"}
        if rebuild:
            fresh = self._ensure_account_fresh()
        else:
            latest = self._last_bar_ts()
            fresh = (not latest) or (self._account_bar_ts() == latest)
        if not fresh:
            return 409, {"ok": False, "error": "账本还停在上一拍，这会儿算价算不准",
                         "hint": "等这一拍算完（页面顶栏的下一次心跳）再点平仓"}
        acct = self._account() or {}
        held = {p.get("symbol"): p for p in (acct.get("open_positions") or [])}
        p = held.get(symbol)
        if not p:
            return 409, {"ok": False, "error": "现在没有 %s 的仓位" % symbol,
                         "hint": "只有真有仓位的标的才能手动平仓",
                         "positions": sorted(k for k in held if k)}
        px, source, age = self._manual_price(symbol)
        if not px:
            return 503, {"ok": False, "error": "拿不到 %s 的价格" % symbol,
                         "hint": "行情还没到位（也没收盘价可退），等下一拍再试"}
        qty = float(p.get("qty") or 0.0)
        gross = qty * px
        fee = costs.fee(gross)
        net = gross - fee
        cost = p.get("cost")
        if cost is None:
            cost = float(p.get("entry_px") or 0.0) * qty + float(p.get("entry_fee") or 0.0)
        return 200, {
            "ok": True, "preview": True, "symbol": symbol,
            "px": px, "px_source": source, "px_age_s": age,
            "qty": qty, "gross": gross, "fee": fee, "net": net,
            "pnl": net - float(cost), "cost": float(cost),
            "entry_px": p.get("entry_px"), "entry_ts": p.get("entry_ts"),
            # 持有几拍：账户快照里这份叫 bars_held（"bars" 是另一个字段名，别再猜错一次）
            "bars": (p.get("bars_held") if p.get("bars_held") is not None else p.get("bars")),
            "fee_note": "手续费 %.2f%% / 边，来源 tradeloupe/costs.py" % (
                costs.FEE_RATE * 100.0),
            "basis": source, "stale_s": age,
            "price_note": _manual_price_note(source, age, self.iv),
            "hint": "确认按钮会按这个价成交；成交价会记进账本，之后重算照抄这个价、不再叠滑点",
        }

    def _manual_close_do(self, body):
        """真平：落一条 close 事件（冻结价 + 数量 + 费用），然后**同步重算**账户。

        为什么必须重算：账户是"从历史起点重放出来"的，光在库里写一条事件不动内存里的
        账本，页面还会显示"有仓"，重启后仓位又"复活"。手动平仓改了历史，所以必须重算
        （pause/resume 不用重算，那是"只影响之后的拍"）。
        """
        symbol = ((body or {}).get("symbol") or "").strip().upper()
        if not symbol:
            return 400, {"ok": False, "error": "没说平哪个标的",
                         "hint": "body 里要有 {\"symbol\": \"BTCUSDT\", \"confirm\": true}"}
        # 二次确认不是只靠页面：服务端也要求 confirm is True（ZCode seq606 P2），
        # 免得任何本机脚本一句 POST 就把仓平了。
        if (body or {}).get("confirm") is not True:
            return 400, {"ok": False, "error": "没确认就平仓，这条不执行",
                         "hint": "body 里要有 \"confirm\": true（页面上是「确认平仓」那一下）"}
        run_id = self._config_run_id()
        bar_ts = self._last_bar_ts()
        if not bar_ts:
            return 503, {"ok": False, "error": "还没有一根收盘 K 线，没法确定平仓记到哪一拍",
                         "hint": f"等第一根 {self.iv} 收盘后再试"}
        # 幂等：同一 (run, 拍, 标的) 已经平过 → 直接回那次的结果，不重复记账
        dup = self.store.manual_close_result(run_id, bar_ts, symbol)
        if dup:
            # 重放一遍当时那几个数（页面/接口拿到的必须和第一次一致，不能这次有、那次没有）
            dpx, dqty, dfee = float(dup["px"]), float(dup["qty"] or 0.0), float(dup["fee"] or 0.0)
            dgross = dqty * dpx
            dnet = dgross - dfee
            t = self._manual_trade_in_account(symbol, bar_ts)
            if t is None:
                # 同一拍再点一次、而上一笔其实**没成交**（重放时被判 stale 丢掉）：
                # 这里不能再回 200 假成功——页面会弹"已平仓"而仓位还在（ZCode seq637 P2-1）。
                reason = self._manual_close_refusal(symbol)
                return 409, {"ok": False, "closed": False, "done": False, "duplicate": True,
                             "symbol": symbol, "px": dpx, "qty": dqty,
                             "gross": dgross, "fee": dfee, "net": dnet,
                             "pnl": None, "bar_ts": bar_ts, "ts": dup["ts"],
                             "rebuilt": False,
                             "error": reason,
                             "hint": ("这一拍这条平仓记录在账本里没有对应的成交，"
                                      "仓位还在；账上一分钱没动，没有重复记账。"
                                      "刷新页面确认持仓后再试。")}
            return 200, {"ok": True, "duplicate": True, "symbol": symbol,
                         "px": dpx, "qty": dqty, "gross": dgross, "fee": dfee, "net": dnet,
                         "pnl": (t.get("net") if t else None),
                         "bars": (t.get("bars") if t else None),
                         "entry_px": (t.get("entry_px") if t else None),
                         "bar_ts": bar_ts, "ts": dup["ts"],
                         "note": "这一拍这个标的已经平过了，这条是当时那次的结果（没有重复记账）"}
        code, plan = self._manual_close_plan(body)
        if code != 200:
            return code, plan
        ts = now_ms()
        px, qty, fee = plan["px"], plan["qty"], plan["fee"]
        note = "手动平仓（%s）" % plan["price_note"]
        # 用户可以在 body 里写原因（设计里允许）；没写就用默认那句
        why = str((body or {}).get("note") or "").strip()
        if why:
            note = "%s：%s" % (note, why[:200])
        self.store.add_manual_event(run_id, "close", ts, bar_ts, symbol=symbol,
                                    px=px, qty=qty, fee=fee,
                                    basis=plan["px_source"], note=note)
        ok = self.rebuild_state()    # 同步重算：账户是重放出来的，不重算仓位不会消失
        # 落库 ≠ 平了：重放时如果冻结数量和当时持仓对不上，引擎只追加一条
        # manual_close_stale 就 continue（ZCode seq622 P2）。这里按账本核验，
        # 没真平就回 409 并把原因带给页面，别让 UI 弹"已平仓"而账户还有仓。
        trade = self._manual_trade_in_account(symbol, bar_ts) if ok else None
        if ok and trade is None:
            reason = self._manual_close_refusal(symbol)
            self._push_event("manual", symbol,
                             "手动平仓 %s 没执行：%s" % (symbol, reason),
                             {"symbol": symbol, "px": px, "qty": qty, "refused": True})
            return 409, {"ok": False, "closed": False, "done": False, "symbol": symbol,
                         "px": px, "px_source": plan["px_source"], "qty": qty,
                         "gross": plan["gross"], "fee": fee, "net": plan["net"],
                         "pnl": plan["pnl"], "bar_ts": bar_ts, "ts": ts,
                         "rebuilt": True,
                         "error": reason,
                         "hint": ("这一笔没有成交，账上一分钱没动；"
                                  "原因是冻结的数量和重放出来的持仓对不上（它在这一拍另有成交）。"
                                  "刷新页面确认持仓后可以再点一次。")}
        self._push_event("manual", symbol,
                         "手动平仓 %s @ %.8g（%s），到手 %.2f%s" % (
                             symbol, px, note, plan["net"], "" if ok else " · 重算没完成"),
                         {"symbol": symbol, "px": px, "qty": qty})
        return 200, {"ok": True, "closed": True, "done": True, "duplicate": False,
                     "symbol": symbol,
                     "px": px, "px_source": plan["px_source"], "qty": qty,
                     "gross": plan["gross"], "fee": fee, "net": plan["net"],
                     "pnl": plan["pnl"], "bar_ts": bar_ts, "ts": ts,
                     "rebuilt": bool(ok),
                     "note": ("已按这个价平仓，费用照扣；这笔记进账本，之后自动交易按冷却 1 拍继续"
                              if ok else "已落库，但账户重算没完成：页面可能还显示有仓，下一拍会自己算对")}

    def _manual_close_refusal(self, symbol):
        """重放后账本没平掉时，把引擎那条 manual_close_* 的原因翻成一句给页面的话。"""
        try:
            payload = snapshot.eval_rows(self._account() or {}, [])
        except Exception:
            payload = {}
        row = (payload or {}).get(symbol) or {}
        note = row.get("risk_note") or ""
        act = row.get("action") or ""
        if note:
            return note
        if act:
            return act
        return "账本里没有这一笔平仓（数量对不上）"

    def _manual_trade_in_account(self, symbol, bar_ts):
        """账户里那笔"这一拍、这个标的"的手动平仓（重复点按钮时把当时的盈亏念回去）。"""
        try:
            acct = self._account() or {}
        except Exception:
            return None
        for t in (acct.get("recent_trades") or []):   # 注意：acct["trades"] 是条数，不是列表
            if (t.get("symbol") == symbol and t.get("reason") == "manual_close"
                    and t.get("exit_ts") == bar_ts):
                return t
        return None

    def policy_view(self):
        """GET /api/policy：参数现在是什么、只能改成什么、改哪几项会换账本、改过几次。"""
        def _rows():
            # 只读副本库的历史：生产库没有这张表，settings_history() 自己返回 []
            with self.store.lock:
                return store.settings_history(self.store.conn, limit=20)

        return 200, policyapi.view(self.policy_path, self.db_path,
                                   watchlist_n=len(self.watchlist), history_reader=_rows)

    def policy_save(self, body):
        """POST /api/policy：校验 → 写文件 → 说清换不换账本、要不要重启、有没有留痕。"""
        def _write(before, after, changed, ledger_keys):
            with self.store.lock:
                store.record_settings_change(self.store.conn, before, after,
                                             changed, ledger_keys, now_ms())

        return policyapi.save(body, self.policy_path, self.db_path,
                              history_writer=_write, watchlist_n=len(self.watchlist))

    def live_valuation(self):
        """此刻值多少钱：实时价 × 持仓 + 现金。

        数字由**服务端**算 —— 页面拿价自己乘就会和账本打架（这是老毛病）。
        没有实时价不是错误：每条持仓回落它最后一根收盘价，并点名哪个标的在回落，
        页面照实写"这个还是收盘价"。行情旧了（stale）也照实说，不装新鲜。
        """
        snap = self.quotes.snapshot()
        if self.offline:
            # 离线实例/离线页：本来就不连网，直接说"没有实时价"，别让页面
            # 显示一个"行情 0 秒没更新"的黄标 —— 那不是故障，是定位。
            return dict(snap, valuation=None, why="离线模式：不连实时行情，按已缓存的 K 线显示")
        items = snap.get("items") or {}
        with self._lock:
            blob = self._state_json
        acct = {}
        if blob:
            try:
                acct = (json.loads(blob) or {}).get("account") or {}
            except ValueError:
                acct = {}
        cash = acct.get("cash")
        held = acct.get("open_positions") or []
        if cash is None:
            return dict(snap, valuation=None, why="还没有账户快照")
        pv = unreal = cost = 0.0
        rows, missing = [], []
        stale_s = snap.get("stale_s") or 20.0
        for p in held:
            sym = p.get("symbol")
            q = items.get(sym) or {}
            px = q.get("mid")
            age = q.get("age_s")
            # 新鲜度按**每只标的自己的报价年龄**判：全板最新那条只代表别人新鲜。
            # 一只 120 秒没动、另一只 0.2 秒前刚动时，前者绝不能被写成"实时 · 0s"。
            fresh = px is not None and age is not None and age <= stale_s
            if not fresh:
                px = p.get("close")
                if px is None:
                    px = p.get("entry_px") or 0.0
                if sym:
                    missing.append(sym)
            qty = p.get("qty") or 0.0
            entry = p.get("entry_px") or 0.0
            mv = qty * px
            pcost = p.get("cost")
            if not pcost:                    # 老快照没给 cost 就按"名义额 + 买入费"补
                pcost = qty * entry + costs.fee(qty * entry)
            # 浮动盈亏 = 市值 − 成本（含买入费），与 snapshot 那本账同一个式子；
            # 差一分钱页面就会同屏出现两个百分比。
            pnl = mv - pcost
            pv += mv
            unreal += pnl
            cost += pcost
            rows.append({"symbol": sym, "price": round(px, 6), "fresh": fresh,
                         "stale": (not fresh) or (age is not None and age > stale_s),
                         "age_s": age, "quote_ts": q.get("ts"),
                         "market_value": round(mv, 2),
                         "unrealized": round(pnl, 2),
                         # 比率也在服务端算：页面一旦自己除，就会出现两套百分比
                         "unrealized_pct": (round(pnl / pcost, 6) if pcost else None),
                         "stop": p.get("stop")})
        for row in rows:            # 权重 = 占持仓市值（也是服务端算）
            row["weight_pct"] = (round(row["market_value"] / pv, 6) if pv else None)
        # 顶栏那个"实时 · Ns"胶囊：持仓里有任何一只的价不新鲜，整块就不许说新鲜 ——
        # 全板最新那条只代表别人在动，不代表你手上这只在动。
        board_stale = bool(snap.get("stale")) or any(not r["fresh"] for r in rows)
        return dict(snap, stale=board_stale, valuation={
            "equity": round(cash + pv, 2),
            "cash": round(cash, 2),
            "positions_value": round(pv, 2),
            "unrealized": round(unreal, 2),
            "unrealized_pct": (round(unreal / cost, 6) if cost else None),
            "positions": rows,
            "missing": missing,
            "priced_n": len(rows) - len(missing),
            "using_close_n": len(missing),
            # 最旧的那只报价多久了：胶囊要说"旧多久"，不能拿最新那条的 0.2s 充数
            "oldest_age_s": (max([r["age_s"] for r in rows if r["age_s"] is not None],
                                 default=None)),
        })

    def status(self):
        ready = self._scan_symbols()
        with self._lock:
            watch = list(self.watchlist)
            loading = sorted(self._loading)
            errors = dict(self._errors)
        last_bar = self._last_bar_ts()          # 只查一次库，下面复用
        base = live.evaluate_status(
            self.feed.state, last_bar, now_ms(),
            feed_error=self.feed.last_error,
            next_retry_s=self.feed.next_retry_s,
            interval_ms=self.iv_ms,     # 15m 实例的超期判据必须按 15m（ZCode seq637 P1-2）
        )
        base.update({
            "process": "alive",
            "heartbeat_at": now_ms(),
            "cycles": self.cycles,
            "poll_seconds": self.poll_seconds,
            # 这一拍是什么时候开始算的、算了多久、拿到几根新 K 线
            "last_cycle_at": self.last_cycle_at,
            "cycle_ms": self.last_cycle_ms,
            "new_bars": self.new_bars,
            # 下一根 K 线收盘的真实时刻（last_bar_ts 是这根 K 线的开盘时刻，要再走两格）
            "next_bar_close_at": ((last_bar + 2 * self.iv_ms) if last_bar else None),
            "interval": self.iv,
            # symbols = 已经在扫的；watchlist = 用户选的（可能还有几个正在下载）
            "symbols": ready,
            "watchlist": watch,
            "discovery": (self.discovery.view(watch) if getattr(self, "discovery", None)
                          else {"state": "offline" if self.offline else "disabled", "items": []}),
            # 24h ticker：此刻多少钱。为空就说明这一拍没拿到，页面不显示这行
            "quotes": dict(self._quotes),
            "quotes_at": self._quotes_at,
            # 实时价 + 服务端算的实时市值/浮动盈亏（同一份 account 持仓，页面不另算）
            "live_now": self.live_valuation(),
            # 只说 host:port：用户要知道"走没走代理"，但代理 URL 里可能有账号密码
            "proxy": proxy.describe(proxy.current()),
            # 风控参数（页面直接显示，不自己算）
            "policy": {"raw": dict(self.policy), "text": policy_mod.summary(self.policy),
                       "ranges": {k: [v[0], v[1], v[2]]
                                  for k, v in policy_mod.RANGES.items()},
                       "sizing_text": policy_mod.SIZING_TEXT,
                       "max_symbols": int(self.policy.get("max_symbols") or
                                          watchlist.MAX_SYMBOLS)},
            "ledger": self._ledger,
            "pending": loading,
            # 还缺行情、这一拍故意不重算的标的：页面横幅要说"在等它到位再算"
            "waiting": list(self._waiting),
            "symbol_errors": errors,
            "strategy": self.strategy,
            "positions": self._position_summary(),
            "db": self.db_path,
            "mode": "paper",
        })
        return base

    # ---- 标的（v0.6）----
    def symbols_block(self):
        """给 GET /api/symbols：可选目录 + 当前选择 + 下载进度 + 每个标的的错。"""
        with self._lock:
            watch = list(self.watchlist)
            loading = sorted(self._loading)
            errors = dict(self._errors)
        return {
            "catalog": list(watchlist.CATALOG),
            "watchlist": watch,
            "ready": self._scan_symbols(),
            "pending": loading,
            "errors": errors,
            "max": int((self.policy or {}).get("max_symbols") or watchlist.MAX_SYMBOLS),
            "live": not self.offline,
        }

    def _human_symbol_error(self, sym, exc):
        kind = getattr(exc, "kind", "")
        detail = str(exc)
        if kind == "http":
            if "400" in detail or "404" in detail:
                return (f"Binance 上没有「{sym}」这个现货交易对 —— 名字可能写错了，"
                        f"要 XXXUSDT 的写法（例如 SOLUSDT）。")
            return f"行情服务器拒绝了「{sym}」的请求（{detail}），可能这个交易对已下架，稍后再试。"
        if kind == "network":
            return f"连不上行情服务器，没能确认「{sym}」—— 网络恢复后再加一次就好。"
        return f"取「{sym}」的行情时出了点问题（{kind}），稍后再试。"

    def _probe_symbol(self, sym):
        """取几根 K 线确认交易对存在。返回一句人话错误；没问题返回空字符串。"""
        try:
            page = datafeed.fetch_page(sym, self.iv, None, 5, self.base_url,
                                      self.feed.timeout, self.feed.get_json)
        except datafeed.FeedError as exc:
            return self._human_symbol_error(sym, exc)
        if not page:
            return (f"行情服务器没有返回「{sym}」的数据，"
                    f"可能这个交易对没有 {self.iv} K 线。")
        return ""

    def apply_symbols(self, body):
        """POST /api/symbols 的全部逻辑。返回 (HTTP 状态码, 响应 dict)，路由层不做业务判断。"""
        items = body.get("symbols") if isinstance(body, dict) else body
        try:
            target = watchlist.normalize(items, limit=self.policy.get("max_symbols"))
        except watchlist.WatchlistError as exc:
            return 400, dict(self.symbols_block(), error=str(exc), hint="原来的列表没动。")

        candidate = body.get("candidate") if isinstance(body, dict) else None
        if candidate is not None and target != list(self.watchlist) + [candidate]:
            return 409, dict(self.symbols_block(), error="观察池已变化，请重新选择候选。")
        fresh = [s for s in target if self.store.last_open_time(s, self.iv) is None]
        if fresh and self.offline:
            return 400, dict(self.symbols_block(),
                             error="离线模式下加不了新标的（没联网，拿不到历史行情）。",
                             hint="去掉 --offline 重新运行 python3 run.py，再来加标的。")

        # 先逐个确认能取到数据，全部通过才落盘 —— 有一个不行就整单回退，不留半截。
        for sym in fresh:
            msg = self._probe_symbol(sym)
            if msg:
                return 400, dict(self.symbols_block(), error=msg,
                                 hint="原来的列表没动，换一个标的再试。")

        # 确认期间可能刚好换 K 线、行情断开，或另一页改过清单。探活后再核对一次。
        if candidate is not None:
            current = self.discovery.view(self.watchlist) if self.discovery else {}
            if current.get("state") != "ok" or not any(
                    r["symbol"] == candidate for r in current["items"]):
                return 409, dict(self.symbols_block(), error="候选已过期，请等下一轮扫描。")
        with self._lock:
            before = list(self.watchlist)
            conflict = candidate is not None and target != before + [candidate]
            if not conflict:
                self.store.set_meta(watchlist.META_KEY, watchlist.dumps(target))
                self.watchlist = target
                self._errors = {k: v for k, v in self._errors.items() if k in target}
        if conflict:
            return 409, dict(self.symbols_block(), error="观察池已变化，请重新选择候选。")
        removed = [s for s in before if s not in target]
        added = [s for s in target if s not in before]
        if before != target:
            # 快照跟着 watchlist 走：去掉的立刻消失；本地已有历史的立刻长出来（不用等下载）。
            # 但如果大脑正卡在等 agent 回话上，同步重算会把这次 POST 拖到超时 ——
            # 那就交给后台线程：HTTP 先返回"改好了"，页面下一次拉取自然看到新结果。
            # 大脑没在等的时候保持原来的同步语义（页面改完立刻就能看到新快照）。
            if self.brain is not None and self.brain.has_pending():
                if self._rebuild_lock.acquire(blocking=False):
                    try:
                        self.rebuild_state()
                    finally:
                        self._rebuild_lock.release()
                else:
                    threading.Thread(target=self._rebuild_soon, daemon=True).start()
            else:
                self.rebuild_state()
        for sym in fresh:
            self._start_load(sym)

        block = self.symbols_block()
        if fresh:
            block["message"] = (f"已加入 {', '.join(fresh)}，正在补历史行情"
                                f"（{self.iv} 一根，从 "
                                f"{human_ts(SEED_BY_INTERVAL.get(self.iv, SEED_BY_INTERVAL['4h']))[:10]} 起）。"
                                f"下好会自动出现在页面上。")
        elif added:
            block["message"] = f"已加入 {', '.join(added)}。本地已有它的历史行情，直接参与扫描。"
        elif removed:
            block["message"] = f"已移除 {', '.join(removed)}。历史数据留在本地，再加回来不用重新下载。"
        else:
            block["message"] = "标的列表没有变化。"
        return 200, block

    def _start_load(self, sym):
        """给某个新标的起一个后台下载。同一标的不会重复起，失败后 120 秒内不重试。"""
        now = now_ms()
        with self._lock:
            if sym in self._loading:
                return
            last = self._last_try.get(sym)
            if last and now - last < RETRY_AFTER_S * 1000:
                return
            self._loading.add(sym)
            self._last_try[sym] = now
        t = threading.Thread(target=self._load_symbol, args=(sym,), daemon=True)
        self._threads.append(t)
        t.start()

    def _load_symbol(self, sym):
        """后台把某个标的从 2025-01-01 补到现在。只取数 + 落库，异常一律翻成人话。"""
        try:
            if self.offline or self._closed:
                return
            bars = datafeed.fetch_since(sym, SEED_BY_INTERVAL.get(self.iv, datafeed.SEED_MS),
                                        now_ms(), self.iv,
                                        self.base_url, self.feed.timeout, self.feed.get_json)
            if not bars:
                raise datafeed.FeedError("parse", "返回的 K 线是空的")
            if self._closed:                 # 下载期间进程被关，就不要往已关闭的库写
                return
            inserted = self.store.upsert_klines(sym, bars, self.iv)
            with self._lock:
                self._errors.pop(sym, None)
                still_wanted = sym in self.watchlist      # 下载期间可能已被移出
            if still_wanted:
                self.log(f"  {sym} 历史行情到位：新写入 {inserted} 根，开始参与扫描。")
            else:
                self.log(f"  {sym} 历史行情到位：新写入 {inserted} 根。"
                         f"它已被移出扫描列表，历史先留在库里，加回来不用重下。")
            if not self._closed:
                self.rebuild_state()
        except datafeed.FeedError as exc:
            msg = self._human_symbol_error(sym, exc)
            with self._lock:
                self._errors[sym] = msg
            self.log(f"  {sym} 下载失败（{RETRY_AFTER_S} 秒后自动重试）：{msg}")
        except Exception as exc:      # 线程里绝不能把异常抛给主线程或页面
            with self._lock:
                self._errors[sym] = (f"「{sym}」下载时出了点问题（{type(exc).__name__}），"
                                     f"{RETRY_AFTER_S} 秒后自动重试。")
            self.log(f"  {sym} 下载异常：{type(exc).__name__}: {exc}")
        finally:
            with self._lock:
                self._loading.discard(sym)

    def _kick_pending(self):
        """每拍检查一次：选中的标的里谁还没有数据，就再试一次下载（有节流）。

        一个标的数据都没有的时候不在这里下手 —— 那种情况（首次启动、空库）交给主循环
        同步走一次，失败原因才能落到状态机上，页面才会说"连不上行情服务器"而不是干等。
        """
        if self.offline:
            return
        if not self._scan_symbols():
            return
        for sym in list(self.watchlist):
            if self.store.last_open_time(sym, self.iv) is None:
                self._start_load(sym)

    # ---- 快照 ----
    def _rebuild_soon(self):
        """后台补一次重算：watchlist 变了但主循环正占着重算锁。"""
        try:
            self.rebuild_state()
        except Exception as exc:      # 后台线程里的失败只能记一笔，不能抛给谁也接不住
            try:
                self.log(f"  后台重算出问题（已跳过）：{type(exc).__name__}: {exc}")
            except Exception:
                pass

    def rebuild_state(self):
        """重算一次快照，并让 /api/light 看得见"正在算"（v1.21：15m 一次要十几秒）。

        页面在重算期间拿到的是**上一拍**的快照（这是对的：宁可用旧的，也不给半截的），
        所以必须明说"正在重算第 N 拍、已经算了几秒"，否则用户只会以为卡死了。
        """
        with self._rebuild_lock:
            with self._lock:
                self._rebuilding = {"since": now_ms(), "cycle": self.cycles}
            started = time.time()
            try:
                return self._rebuild_state_locked()
            finally:
                ms = int((time.time() - started) * 1000)
                self.last_rebuild_ms = ms
                with self._lock:
                    self._rebuilding = None

    def _rebuild_state_locked(self):
        ready = self._scan_symbols()
        missing = [s for s in self.watchlist if s not in ready]
        # 冷启动（还一次都没算出来过）不必等：先把到位的算一份挂上，横幅照实写"在等谁"。
        # 否则"只有 AAA 的数据 + 另选了一个还没下载完"的实例每次重启都要白等 180 秒。
        # 运行中新增标的仍按 HOLD_FOR_DATA_S 等 —— 那是为了不按少算一份的预算去成交。
        if missing and self._state_json is None:
            now = now_ms()
            with self._lock:
                for s in missing:
                    self._missing_since.setdefault(s, now)
                self._waiting = list(missing)
        # 缺了就等（页面写"等 XXX 到位再算"）；不缺了这里顺手把 _waiting 清掉
        elif self._hold_for_missing(missing):
            # 这一拍不重算：保留上一拍的快照（页面会写"等 XXX 历史到位再算"）。
            # 冷启动时还没有快照，state_json 那边会回"还没有数据 + 在等谁"。
            return False
        bars_by_symbol = {s: self.store.bars(s, self.iv) for s in ready}
        bars_by_symbol = {k: v for k, v in bars_by_symbol.items() if v}
        if self._rebuilding is not None:
            # 让页面能说"正在重算 X 根"：15m 换档首次重放几万根，用户得知道卡在哪
            with self._lock:
                if self._rebuilding is not None:
                    self._rebuilding["bars"] = sum(len(v) for v in bars_by_symbol.values())
        if not bars_by_symbol:
            with self._lock:
                self._state_json = None
                self._payload_cache = None
            return False

        # 数据没变就不重算。2 策略 × 8 标的要 2.7 秒，而 4h 周期里 240 拍只有 1 拍
        # 真的有新 K 线 —— 其余 239 拍重算出来的东西和上一次逐字节相同。
        # 只更新 live（灯/心跳/最后一根）与 generated_at，其余原样复用。
        # v1.20b：手动平仓是"事件源"——重算时照抄当初冻结的成交价。
        # 它**必须进下面的指纹**：不加的话，平完仓数据没变、命中缓存直接返回，
        # 页面还是"有仓"，用户以为按钮没反应（ZCode 的"事件源要能触发重算"同理）。
        manual_close_at = self._manual_close_at_fn(self._config_run_id())
        manual_sig = tuple(sorted(
            (bar_ts, sym, info.get("px"))
            for bar_ts, items in (self.store.manual_closes(self._config_run_id()) or {}).items()
            for sym, info in items.items()))
        sig = (self.strategy, tuple(sorted(self.watchlist)),
               tuple((sym, bars[-1]["ts"], len(bars))
                     for sym, bars in sorted(bars_by_symbol.items())),
               manual_sig)
        with self._lock:
            cache = self._payload_cache
        if cache is not None and cache[0] == sig:
            payload = cache[1]
            if self._ledger is None:        # 重启后第一拍走的是复用分支，账本从库里捡回来
                self._read_ledger_from_db(payload)
            payload["live"] = self.live_block()
            payload["brain"] = self.brain_block()
            payload["meta"]["generated_at"] = now_ms()
            blob = _dump(payload)
            with self._lock:
                self._state_json = blob
            return True

        # 快照里带一份轻量 live（心跳/灯/最后一根），契约与离线页只差这一个顶层字段
        # 顺手把"落库要的那一份"接出来。必须是同一次计算 —— 页面看到的和库里记的
        # 如果来自两次计算，就又是"两套代码各算一遍"的老问题。
        # v1.20：这本账当前"哪些拍暂停"。每次重算都从库里读时间线（几十行，忽略不计），
        # 不缓存 —— 缓存就要处理"刚点了暂停、下一次重算还没读到"的时序问题。
        paused_at = self._paused_at_fn(self._config_run_id())

        # 把这一份 bars 绑给大脑，并告诉它"账户现在长什么样"（上一次重算的结果）。
        # 每次重建都要重绑：库里读出来的 bars 是新对象，id() 会变。
        if self.brain_session is not None:
            # 判断是事件源：重算时先读库，库里有的拍绝不重问 —— 否则同一根 K 线
            # 每次重算都问一遍，既不一致也不可持续。
            run_id = self._config_run_id()
            try:
                self.brain_session.decisions = self.store.brain_decisions(run_id)
                asked = self.store.get_meta("brain_asked:" + run_id)
                self.brain_session.asked_before = int(asked) if asked else None
            except Exception:
                self.brain_session.decisions = {}
                self.brain_session.asked_before = None
            # 现金/净值/持仓**不在这里塞** —— 上一拍 payload 里没有持仓字段，
            # 拿它喂大脑会让它永远以为空仓。仓位由 pipeline 在问的那一刻当场给
            # （见 engine.PortfolioPipeline.step 里的 set_live）。
            # v1.20：暂停的那些拍不打扰大脑（问了也不执行，白花一次 token）
            self.brain_session.paused_at = paused_at
            self.brain_session.bind(bars_by_symbol)
            self.brain_session.bind_context(self._context_bars(list(bars_by_symbol)))
            self.brain_session.ask_from_ts = self._brain_ask_from(bars_by_symbol)

        led = {}
        payload = snapshot.build_payload(bars_by_symbol, self.strategy,
                                         timeframe=self.iv,
                                         generated_at=now_ms(), live=self.live_block(),
                                         books=BOOKS, ledger=led, policy=self.policy,
                                         paused_at=paused_at,
                                         manual_close_at=manual_close_at)
        payload["brain"] = self.brain_block()
        blob = _dump(payload)
        with self._lock:
            self._state_json = blob
            self._payload_cache = (sig, payload)
        for sym, block in payload["symbols"].items():
            self.store.record_trades(sym, block["trades"])
        self._write_ledger(led)
        if self.brain_session is not None and self.brain_session.asked_as_of:
            asked = max(self.brain_session.asked_as_of)
            last = self.brain._last or {}
            state = last.get("status") or "?"
            ms = last.get("latency_ms")
            got = len(last.get("decisions") or {})
            # 只有"真答上话"的那一拍才记进 brain_asked。
            # 否则一次 401 / 超时就把这一拍钉死了：用户改好 key 重启，系统还认为
            # "这拍问过了"，于是干等到下一根 K 线 —— 最长 4 小时，他只会以为没生效。
            # 同一根 K 线在同一个进程里仍然只问一次（那是内存里的 asked_as_of 管的）。
            if state in ("ok", "partial"):
                try:
                    self.store.set_meta("brain_asked:" + self._config_run_id(), asked)
                except Exception:
                    pass      # meta 写不进去最多多问一次，不影响账
            n_asked = len(self.brain_session.asked_as_of)
            if state in ("ok", "partial"):
                text = "问大脑：%s · %d 条可用 · %s%s" % (
                    state, got, ("%.1fs" % (ms / 1000.0)) if ms else "—",
                    ("（这 %d 拍是补问的历史）" % n_asked) if n_asked > 1 else "")
            elif state == "timeout":
                text = "大脑没回话：超时（%s），这一拍不动手" % (last.get("error") or "")
            elif state == "superseded":
                text = "大脑这一拍被下一拍顶掉了：不动手"
            else:
                text = "大脑回话没法用（%s）：这一拍不动手" % (last.get("error") or state)
            self._push_event("brain", None, text, {"as_of": asked, "state": state})
            if last.get("rejects"):
                first = last["rejects"][0]
                self._push_event("brain", first.get("symbol") or None,
                                 "大脑有 %d 条被判不合法：%s — %s"
                                 % (len(last["rejects"]), first.get("code"),
                                    first.get("text")), {"rejects": last["rejects"]})
        return True

    def _read_ledger_from_db(self, payload):
        """数据没变、不重算时，账本从库里读 —— 重启不等于账本归零。

        对账用页面正在显示的那本账（payload.account）跟库里的 fills 重放结果比，
        两者都是"这一次进程能不能自证清白"的证据。
        """
        acc = (payload or {}).get("account") or {}
        run_id = self._config_run_id()
        try:
            info = self.store.ledger_summary(run_id)
            snap = None
            if acc.get("last_ts"):
                snap = {"ts": acc["last_ts"], "equity": acc.get("final")}
            cash = acc.get("cash")
            if cash is None:               # 现金恰好 0（全押）是合法值，不能拿 or 退回净值
                cash = acc.get("final", 0.0)
            rep = self.store.reconcile(acc.get("initial", 10_000.0),
                                       cash, snap, run_id)
        except Exception as e:
            with self._lock:
                self._ledger = {"ok": False, "error": str(e), "rows_added": 0}
            return
        with self._lock:
            self._ledger = {
                "ok": rep["ok"], "diff": rep["diff"], "rows_added": 0,
                "source": "db", "run_id": run_id,
                "fills": info["fills"], "signals": info["signals"],
                "last_snap_ts": info["last_snap_ts"],
                "last_equity": info["last_equity"],
                "replay_cash": (rep["items"][0][1] if rep["items"] else None),
                "pipeline_cash": (rep["items"][1][1] if len(rep["items"]) > 1 else None),
            }

    def _config_run_id(self):
        """这一本账属于哪套配置：策略名 + 策略参数 + 仓位方式 + 起点 + 标的清单 + 代码指纹。

        不换就会出这个事：用户点了加一个标的，新账户的 initial 拿去重放旧配置的
        fills，现金永远对不上 —— 而且越算越红，自愈不了。

        代码指纹是 ZCode 提的第三条：改了撮合/账本/策略代码（或参数）以后，
        同一 run_id 的旧 fills 还是老成交，重放必然对不上、永久亮红。
        带上指纹，代码一变就另起一本账，旧账原样留着 —— 代价是一轮重算。
        """
        # 用"有数据的那份清单"，不是 watchlist：两者一致，预算和账本才是一本账
        syms = ",".join(sorted(self._book_symbols()))
        try:
            pj = json.dumps(strategies.load(self.strategy).p, sort_keys=True,
                            ensure_ascii=False, default=str)
        except Exception:                     # 策略加载不了就不让账本这步连累页面
            pj = "?"
        # 大脑身份用指纹（命令全文 / push 标识），不只是名字：换一个 brain 脚本
        # 等于换一套判断，旧 fills 和新判断必然对不上。
        ident = "-"
        if self.brain is not None:
            ident = hashlib.sha1(self.brain.fingerprint().encode()).hexdigest()[:8]
        raw = "%s|%s|%s|%.2f|%s|%s|%s|%s" % (
            self.strategy, pj, policy_mod.fingerprint(self.policy), 10_000.0, syms,
            _code_fingerprint(), ident, self._interval_fp())
        return "r" + hashlib.sha1(raw.encode()).hexdigest()[:10]

    def _interval_fp(self):
        """周期指纹：决策周期 + 上下文周期。改任何一个都是另一本账。

        为什么上下文周期也要进 run_id（设计稿 rev2 §2.4 / leader seq452）：
        大脑看到的东西变了，它给出的判断就会变；同一本账里混着"看了 1h"和
        "没看 1h"的两种判断，回放时永远对不上。代价是改 context_tfs 要重算一轮。
        """
        raw = "%s|%s" % (self.feed.interval,
                         ",".join(sorted(context_mod.CONTEXT_TFS)))
        return hashlib.sha1(raw.encode()).hexdigest()[:8]

    def _write_ledger(self, led):
        """把这一次算出的账落到库里，再把库里的账重放一遍跟它对照。

        落库是幂等的（同一份结果写两次不涨行），所以重启重算不会重复记账；
        对账是对"账本本身没坏"的证明 —— 对不上就报出来，而不是让页面接着显示。
        """
        if not led or not led.get("snap"):
            return
        run_id = self._config_run_id()
        snap = led["snap"]
        # 对账要比的是**现金**，不是净值：末拍还拿着仓时，净值里有持仓市值，
        # 而账本里只有已落袋的成交 —— 拿净值比账本，等于要求"账本里有笔没发生的卖出"。
        cash = snap.get("cash")
        try:
            n = self.store.append_ledger(led["trades"], snap,
                                         led["signals"], led["blocks"], self.strategy,
                                         run_id, led.get("open"))
            rep = self.store.reconcile(led["initial"], cash, snap, run_id)
            info = self.store.ledger_summary(run_id)
        except Exception as e:                       # 账本坏了不能连累页面
            with self._lock:
                self._ledger = {"ok": False, "error": str(e), "rows_added": 0}
            return
        with self._lock:
            self._ledger = {
                "ok": rep["ok"], "diff": rep["diff"], "rows_added": n,
                "run_id": run_id,
                "fills": info["fills"], "signals": info["signals"],
                "last_snap_ts": info["last_snap_ts"],
                "last_equity": info["last_equity"],
                "replay_cash": (rep["items"][0][1] if rep["items"] else None),
                "pipeline_cash": (rep["items"][1][1] if len(rep["items"]) > 1 else None),
            }

    def _refresh_quotes(self):
        """一次请求拿全部标的的 24h 快照。失败就保留上一次的（并留时间戳让人看得出旧）。"""
        syms = self._scan_symbols()
        if not syms:
            return
        try:
            quotes = datafeed.fetch_ticker(syms, self.base_url, self.feed.timeout,
                                           self.feed.get_json)
        except Exception:          # fetch_ticker 本身不抛，这里只是最后一道保险
            return
        if quotes:
            with self._lock:
                self._quotes = quotes
                self._quotes_at = now_ms()

    def _context_bars(self, syms, keep=400):
        """上下文周期（1h/15m）的 K 线：**只有切到 klines_v2 之后才有**。

        老表 `klines` 的主键没有 interval，只能存 4h —— 这时候返回空字典，
        大脑看到的会是"这个周期没有数据"，而不是拿 4h 冒充 1h。
        `keep` 只留最近 400 根：摘要只用得上几十根，多读一遍库是白花时间。
        """
        if not syms:
            return {}
        try:
            # 按本实例周期判（ZCode seq637 P1-1）：无周期的老判据只看"v2 有没有 4h"，
            # 15m-only 的 v2 会被判成"不是 v2"，上下文整段关掉。
            if self.store.kline_table(iv_hint(self)) != "klines_v2":
                return {}
            out = {}
            for s in syms:
                per = {}
                for tf in context_mod.CONTEXT_TFS:
                    rows = self.store.bars(s, tf)
                    if rows:
                        per[tf] = rows[-keep:]
                if per:
                    out[s] = per
            return out
        except Exception as exc:      # 读上下文失败不许拖垮重建（大脑少一段就少一段）
            self.log("  读上下文周期失败（已跳过）：%s" % exc)
            return {}

    def _brain_ask_from(self, bars_by_symbol):
        """哪一段历史值得问外部大脑。

        默认只问最新那一拍：pipeline 每拍都从头重算，每拍都问就是 8×4338 次调用。
        --brain-warmup N 只在第一次重建时放开到最近 N 根，把历史问一次写进缓存，
        之后每拍还是只问最新。
        """
        if self._brain_warmup <= 0:
            return None                     # None = 只问最新一拍
        latest = None
        for bars in bars_by_symbol.values():
            if bars:
                latest = bars[-1]["ts"] if latest is None else max(latest, bars[-1]["ts"])
        if latest is None:
            return None
        return latest - self._brain_warmup * self.iv_ms

    def brain_block(self):
        """给页面用的 brain 形状。没接大脑时也返回一个（enabled=False），页面不用判空。"""
        if self.brain is None:
            return {"enabled": False, "name": "内置策略：%s" % self.strategy,
                    "mode": "builtin", "status": "idle", "request_id": None,
                    "as_of": None, "latency_ms": None, "decisions_n": 0,
                    "last_symbol": None, "last_reason": None, "last_action": None,
                    "kind": "internal", "state": "idle", "last_decisions_n": 0,
                    "rejects_n": 0, "rejects": [], "last_error": None,
                    "error": None, "errors": [], "calls": 0,
                    "decisions_n_db": 0, "timeout_ms": None, "log_path": None}
        blk = self.brain.block()
        try:
            rows = self.store.brain_decisions(self._config_run_id())
        except Exception:
            rows = {}
        blk["decisions_n_db"] = len(rows)
        if rows and blk.get("as_of") is None:
            # 这一次进程还没问过（重启后直接进了重放），但库里有判断 —— 页面照实显示
            last_ts = max(k[0] for k in rows)
            blk["as_of"] = last_ts
            blk["request_id"] = brain.request_id_for(last_ts)
            blk["state"] = blk["status"] = "replay"
            blk["last_decisions_n"] = blk["decisions_n"] = sum(
                1 for k in rows if k[0] == last_ts)
        return blk

    def brain_context(self):
        """GET /api/brain/context：长驻 agent 来取这一拍要它判断什么。

        幂等：取多少次都是同一份，取不会把请求消费掉（消费靠 POST）。
        没有请求时明确回 idle —— agent 靠这个字段决定"要不要继续轮询"。
        """
        if self.brain is None:
            return {"request_id": None, "status": "idle", "pending": False,
                    "hint": "这个实例没接外部大脑；用 --brain-cmd 启动"}
        if self.brain.mode != "push":
            return {"request_id": None, "status": "idle", "pending": False,
                    "hint": "这个实例用的是 --brain-cmd（系统把 context 从 stdin 递进去），"
                            "不需要这个接口"}
        ctx = self.brain.context()
        if ctx is None:
            out = self.brain.idle_block()
            out["pending"] = False
            out["as_of"] = self.brain.block().get("as_of")
            out.setdefault("hint", ("现在没有等着判断的请求"
                                    f"（只在 {self.iv} 收盘有新 K 线时才发）"))
            return out
        return {"request_id": ctx["request_id"], "status": "pending",
                "pending": True, "context": ctx}

    def brain_dryrun(self):
        """POST /api/brain/dryrun：用当前提示词把刚才那一拍再问一次（不下单、不动账）。"""
        if self.brain is None:
            return 409, {"ok": False,
                         "error": "这台实例用的是内置策略，没有可以试问的大脑",
                         "hint": "先把大脑设成 LLM 或外部命令，重启后再试"}
        code, body = self.brain.dryrun()
        if code == 200:
            self._push_event("brain", None,
                             "试问一拍：%s · %d 条能用（没下单、没动账）"
                             % (body.get("status"), len(body.get("usable") or [])),
                             {"as_of": body.get("as_of"), "dry": True})
        return code, body

    def brain_decision(self, body):
        """POST /api/brain/decision：长驻 agent 把判断交回来。"""
        if self.brain is None:
            return 400, {"ok": False,
                         "error": "这个实例没接外部大脑",
                         "hint": "用 --brain-cmd 启动；命令式不需要这个接口"}
        if self.brain.mode != "push":
            return 400, {"ok": False, "error": "这个实例用的是 --brain-cmd，不需要 POST 判断"}
        if not isinstance(body, dict):
            return 400, {"ok": False, "status": "invalid",
                         "error": "发上来的不是一个 JSON 对象"}
        code, blk, decisions = self.brain.submit(body)
        if code == 200:
            n = len(body.get("decisions") or [])
            if blk.get("status") == "duplicate":
                self._push_event("brain", None, "大脑重复交了同一拍的判断（不重复下单）", {})
            elif decisions:
                self._push_event("brain", None, "大脑交回判断（%d 条可用）" % len(decisions),
                                 {"as_of": body.get("as_of"), "rejects": blk.get("rejects_n")})
            else:
                self._push_event("brain", None, "大脑交回判断，但一条都不合法（%d 条）" % n,
                                 {"rejects": blk.get("rejects_n")})
            return 200, dict(blk, ok=True)
        # 409 冲突 / 410 过期 / 404 不认识：不动手，但要让人看见原因
        self._push_event("brain", None, "大脑交回判断被拒：%s" % blk.get("error"), {})
        return code, dict(blk, ok=False)

    def live_block(self):
        """给 /api/state 用的轻量 live：只放页面判灯要用的字段，不带仓位。"""
        last_bar = self._last_bar_ts()
        if self.offline:
            base = live.evaluate_status("offline", last_bar, now_ms(), self.feed.last_error)
        else:
            base = live.evaluate_status(self.feed.state, last_bar, now_ms(),
                                        feed_error=self.feed.last_error,
                                        interval_ms=self.iv_ms,
                                        next_retry_s=self.feed.next_retry_s)
        keep = ("state", "light", "fresh", "last_bar_ts", "stale_minutes",
                "next_retry_s", "message")
        block = {k: base[k] for k in keep if k in base}
        block["heartbeat_at"] = now_ms()
        block["poll_seconds"] = self.poll_seconds
        with self._lock:
            block["waiting"] = list(self._waiting)   # 还缺行情、这一拍不重算的标的
        with self._lock:
            block["ledger"] = self._ledger      # 库里的账 + 对账结果，页面要显示
        return block

    def state_json(self):
        with self._lock:
            blob = self._state_json
        if blob is None:
            # 页面线程绝不排到主循环后面去：正在算这一拍时就直接告诉它"还在算"。
            # 否则接推送式大脑那一下（等 agent 回话，最长 60s）页面会一直转圈。
            if not self._rebuild_lock.acquire(blocking=False):
                return json.dumps({"error": "还在算这一拍",
                                   "hint": "第一次算完就好了；接了外部大脑时，"
                                           "它在等 agent 回话（最长 60 秒）",
                                   "pending": sorted(self._loading)},
                                  ensure_ascii=False)
            try:
                self.rebuild_state()
            finally:
                self._rebuild_lock.release()
            with self._lock:
                blob = self._state_json
        if blob:
            return blob
        with self._lock:
            loading = sorted(s for s in self._loading if s in self.watchlist)
        with self._lock:
            waiting = list(self._waiting) or loading
        hint = ("还在等 %s 的历史行情到位 —— 到齐了才算、才成交，"
                "这样账户不会按少算一个标的的预算去下单。" % "、".join(waiting)
                if waiting else
                "还没拿到任何行情数据，等第一次下载完成，或检查网络。")
        return json.dumps({"error": "还没有数据", "hint": hint,
                           "watchlist": list(self.watchlist),
                           "pending": loading}, ensure_ascii=False)

    # ---- K 线推流（v1.18 第 3 步）----
    def _kline_intervals(self):
        """要订阅哪些周期：决策周期永远要；其余周期只在 klines_v2 生效后才订。

        老表（klines）主键没有 interval，往里写 1m 会被 store 直接拒绝 ——
        与其让每一分钟刷一条写库失败，不如等 12-31 之后切到 klines_v2 再订。
        """
        out = [self.feed.interval]
        try:
            if self.store.kline_table(iv_hint(self)) == "klines_v2":
                out += [i for i in CONTEXT_TFS if i != self.feed.interval]
        except Exception:
            pass
        return out

    def _on_kline_closed(self, symbol, interval, bar):
        """一根 K 线收盘了：幂等写库，只有真写进去才叫醒主循环。

        `upsert_klines` 的返回值就是"真正新写入几根"。它等于 0 有两种来路：
        REST 已经先补过、或者重连时同一帧又送了一次 —— 两种都不该再决策一次。
        """
        # 重订阅窗口里旧连接可能还在送帧（关闭要一秒）。不在这儿挡一道，
        # 已经移出观察池的标的会被"最后一帧"写进库，页面就多出一个不该有的币。
        if getattr(self, "_closed", False):
            return 0                    # 已经在关库了：迟到的帧一律不写
        wl = getattr(self, "watchlist", None)      # 测试里的假 runner 没有这份清单，就不筛
        if wl is not None and symbol not in wl:
            return 0
        if interval not in self._kline_intervals():
            return 0
        with self._db_lock:
            n = self.store.upsert_klines(symbol, [bar], interval)
        if not n:
            return 0
        with self._lock:
            self.kline_new += n
            if interval == self.feed.interval:
                # getattr：测试里的假 runner 没有这份计数器，别为它改假对象
                self._kline_new_decision = getattr(self, "_kline_new_decision", 0) + n
        if interval == self.feed.interval:
            self._bar_event.set()      # 决策周期收盘了：让主循环立刻跑一拍
        return n

    def _take_stream_new(self):
        """取走"推流写进库的决策周期根数"（取一次就清零，不会重复计一次重建）。"""
        lock = getattr(self, "_lock", None)
        if lock is None:
            n = getattr(self, "_kline_new_decision", 0)
            self._kline_new_decision = 0
            return n
        with lock:
            n = getattr(self, "_kline_new_decision", 0)
            self._kline_new_decision = 0
        return n

    def wait_next(self, stop, timeout):
        """等下一拍：定时到了就跑，或者推流说决策周期收盘了就叫醒。返回是否被 K 线叫醒。"""
        step = 0.5
        waited = 0.0
        while waited < timeout:
            if stop.is_set():
                return False
            if self._bar_event.wait(step):
                self._bar_event.clear()
                return True
            waited += step
        return False

    # ---- 主循环 ----
    def cycle(self):
        started = now_ms()
        self.cycles += 1
        self._cycle_facts = False        # 这一拍有没有事实：由 _push_event 顺手置位
        self.last_cycle_at = started      # 一拍开始就记时间，页面才知道"这一拍是什么时候开始的"
        self._kick_pending()
        ready = self._scan_symbols()
        if self.offline:
            self.feed.symbols = ready or list(self.watchlist)
            inserted, ok = 0, False
        else:
            # 一个标的都还没数据时也自己拉一次（首次启动、空库、之前全部失败）：
            # 只有真去请求了，状态机才知道是成功还是失败，页面才不会一直挂着"正在下载"。
            self.feed.symbols = ready or list(self.watchlist)
            res = self.feed.sync_once()
            inserted, ok = res["inserted"], res["ok"]
            # 推流之外的兜底：WS 活着但某标的的收盘帧丢了，它永远等不到下一次决策。
            # 缺多少补多少（按本地最后一根和"最新已收盘那根"的差值算，最多 20 根），
            # 不是固定 2 根——断网两小时就缺两根，断一天就是六根，固定 2 永远追不上。
            rec = self.feed.reconcile_recent(symbols=ready or list(self.watchlist))
            inserted += rec["inserted"]
            # 推流写的决策周期 K 线也算"这一拍有新根"：REST 那头看到库里有这根，
            # inserted 会是 0，光看它就会漏掉"推流先写进来"的那条路径。
            inserted += self._take_stream_new()
            self._refresh_quotes()
        if inserted or self._state_json is None:
            self.rebuild_state()
        # v1.21：这一拍到底有没有"事实"（新 K 线 / 成交 / 拦截 / 状态变化）。
        # 没有事实的心跳不值得每 5 秒在日志里刷一行 —— 那是几十 MB 的噪音。
        self._cycle_facts = bool(inserted) or getattr(self, "_cycle_facts", False)
        # 这一拍的生命周期与事件：页面靠它显示"系统此刻在干什么"
        self.last_cycle_ms = now_ms() - started
        self.new_bars = inserted
        self._beat = {"cycle": self.cycles, "ts": started,
                      "new_bars": inserted, "bars": len(ready)}
        with self._lock:
            self._cycles_hist.append({"ts": started, "ms": self.last_cycle_ms, "bars": inserted})
        try:
            self._record_cycle(inserted)
            self._record_discovery()
        except Exception as exc:      # 记事件失败绝不能拖垮主循环
            self.log(f"  记事件时出了点问题（已跳过）：{type(exc).__name__}: {exc}")
        try:
            self._record_beat(inserted)
        except Exception as exc:      # 一拍一档是展示用的旁路，同样不许拖垮主循环
            self.log(f"  记这一拍时出了点问题（已跳过）：{type(exc).__name__}: {exc}")
        # 第一拍跑完了：之后对"最新那根"的问才算是心跳那一拍问的。
        # 启动时那次重建对最新根的补问已经按 warmup 记进 brain_raw（见 source_for）。
        if self.brain_session is not None and not self.brain_session.live_started:
            self.brain_session.live_started = True
        last_bar = self._last_bar_ts()
        state = self.feed.state if not self.offline else "offline"
        pos = self._position_summary()
        pos_txt = "、".join(f"{k} {'持仓' if v['has_position'] else '空仓'}" for k, v in pos.items()) or "—"
        last_close = (last_bar + self.iv_ms) if last_bar else None
        pending = sorted(self._loading)
        pending_txt = f" · 正在下载 {', '.join(pending)}" if pending else ""
        # v1.21 日志节流：有事实（新 K 线/成交/拦截/按钮/行情灯变了）立刻写；
        # 什么都没有的拍每 log_every 拍才写一行（默认 12 拍 ≈ 60 秒）——
        # 5 秒一拍全写就是 1.7 万行/天，真正的信号会被埋掉。
        state_key = (state, inserted, len(pending))
        changed = state_key != getattr(self, "_last_beat_key", None)
        self._last_beat_key = state_key
        if self._cycle_facts or changed or self.cycles % self.log_every == 0 or self.cycles <= 2:
            self.log(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] 第 {self.cycles} 次心跳 · 行情 {state}"
                     f" · 新增 {inserted} 根 · 最后一根收盘 {human_ts(last_close)} · 仓位 {pos_txt}"
                     f"{pending_txt}")
            self._logged_cycles = getattr(self, "_logged_cycles", 0) + 1
        return ok, inserted

    def close(self):
        # 先让后台下载线程停手：它们和主线程共用一个 SQLite 连接，
        # 库关了还去写，会报 disk I/O error 或半截事务（WAL 允许多读单写）。
        self._closed = True
        if getattr(self, "discovery", None) is not None:
            self.discovery.close()
        self._kline_stop.set()                  # 让 K 线推流线程别再重连
        self._bar_event.set()                   # 正在等"下一拍"的循环立刻醒，别拖到超时
        kt = self._kline_thread
        if kt is not None and kt.is_alive():
            # run_klines 退出前会逐个 join 各条 sleeve（每条 socket 最长阻塞 5 秒），
            # 这里必须等它收完再关库，否则 sleeve 还在 recv 时库已经被关掉了。
            kt.join(timeout=12.0)
        self._kline_thread = None
        self._quote_stop.set()                  # 让实时报价线程别再重连
        for t in list(self._threads):
            t.join(timeout=3.0)
        self._threads = []
        qt = getattr(self, "_quote_thread", None)
        if qt is not None:
            # 报价线程是 daemon，不 join 也能退；但让它把 socket 收干净，
            # 免得退出瞬间和"库已关"撞在一起（最多等 2 秒，超时就走）。
            qt.join(timeout=2.0)
            self._quote_thread = None
        if self.brain is not None:
            try:
                self.brain.close()      # 收掉还活着的 brain 子进程，别留孤儿
            except Exception:
                pass
        try:
            self.store.close()
        except Exception:
            pass


def _dump(payload):
    """出账统一在这里序列化：非有限数先变成 null，再确保是合法 JSON。

    allow_nan=False 是最后一道闸：万一哪天有人绕过 jsonable 塞了个 inf 进来，
    这里会当场报错，而不是把一个浏览器解析不了的 payload 发出去。
    """
    return json.dumps(snapshot.jsonable(payload), ensure_ascii=False,
                      separators=(",", ":"), allow_nan=False)


def load_page_template(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def main(argv=None):
    ap = argparse.ArgumentParser(description="TradeLoupe 纸面模拟盘（paper only）")
    ap.add_argument("--host", default="127.0.0.1", help="只绑本机，默认 127.0.0.1")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--symbols", nargs="+", default=None,
                    help="要扫描的标的（XXXUSDT）。不给就沿用上次在页面里选的，"
                         "第一次启动默认 BTCUSDT、ETHUSDT")
    ap.add_argument("--strategy", default="regime_portfolio")
    ap.add_argument("--db", default=os.path.join(ROOT, "data", "tradeloupe.db"))
    ap.add_argument("--settings", default=policy_mod.CONFIG_PATH,
                    help="风控参数文件（页面「设置」写这个）。测试/演示指到 /tmp，别动仓库那份")
    ap.add_argument("--template", default=os.path.join(ROOT, "web", "template.html"))
    ap.add_argument("--base-url", default=datafeed.BASE_URL, help="行情地址（测试时可换成假服务）")
    ap.add_argument("--poll", type=int, default=DEFAULT_POLL_SECONDS,
                    help="多少秒醒一次看有没有新 K 线（默认 5；范围 1–60）。"
                         "没有新 K 线的一拍不请求交易所、不写库，只有一次本地探测")
    ap.add_argument("--log-every", type=int, default=DEFAULT_LOG_EVERY,
                    help="没事实发生的心跳日志每几拍写一行（默认 12 ≈ 60 秒）。"
                         "有新 K 线/成交/拦截/按钮时一律立刻写")
    ap.add_argument("--interval", default=CLI_DEFAULT_INTERVAL, choices=CLI_INTERVAL_CHOICES,
                    help="决策周期。默认 auto＝跟着这个库里已有的周期走（新库 15m）；"
                         "4h 是 v1.20 及以前的老节奏。换周期=换账本：账户按新周期从起点重放一遍，"
                         "旧账原样留着")

    ap.add_argument("--offline", action="store_true", help="不联网，只看已缓存的数据")
    ap.add_argument("--no-discovery", action="store_true", help="关闭池外机会发现，只扫自选标的")
    ap.add_argument("--no-kline-stream", action="store_true",
                    help="不订阅 K 线推流，只靠每拍 REST 拉（调试用；正常不用开）")
    ap.add_argument("--sizing", default=None, choices=("risk", "equal", "full"),
                    help="买多少怎么算：risk = 按止损距离定仓（默认）；"
                         "equal = 本金平均分；full = 单标的全押（只做对照）。"
                         "其余风控参数看 data/system_settings.json")
    ap.add_argument("--risk-pct", type=float, default=None,
                    help="每笔最多亏净值的百分之几（默认 1.0，写 1 = 1%%）")
    ap.add_argument("--max-symbols", type=int, default=None,
                    help="观察池上限（默认 24，硬顶 50）")
    ap.add_argument("--proxy", default=None,
                    help="本机代理，例如 http://127.0.0.1:7897（也可以写 127.0.0.1:7897）。"
                         "只支持 http:// —— 到代理这一段是明文 CONNECT，https:// 会直接报错，"
                         "不假装支持。不填就看环境变量 TL_PROXY，再没有就看 data/proxy.json；"
                         "写 off 强制直连（这时不再回头读文件）。"
                         "系统里的 HTTPS_PROXY/ALL_PROXY 故意不读")
    ap.add_argument("--brain-cmd", default=None,
                    help="把判断交给外部命令：每根新 K 线把 context 写它的 stdin，"
                         "读它的 stdout 当判断。例：--brain-cmd 'python3 examples/brain_echo.py'")
    ap.add_argument("--brain-timeout", type=float, default=None,
                    help="等大脑回话多少秒（同 --brain-timeout-ms，单位换成秒）")
    ap.add_argument("--brain-timeout-ms", type=int, default=None,
                    help="等大脑回话多少毫秒（默认 60000）。超时就这一拍不动手")
    ap.add_argument("--brain-push", action="store_true",
                    help="推送式：不起子进程，等长驻 agent 自己来取 "
                         "GET /api/brain/context、交回 POST /api/brain/decision")
    ap.add_argument("--brain-name", default=None,
                    help="页面上显示的大脑名字（默认就是你给的命令）")
    ap.add_argument("--brain-warmup", type=int, default=0,
                    help="启动时先把最近 N 根 K 线各问一次大脑（默认 0 = 只问最新一拍）。"
                         "4h 周期下 120 根是 20 天，用来给页面攒一段可看的历史")
    args = ap.parse_args(argv)
    # 相对路径一律按仓库根解释：从 /tmp 启动时不该写出一份 /tmp/data/system_settings.json
    if not os.path.isabs(args.settings):
        args.settings = os.path.join(ROOT, args.settings)
    if args.brain_cmd and args.brain_push:
        print("  --brain-cmd 和 --brain-push 只能二选一：一个是系统去问它，"
              "一个是它来问系统，不能同时接。")
        return 2
    # 两个参数说的是同一件事，单位不同。毫秒优先（新的那个更精确）。
    if args.brain_timeout_ms is not None:
        cli_timeout_ms = int(args.brain_timeout_ms)
    elif args.brain_timeout is not None:
        cli_timeout_ms = int(args.brain_timeout * 1000)
    else:
        cli_timeout_ms = None

    # 判断从哪来：命令行 > data/brain_settings.json > 内置策略。
    # 用户在页面里存了 LLM，命令行却带 --brain-cmd —— 以命令行为准，并明说一句，
    # 免得"我明明在页面里配了，怎么没生效"。
    saved = settings.load()
    resolved = settings.resolve(cli_cmd=args.brain_cmd, cli_push=args.brain_push,
                                cli_timeout_ms=cli_timeout_ms, cli_name=args.brain_name,
                                data=saved)
    brain_timeout_ms = resolved["timeout_ms"]
    if resolved["note"]:
        print("  提示：" + resolved["note"])
    # /api/settings 要能回答"现在跑的是哪个"：命令行给的也要算进去
    running_data = saved if resolved["source"] in ("file", "builtin") else {
        "brain": {"kind": resolved["kind"], "cmd": resolved["cmd"] or "",
                  "name": resolved["name"] or ""}}
    effective_desc = settings.describe_resolved(resolved)
    effective_fp = settings.fingerprint(running_data)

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

    # 风控参数：文件里的优先，命令行只覆盖明确给的那几项
    pol = policy_mod.load(os.path.join(ROOT, policy_mod.CONFIG_PATH))
    overrides = {}
    if args.sizing:
        overrides["sizing"] = args.sizing
    if args.risk_pct is not None:
        overrides["risk_pct"] = args.risk_pct
    if args.max_symbols is not None:
        overrides["max_symbols"] = args.max_symbols
    if overrides:
        pol, pol_problems = policy_mod.normalize({**pol, **overrides})
        for one in pol_problems:
            print("  参数  ：" + one)

    # 代理先配好，再建 Runner：Runner 构造时就会拉实时报价线程，
    # 晚一步配代理的话第一根 WS 是直连的（"显示走代理、实时价却先直连"）。
    try:
        # data/proxy.json 按程序根目录解析：从别的目录启动时也要读到同一份配置
        px = proxy.configure("off" if args.offline else args.proxy,
                             os.path.join(ROOT, proxy.CONFIG_PATH))
    except ValueError as exc:
        print(f"  代理  ：{exc}")
        return 2

    # 决策周期先定下来：auto 要读库判，判完把"为什么是这个"写进启动行，
    # 免得"我想 15m 怎么还是 4h"变成一句猜谜。
    interval, interval_why = resolve_interval(args.db, args.interval)

    try:
        runner = Runner(args.db, args.symbols, args.strategy, args.base_url,
                        poll_seconds=args.poll, offline=args.offline,
                        interval=interval, log_every=args.log_every,
                        brain_cmd=resolved["cmd"], brain_push=resolved["push"],
                        brain_timeout=brain_timeout_ms,
                        brain_name=resolved["name"], brain_warmup=args.brain_warmup,
                        brain_env=resolved["env"], brain_fp=resolved["fp"],
                        # 实时报价只在真跑时开：离线 / 测试不连网，也不起后台线程
                        quote_stream=not args.offline,
                        discover=not args.no_discovery,
                        kline_stream=not args.offline and not args.no_kline_stream,
                        # 原始往返跟数据库同目录：临时库不往仓库 data/ 里写（ZCode P2）
                        raw_path=cycle_mod.raw_path_for(
                            os.path.dirname(os.path.abspath(args.db)) or os.path.join(ROOT, "data")),
                        policy_path=args.settings,
                        policy=pol)
    except watchlist.WatchlistError as exc:
        print(f"  标的列表有问题：{exc}")
        return 2

    page_html = load_page_template(args.template).replace("__DATA_JSON__", "null")

    print(f"  数据库：{args.db}")
    if px:
        print(f"  代理  ：{proxy.describe(px)}（行情请求与实时流都走它；不打印账号密码）")
    elif not args.offline:
        print("  代理  ：不用（直连）。若这台机器被 Binance 判为受限地区，用 --proxy 指到本机 Clash")
        ambient = proxy.ambient_env()
        if ambient:
            print(f"  提示  ：系统里有 {('/'.join(ambient))} 这类代理变量，本程序故意不采用；"
                  "要拿它取行情请显式加 --proxy")
    if args.offline:
        print("  实时价：关（--offline 不连网，数字都按已缓存的 K 线算）")
    else:
        print("  实时价：开（Binance 买一/卖一推流；连不上自动退回 REST 轮询，页面顶栏有「实时」胶囊）")
    if runner.brain is not None:
        print(f"  大脑  ：{runner.brain.name} · {runner.brain.mode}"
              f" · 超时 {brain_timeout_ms / 1000:g}s · 预热 {args.brain_warmup} 根")
        print("          它只出判断（进/出/不动 + 止损 + 理由），钱和风控仍由系统管。")
        print("          在页面上点「⚙ 大脑设置」可以换供应商 / 换模型，保存后重启生效。")
    else:
        print(f"  策略  ：{args.strategy}（纸面，1x 现货只做多）")
    print(f"  标的  ：{', '.join(runner.watchlist)} · 每根 {interval} K 线决策"
          f"（{interval_why}）")
    print(f"          页面里可以自己加减（最多 {pol['max_symbols']} 个），选过会自动记住。")
    print(f"  仓位  ：{policy_mod.summary(pol)}")
    print(f"          参数在 {args.settings}（没有就用默认），改了重启生效；"
          "买不买由策略/大脑决定，买多少只由这里算。")
    if args.offline:
        print("  模式  ：离线（不联网）")
    print("  正在取第一根数据……（首次启动需要几秒到一分钟，请稍等）")

    # killer 可能是 Ctrl+C（SIGINT），也可能是 nohup 之后 kill（SIGTERM）。
    # 两种都要走同一条收尾：先停 HTTP，再让下载线程停手，最后关库。
    # 不接 SIGTERM 的话，kill 会让进程当场消失，库连接不关、日志没有收尾那一行。
    #
    # 位置很要紧：必须赶在第一拍 runner.cycle() 之前挂上。
    # 第一拍可能就在等大脑（命令式子进程要跑几十秒），这时候 kill 如果没接住，
    # 父进程会被默认动作直接干掉 —— 那个子进程就成了没人管的孤儿，继续睡它的大觉。
    stop = threading.Event()

    def _ask_stop(signum, frame):
        stop.set()
        # 让大脑的等待立刻放行：不然 SIGTERM 之后还要陪它等满 60 秒
        if runner.brain is not None:
            try:
                runner.brain.stop()
            except Exception:
                pass

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _ask_stop)
        except (ValueError, OSError):        # 非主线程/受限环境，忽略
            pass

    server = live.LiveServer(host=args.host, port=port,
                             status_fn=runner.status,
                             state_fn=runner.state_json,
                             page_fn=lambda: page_html,
                             symbols_fn=runner.symbols_block,
                             set_symbols_fn=runner.apply_symbols,
                             activity_fn=runner.activity,
                             brain_context_fn=runner.brain_context,
                             brain_decision_fn=runner.brain_decision,
                             policy_fn=runner.policy_view,
                             set_policy_fn=runner.policy_save,
                             dryrun_fn=runner.brain_dryrun,
                             settings_fn=lambda: settings.api_get(
                                 effective=effective_desc, effective_fp=effective_fp),
                             set_settings_fn=settings.api_post,
                             # 一拍一档 + 轻量轮询：页面「这一拍」与 5 秒心跳都读这里
                             cycle_fn=runner.cycle_view,
                             light_fn=runner.light,
                             rules_fn=runner.rules,
                             # v1.20 手动控制（a 批：暂停/开始）
                             manual_fn=runner.manual_view,
                             trade_fn=runner.trade_action)
    server.start()
    # 先起页面再跑第一拍：推送式大脑的第一次判断要等 agent 来交，
    # 如果先跑 cycle，HTTP 还没监听，agent 根本连不上 —— 只能干等到超时。
    ok, inserted = runner.cycle()
    if stop.is_set():
        # 第一拍还没跑完就收到了 kill：不继续进循环，直接走收尾。
        print("\n  正在收尾：停页面、等下载线程停手、关数据库……")
        server.stop()
        runner.close()
        print("  已停止。数据都在本地数据库里，下次启动接着跑。")
        return 0
    if not ok and not args.offline:
        print(f"  提示：{runner.feed.last_error}")

    print()
    print(f"  打开页面： {server.url}")
    print("  停止程序： 按 Ctrl+C，或 kill 这个进程（两种都会先关库再退出）")
    print("=" * 62)

    try:
        while not stop.is_set():
            # 定时到点就跑；K 线推流说"决策周期又收了一根"时也立刻跑（不用等满 60 秒）
            runner.wait_next(stop, runner.poll_seconds)
            if stop.is_set():
                break
            try:
                runner.cycle()
            except Exception as exc:  # 单次失败不杀主循环
                print(f"  本轮同步出问题（已跳过，稍后自动重试）：{type(exc).__name__}: {exc}")
    except KeyboardInterrupt:
        pass
    finally:
        print("\n  正在收尾：停页面、等下载线程停手、关数据库……")
        server.stop()
        runner.close()
        print("  已停止。数据都在本地数据库里，下次启动接着跑。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
