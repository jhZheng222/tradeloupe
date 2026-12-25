"""大脑设置：把"判断来自谁"交给用户在页面里配，而不是改代码或记环境变量。

三件事要一起成立，否则这个功能只会添乱：

1. **key 只在一个地方**：`data/brain_settings.json`（0600），不进数据库、不进日志、
   不进 `/api/state`，连 `/api/settings` 的响应里也只回"有没有、尾号几位"。
   公开仓库 + 本地端口 = 任何一处泄漏都等于把 key 送人。
2. **换大脑就是换账本**：kind / cmd / model / base_url 进 run_id 指纹；
   key 不进 —— 换个 key 不该让账户从 10000 重开。
3. **写不坏**：临时文件 + `os.replace` 原子写，权限 0600；读坏了就退回默认值，
   不让一个坏 JSON 把整个程序挡在门外。

文件形状（这就是全部）：

    {"brain": {"kind": "builtin|cmd|push|llm",
               "name": "...", "cmd": "...", "timeout_ms": 60000,
               "llm": {"base_url": "...", "model": "...", "api_key": "..."}}}
"""

from __future__ import annotations

import json
import os
import tempfile

from . import prompts as prompts_mod

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

KINDS = ("builtin", "cmd", "push", "llm")
DEFAULT_TIMEOUT_MS = 60_000
TIMEOUT_MIN = 1_000
TIMEOUT_MAX = 600_000
MAX_CMD = 500
MAX_NAME = 80
MAX_MODEL = 100
MAX_URL = 300
MAX_KEY = 400
MAX_PROMPT = prompts_mod.MAX_PROMPT


class SettingsError(ValueError):
    """配置说不过去。消息直接给用户看，所以必须是人话。"""


def default_path():
    """配置放哪。测试用 TRADELOUPE_BRAIN_SETTINGS 指到临时目录，别碰真的那份。"""
    env = (os.environ.get("TRADELOUPE_BRAIN_SETTINGS") or "").strip()
    if env:
        return env
    return os.path.join(ROOT, "data", "brain_settings.json")


def defaults():
    return {"brain": {"kind": "builtin", "name": "", "cmd": "",
                      "timeout_ms": DEFAULT_TIMEOUT_MS,
                      # prompt 空字符串 = 用内置默认提示词（见 tradeloupe/prompts.py）
                      "prompt": "",
                      "llm": {"base_url": "", "model": "", "api_key": ""}}}


def _clean_str(v, cap):
    if v is None:
        return ""
    if not isinstance(v, str):
        raise SettingsError("这个字段要填文字")
    v = v.strip()
    if len(v) > cap:
        raise SettingsError("太长了（最多 %d 个字符）" % cap)
    return v


def _clean_prompt(brain, prev):
    """提示词：留空或 reset_prompt=true 都表示"用内置默认"。

    不 strip 缩进以外的东西：提示词是用户的话，换行与缩进都照原样存。
    只做两件事——长度上限、去掉首尾空白（首尾空白不会影响模型，却会让
    "是不是默认"这个判断永远为假）。
    """
    if brain.get("reset_prompt"):
        return ""
    raw = brain.get("prompt", prev.get("prompt"))
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise SettingsError("提示词要填文字")
    raw = raw.strip()
    if len(raw) > MAX_PROMPT:
        raise SettingsError("提示词太长了（最多 %d 个字符，现在 %d）"
                            % (MAX_PROMPT, len(raw)))
    if raw == prompts_mod.DEFAULT_PROMPT.strip():
        # 和内置默认逐字一样 → 就等于"没改"。否则用户只改 base_url、提示词框里是回填的
        # 默认全文时，保存一次就变成"你自己写的提示词"，以后默认升级也不跟随了。
        return ""
    return raw


def prompt_source(data=None):
    """现在用的是自定义提示词还是内置默认（流水/页面都照这一句说）。

    读文件现判，不缓存：用户改完提示词，下一次问大脑就该标成 custom。
    """
    if data is None:
        try:
            data = load()
        except (OSError, ValueError, SettingsError):
            data = {}
    brain = (data or {}).get("brain") or {}
    # 提示词只喂 LLM。cmd / push / builtin 大脑根本不读它 —— 文件里留着一句旧 prompt
    # 不该让 brain_echo 的流水标成 custom（那是"嘴上说的"和"实际用的"不一致）。
    if (brain.get("kind") or "builtin") != "llm":
        return "default"
    text = brain.get("prompt") or ""
    return "custom" if str(text).strip() else "default"


def normalize(raw, previous=None):
    """把用户交上来的东西收拾成要存的样子；说不过去就抛 SettingsError。

    `previous` 是**上一次存下来的**那份：`api_key` 留空表示"不改"，
    只有明确 `clear_key: true` 才真的删。这样页面上不用为了改个模型名再贴一遍 key。
    """
    if not isinstance(raw, dict):
        raise SettingsError("要一个 JSON 对象，比如 {\"brain\": {...}}")
    brain = raw.get("brain", raw)          # 也接受直接给 brain 那一层
    if not isinstance(brain, dict):
        raise SettingsError("brain 这一项得是对象")

    prev = (previous or {}).get("brain") or {}
    prev_llm = prev.get("llm") or {}

    kind = brain.get("kind", prev.get("kind") or "builtin")
    if kind not in KINDS:
        raise SettingsError("类型只能是这几种：%s" % "、".join(KINDS))

    out = {"kind": kind,
           "name": _clean_str(brain.get("name", prev.get("name")), MAX_NAME),
           "cmd": _clean_str(brain.get("cmd", prev.get("cmd")), MAX_CMD),
           "timeout_ms": DEFAULT_TIMEOUT_MS,
           "prompt": _clean_prompt(brain, prev),
           "llm": {"base_url": "", "model": "", "api_key": ""}}

    t = brain.get("timeout_ms", prev.get("timeout_ms", DEFAULT_TIMEOUT_MS))
    try:
        t = int(t)
    except (TypeError, ValueError):
        raise SettingsError("超时得是毫秒数（1000 ~ 600000）")
    if not (TIMEOUT_MIN <= t <= TIMEOUT_MAX):
        raise SettingsError("超时要在 %d ~ %d 毫秒之间（%.0f 秒 ~ %.0f 分钟）"
                            % (TIMEOUT_MIN, TIMEOUT_MAX, TIMEOUT_MIN / 1000.0,
                               TIMEOUT_MAX / 60000.0))
    out["timeout_ms"] = t

    if kind == "cmd" and not out["cmd"]:
        raise SettingsError("选了「外部命令」就得填命令，比如 python3 examples/brain_echo.py")

    if kind == "llm":
        llm = brain.get("llm") or {}
        if not isinstance(llm, dict):
            raise SettingsError("llm 这一项得是对象")
        base_url = _clean_str(llm.get("base_url", prev_llm.get("base_url")), MAX_URL)
        model = _clean_str(llm.get("model", prev_llm.get("model")), MAX_MODEL)
        if not base_url:
            raise SettingsError("选了 LLM 就得填接口地址，例如 https://api.deepseek.com/v1")
        if not (base_url.startswith("http://") or base_url.startswith("https://")):
            raise SettingsError("接口地址要以 http:// 或 https:// 开头")
        if not model:
            raise SettingsError("选了 LLM 就得填模型名，例如 deepseek-chat")
        out["llm"]["base_url"] = base_url.rstrip("/")
        out["llm"]["model"] = model

        if llm.get("clear_key"):
            key = ""
        else:
            key = _clean_str(llm.get("api_key"), MAX_KEY)
            if not key:
                key = prev_llm.get("api_key") or ""     # 留空＝不改
        out["llm"]["api_key"] = key
    else:
        # 不是 LLM 时 key 没意义：留着只会变成一个没人看的秘密。
        out["llm"]["api_key"] = ""

    return {"brain": out}


def load(path=None):
    """读配置。没有、读坏、形状不对 —— 一律退回默认值，绝不因此起不来。"""
    path = path or default_path()
    try:
        with open(path, encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        return defaults()
    try:
        brain = (raw or {}).get("brain") or {}
        if brain.get("kind") not in KINDS:
            return defaults()
        return {"brain": {"kind": brain["kind"],
                          "name": brain.get("name") or "",
                          "cmd": brain.get("cmd") or "",
                          "prompt": brain.get("prompt") or "",
                          "timeout_ms": int(brain.get("timeout_ms") or DEFAULT_TIMEOUT_MS),
                          "llm": {"base_url": (brain.get("llm") or {}).get("base_url") or "",
                                  "model": (brain.get("llm") or {}).get("model") or "",
                                  "api_key": (brain.get("llm") or {}).get("api_key") or ""}}}
    except (TypeError, ValueError, AttributeError):
        return defaults()


def save(data, path=None):
    """原子写 + 0600。返回写好的路径。

    先写同目录临时文件再 os.replace：断电/被杀时要么是旧文件、要么是新文件，
    不会出现半个 JSON —— 那会让下次启动直接退回默认值，用户以为"保存没生效"。
    """
    path = path or default_path()
    folder = os.path.dirname(path) or "."
    os.makedirs(folder, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".brain_settings.", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    try:
        os.chmod(path, 0o600)          # 有的文件系统 replace 后权限会跟着临时文件走
    except OSError:
        pass
    return path


def has_key(data):
    return bool((((data or {}).get("brain") or {}).get("llm") or {}).get("api_key"))


def key_tail(data):
    key = (((data or {}).get("brain") or {}).get("llm") or {}).get("api_key") or ""
    return key[-4:] if len(key) >= 4 else ""


def public(data, effective=None, restart_required=False, effective_fp=None):
    """给页面/接口看的形状。**永远不含 key 原文**，只给有没有 + 尾号。"""
    b = (data or {}).get("brain") or {}
    llm = b.get("llm") or {}
    if effective_fp is not None:
        restart_required = (effective_fp != fingerprint(data))
    prompt = (b.get("prompt") or "").strip()
    return {"brain": {"kind": b.get("kind") or "builtin",
                      "name": b.get("name") or "",
                      "cmd": b.get("cmd") or "",
                      # 提示词不是秘密，改了要看得见；置空表示用内置默认（原样给出来）
                      "prompt": prompt,
                      "prompt_is_default": not prompt,
                      "default_prompt": prompts_mod.DEFAULT_PROMPT,
                      "prompt_chars": len(prompt or prompts_mod.DEFAULT_PROMPT),
                      "timeout_ms": b.get("timeout_ms") or DEFAULT_TIMEOUT_MS,
                      "llm": {"base_url": llm.get("base_url") or "",
                              "model": llm.get("model") or "",
                              "has_key": bool(llm.get("api_key")),
                              "key_tail": key_tail(data)}},
            "effective": effective,
            "restart_required": bool(restart_required)}


def fingerprint(data):
    """这一份配置"算哪个大脑"。key 与提示词刻意都不在里面。

    为什么提示词不算：指纹记的是"谁的哪张嘴"，不是"它说了什么"。
    外部命令大脑换了脚本内容也不换账本（只看命令字符串），提示词同理 ——
    改提示词成交当然会不一样，但那和"换了个大脑"不是一回事，不该因为改一句话
    就把账户重新起算。页面上会明说这一条。
    """
    b = (data or {}).get("brain") or {}
    kind = b.get("kind") or "builtin"
    if kind == "llm":
        llm = b.get("llm") or {}
        return "llm:%s@%s" % (llm.get("model") or "", llm.get("base_url") or "")
    if kind == "cmd":
        return "cmd:%s" % (b.get("cmd") or "")
    if kind == "push":
        return "push:%s" % (b.get("name") or "")
    return "builtin"


def llm_cmd(root=None):
    """LLM 大脑的启动命令。用绝对路径：从别的目录起 run.py 也能找到脚本。"""
    root = root or ROOT
    return '"%s" "%s"' % (os.sys.executable,
                          os.path.join(root, "examples", "brain_llm.py"))


def llm_env(data, timeout_ms):
    """只给这个子进程的环境变量。brain_llm.py 读的就是这四个。

    子进程超时留 5 秒余量：系统等它 60 秒，它自己 60 秒才放弃，
    那就永远等不到它那句"我超时了"，页面只能看到一个空超时。
    """
    llm = ((data or {}).get("brain") or {}).get("llm") or {}
    inner = max(5.0, (timeout_ms or DEFAULT_TIMEOUT_MS) / 1000.0 - 5.0)
    return {"BRAIN_API_KEY": llm.get("api_key") or "",
            "BRAIN_BASE_URL": (llm.get("base_url") or "").rstrip("/"),
            "BRAIN_MODEL": llm.get("model") or "",
            "BRAIN_TIMEOUT": ("%g" % inner)}


def describe(data):
    """人话描述"现在是哪个大脑"，给启动日志和 /api/settings 的 effective。"""
    b = (data or {}).get("brain") or {}
    kind = b.get("kind") or "builtin"
    if kind == "builtin":
        return "内置策略（本地规则）"
    if kind == "llm":
        llm = b.get("llm") or {}
        return "LLM · %s（%s）" % (llm.get("model") or "?", llm.get("base_url") or "?")
    if kind == "push":
        return "推送式（等长驻 agent 来取）"
    return "外部命令 · %s" % (b.get("cmd") or "")


def describe_resolved(r):
    """`resolve()` 的结果 → 页面上那句"现在是哪个大脑"。"""
    if (r or {}).get("kind") == "builtin":
        return "内置策略（本地规则）"
    src = {"cli": "命令行", "file": "data/brain_settings.json"}.get((r or {}).get("source"))
    name = (r or {}).get("name") or (r or {}).get("cmd") or "外部大脑"
    return name + ("（来自 %s）" % src if src else "")


def resolve(cli_cmd=None, cli_push=False, cli_timeout_ms=None, cli_name=None,
            data=None):
    """决定这一次到底接哪个大脑：命令行 > 文件 > 内置。

    返回 dict：{kind, cmd, push, timeout_ms, name, env, fp, note, source}
      - `env`：只给 cmd 子进程的环境变量（LLM 用），其余情况为 {}
      - `fp`：进 run_id 指纹的额外标识；None 表示"命令本身已经说明了一切"
      - `note`：要打在启动日志里的一句说明（比如命令行覆盖了页面配置）
    """
    data = data or defaults()
    b = (data or {}).get("brain") or {}

    if cli_cmd or cli_push:
        kind = "push" if cli_push else "cmd"
        note = None
        if (b.get("kind") or "builtin") != "builtin":
            note = ("命令行给了大脑，这次忽略 data/brain_settings.json 里的设置"
                    "（页面里保存的配置下次不带 --brain-* 启动才生效）")
        return {"kind": kind, "cmd": cli_cmd, "push": bool(cli_push),
                "timeout_ms": int(cli_timeout_ms or DEFAULT_TIMEOUT_MS),
                "name": cli_name or (cli_cmd if cli_cmd else "外部大脑（推送式）"),
                "env": {}, "fp": None, "note": note, "source": "cli"}

    kind = b.get("kind") or "builtin"
    timeout_ms = int(cli_timeout_ms or b.get("timeout_ms") or DEFAULT_TIMEOUT_MS)
    name = cli_name or b.get("name") or ""
    if kind == "builtin":
        return {"kind": "builtin", "cmd": None, "push": False, "timeout_ms": timeout_ms,
                "name": "内置策略", "env": {}, "fp": None, "note": None, "source": "builtin"}
    if kind == "llm":
        llm = b.get("llm") or {}
        return {"kind": "llm", "cmd": llm_cmd(), "push": False, "timeout_ms": timeout_ms,
                "name": name or ("LLM · %s" % (llm.get("model") or "?")),
                "env": llm_env(data, timeout_ms), "fp": fingerprint(data),
                "note": None, "source": "file"}
    if kind == "push":
        return {"kind": "push", "cmd": None, "push": True, "timeout_ms": timeout_ms,
                "name": name or "外部大脑（推送式）", "env": {}, "fp": None,
                "note": None, "source": "file"}
    return {"kind": "cmd", "cmd": b.get("cmd"), "push": False, "timeout_ms": timeout_ms,
            "name": name or (b.get("cmd") or "外部大脑（命令式）"), "env": {}, "fp": None,
            "note": None, "source": "file"}


# ---------- 给 HTTP 用的两个口子 ----------

def api_get(effective=None, effective_fp=None, path=None):
    data = load(path)
    return 200, public(data, effective=effective, effective_fp=effective_fp)


def api_post(body, path=None):
    """保存设置。坏输入一律 400 + 人话，绝不 500。"""
    path = path or default_path()
    prev = load(path)
    try:
        clean = normalize(body, previous=prev)
    except SettingsError as exc:
        return 400, {"ok": False, "error": str(exc),
                     "hint": "改一下再保存；原来的设置没动"}
    try:
        save(clean, path)
    except OSError as exc:
        return 500, {"ok": False, "error": "没能写进配置文件（%s）" % exc.__class__.__name__,
                     "hint": "看看 data/ 目录的权限；原来的设置没动"}
    out = public(clean, effective=None, restart_required=True)
    out["ok"] = True
    # 文案照实说：只有"换了个大脑"才换账本。只改提示词/超时/key 的时候
    # 说"会开始新的 run_id"是吓人也是错的（提示词与 key 都不在 fingerprint 里）。
    if fingerprint(clean) != fingerprint(prev):
        out["message"] = "已保存，重启后生效（换了个大脑：会开始新的 run_id，账户重新起算）"
    else:
        out["message"] = "已保存，重启后生效（还是同一本账：提示词/超时这类不进账本指纹）"
    return 200, out
