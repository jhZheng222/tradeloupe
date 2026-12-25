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

SYSTEM_PROMPT = (
    "你是一个 4 小时 K 线、现货只做多 1x 的量化大脑。"
    "根据给你的全景对每个标的给出这一拍的判断。\n"
    "给你的数据（context_version=2）——每个标的都有：\n"
    "- close/atr14/atr_pct/rsi14；trend 里的 ma20/60/120/200 与收盘距均线百分比；\n"
    "- channel 的 20/60 根通道高低点与距上沿百分比；return_pct 的 1/7/30 天涨跌；\n"
    "- range_30d 的 30 天高低点与当前位置；volume 的最新量、20 根均量与量比\n"
    "  （volume.available=false 表示这个标的历史没有成交量数据，不要假装看到量）；\n"
    "- regime 的市况标签（trend_up/range/trend_down/high_vol）；my_last 是你上一拍\n"
    "  对这个标的的结论与理由（第一次看它时为 null）；context 里的 1h/15m 是更细周期的\n"
    "  摘要（missing=true 表示这个周期还没有数据）；\n"
    "- account.risk_limits 是系统的风控上限（每笔风险、单仓上限、组合未平仓风险上限等），\n"
    "  recent_trades 是最近几笔已平仓 —— 你不需要算钱，但要按这个边界给判断；\n"
    "- recent_bars 是最近已收盘的 4h K 线（老数据 volume 为 null）。\n"
    "只依据给你的数字说话：没给的字段不要说、不要推测；量没有就别说\"放量确认\"。\n"
    "只输出一个 JSON 对象，不要 markdown、不要解释文字。格式：\n"
    '{"decisions":[{"symbol":"BTCUSDT","enter":false,"exit":false,'
    '"stop_distance":null,"trailing_stop":null,"reason":"这一拍不动的理由","diag":{}}]}\n'
    "规则：\n"
    "- enter / exit 必须是 JSON 布尔（true/false），且不能同时为 true；\n"
    "- enter=true 时必须给 stop_distance：止损距离，价格单位（不是百分比），大于 0；\n"
    "- 只有 has_position=true 才能 exit=true（没仓位说离场会被系统拒绝）；\n"
    "- reason 用中文人话写依据，不超过 500 字；不动的标的也要写一条；\n"
    "- 不要给 qty / price / cash / fee 等字段：仓位和成交价由系统决定，给了也会被忽略；\n"
    "- 只看这一拍的数据，不要预测未来，不要编造没有给你的数字。"
)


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
            {"role": "system", "content": SYSTEM_PROMPT},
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
