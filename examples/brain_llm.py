#!/usr/bin/env python3
"""把判断交给任意 OpenAI 兼容的对话模型（DeepSeek 等）—— 命令式大脑。

配置全部走环境变量，key 不写进代码、不进仓库、不进数据库：

    export BRAIN_API_KEY=sk-...                      # 供应商给的 key
    export BRAIN_BASE_URL=https://api.deepseek.com/v1   # 可换成你的供应商（OpenAI 兼容即可）
    export BRAIN_MODEL=deepseek-chat                 # 模型名
    export BRAIN_TIMEOUT=45                          # 单次请求超时秒（要比 --brain-timeout-ms 小）

    python3 run.py --brain-cmd 'python3 examples/brain_llm.py'

stdin 是这一拍的全景（context），stdout 回 {"request_id": ..., "decisions": [...]}。
调不通 / 模型没回合法 JSON：stderr 写原因、stdout 回空 decisions、**退出码 3** ——
系统按"这一拍没判断成"处理，并把 stderr 那句原因原样显示在页面的大脑器官上。
（退出 0 + 空 decisions 意思是"我看过了，结论是不动手"，两件事不能混。）

注意：--brain-warmup N 会真的调用外部 N 次。接付费 API 时先 --brain-warmup 0 跑通再放开。
"""
import json
import os
import re
import sys
import urllib.error
import urllib.request

API_KEY = os.environ.get("BRAIN_API_KEY", "").strip()
BASE_URL = os.environ.get("BRAIN_BASE_URL", "https://api.deepseek.com/v1").rstrip("/")
MODEL = os.environ.get("BRAIN_MODEL", "deepseek-chat").strip()
TIMEOUT = float(os.environ.get("BRAIN_TIMEOUT", "45"))

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from tradeloupe import prompts as _prompts          # noqa: E402
from tradeloupe import settings as _settings        # noqa: E402


def system_prompt():
    """这一拍用哪份提示词：`data/brain_settings.json` 的 brain.prompt 优先，读不到用内置默认。

    提示词是判断口径的一部分，所以它跟 key 一样只存在本机（0600、不进仓库、不进日志）。
    用了默认就明说一句 —— 用户改过提示词却在跑默认值，是最难发现的那种"改了没生效"。
    """
    data = _settings.load()          # 路径可用 TRADELOUPE_BRAIN_SETTINGS 指到别处
    p = (((data or {}).get("brain") or {}).get("prompt") or "").strip()
    if p:
        return p
    print("提示词：当前用的是内置默认提示词（data/brain_settings.json 里没设 brain.prompt）",
          file=sys.stderr)
    return _prompts.DEFAULT_PROMPT


_PROMPT = None


def prompt():
    global _PROMPT
    if _PROMPT is None:
        _PROMPT = system_prompt()
    return _PROMPT


# 供应商回的错误码翻成人话：用户在页面上看到的应该是"key 错了"，不是一坨 JSON。
_HTTP_HINT = {
    401: "key 无效或没有权限 —— 检查 API Key 有没有贴全、有没有过期",
    403: "这个 key 没有调这个模型的权限 —— 看看供应商后台的模型授权",
    404: "接口地址不对 —— base_url 一般要带 /v1，例如 https://api.deepseek.com/v1",
    429: "被限流了（请求太密或余额不足）—— 等一会儿，或看看账户余额",
}


def _human_http_error(exc):
    """HTTP 错误 → 一句能看懂的话。原文只留前 160 字，够定位就行。"""
    raw = ""
    try:
        raw = exc.read().decode("utf-8", "replace")
    except Exception:
        pass
    msg = ""
    try:
        obj = json.loads(raw)
        err = obj.get("error") if isinstance(obj, dict) else None
        if isinstance(err, dict):
            msg = err.get("message") or ""
        elif isinstance(err, str):
            msg = err
        if not msg and isinstance(obj, dict):
            msg = obj.get("message") or ""
    except Exception:
        msg = ""
    if not msg:
        msg = " ".join((raw or "").split())[:160]
    # 供应商爱在错误里塞一串 request_id（40 位十六进制），对用户没意义，占满一行
    msg = re.sub(r"\s*\(request_id[:=][^)]*\)", "", msg or "").strip()
    if len(msg) > 160:
        msg = msg[:160] + "…"
    hint = _HTTP_HINT.get(exc.code) or (
        "供应商那边出问题了，这一拍先不动手" if exc.code >= 500 else "")
    head = ("HTTP %s" % exc.code) + ("：" + msg if msg else "")
    return head + (("（%s）" % hint) if hint else "")


def ask_model(ctx):
    """调一次对话接口，返回模型文本。失败抛异常，由 main 统一兜底。"""
    url = BASE_URL + "/chat/completions"
    body = {
        "model": MODEL,
        "temperature": 0,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": prompt()},
            {"role": "user", "content": json.dumps(ctx, ensure_ascii=False)},
        ],
    }
    headers = {"Content-Type": "application/json",
               "Authorization": "Bearer " + API_KEY}
    got_400 = False
    for attempt in range(2):
        try:
            req = urllib.request.Request(
                url, data=json.dumps(body).encode("utf-8"),
                headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                data = json.loads(r.read().decode("utf-8"))
            return data["choices"][0]["message"]["content"] or ""
        except urllib.error.HTTPError as exc:
            detail = _human_http_error(exc)
            # 有些供应商不认 response_format；试一次不带它的请求
            if exc.code == 400 and not got_400 and "response_format" in body:
                body.pop("response_format", None)
                got_400 = True
                continue
            raise RuntimeError(detail)
    raise RuntimeError("请求失败")


def parse_model_text(text):
    """模型文本 → decisions 列表。剥掉 markdown 围栏；不是 JSON 就抛。"""
    t = (text or "").strip()
    if t.startswith("```"):
        t = t.split("\n", 1)[-1] if "\n" in t else t
        t = t.rsplit("```", 1)[0].strip()
    obj = json.loads(t)
    if not isinstance(obj, dict) or not isinstance(obj.get("decisions"), list):
        raise ValueError("模型 JSON 里没有 decisions 数组")
    return obj["decisions"]


def main():
    ctx = json.load(sys.stdin)
    out = {"request_id": ctx.get("request_id"), "decisions": []}
    if not API_KEY:
        # 退出码非 0：系统据此判"这一拍没判断成"，把 stderr 最后一行原样写到页面上。
        # 退出 0 + 空 decisions 会被当成"我看过了，结论是不动手" —— 用户贴错 key
        # 只会看到"已回话 0 条"，根本不知道 401 了。
        print("没设 BRAIN_API_KEY，这一拍不动手", file=sys.stderr)
        json.dump(out, sys.stdout, ensure_ascii=False)
        return 3
    # 支持 response_format 的供应商（DeepSeek 等）输出更稳；不支持时 ask_model 会重试
    try:
        text = ask_model(ctx)
        decisions = parse_model_text(text)
        # 只做最基本的形状过滤；严格校验仍由系统做（被拒会带 code 上页面）
        symbols = set((ctx.get("symbols") or {}).keys())
        out["decisions"] = [d for d in decisions
                            if isinstance(d, dict) and d.get("symbol") in symbols]
        json.dump(out, sys.stdout, ensure_ascii=False)
        return 0
    except Exception as exc:
        # 系统会把这一行原样放到页面上，所以这里只写"为什么"：
        # RuntimeError 的正文已经是人话（HTTP 401：…（key 无效…）），别再加类名。
        msg = str(exc) if isinstance(exc, RuntimeError) else "%s: %s" % (type(exc).__name__, exc)
        print(msg, file=sys.stderr)
        json.dump(out, sys.stdout, ensure_ascii=False)
        return 3                    # 让系统把这句原因带到页面上，别伪装成"已回话"


if __name__ == "__main__":
    sys.exit(main())
