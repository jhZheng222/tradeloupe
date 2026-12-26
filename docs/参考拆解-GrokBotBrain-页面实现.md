# 参考拆解：Grok Bot Brain 页面是怎么搭的（展示内容 + 实现效果）

> 2026-12-25 · 来源：https://x.com/ZJPG123/status/2135627750262321603（@ZJPG123）
> 样本：17.55s 视频（1080×1350，60fps），本地 `/Users/zhengxiaoyu/Downloads/X-ZJPG123-2135627750262321603-GrokBot.mp4`
> 抽帧：每 1.5 秒一张，共 12 张（临时目录 `/tmp/xvid/frames/`）
> 定位：**只拆界面语言、信息流动和实现手法**。它的收益叙事、真下单、伪造数据一律不学（纪律见本文件末尾）。

---

## 一、一屏长什么样（分区）

```
┌──────────────────────────────────────────────────────────────────────┐
│ 顶栏： ◉ 运行中  Grok Bot Brain        余额 $141.30       交易 0      │
│       running · 23:00:00   [状态胶囊]   every trade gets a reason  0 胜 0 负 │
├────────────┬─────────────────────────────────────────────────────────┤
│ 左栏        │ 候选条：$MANGI ● LP 82% locked  $PRUNO ● spike 2.4x …   │
│ AGENTS 六格 │ ──────────────────────────────────────────────────────  │
│ 01 SCANNER │   LIVE FLOW · SCAN → CHECK → SIZE → EXEC → LOG            │
│ 02 RUG CHECK│      （盾牌/撮合/执行 三节点 + 移动光点 + 候选小币）      │
│ 03 SIZER   │   四小卡：FILTERED 2 · SIZER 25% eq · LOGGER line#17 ·   │
│ 04 EXECUTOR│           EQUITY — last close                           │
│ 05 LOGGER  │ ──────────────────────────────────────────────────────  │
│ 06 EQUITY  │  TRADE · ENTRY vs EXIT         │  tail -f night.log       │
│ 07 YOU     │  入场/出场/仓位%/reason         │  一行一条尾巴日志        │
│            │ ──────────────────────────────────────────────────────  │
│            │  RESULT · start vs now（进度条 $141.30 → 现值）          │
│            │ ──────────────────────────────────────────────────────  │
│            │  LOG（逐条：时间 + FILTERED/ENTER/EXIT 标签 + 原因 + 金额）│
└────────────┴─────────────────────────────────────────────────────────┘
```

## 二、每个区块在讲什么

### 1. 顶栏（常驻总账）
- 最左：圆形运行按钮 + 标题 `Grok Bot Brain`，副标题 `overnight · six agents · log first`。
- `running · 23:00:00` 运行时钟（绿点），旁边一个几秒换一次的状态胶囊：`SCANNER · WAITING UP` → `RUG CHECK · FILTERED $DERPY` → `EXECUTOR · ENTERED $QUIBB` → `EXECUTOR · EXITED $WJZ` …
- 一句话口号：`every trade gets a reason`。
- 右上三组大数字：**余额**（最大）、**交易数**、**胜 / 负**（绿 / 红）。

### 2. 左栏：六个器官 + 一个“你”
每张卡都是同一个结构：`编号 + 名字 + 彩色标签` / 一句干什么 / 一句铁律 / 一行“当前对象”。

| # | 器官 | 颜色 | 干什么 | 铁律（卡上原话） | 当前对象示例 |
|---|---|---|---|---|---|
| 01 | SCANNER | 黄 | 发现新币对 + 放量 | flags only, never trades | `next $MANGI · LP 88% locked` |
| 02 | RUG CHECK | 红 | 过滤可疑代币 | nothing executes before a pass | `filtered $DERPY` |
| 03 | SIZER | 紫 | 按账户权益定仓位 | never trades a fixed ticket | `0% of $141.30` → `33% of $353.67` |
| 04 | EXECUTOR | 绿 | 开仓 / 平仓 / 盯滑点 | slippage cap 2.0% | `flat` → `LONG $QUIBB slip 0.64%` |
| 05 | LOGGER | 橙 | 每笔写理由 | no trade without a reason | `line #49 · exit $CHUFF` |
| 06 | EQUITY | 蓝 | 余额 + 曲线 | updates on every close | `$353.67 · 9 closes` |
| 07 | YOU | 灰 | 早上读日志的人 | stopped asking, started reading | `49 lines to read` |

第 7 格是点睛：它把“人”也画进了流水线——人不再问“该买什么”，只读已经写完的日志。

### 3. 候选条（顶部横排小芯片）
每个候选一个小芯片：`$符号` + 一颗彩色圆点 + 一句参数（`LP 82% locked`、`spike 2.4x`、`vol 3.6x`、`vol 9.2x`）。**被过滤的、被选中进场的会从这排里消失/换新**，这排一直在动。
右侧有累计计数 `checked N`（0 → 13 → 26 → 30 → … → 238）。

### 4. 中心 LIVE FLOW
- 一条从 SCAN → CHECK → SIZE → EXEC → LOG 的流程图，三个图标节点（盾牌 = RUG CHECK，紫色 = SIZER，绿色圆环 = EXECUTOR）。
- 节点旁小字：`pass → size → enter`；当前流到哪个节点，哪个节点高亮/外圈发光。
- 连线是弧线，上面有**移动的小光点**（表示“这个候选正在流过去”）。
- 流程区顶部浮着一个状态条：`RUG CHECK · FILTERED $DERPY`、`SIZER · 25% eq` 之类，当前动作一句话。
- 下方四格小卡（同一套指标的第二处投影）：
  - `FILTERED 2 · 0 skipped`
  - `SIZER 25% eq · $45.74`
  - `LOGGER line #17 · each with a reason`
  - `EQUITY — last close`

### 5. 焦点卡 TRADE · ENTRY vs EXIT
当前一笔的解剖：
```
ENTER $QUIBB
entry 0.02201
size 32% of equity
reason: smart wallets 3 in · LP burned
exit: take-profit 3R
```
出场后换成 `+$23.59` 的绿字（或亏损红字），下一笔进来又被替换。没有交易时是空的 `—`。

### 6. 日志流（两处）
- 右侧 `tail -f night.log`：最近几行，像终端尾巴。
- 底部 `LOG`：完整列表，一条 = 时间 + 彩色标签（`FILTERED` 红 / `ENTER` 绿 / `EXIT` 黄）+ 标的 + 原因 + 结果，例如：
  - `23:05 FILTERED $BIZZY · reason: dev wallet 27% · not traded`
  - `23:15 ENTER $SFLINX · reason: smart wallets 3 in · LP burned · size 32%`
  - `23:26 EXIT $SFLINX · reason: take-profit 3R · +$23.59`
  - `23:37 FILTERED $DERPY · reason: honeypot: sell sim failed · not traded`
  - 底部小字 `N lines to read`（与左栏 YOU 卡同一份计数）。
- 出现的各种“原因”词条：`smart wallets 3 in`、`LP burned`、`LP locked`、`LP 90% locked`、`volume 7.4x in 4m`、`dev wallet 27%`、`honeypot: sell sim failed`、`mint authority live`、`freeze authority on`、`take-profit 3R`、`trailing stop hit`、`stop 10% hit`、`volume fade 55%`、`liquidity expanding — stop raised`、`liquidity: stop raised`、`and exit 5.2%` 等。

### 7. RESULT · start vs now
`START $141.30` → `NOW $413.55`（跟着涨），一根进度条；右侧角标 `one night · 23:00 – 07:00`、`trade-level detail illustrative`（示意，非真实成交）。

## 三、视觉语言（照抄这套就能出味道）

- **暗底**：近黑背景 + 深灰卡片 + 1px 低对比细边框，圆角小（6–8px），没有阴影堆叠。
- **一处一种颜色**：每个器官固定一个强调色（黄/红/紫/绿/橙/蓝），全页复用（卡片标签、流图节点、状态条、日志 TAG），其余文字白/灰。
- **等宽数字 + 小号字距放开的大写英文标签**（`LIVE FLOW`、`SCANNER`、`FILTERED`），中文只用小字。
- **大数字只有一处**：右上余额最大；其余都是 11–13px。
- **胶囊/标签**：状态用细边胶囊（`running`、`pass`、`block`、`line #9 · boot`）。
- **信息密度高但不挤**：三栏 → 左窄（器官）/ 中宽（流动）/ 右（日志），每个卡片一个主题、一行小字说明。

## 四、它“活”在哪儿（动效从哪来）

画面每 1.5 秒换一代状态，**一整屏是同一件事的多个视图**：

| 事件一览 | 顶栏 | 器官卡 | 候选条 | 流图 | 焦点卡 | 日志 | 计数 |
|---|---|---|---|---|---|---|---|
| 冒出一个候选 | checked +1 | scanner 当前对象换 | 新芯片 | 光点从 SCAN 走 | — | — | — |
| 被 rug check 滤掉 | — | 02 闪红 | 芯片消失 | 走到 CHECK 停 | — | 新增 FILTERED 行 | filtered +1 |
| 通过 | — | 02 闪绿（pass） | — | 继续到 SIZE | — | — | — |
| 进场 | trades +1 | 03/04 当前对象 | — | 走到 EXEC 高亮 | 换成 ENTER 卡 | 新增 ENTER 行 | — |
| 出场 | wins/losses +1，balance 改 | 06 equity 更新 | — | — | 换成 +$ 卡 | 新增 EXIT 行 | closes +1 |

**动效清单**：运行时钟走字、状态胶囊换字、节点高亮环、连线光点移动、日志行滑入、计数器跳动、进度条增长、候选芯片替换。全部由“事件”触发，没有一处独立循环的假动画。

## 五、它实际是怎么实现的（推断）

证据指向它是一个**脚本化时间轴回放的演示**，不是实时系统：

1. **倍率恒定**：抽帧看时钟，每 1.5 秒画面走 41–42 分钟 → 约 1650× 快进；各帧间隔均匀。
2. **自标示意**：界面自己写着 `trade-level detail illustrative`。
3. **数字对不上**：推文正文 `$44.82 → $11,643.21`，视频里 `$141.30 → $10,666.19`。
4. **末帧小矛盾**：顶栏 `$10,666.19` vs EQUITY 卡 `$10,412.82 · 53 closes`。

合理的实现形态（也是**我们若要复刻效果该走的路线**）：

```
一份事件时间轴（events: [{t, type: filtered|enter|exit|sized, symbol, reason, price, qty, pnl}])
        │
        ▼  一个 timer / requestAnimationFrame 按倍率播放
一个纯函数 reducer：events[0..i] → 全局状态
  { balance, trades, wins, losses, runtime, checked, filtered, skipped,
    agents{scan,rug,sizer,exec,logger,equity}, candidates[], flowNode, focusTrade, log[] }
        │
        ▼  状态 → DOM（或直接组件重绘）
 顶栏数字 / 六器官卡 / 候选条 / 流图高亮 / 焦点卡 / 日志列表 / 计数
```

- **单页 HTML/CSS/JS 就能做**：CSS Grid 三栏；流程连线用内联 SVG 曲线 + 沿路径动画（`stroke-dashoffset` 或 JS 按路径插值移动圆点）；日志列表 append；数字更新用 `textContent`。
- **没有框架依赖**：动效是 CSS transition/animation + JS 定时器，几十行就够。
- **如果要变成真的**：把时间轴换成后端事件流（`/api/activity` 轮询或 SSE），reducer 换成快照（快照就是状态），其它部件不动——这正是“事件驱动观察者”的思路。

## 六、和我们 TradeLoupe 页面的对照

| 它 | 我们（v1.8 页面） | 差异/待补 |
|---|---|---|
| 六器官（扫描→rug→sizer→executor→logger→equity） | 六器官流水线：扫描行情→策略信号→可交易筛选→模拟执行→持仓与平仓→账本 | 结构同构；我们的每格带“数字 + 该做/不该做”的人话解释 |
| 顶部余额/交易/胜负 | 顶部余额、已实现、浮盈亏、心跳 | 我们的“活跃”感取决于 `run.py` 在线态 |
| 候选条（多币流动） | 标的选择条 + watchlist | 我们没有“候选池流动”（只扫 watchlist ≤8 个，不做全市场雷达） |
| 中心流图（光点流动） | 流水线亮灯 + 焦点卡 + 日志流 | 光点/连线动画可参考；动效必须由真实事件/心跳驱动 |
| 焦点卡（TRADE ENTRY vs EXIT） | 焦点卡（当前标的：信号/风控/执行/决策链） | 已有对应物 |
| `tail -f night.log` | 实时日志流（`/api/activity`） | 已有，只在真的变化时记一条 |
| 日志 `理由` 每笔必写 | `Decision.reason` + `diag`（硬规则） | 同一条纪律 |
| 假快进 + 收益叙事 | 离线页标“非实时”；亏损照实展示 | 不学 |

## 七、可借鉴 / 不借鉴

**可取**：三栏布局与器官颜色编码；一屏多视图同源（一个事件同时驱动顶栏/器官/流图/焦点/日志）；损失/胜利用红绿克制表达；日志是主角（log first）；“每笔必须有理由”的文案体系；大字只给余额、其余小字高密度的层次感。

**不取**：快进假动画、$141→$10,666 的收益叙事、“六个 AI 自动交易”的不可验证宣称、Dawn 真下单链接、任何把演示说成实盘的口径。

—— 纪律：动效只能由真实心跳/事件驱动；页面不算钱；亏损照实；我们不做的（全市场扫币/rug check/真下单）写在 `docs/系统结构.md` 的“现在没做的”里。

---

## 八、2026-12-26 复核更正（leader 重看原视频）

重新抽帧核对了 `X-ZJPG123-2135627750262321603-GrokBot.mp4`（17.55s / 1080×1350 / 60fps，与 `/tmp/xref/ref.mp4` 内容一致），
更正本文件前文几处记错的事实：

1. **主题是浅色不是暗色**：背景浅灰白（像素均亮 ~230/255），白卡片 + 彩色边框、圆角约 14px；彩色器官图标（黄/红/紫/绿/橙/蓝）。
   前文“暗底/深灰卡片/圆角 6–8px”不成立。我们页面选暗色是**我们自己的选择**，不是照搬它。
2. **末帧数字**：顶栏 `$13,962.13` / 63 trades / 47 wins / 16 losses；EQUITY 卡 `$13,962.13 · 63 closes`；
   LOGGER `line #319`；`tail -f night.log` 319 lines；checked 262；FILTERED 33（+10 skipped）。前文写的
   “$10,666.19 / $10,412.82 / 53 closes” 与实际不符，作废。
3. **自洽性比想象的好**：余额 = 起始 $141.30 + 已平仓逐笔净盈亏（抽查第 3 帧：3 笔全胜 +$18.07 +$7.98 +$23.59 = +$49.64 → $141.30+49.64=$190.94，分毫不差）；
   日志时间与模拟时钟对齐（时钟 06:57:24 时 LOG 末条 06:55）；trades 63 = 47+16 = closes 63；时钟恒定约 1640× 快进（1.5s ≈ 41 分钟）。
4. **片内自标**：RESULT 右下写着 `trade-level detail illustrative`；顶栏 `every trade gets a reason`；底部 `would you long this? → reading the log`；
   左上角黑色圆钮是时间轴暂停图标（不是交易开关）。收益 $141→$13,962（~99×/夜、胜率 74.6%）属演示叙事，不采信。
5. **值得再偷师的点**：候选条 4 个芯片随 checked 计数轮换（`$WAFFY LP 90% locked / $SNORB spike 5.6× / $CUDDL vol 6.0×`），
   这是全屏“最活”的部件——我们的观察池是固定 watchlist，没有对应物；日志双写（`tail -f night.log` 摘要 + 底部完整 LOG）
   与 `line #N` 行号计数器让“系统在写”这件事可感知；“YOU 卡：stopped asking, started reading / 319 lines to read” 把用户画进流水线。
   动效均由事件驱动、状态同源（一次事件同时改顶栏/器官/流图/焦点卡/日志/计数），这点与我们 v1.9 页面已一致。

