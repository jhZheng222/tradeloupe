"""扫描标的列表：校验规则、默认值、持久化的键名。

规则只写在这一处，服务端和页面都从这里取 —— 免得两边各有一套判断，
出现"页面让加、后端却拒绝"这种新手最容易被卡住的情况。
"""
from __future__ import annotations

import json
import re

# 观察池上限。v1.17 从 8 放到 24：标的多了以后"每个固定 1/8"那种分法必然不对，
# 定仓改成按风险算（见 engine._plan_spend）。50 是硬顶：再多，一轮拉 K 线的时间和
# 请求量都会把 data-api 的限速踩到（450/429），新手只会看到"卡住了"。
MAX_SYMBOLS = 24
MAX_SYMBOLS_CAP = 50
META_KEY = "watchlist"
DEFAULT = ("BTCUSDT", "ETHUSDT")

# 只认 USDT 现货对：本项目只做多现货，合约、币本位、杠杆都不在范围内。
PATTERN = re.compile(r"^[A-Z0-9]{2,20}USDT$")

# 常用现货对，页面拿它们做芯片。这不是"推荐买什么"，只是为了少打字。
CATALOG = (
    "BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT",
    "DOGEUSDT", "ADAUSDT", "AVAXUSDT", "LINKUSDT", "LTCUSDT",
)


class WatchlistError(ValueError):
    """校验没过。str(exc) 就是能直接显示给用户的一句话。"""


def normalize(items, limit=None):
    """大写、去空白、去重，再校验。返回干净列表；不合法抛 WatchlistError。

    limit 由调用方传（来自 policy.max_symbols），不传就用 MAX_SYMBOLS ——
    规则只在这一处，服务端和页面不会各说一套。
    """
    limit = int(limit or MAX_SYMBOLS)
    limit = max(1, min(limit, MAX_SYMBOLS_CAP))
    if items is None:
        raise WatchlistError("没收到标的列表，页面可能没把选择发上来 —— 刷新一下再试。")
    if isinstance(items, str):          # 单个字符串也接住，别让调用方踩坑
        items = [items]
    elif not isinstance(items, (list, tuple)):
        # dict 会被逐键遍历、int 会直接 TypeError 冒成 500 —— 都不是"用户能懂"的错
        raise WatchlistError("标的列表的格式不对 —— 应该是一个列表，"
                             "例如 [\"BTCUSDT\", \"ETHUSDT\"]。")

    clean, seen = [], set()
    for raw in items:
        sym = str(raw or "").strip().upper()
        if not sym:
            continue
        if not PATTERN.match(sym):
            raise WatchlistError(f"「{sym}」不像一个 USDT 现货交易对。"
                                 f"要写成 XXXUSDT 的形式，例如 SOLUSDT。")
        if sym in seen:
            continue
        seen.add(sym)
        clean.append(sym)

    if not clean:
        raise WatchlistError("至少要留 1 个标的在扫描，否则页面没有东西可看。")
    if len(clean) > limit:
        raise WatchlistError(f"最多同时扫 {limit} 个标的，你现在给了 {len(clean)} 个。"
                             f"去掉几个再试。")
    return clean


def loads(text, default=None, limit=None):
    """从 meta 读回来。内容坏了就退回默认值，不让进程起不来。"""
    fallback = list(default or DEFAULT)
    if not text:
        return fallback
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return fallback
    try:
        return normalize(data, limit=limit)
    except WatchlistError:
        return fallback


def dumps(symbols):
    return json.dumps(list(symbols), ensure_ascii=False)


def short(sym):
    """BTCUSDT → BTC，芯片上省点地方。"""
    return sym[:-4] if sym.endswith("USDT") else sym
