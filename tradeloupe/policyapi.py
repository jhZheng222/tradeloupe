"""风控参数的读写接口（v1.19 D）：页面「设置」背后就这两个函数。

口径（见 docs/v1.19-透明与设置.md）：
- 读：当前值 + 默认值 + 合法范围 + 每一项"改了换不换账本"，全部来自 policy / rules，不另写数字。
- 写：先 `policy.normalize`（一次把问题全列出来，不是改一项撞一次），然后原子写文件。
  保存的永远是**整份参数**，不是补丁 —— 否则"当前文件里有坏值"时补丁会把坏值带进去。
- 留痕：`settings_history` 表**只在副本库建**（12-31 前生产库不动）。生产库上保存时，
  响应里明说"这次没留痕"，不假装记过。
- 保存后**必须重启**才生效：policy 进 run_id 指纹，换账本型参数一改就是另一本账。
"""
from __future__ import annotations

import os

from . import policy as policy_mod
from . import rules as rules_mod

# 生产库的判定**必须锚在仓库根**上：以前写的是相对路径 "data/tradeloupe.db"，
# 从别的目录启动（`python3 /Users/.../run.py`、`.command` 没 cd）时 abspath 会跟着 cwd
# 变成 "<cwd>/data/tradeloupe.db"，于是真生产库被判成"不是生产库"，
# 页面一保存参数就会在生产库建表 —— 直接破掉"12-31 前生产库不动 schema"。
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROD_DB = os.path.join(ROOT, "data", "tradeloupe.db")
PROD_HINT = "12-31 前只有副本库（/tmp）留痕；生产库保存只改文件，不留痕"


def _same_file(a, b):
    """两条路径是不是同一个文件：先 realpath（防 symlink / `..`），再 abspath 兜底。"""
    try:
        return os.path.realpath(a) == os.path.realpath(b)
    except (OSError, ValueError):
        return os.path.abspath(a) == os.path.abspath(b)


def history_allowed(db_path):
    """12-31 前：只有非生产库才建 settings_history 表。"""
    if not db_path:
        return False
    if _same_file(db_path, PROD_DB):
        return False
    # 同一个文件名也算生产库（有人把 --db 写成别的相对路径指到同一处）
    try:
        if os.path.exists(db_path) and os.path.exists(PROD_DB):
            if os.stat(db_path).st_ino == os.stat(PROD_DB).st_ino:
                return False
    except OSError:
        pass
    return True


def view(path=None, db_path=None, watchlist_n=None, history_reader=None):
    """GET /api/policy：当前值 / 默认值 / 范围 / 账本标记 / 文件里的问题 / 变更历史。"""
    path = path or policy_mod.CONFIG_PATH
    now = policy_mod.load(path)
    raw_problems = []
    if os.path.exists(path):
        try:
            import json
            with open(path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
            _clean, raw_problems = policy_mod.normalize(raw)
        except (OSError, ValueError) as exc:
            raw_problems = ["参数文件读不出来（%s），现在按默认值跑" % exc.__class__.__name__]
    history = []
    if history_allowed(db_path) and history_reader:
        try:
            history = history_reader() or []
        except Exception:            # 历史读不出来不影响看当前值
            history = []
    return {
        "ok": True,
        "summary": policy_mod.summary(now),
        "params": rules_mod.params_view(now),
        "defaults": dict(policy_mod.DEFAULTS),
        "now_raw": now,
        "problems": raw_problems,
        "config_path": path,
        "fingerprint": policy_mod.fingerprint(now),
        "watchlist_n": watchlist_n,
        "history": {"allowed": history_allowed(db_path),
                    "note": PROD_HINT if not history_allowed(db_path) else "副本库：改动会写进 settings_history",
                    "rows": history},
        "restart_required": False,
    }


def save(body, path=None, db_path=None, history_writer=None, watchlist_n=None):
    """POST /api/policy：校验 → 写文件 → 说清"换不换账本、要不要重启、有没有留痕"。

    `body` 可以是整份参数，也可以是只带改动项的字典；两种都先和当前值合并再校验。
    返回 (status, obj)。
    """
    path = path or policy_mod.CONFIG_PATH
    if not isinstance(body, dict):
        return 400, {"ok": False, "error": "发上来的内容看不懂",
                     "hint": "刷新页面再试；原来的设置没动"}
    reset = bool(body.get("reset"))
    patch = body.get("params") if isinstance(body.get("params"), dict) else body
    before = policy_mod.load(path)
    if reset:
        # 恢复默认：写的还是整份参数文件，只是值取 DEFAULTS。
        # 它同样是一条历史记录，不是"清空历史"。
        merged = dict(policy_mod.DEFAULTS)
    else:
        merged = dict(before)
        merged.update({k: v for k, v in patch.items() if k in policy_mod.DEFAULTS})
    clean, problems = policy_mod.normalize(merged)
    if not problems and watchlist_n and clean["max_symbols"] < int(watchlist_n):
        # 观察池有 N 个标的，上限却小于 N：每拍只算前 N 个，后面的永远轮不到，
        # 而页面还照样列着 —— 这种"看着有、其实不算"的账不能让它存进去。
        problems = ["观察池现在有 %d 个标的，观察池上限不能小于 %d（否则后面的标的永远轮不到）"
                    % (int(watchlist_n), int(watchlist_n))]
    if problems:
        return 400, {"ok": False, "error": "有几项不对，一条都没保存",
                     "problems": problems, "hint": "改一下再保存；原来的设置没动"}
    changed = {k: {"from": before.get(k), "to": clean.get(k)}
               for k in policy_mod.DEFAULTS if before.get(k) != clean.get(k)}
    if not changed:
        return 200, {"ok": True, "saved": False, "changed": {}, "reset": reset,
                     "message": ("已经是默认值了，文件没动" if reset else "没有改动，文件没动"),
                     "restart_required": False, "ledger_changed": False,
                     "history": {"allowed": history_allowed(db_path), "saved": False,
                                 "note": PROD_HINT}}
    try:
        policy_mod.save(clean, path)
    except OSError as exc:
        return 500, {"ok": False, "error": "没能写进参数文件（%s）" % exc.__class__.__name__,
                     "hint": "看看 data/ 目录的权限；原来的设置没动"}
    ledger_keys = [k for k in changed if k in policy_mod.LEDGER_KEYS]
    out = {
        "ok": True, "saved": True,
        "changed": changed,
        "ledger_changed": bool(ledger_keys),
        "ledger_keys": ledger_keys,
        "restart_required": True,
        "fingerprint_before": policy_mod.fingerprint(before),
        "fingerprint_after": policy_mod.fingerprint(clean),
        "summary": policy_mod.summary(clean),
        "reset": reset,
        "message": ("已恢复默认。重启后生效："
                    + ("这几个是账本型参数，重启会开始新的 run_id、账户重新起算（旧账保留）。"
                       if ledger_keys else "只影响看得到多少，不换账本。")
                    if reset else
                    ("已保存。重启后生效："
                     + ("这几个是账本型参数，重启会开始新的 run_id、账户重新起算（旧账保留）。"
                        if ledger_keys else "只影响看得到多少，不换账本。"))),
        "history": {"allowed": history_allowed(db_path), "saved": False,
                    "note": PROD_HINT if not history_allowed(db_path)
                            else "副本库：改动会写进 settings_history"},
    }
    if history_allowed(db_path) and history_writer:
        try:
            history_writer(before, clean, changed, ledger_keys)
            out["history"]["saved"] = True
            out["history"]["note"] = "已写 settings_history（副本库）"
        except Exception as exc:                     # 留痕失败不该让保存失败
            out["history"]["note"] = "参数已保存，但留痕没写成（%s）" % exc.__class__.__name__
    return 200, out
