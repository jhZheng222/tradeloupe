"""账户级风控参数（v1.17）：默认值写死在代码里，文件只负责覆盖。

为什么单独一个模块：参数要同时被三处用 —— 账户引擎（买多少）、页面（写成
人话给用户看）、run_id 指纹（参数变了就得另立一本账）。三处各写一份默认值，
迟早出现"引擎按 20% 买、页面写 15%"这种自相矛盾。

文件：`data/system_settings.json`（0600、原子写、已 gitignore）。没有文件 = 全套默认。
单位约定：所有 `*_pct` 都是**百分数**（1.0 表示 1%），页面上直接显示，不用换单位。
"""
from __future__ import annotations

import json
import os
import tempfile

CONFIG_PATH = os.path.join("data", "system_settings.json")

# 默认值就是"用户第一次跑起来看到的规则"，改它等于改所有人的默认行为。
DEFAULTS = {
    "sizing": "risk",              # risk（按止损距离定仓）/ equal（等额分仓）/ full（单标的全押，仅对照）
    "risk_pct": 1.0,               # 每笔最多亏净值百分之几（止损打到就亏这么多）
    "max_position_pct": 20.0,      # 单个标的的市值上限（占净值）
    "max_total_exposure_pct": 80.0,  # 全部持仓市值上限 → 现金永远 ≥20%（缓冲）
    "max_open_risk_pct": 5.0,      # 所有持仓的止损风险之和上限（组合级，v1.18）
    "max_positions": 0,            # 同时最多几个仓位；0 = 跟随观察池数量
    "max_adds": 2,                 # 每个仓位最多加几次（只给盈利且止损已抬到成本之上的仓）
    "min_order_pct": 0.5,          # 单笔低于净值这个比例就不下单（省手续费）
    "max_symbols": 24,             # 观察池上限（硬顶见 MAX_SYMBOLS_CAP）
}

MAX_SYMBOLS_CAP = 50

# 哪些参数"改了就是另一本账"：它们决定买多少、什么时候买，成交会不一样。
# 只有这些进 run_id 的 policy 指纹；改观察池上限（max_symbols）不该换账本 ——
# 那只是"我最多看几个"，不是"我怎么下单"。
# max_positions 也算账本型：它决定"最多能同时拿几个仓"，改成交不等于改显示。
LEDGER_KEYS = ("sizing", "risk_pct", "max_position_pct", "max_total_exposure_pct",
               "max_open_risk_pct", "max_positions", "max_adds", "min_order_pct")
# 展示型/容量型：只影响看得到多少、看得到什么，不改变已有成交。
DISPLAY_KEYS = ("max_symbols",)

# 每项的合法区间 + 一句人话。页面直接拿它做提示与校验，不另写一份。
RANGES = {
    "risk_pct": (0.05, 5.0, "每笔最多亏净值的百分比"),
    "max_position_pct": (1.0, 100.0, "单个标的占净值上限"),
    "max_total_exposure_pct": (10.0, 100.0, "全部持仓占净值上限（剩下的就是现金缓冲）"),
    "max_open_risk_pct": (0.5, 20.0, "所有持仓的止损风险合计上限（组合级）"),
    "max_positions": (0, MAX_SYMBOLS_CAP, "同时最多持仓数，0 = 跟随观察池"),
    "max_adds": (0, 5, "每个仓位最多加几次"),
    "min_order_pct": (0.0, 5.0, "单笔低于净值的这个比例就不下单"),
    "max_symbols": (1, MAX_SYMBOLS_CAP, "观察池上限"),
}

SIZING_TEXT = {
    "risk": "按风险定仓：先算这笔止损会亏多少，再反推该买多少",
    "equal": "等额分仓：本金平均分给每个标的",
    "full": "单标的全押（只留作对照，风险极高）",
}


def defaults():
    return dict(DEFAULTS)


def normalize(obj):
    """把外部给的参数收敛成合法值。返回 (干净参数, 问题列表)。

    问题列表非空时**不抛异常**：页面要一次把"哪一项不对"全列出来，
    而不是让用户改一项、再撞下一项。
    """
    clean = defaults()
    problems = []
    if not isinstance(obj, dict):
        return clean, ["参数文件应该是一个 JSON 对象"]

    if "sizing" in obj:
        v = obj["sizing"]
        if v in SIZING_TEXT:
            clean["sizing"] = v
        else:
            problems.append("sizing 只能是 %s，收到 %r" % ("/".join(SIZING_TEXT), v))
    for key, (lo, hi, label) in RANGES.items():
        if key not in obj:
            continue
        raw = obj[key]
        try:
            val = float(raw)
        except (TypeError, ValueError):
            problems.append("%s 要写数字（%s），收到 %r" % (key, label, raw))
            continue
        if val != val or val in (float("inf"), float("-inf")):
            problems.append("%s 得是正常数字，收到 %r" % (key, raw))
            continue
        if not (lo <= val <= hi):
            problems.append("%s 要在 %g~%g 之间（%s），收到 %g" % (key, lo, hi, label, val))
            continue
        clean[key] = int(val) if key in ("max_positions", "max_adds", "max_symbols") else val
    # 单个标的上限不能超过总敞口上限，否则"单仓 30%"永远买不到，用户会以为坏了
    if clean["max_position_pct"] > clean["max_total_exposure_pct"]:
        problems.append("单仓上限（%g%%）不能大于总敞口上限（%g%%）："
                        "总敞口就是现金缓冲那条线。"
                        % (clean["max_position_pct"], clean["max_total_exposure_pct"]))
    return clean, problems


def load(path=CONFIG_PATH):
    """读参数文件；没有 / 读坏了就用默认值，绝不因为一个参数文件起不来。"""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        return defaults()
    clean, _problems = normalize(raw)
    return clean


def save(patch, path=CONFIG_PATH):
    """合并保存（0600、先写临时文件再原子换）。返回 (参数, 问题列表)。"""
    current = load(path)
    current.update(patch or {})
    clean, problems = normalize(current)
    if problems:
        return clean, problems
    d = os.path.dirname(path) or "."
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".system_settings.", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(clean, fh, ensure_ascii=False, indent=2, sort_keys=True)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return clean, []


def fingerprint(policy):
    """进 run_id：**账本型**参数一变就是另一本账（旧账保留，不是删除）。

    v1.18 起只算 `LEDGER_KEYS`：改 `max_symbols`（观察池上限）不再换账本。
    换观察池的**标的清单**仍然换账本（`symbols` 在 run_id 里另算），因为那换的是
    "哪些东西会被买"，跟"最多看几个"不是一回事。
    """
    p = policy or DEFAULTS
    return "|".join("%s=%s" % (k, p.get(k)) for k in LEDGER_KEYS)


def summary(policy):
    """给页面用的一句人话规则，别让用户去读代码或 JSON。"""
    p = policy or defaults()
    if p["sizing"] == "equal":
        return "等额分仓：本金平均分给 %d 个标的，不按风险调仓。" % p["max_symbols"]
    if p["sizing"] == "full":
        return "单标的全押（仅对照用，风险极高）。"
    return ("每笔最多亏净值 %.2f%%（按止损距离反推数量）· 单仓 ≤%g%% · "
            "总敞口 ≤%g%%（现金至少留 %g%%）· 全部仓位合计最多亏 %g%% · 每仓最多加 %d 次"
            % (p["risk_pct"], p["max_position_pct"], p["max_total_exposure_pct"],
               100 - p["max_total_exposure_pct"],
               p.get("max_open_risk_pct", DEFAULTS["max_open_risk_pct"]), p["max_adds"]))


def as_fractions(policy):
    """引擎内部用的"小数"版本：页面/文件里写 1.0 表示 1%，这里换 0.01。"""
    p = policy or defaults()
    return {
        "sizing": p["sizing"],
        "risk": p["risk_pct"] / 100.0,
        "max_position": p["max_position_pct"] / 100.0,
        "max_exposure": p["max_total_exposure_pct"] / 100.0,
        "max_open_risk": p.get("max_open_risk_pct", DEFAULTS["max_open_risk_pct"]) / 100.0,
        "max_positions": int(p["max_positions"]),
        "max_adds": int(p["max_adds"]),
        "min_order": p["min_order_pct"] / 100.0,
        "max_symbols": int(p["max_symbols"]),
    }
