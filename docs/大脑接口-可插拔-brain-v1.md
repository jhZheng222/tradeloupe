# 大脑（Brain）接口 v1：可插拔决策层

> 2026-12-25 · leader 定稿 · 依据用户指示：
> 「我们可能不用 grok bot，要方便我们使用自己的 ai 或者 agent 作为 brain」
> 后续以本文为准，不以聊天记录为准。

## 0. 一句话

系统里只有一处做「判断」：**Brain**。内置策略、外部 AI、Agent、脚本都是同一种 Brain。
Brain 只输出结构化 `Decision`（进/出/不动 + 止损距离 + 一句人话 reason + diag 数字）；
**数据、风控、仓位、成本、撮合、账本、日志、页面一律由系统负责** ——「策略不碰钱」的红线不变。

```
datafeed → SQLite → 扫描(每根4h收盘) → 【BRAIN 判断】→ 风控/仓位 → 模拟执行 → 账本 → 页面/日志
                                            ↑
                        内置策略 / AI / agent / 任何脚本（可插拔）
```

## 1. 改动点（在现有架构上，不推倒）

- 现有 `tradeloupe/strategies/` 的 Strategy 插件就是「判断」，但只能内嵌规则。
- 新增一个 **外部 Brain 适配**：判断来自外部 AI/agent。三条接入路径共享同一份 Decision 契约：

| 来源 | 触发方式 | 入口 |
|---|---|---|
| 内置策略（沿用） | 同步 | `--strategy donchian_atr`（`always_flat` 对照组） |
| 外部 brain · 命令式 | 系统调用，每根新 K 线一次 | `python3 run.py --brain-cmd '<命令>'` |
| 外部 brain · 推送式 | 长驻 agent 主动取/交 | `GET /api/brain/context` + `POST /api/brain/decision` |

- 命令式：context JSON 写到子进程 stdin，从 stdout 读 decision JSON，超时默认 60s。
- 推送式：`GET /api/brain/context` 取最新未过期请求；`POST /api/brain/decision` 提交。
- 两种方式都只接受「当前这一拍」的 request_id；过期/重复一律拒绝（不动手）。

## 2. 契约

### 2.1 请求：系统 → Brain（`GET /api/brain/context` 或 stdin）

```json
{
  "request_id": "brain-1766635200000",
  "as_of": 1766635200000,
  "timeframe": "4h",
  "symbols": {
    "BTCUSDT": {
      "close": 61234.5,
      "atr14": 1234.5,
      "has_position": false,
      "position": null,
      "stop_line": null,
      "recent_bars": [{"ts": 0, "open": 0, "high": 0, "low": 0, "close": 0}, "…最近 48 根"]
    }
  },
  "account": {"cash": 8949.85, "equity": 8949.85, "positions": [], "max_positions": 8, "sizing": "equal"},
  "rules": ["只做多 1x", "下一根开盘价成交", "enter 必须给 stop_distance", "reason 必填"],
  "costs": {"fee_rate": 0.001, "slippage_bps": 2},
  "deadline_ms": 60000
}
```

- 触发：`inserted > 0`（有新收盘 K 线）且不是首拍。
- 请求 = 一次覆盖全部 watchlist 标的（一次调用，不是每标的各一次）。
- `request_id` 每根新 K 线一个新值（用 as_of 时间戳派生，便于追溯）。

### 2.2 回答：Brain → 系统

```json
{
  "request_id": "brain-1766635200000",
  "decisions": [
    {"symbol": "BTCUSDT", "enter": true, "exit": false,
     "stop_distance": 1234.5, "trailing_stop": null,
     "reason": "收盘突破前 20 根最高，放量确认", "diag": {"close": 61234.5, "upper": 61000.0}},
    {"symbol": "ETHUSDT", "enter": false, "exit": false,
     "reason": "离通道上沿还差 3.4%，不动", "diag": {}}
  ],
  "note": "可选：这一拍的整体说明"
}
```

- 字段与 `tradeloupe/strategies/base.py::Decision` 一一对应。
- **`add` 是可选字段（v1.17a 起）**：想给已有仓位加仓，要显式写 `"add": true`（不写 = 不加）。
  旧大脑不写这个字段，行为和以前完全一样 —— 这是硬要求：**不能**把持仓时的 `enter=true`
  悄悄解释成加仓，否则同一份判断在升级前后会干出不同的事（老语义里那只是"我还想买"）。
- 缺的 symbol 视为「不动手」（不报错）。
- **校验规则**（不通过 → 该条不动手，并写清原因）：
  - `request_id` 必须等于当前请求；
  - symbol 必须在 watchlist；
  - `enter=true` 必须带 `stop_distance > 0`；
  - `add=true` 只能用在**有仓位**的标的上（空仓说加 → `add_while_flat`）；
    不能和 `enter` 或 `exit` 写在同一条里（`add_and_enter` / `add_and_exit`）；
    `add` 不是 JSON 真布尔 → `add_not_bool`；
  - `add=true` 不需要另给 `stop_distance`：这一笔对着的是本仓**现在**的止损，
    能加多少由风险预算算（见 §8.3 之后"加仓的钱"）；
  - `reason` 必须非空（本项目「每笔都要说人话」）；
  - 出现未知字段忽略，不报错。
- **失败处理**（一律不动手 + 记原因）：超时、无回应、JSON 解析失败、校验失败、过期/重复。

### 2.3 留痕（每一步可解释）

- `data/brain_decisions.jsonl`（append-only，一行一次请求）：`request_id, as_of, status(ok|timeout|invalid|expired), latency_ms, decisions_n, error, decisions`
- 页面日志流出现对应事件：`大脑 收到请求` / `大脑 回话 n 条` / `大脑 超时（不动手）` / `大脑 格式不对（不动手）`
- 每笔交易仍带 reason（来自 brain），trade 记录结构与现有口径不变。
- 出错的 reason 也要能在页面上看到（不要吞掉错误）。

## 3. 页面（供 OpenCode）

把「策略信号」器官升级成「大脑 BRAIN」；版式参考 `docs/参考拆解-GrokBotBrain-页面实现.md`：

- 器官卡：brain 身份（内置策略名 / 外部 brain 名）、状态（等待 / 已呼叫 / 已回话 / 超时 / 格式错）、上次用时 ms、最近一句判断；
- 流水线：扫描 → **大脑** → 风控/仓位 → 模拟执行 → 持仓与平仓 → 账本；
- 焦点卡：「大脑的判断」直接用它的 reason 那句话；
- 顶部：余额、交易数、胜负、运行时长（沿用真实数据，不造假）；
- 其余（LIVE FLOW 节点/光点、候选条、日志流、RESULT 条）按参考拆解落地；
- **动效只能由真实事件/心跳驱动，禁止伪造**；离线页（`web/index.html`）仍须可打开并标注非实时。

## 4. 验收（硬判据）

1. 用 `--brain-cmd` 接一个 ~10 行脚本当 brain，喂一个新 K 线 → 对应标的出现它的决策，reason 显示在决策链。
2. 无回应 / 超时 / 坏 JSON / reason 为空 → 一笔都不下，日志写明原因；重复 POST 或过期 request_id 不会重复下单。
3. 既有 224 条测试不退化；新增 brain 测试覆盖：正常 enter/exit、校验拒绝、超时、幂等。
4. 推送式：提供一个示例 agent 脚本（`examples/` 或 `docs/`）演示 GET context → POST decision。
5. 页面不造假；离线页可打开且可看懂（沿用「页面说的=账本做的」测试约束）。

## 5. 分工（文件所有权，防打架）

| 谁 | 交付 | 文件 |
|---|---|---|
| Doubao | Brain 后端：context/decision 契约、校验、命令式 + 推送式接入、留痕、payload.brain、测试、接入文档 | `tradeloupe/brain.py`（新）、`run.py`、`tradeloupe/live.py`、`tests/test_brain.py`（新）、`docs/大脑接入.md`（新） |
| OpenCode | 页面：大脑器官 + Grok 式版式（按参考拆解） | `web/template.html`（owner）、如需要 `scripts/build_page.py`、重新生成 `web/index.html` |
| ZCode | 复核：契约漏洞 + 实测（超时/坏 JSON/幂等/越权） | 只读不写码；结论回群 |
| WorkBuddy CN | 独立验收：干净副本跑通「脚本 brain」全流程 + 判据逐条 + 截图 | `docs/验收-大脑-v1.md`（可选） |

协调约定：

- Doubao 先落 `payload.brain` 的字段形状并**在群里公布**（OpenCode 照它写页面；此前 OpenCode 可先做静态版式）。
- 两人都要改 `web/template.html` 时**以 OpenCode 为 owner**，Doubao 提需求不直接改。
- 不重启/不改绑 8080 第二轮（`data/run-2.log`）；测试一律 `/tmp` 库 + 临时端口。
- 谁都不 `git add -A`；不装依赖；单进程、Python 标准库、127.0.0.1 不变。

## 6. 边界（不做）

不接真钱；不改 4h 口径；不新增内置策略；不做全市场选币雷达；不引入第三方库
（前端不引 CDN）；本轮不做「历史回放」模式（先把真节奏 + brain 跑通，回放另议）。

## 7. 默认决定（前一轮三问的回答，无需再问用户）

1. **复现范围**：A —— 系统形态 + 可视化对齐，标的仍是真实 watchlist ≤8，纸面撮合。
2. **“活”的节奏**：真实节奏（心跳/倒计时在动，4h 收盘才有一波事件）为主；「回放模式」延后。
3. **页面**：直接改生产页 `web/template.html`，旧截图留档对照。

---

## 8. v1.1 修订：采纳 ZCode 复核（2026-12-25）

ZCode 复核指出 7 处漏掉的契约，**全部采纳**。本节优先级高于前文；实现按本节。

### 8.1 push 时序状态机（补 §1、§2）

请求生命周期：`pending → claimed → applied`（终态 `timeout` / `superseded` / `invalid`）。

- 新收盘 bar → 创建 `pending`：`request_id` 绑定这一根 bar，`deadline = 创建时刻 + timeout_ms`（默认 60s）。
- 等待期间 `inserted=0` 的拍**不覆盖、不重建** pending。
- `deadline` 到期（主循环每拍检查，POST 进入时也查）→ 记 `timeout`，按「无决策」推进，写事件「大脑没回话：超时，不动手」。
- 旧 pending 未决时新 bar 到来 → 旧标 `superseded`，建新 pending。
- `GET /api/brain/context` 幂等、不消费；无请求时 `200 {"request_id": null, "status": "idle"}`。
- `--brain-cmd` 与 push 互斥：同时配置 → 启动时报人话错误并退出。
- 第一个合法 POST 在**同一把锁内** claim + 校验 + apply（重建快照）；此后同一 request_id：内容相同 → `200 {"status":"duplicate"}`（不重复 apply）；内容不同 → 409；过期 → 410；未知/重启前 → 404。

### 8.2 brain 决策必须可重放（补 §2）

- 校验通过的决策按 `(bar_ts, symbol)` 持久化（SQLite 新表 `brain_decisions`，随库备份/对账）。
- rebuild 时按每根 bar 的 `(bar_ts, symbol)` 取决策喂给 BrainStrategy；**没有记录的历史 bar = 不动手**（reason 写明「这一根没有大脑决策」），不许偷用内置策略兜底。
- `run_id` 指纹必须包含 brain 身份（名称 + 命令哈希 / push 标识）。
- `data/brain_decisions.jsonl` 单写者 + 锁 + flush。

### 8.3 校验规则（补 §2.2）

- `enter` / `exit` 必须是 JSON bool（字符串 `"false"`、数字 1 一律拒）。
- `stop_distance` 必须是 number（非 bool）、finite、`> 0`；`json.loads` 必须配 `parse_constant` 全局拒绝 `NaN/Infinity`；`0 / -1 / "1" / true` 拒。
- `enter && exit` 同真 → 该条 invalid；空仓（context `has_position=false`）却 `exit=true` → 该条 invalid（`exit_while_flat`）。
- 同 symbol 重复 decision → **整单 invalid**；`decisions` 非 list → 整单 invalid。
- `reason` 必须是 str，strip 后非空，长度 ≤ 500；`diag` 必须是 dict，序列化 ≤ 4KB。
- `decisions` 条数 ≤ watchlist 数；`request_id` 必须 str 严格相等。
- 未知字段忽略；**系统绝不读取** `qty/price/cash/fee/max_positions/account` 等字段（测试钉死）。
- `add=true` 与 `enter` / `exit` 的互斥、以及空仓加仓，按 §2.2 的规则整条拒。
- **加仓的钱**：`max_adds` 只数次数，钱由风险预算管 —— 加完若止损被打到，
  总亏损 = `总数量 ×（加权成本 − 止损）` 必须 ≤ `净值 × risk_pct`；预算不够就只加到能加的量。
  止损必须在成本价之上（真打到也是赚的），所以加仓永远不会是"摊平"。
- **落库不改表结构**：`brain_decisions` 这张表不加列（生产库正在跑 7 天记录），
  `add` 标志写进 `diag` 的保留键 `__tl_add__`，读库时还原成 `Decision.add` 并从展示用的 `diag` 里剥掉。
- watchlist 以 POST 当时为准重新校验：GET 后被 `/api/symbols` 移掉的标的不接受（`not_in_watchlist`）。
- 条目级失败：该条不生效、其余合法条目照常生效 → 请求状态 `partial`；全部失败 → `invalid`。
- 请求 `status` 取值：`ok | partial | invalid | timeout | superseded`（无请求 = `idle`）。

### 8.4 HTTP 合约（补 §1）

- `POST /api/brain/decision` 只收 `application/json`（否则 415）；body ≤ 64KB（413）；坏 JSON → 400。
- 过期判断在 handler 入口做（防卡点 POST）。
- claim / watchlist 校验 / apply 同一把锁内原子完成（并发两个 POST 只能一个生效）。

### 8.5 命令式子进程（补 §1）

- `--brain-cmd` 用 `shlex.split` 解析，**不用 shell=True**。
- stdin UTF-8 写后 close；timeout 覆盖整个调用并杀进程组（`start_new_session`，防孤儿）。
- 限制读取：stdout ≤ 1MB，stderr 只留尾部 ≤ 4KB 进日志。
- 非零退出 / 空输出 / 坏 JSON → `invalid` + 人话原因（stderr 可附）。
- `--brain-timeout-ms` 可配（默认 60000），否则验收超时只能真等 60s。
- 主进程收到 SIGTERM 时要能终止子进程再退出。

### 8.6 触发与首拍（补 §2.1）

- 触发条件不用「`inserted>0` 且不是首拍」，改成「**最新已收盘 bar 的标识 > 上次 brain 已处理的 bar**」（重启后最新一根没处理过 → 补一次请求）。
- 一次回填多根：只对最新一根请求 brain；更早的 bar 没决策 = 不动手。
- `request_id` 绑定的 bar 时间字段（open_time 还是 close_time）写死并写入文档。
- 多标的合并成一个 context；只接受 `bar_ts == as_of` 的标的。
- context 的 `costs` 从 `costs.describe()` 派生，**禁止**在 brain.py 写 `0.001/0.0002` 字面量（`tests/test_costs.py` 的 AST 扫描会抓）。

### 8.7 留痕与观测（补 §2.3）

- jsonl 一行 = `request_id, as_of, status, latency_ms, decisions(有效), rejects(每条 code/text), error`；不能只记原始 decisions。
- 事件进 `/api/activity`：发出请求 / 收到 / 部分拒绝 / 超时 / 迟到。
- `payload.brain` 字段形状由 Doubao 公布（建议含：`name, kind(internal|cmd|push), state, request_id, as_of, latency_ms, last_reason, last_decisions_n, rejects_n, last_error`）。
- 测试断言：坏决策不产生任何 fill / account 变化；信号守恒 `signals = fills + blocks` 仍成立。

---

## 9. 上下文 v2（2026-12-25，用户 seq449/451 拍板）

用户问：「这点数据足够支撑大脑判断么」→ 结论是**不够**：原来只有最近 48 根裸 K 线
（约 8 天）+ ATR，没有量、没有均线、没有多周期、没有账户约束、也没有自己上一拍说过什么。
在这一版里补齐，`context_version: 2`。本节优先于 §2.1 的字段表。

### 9.1 每个标的（`symbols[sym]`）

| 字段 | 含义 | 历史不够时 |
|---|---|---|
| `close` / `atr14` / `atr_pct` | 收盘价、ATR14、ATR 占价格百分比 | `null` |
| `rsi14` | Wilder RSI14 | `null` |
| `trend.ma20/60/120/200` | 均线（收盘价简单平均） | `null` |
| `trend.ma20_pct` … | 收盘距各均线的百分比（正=在上方） | `null` |
| `channel.high20/low20/high60/low60` | 唐奇安通道上下沿（**不含当前这根**，与策略同口径） | `null` |
| `channel.to_high20_pct` | 收盘距 20 根上沿的百分比（差多少突破） | `null` |
| `return_pct.d1/d7/d30` | 近 6 / 42 / 180 根（≈1/7/30 天）涨跌幅 | `null` |
| `range_30d.high/low` + `from_high_pct/from_low_pct` | 30 天高低点与当前位置 | `null` |
| `volume.available/last/ma20/ratio` | 最新一根量、20 根均量、量比 | `available: false` |
| `regime.state/text` | 制度开关的现成结论（trend_up/range/trend_down/high_vol），**不另算一套** | `unknown` |
| `my_last.action/reason` | 上一拍**它自己**对这个标的的结论（买入/加仓/离场/不动手 + 理由 120 字） | `null` |
| `recent_bars` | 最近 48 根 4h（收盘价窗口含 `volume`，老数据为 `null`） | — |
| `context["1h"/"15m"]` | 上下文周期摘要：`close/bars/ma20/ma20_pct/atr_pct/chg20_pct/where/as_of_close_ts` | `{"missing": true}` |

纪律：所有数字由 `tradeloupe/indicators.py` + `regime.py` 算（和回测、页面同一份代码），
且**只用 `ts <= as_of` 的已收盘 K 线**。缺数据一律 `null` / `missing`，绝不用 0 或近似值填。

上下文周期同样是"只到这一拍"：只取 `close_ts <= 这一拍 4h 根的 close_ts` 的 1h/15m 根
（`as_of_close_ts` 因此永不越过该拍收盘）。库里存的是最新 400 根，直接喂摘要就会在
回放/预热时拿"现在"冒充"当时"—— 这就是补丁3 修掉的那处未来泄漏。

### 9.2 账户块（`account`）

原字段不变（`cash/equity/positions/max_positions/sizing`），新增：

- `risk_limits`：`sizing, risk_pct, max_position_pct, max_total_exposure_pct, max_open_risk_pct,
  max_positions, max_adds, min_order_pct, open_risk, open_risk_held, open_risk_pending, open_risk_cap`
  —— 数字全部来自 `policy`，**不是让大脑算钱**，是让它知道"系统最多给这笔多少空间"。
- `recent_trades`：最近 ≤5 笔**真平仓**（`symbol/entry_ts/entry_px/exit_ts/exit_px/net/reason/reason_text`）。
  按 `exit_ts` 倒序，最多 5 笔。`net` 是**含费净额**（美元）：已扣两边手续费
  （`costs.FEE_RATE` 0.1%/边）与两边滑点（`costs.SLIPPAGE_RATE` 2bp/边），
  **等于页面上"已平仓"那一行的盈亏数字**；正数赚、负数亏，不是毛价差、不是收益率。
  字段名是 `net` 不是 `pnl`（老版文档写过 `pnl`，以此处为准）。
  `reason == "open_at_end"` 的**期末伪成交不进来**：那是 `finish()` 为了算期末净值把
  还没平的仓按最后收盘价强行结算记的一笔，不是"我平了仓"。混进来会让大脑以为自己
  刚离场、下一拍接着想卖。

### 9.3 体积与截断

- 目标：24 标的 ≤ 150 KB（`context.SIZE_TARGET`）；硬顶 200 KB（`SIZE_CAP`）。
  默认形态（24 标的 × 48 根 4h + 1h/15m 摘要 + 成交量）实测 **129 KB**，
  测试线卡在 **≤148 KB**（`tests/test_v118_patch3.py`），留 2 KB 余量给以后加字段。
- 超顶依次降级，并写进 `ctx_truncated`：`recent_bars`（48→24）→ `context_tfs`
  （1h/15m 只留收盘 + 均线位置）→ `summaries`（拿掉长窗口摘要，只留价格/ATR/持仓/最近 K 线）。
- `ctx_bytes` 每次都会带上，页面/日志可以直接显示"这一拍喂了多大"。
- 省体积的具体做法：裸 K 线的 o/h/l/c 按 8 位、量按 4 位取整（浮点噪音
  `20.200000000000003` 一根白占十来个字符，24 标的 × 48 根就是几 KB，
  而且那是大脑根本不需要的精度）。

### 9.4 版本与账本

- `context_version: 2`；`context_tfs`（默认 `("1h","15m")`，1m 永不进上下文）进
  `interval_fp`，进而进 `run_id`：改了上下文就是另一本账。
- 老大脑（`brain_echo` 等只读 `close`/`recent_bars` 的脚本）**不需要改**：新增字段只加不改。

### 9.5 成交量怎么来（数据侧）

- 新表 `klines_v2` 增 `volume` / `quote_volume`（可空）；`datafeed.parse_rows` 取 Binance 第 5/7 列，
  `livefeed.parse_kline_message` 取 `k.v/k.q`。
- 老表 `klines` 不动（仍只存 6 列）；迁移脚本把历史行的量写 `NULL`（不是 0）。
- 回补：`scripts/backfill_volume.py --dst <副本>`（只写副本；只 UPDATE `volume IS NULL` 的行）。

## 10. 一拍一档：`/api/cycle` + `/api/light` + `brain_raw.jsonl`（v1.18 第 5 步）

页面「这一拍」以前是从 `/api/state` 的 `account.last_eval + brain` 拼的 —— 那是**账户视角的
最后一拍**：问不了"上一拍"，也分不清"这一拍没问过大脑"和"这一拍没记录原文"。
`brain_decisions` 是账本（12-31 后还要做空表对账），不该拿来当展示缓存。所以分两层：

### 10.1 内存环（最近 12 拍，不落库）

`tradeloupe/cycle.py` 的 `CycleBook`：`bar_ts` 为键，同一根 4h K 线的多次心跳**覆盖**同一条
（拍是 K 线，不是心跳）。一条档案件：

| 字段 | 含义 |
|---|---|
| `bar_ts` / `cycle` / `at` / `new_bars` | 这一拍是哪根 K 线、第几次心跳记的、记的时刻、这拍新增几根 |
| `brain` | 问大脑的形状：`state`、`request{symbols,chars,version,bytes,truncated,request_id,as_of}`、`decisions_n`、`rejects`、`answer`、`asked_this_beat` |
| `symbols[]` | 每个标的：`action`、`reason`、`close`、`signal`、`has_position`、`risk_state/code/note`、`executed`（本拍真成交/真平仓，来自事件流） |
| `account` | 净值/现金/已实现/浮盈、`open_positions` 数、`open_risk_parts`、`open_risk_cap` |
| `notes[]` | 缺口原样写：`这一拍没发生（不在最近 12 拍里…）`、`这一拍没问大脑…`、`这一拍没记录原文`、`被下一拍顶掉` |

`GET /api/cycle[?bar_ts=<ms>][&symbol=BTCUSDT]`：默认最新一拍；`bar_ts` 乱给当没给；
找不到就是 `found=false` + `notes`，**绝不用别的拍填**。最多回 24 个标的（多于此写进 `notes`）。

### 10.2 `data/brain_raw.jsonl`（旁路，不进 SQLite）

每次**真问**一次大脑一行：`{bar_ts, request_id, ts, status, latency_ms, source,
request:{symbols, n_symbols, chars, context_version, intervals, prompt_source},
answer_raw（截 2000）, answer_truncated, rejects, error}`。

- 0600、约 200 行轮转（读-写临时文件-换名），**永不长大**；
- `source`：`live` 实时心跳 / `replay` 预热重放（回放问的题不许冒充"这一拍真问过"）；
- 绝不落 key、base_url、prompt 原文；`prompt_source` 只记 `custom|default`；
- push 模式的"原文"是 `submit` 收到的那份 body（`submitted_raw`），所以
  `Brain.block()["answer"]` 在 push 模式不再恒为空；
- 试问（试问不写账本）仍只写 `brain_dryrun.jsonl`，不进这里。

### 10.3 `/api/light`

5 秒轮询用的轻量形状：`{now, cycles, new_bars, poll_seconds, next_cycle_in_s, seq,
beat{bar_ts,cycle,new_bars}, brain{enabled,state,request_bytes,request_version,latency_ms,
decisions_n,error}, money{equity,cash,positions,unrealized,realized,open_risk}, scan{text,bars}}`。
**不带**标的明细、不带原文（24 标的也在几 KB，红线 200 KB 写在 `cycle.LIGHT_MAX_BYTES`）。
`/api/state` 的默认形状不变。

### 10.4 页面怎么用

「这一拍」只读 `/api/cycle`（一套渲染）：实时读服务端；离线快照把 `last_eval + brain`
拼成同一形状再渲染，不保留两份代码。第 1 段按**收盘时刻**（`bar_ts + 4h`）说"哪一根"；
第 6 段把 `notes` 原样念出来；「翻看」列出环里那几拍，点一下换 `bar_ts` 重取。
`superseded` / `replay` 已翻成中文，`request.as_of` 对不上这一拍时写"这一拍没问大脑"。
