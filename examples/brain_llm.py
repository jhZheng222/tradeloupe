#!/usr/bin/env python3
"""把判断交给任意 OpenAI 兼容的对话模型（DeepSeek 等）—— 命令式大脑。

配置全部走环境变量，key 不写进代码、不进仓库、不进数据库：

    export BRAIN_API_KEY=sk-...                      # 供应商给的 key
    export BRAIN_BASE_URL=https://api.deepseek.com/v1   # 可换成你的供应商（OpenAI 兼容即可）
    export BRAIN_MODEL=deepseek-chat                 # 模型名
    export BRAIN_TIMEOUT=45                          # 单次请求超时秒（要比 --brain-timeout-ms 小）

    python3 run.py --brain-cmd 'python3 examples/brain_llm.py'

stdin 是这一拍的全景（context），stdout 回 {"request_id": ..., "decisions": [...]}。
调不通 / 模型没回合法 JSON：stdout 回空 decisions 并在 stderr 写明原因 ——
系统的反应是「这一拍不动手」，不会猜。

注意：--brain-warmup N 会真的调用外部 N 次。接付费 API 时先 --brain-warmup 0 跑通再放开。
"""
import json
import os
import sys
import urllib.error
import urllib.request

API_KEY = os.environ.get("BRAIN_API_KEY", "").strip()
BASE_URL = os.environ.get("BRAIN_BASE_URL", "https://api.deepseek.com/v1").rstrip("/")
MODEL = os.environ.get("BRAIN_MODEL", "deepseek-chat").strip()
TIMEOUT = float(os.environ.get("BRAIN_TIMEOUT", "45"))

SYSTEM_PROMPT = (
    "你是一个 4 小时 K 线、现货只做多 1x 的量化大脑。"
    "根据给你的全景（账户、持仓、最近 48 根 K 线）对每个标的给出这一拍的判断。\n"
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
            detail = exc.read().decode("utf-8", "replace")[:500]
            # 有些供应商不认 response_format；试一次不带它的请求
            if exc.code == 400 and not got_400 and "response_format" in body:
                body.pop("response_format", None)
                got_400 = True
                continue
            raise RuntimeError("HTTP %s: %s" % (exc.code, detail))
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
        print("没设 BRAIN_API_KEY，这一拍不动手", file=sys.stderr)
        json.dump(out, sys.stdout, ensure_ascii=False)
        return 0
    # 支持 response_format 的供应商（DeepSeek 等）输出更稳；不支持时 ask_model 会重试
    try:
        text = ask_model(ctx)
        decisions = parse_model_text(text)
        # 只做最基本的形状过滤；严格校验仍由系统做（被拒会带 code 上页面）
        symbols = set((ctx.get("symbols") or {}).keys())
        out["decisions"] = [d for d in decisions
                            if isinstance(d, dict) and d.get("symbol") in symbols]
    except Exception as exc:
        print("这一拍不动手：%s: %s" % (type(exc).__name__, exc), file=sys.stderr)
    json.dump(out, sys.stdout, ensure_ascii=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
