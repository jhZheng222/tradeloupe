#!/usr/bin/env python3
"""生成离线演示页：跑回测 → data/demo.json → 注入 web/template.html → web/index.html。

换策略只改 --strategy，页面与撮合代码都不动。
快照结构由 tradeloupe/snapshot.py 统一定义，live runner 的 /api/state 用的是同一个函数。

离线页还要装"最近几拍"：`file://` 下没有服务端，查看器只能念快照里带的。
口径（v1.19 §3/G）：**最新 5 拍带问答原文，其余只留摘要，整页 ≤ 500 KB**。
装不下就按顺序退让：先砍老的问答原文 → 再把图表曲线按每 N 点取一（数字仍是真的），
并把让了什么写进 `meta.offline.note`，页面照念。
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import sys
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import backtest as bt  # noqa: E402
from tradeloupe import policy as policy_mod  # noqa: E402
from tradeloupe import snapshot  # noqa: E402

SYMBOLS = ["BTCUSDT", "ETHUSDT"]
OUT_JSON = os.path.join(ROOT, "data", "demo.json")
TEMPLATE = os.path.join(ROOT, "web", "template.html")
OUT_HTML = os.path.join(ROOT, "web", "index.html")

# 离线快照的硬上限：双击就能发出去的一份文件，超过这个数就不该叫"快照"了
MAX_BYTES = 500 * 1024
# 装不下时按这个顺序退让（每次翻倍取点），到 32 还不行就只剩骨架了
SHRINK_STEPS = (2, 4, 8, 16, 32)


def load_beats(path, limit, full_n):
    """从 `brain_raw.jsonl`（每次真问一行）里取最近几拍。

    最新 `full_n` 拍带回答原文与被拒原因（"完整问答链"），更老的只留摘要 ——
    20 拍各带 2000 字原文会把快照撑成几 MB，那就不是快照了。
    """
    if not path or not os.path.exists(path):
        return []
    rows = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if not isinstance(rec, dict) or rec.get("bar_ts") is None:
                continue
            rows.append(rec)
    if not rows:
        return []
    # 同一个 bar_ts 可能有多条（重启后的 warmup、回放、试问都算不同一次问）：
    # 只留一条代表这一拍，口径是「优先 live，其次是更晚的那次」，并把挤掉几条记下来。
    best = {}
    for rec in rows:
        key = rec.get("bar_ts")
        prev = best.get(key)
        if prev is None:
            best[key] = [rec, 0]
            continue
        prev[1] += 1
        rank_new = (rec.get("source") == "live", rec.get("ts") or 0)
        rank_old = (prev[0].get("source") == "live", prev[0].get("ts") or 0)
        if rank_new > rank_old:
            prev[0] = rec
    rows = [pair[0] for pair in best.values()]
    dups = {pair[0].get("bar_ts"): pair[1] for pair in best.values()}
    rows.sort(key=lambda r: (r.get("bar_ts") or 0), reverse=True)
    rows = rows[:max(0, limit)]
    out = []
    for i, rec in enumerate(rows):
        req = rec.get("request") or {}
        item = {"bar_ts": rec.get("bar_ts"), "ts": rec.get("ts"),
                "status": rec.get("status"), "latency_ms": rec.get("latency_ms"),
                "source": rec.get("source"),
                "request": {"request_id": rec.get("request_id"),
                            "as_of": rec.get("bar_ts"),
                            "symbols": req.get("symbols"),
                            "chars": req.get("chars"),
                            "version": req.get("context_version"),
                            "intervals": list(req.get("intervals") or []),
                            "prompt_source": req.get("prompt_source")},
                "rejects_n": len(rec.get("rejects") or []),
                "error": rec.get("error")}
        if dups.get(item["bar_ts"]):
            item["dups"] = dups[item["bar_ts"]]      # 这一拍另有几次问（预热/回放），没装
        if i < full_n:
            item["answer"] = rec.get("answer_raw") or ""
            item["answer_truncated"] = bool(rec.get("answer_truncated"))
            item["rejects"] = rec.get("rejects") or []
        out.append(item)
    return out


def shrink(payload, factor):
    """把图表曲线按每 `factor` 点取一（保留每段最后一个点）。

    这不是"造数"：曲线上的点都是真的，只是画得细一点。账户与成交一分不改。
    """
    def thin(arr):
        if not isinstance(arr, list) or len(arr) <= 10:
            return arr
        kept = arr[::factor]
        if arr[-1] not in kept:
            kept = kept + [arr[-1]]
        return kept

    for block in (payload.get("symbols") or {}).values():
        for key in ("equity", "bench", "drawdown", "tape"):
            block[key] = thin(block.get(key))
    acc = payload.get("account") or {}
    for key, val in list(acc.items()):
        if key in ("equity", "drawdown", "bench"):
            acc[key] = thin(val)
    for block in (payload.get("accounts") or {}).values():
        if isinstance(block, dict):
            for key in ("equity", "drawdown", "bench"):
                block[key] = thin(block.get(key))
    return payload


def render(template, payload):
    blob = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return html_with(template, blob), len(blob.encode("utf-8"))


def html_with(template, blob):
    return template.replace("__DATA_JSON__", blob)


def _with_note(template, payload, notes):
    """把"让了什么"写进 payload 再渲染 —— 说明必须和最终那份 HTML 一起生出来。

    以前是先渲染、再往 payload 补 note，结果 demo.json 有说明、index.html 里没有。
    """
    off = payload.setdefault("meta", {}).setdefault("offline", {})
    off["note"] = "；".join(notes) if notes else None
    html, _ = render(template, payload)
    return html


def fit(template, payload):
    """装到 ≤ 500 KB：先砍老拍的原文，再细画曲线。返回 (html, payload, 说明)。

    每一档都从**原始 payload** 重新退让一次（不是在上一次的结果上再砍），
    所以说明里写的"每 N 点取一"就是最终真实的采样间隔。
    """
    payload = copy.deepcopy(payload)
    notes = []
    html = _with_note(template, payload, notes)
    if len(html.encode("utf-8")) <= MAX_BYTES:
        return html, payload, notes

    base = copy.deepcopy(payload)
    trimmed = 0
    for i, item in enumerate(payload.get("beats") or []):
        if i == 0:
            continue                          # 最新一拍留着原文
        if item.pop("answer", None) is not None:
            item["answer_dropped"] = "为了把快照压到 500 KB 以内，这一拍的原文没装"
            item.pop("rejects", None)
            trimmed += 1
    if trimmed:
        notes.append("装不下 500 KB：只有最新一拍带回答原文，另外 %d 拍只留摘要" % trimmed)
        # 页面会说"最新 N 拍带原文"，那个 N 必须跟着实际剩下的一致
        meta = (payload.get("meta") or {}).get("offline")
        if isinstance(meta, dict):
            meta["beats_full"] = sum(1 for it in payload.get("beats") or []
                                     if it.get("answer") is not None)
        html = _with_note(template, payload, notes)
        if len(html.encode("utf-8")) <= MAX_BYTES:
            return html, payload, notes
        base = copy.deepcopy(payload)         # 再往下细画曲线时，从"已砍原文"的这版起

    # 契约：返回的 (html, payload) 一定是**同一份**（main 按 html 的尺寸决定写不写盘），
    # 所以全档失败时返回"最后一个候选"，不能另起一份 base 与 html 对不上。
    best = (html, payload, notes)         # 兜底：SHRINK_STEPS 为空时也有返回
    for factor in SHRINK_STEPS:
        cand = copy.deepcopy(base)
        shrink(cand, factor)
        trial = notes + ["图表曲线按每 %d 点取一（点都是真的，只是画得细）" % factor]
        trial_html = _with_note(template, cand, trial)
        best = (trial_html, cand, trial)
        if len(trial_html.encode("utf-8")) <= MAX_BYTES:
            return best
    # 全都压不下去：原样返回最后一档 + 全部说明，由 main 决定"不落盘"
    return best


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--strategy", default="regime_portfolio")
    ap.add_argument("--data-dir", default=bt.DEFAULT_DATA_DIR)
    ap.add_argument("--db", default=None, help="改用 SQLite 里的 K 线（live runner 写的那个）")
    ap.add_argument("--symbols", nargs="+", default=SYMBOLS)
    # 离线查看器要装的拍：默认 20 条摘要、最新 5 条带原文；--beats 0 表示不装
    ap.add_argument("--beats", type=int, default=20, help="装最近几拍（0 = 不装）")
    ap.add_argument("--beats-full", type=int, default=5, help="其中最新几拍带回答原文")
    ap.add_argument("--beats-raw", default=None,
                    help="brain_raw.jsonl 路径（默认取 --db 同目录）")
    # 交付物默认写到仓库；测试必须给临时路径，否则跑一次测试就把演示页覆盖了
    ap.add_argument("--out-json", default=OUT_JSON, help="demo.json 写到哪")
    ap.add_argument("--out-html", default=OUT_HTML, help="index.html 写到哪")
    args = ap.parse_args()

    bars_by_symbol = {}
    for sym in args.symbols:
        bars = bt.load_bars(args.data_dir, sym, args.db)
        if bars:
            bars_by_symbol[sym] = bars

    payload = snapshot.build_payload(bars_by_symbol, args.strategy,
                                     generated_at=int(datetime.now(timezone.utc).timestamp() * 1000),
                                     books=["regime_portfolio", "donchian_atr"],
                                     # 离线页和实时页同一个口径：买多少也按风险表算
                                     policy=policy_mod.load(
                                         os.path.join(ROOT, policy_mod.CONFIG_PATH)))

    raw = args.beats_raw
    if raw is None and args.db:
        raw = os.path.join(os.path.dirname(os.path.abspath(args.db)), "brain_raw.jsonl")
    beats = load_beats(raw, args.beats, args.beats_full) if args.beats > 0 else []
    if beats:
        payload["beats"] = beats
    offline = {"beats": len(beats), "beats_full": min(args.beats_full, len(beats)),
               "beats_raw": os.path.basename(raw) if raw else None,
               "limit_kb": MAX_BYTES // 1024}
    payload.setdefault("meta", {})["offline"] = offline

    with open(TEMPLATE, encoding="utf-8") as fh:
        template = fh.read()
    html, payload, notes = fit(template, payload)
    size = len(html.encode("utf-8"))
    if size > MAX_BYTES:
        # 先验后写：压不下去就一个字节都不落盘，别把上一版好快照换成超限的那份
        print("  ！还是超过 %d KB：这份快照不该发出去（没有写文件）"
              % (MAX_BYTES // 1024))
        print("     减 --beats 或裁曲线后再跑")
        return 1

    def _atomic_write(path, text):
        """临时文件写完再 os.replace：中途失败也不会留下半个文件。"""
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, path)

    os.makedirs(os.path.dirname(os.path.abspath(args.out_json)), exist_ok=True)
    _atomic_write(args.out_json, json.dumps(payload, ensure_ascii=False))
    _atomic_write(args.out_html, html)

    print("策略 %s｜demo.json %.0f KB｜index.html %.0f KB（上限 %d KB）"
          % (payload["meta"]["slug"], os.path.getsize(args.out_json) / 1024.0,
             size / 1024.0, MAX_BYTES // 1024))
    off = (payload.get("meta") or {}).get("offline") or {}
    print("  离线拍：%d 条（带原文 %d 条）%s"
          % (off.get("beats", 0), off.get("beats_full", 0),
             ("｜" + off["note"]) if off.get("note") else ""))
    for sym, s in payload["symbols"].items():
        m = s["metrics"]
        print("  %s: 收益 %+.2f%% 交易 %d" % (sym, m["total_return"] * 100, m["trades"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
