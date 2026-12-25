# 交易放大镜 · TradeLoupe

> 一台在本地真跑着的纸面交易系统：扫描行情、发现信号、筛掉不可执行的、
> 模拟成交与平仓 —— 你在页面上能看见它在动，而不是看一张事后截图。
> 同时把每一笔讲清楚：为什么买、为什么没买、亏在哪。

**这不是投资建议，也不是赚钱机器。** 项目默认只跑模拟盘（dry-run），不接真钱，不承诺任何收益。

## 这是什么

一个在本机跑的单页交易模拟台，目标是：**完全没接触过量化的人，不问人、不查资料，30 分钟内跑起来，并看懂"这笔为什么买、为什么卖、亏在哪"。**

三条设计红线：

- 每个数字都有人话解释，页面上不出现裸术语
- 每根 K 线都能看到决策链：有没有信号 → 过没过风控 → 为什么没下单（空仓也给原因）
- 出错说人话，断网、缺数据、进程挂了，都写"发生了什么 + 该怎么办"

完整需求与判据见 [docs/需求-新手友好-v1.md](docs/需求-新手友好-v1.md)。

## 长什么样

### v0.8：先看它在动

页面按"一台机器"来组织，不是按"一份报告"：

- **顶部常驻条**：三档状态灯、`PAPER` 标记、"上次扫描几秒前 / 下一拍几秒 / 下一根 4h K 线还有多久收盘"。这几个数每秒自己跳，来自后端真实时间戳，不是装饰。
- **一排六个器官**：扫描行情 → 策略信号 → 可交易筛选 → 模拟执行 → 持仓与平仓 → 账本。每格有累计计数、当前处理对象、状态灯；每拍跑完，流水线按真实顺序点亮一遍，数字变化时闪一下。
- **中央焦点卡**：当前标的此刻的价格、触发线/离场线、离它多远、风控结论、此刻的动作，一句话说清。
- **右侧实时事件流**：新 K 线到了、出了信号、被风控拦下、模拟成交、平仓落袋，一条条往下走，带时间、彩色标签和关键数字。**只在真的发生变化时记一条**，没变化不刷屏（顶部"第 N 拍"照样每拍更新）。
- **历史证据收进下方折叠区**：净值曲线、漏斗、亏损归因、逐笔成本，要看再展开。

![运行控制台：持仓中，时钟在跳](docs/images/page-console-live.png)

同上，把标的切到出信号的那个，就是"发现信号 → 风控放行 → 下一根开盘买入"的完整链条：

![运行控制台：信号成立、风控通过](docs/images/page-console-signal.png)

> 上图是为了拍到"出信号"这一态：在 `/tmp` 的库副本里把 ETHUSDT 最后一根已收盘 K 线的收盘价改成冲出前 20 根最高价（收盘 1,592.00，触发线 1,584.57），复现"信号成立 → 风控放行 → 下一根开盘买入"。生产数据没有被改动，页面也没有造假数字 —— 它显示的就是库里那根 K 线算出来的结果。旧版（v0.8 浅色前的深色信号态）留在 `docs/images/page-console-signal-v08.png`。

**动效只由真实状态驱动**：倒计时用后端的 `last_cycle_at` / `next_bar_close_at` 算，流水线只在轮询到新的一拍时点亮，绝不伪造信号、成交、收益。离线页（`web/index.html`）用同一套模板，但明确标"离线快照 · 非实时"，三个时钟显示"—"，不倒计时冒充实况。

### v0.9：仪器台 —— 一屏看得出这台机器此刻的体征

首屏再往下，是 8 块小仪表。每一块都只用真实数字画，没数据就写"暂无数据"，不画假线、也不引入任何图表库（全部手写内联 SVG / CSS）：

| 仪表 | 画的是什么 | 数字从哪来 |
| --- | --- | --- |
| K 线 | 当前标的最近 32 根 4h 蜡烛，红绿按真实涨跌 | `symbols.<SYM>.recent_bars`（最近 96 根 OHLC） |
| 净值 / 回撤 | 净值折线 + 回撤填充，起点 10,000 | `equity` / `drawdown`（各 4,335 个点，采样到 120） |
| 离关键线 | 收盘离"触发线"（空仓）或"离场线"（持仓）还有多远 | `last_decision.close / upper / exit_line / gap_pct` |
| 从扫到平 | 扫描 → 出信号 → 成交 → 平仓，四级漏斗条 | `tape.funnel` |
| 每笔盈亏 | 86 笔的净额直方图，绿正红负，中间一条零线 | `trades[].net` |
| 胜率 | 环图 + 胜/负笔数 + 盈亏比 | `metrics.win_rate / profit_factor`、`funnel.wins/losses` |
| 成本吃掉多少 | 手续费与滑点占本金的条，以及占已落袋亏损的比例 | `funnel.fees_total / slippage_total / net_total` |
| 心跳节奏 | 最近 40 拍的耗时柱，紫柱=那一拍拿到了新 K 线 | `/api/activity` 的 `recent_cycles`（只在内存里，不落库） |

![仪器台：八块只用真实数据画的小仪表](docs/images/page-instruments.png)

心跳那格是唯一跟着轮询动的：每跑完一拍就多一根柱子，所以放着不动也能看出它在呼吸。离线页（`web/index.html`）里这一格会写"离线快照没有心跳，这里是死图"——**不给数据就不画，不假装在跑。**

**没画的东西**：盘口深度、资金费率、链上数据、期权、清算，这些 TradeLoupe 根本没有，一律不画。不为了"看起来专业"去造不存在的面板。

### 各区块细节

**扫描标的（v0.6）**：页面上方是常用 USDT 对芯片，点一下加入或移出；想扫别的就自己敲交易对名（小写也行），最多同时 8 个。新加的标的会先在后台补历史行情（从 2025-01-01 起的 4h 收盘），这期间芯片是虚线的"…"，页面照常可读可切，补完自动长出它的标签页，不用刷新。离线页（`web/index.html`）没有后台，这一区只说明"离线快照里只有 BTCUSDT、ETHUSDT"，不假装能加。

**最近一次决策的四步链**：数据检查 → 信号判断 → 风控检查 → 执行结果，每步都带当时的数字。第 3 步（v0.7）只列真正生效的两条规则，结论随最后一根 K 线走：没有信号时灰字"无事可做"，被拦时红字给出拦截码，通过时绿字说明"等下一根开盘成交"。

![四步决策链：数据检查、信号判断、风控检查、执行结果](docs/images/page-steps.png)

**从扫描到平仓（v0.4 信号带）**：四个漏斗数说清"多少根 K 线看过、多少次真的买了、多少笔已经落袋"。

![漏斗：扫描 4,335 根 → 出信号 86 次 → 实际买入 86 次 → 已平仓 85 笔](docs/images/page-funnel.png)

下面再按轮列出来，每一轮都能看到当时的数字和判断：

![从扫描到平仓：逐轮清单](docs/images/page-tape.png)

**钱从哪来、主要亏在哪类出场（v0.5）**：把已落袋的交易按出场原因分组，直接回答"钱主要漏在哪"。仍持仓的那笔单独列在下面，不混进已落袋。

![亏损归集：按出场原因分组](docs/images/page-byexit.png)

**每一笔的账**：点开一行能看到毛利、成本、净额怎么算出来的，以及出场原因。

![逐笔交易与成本拆解](docs/images/page-trades.png)

## 快速开始（三种跑法，任选一种）

```bash
# 1) 实时纸面盘（推荐）：一个命令，自动下载行情、起页面
python3 run.py
#    macOS 也可以直接双击 start.command，等价于上面这条命令
#    浏览器打开 http://127.0.0.1:8080
#    想换标的不用改代码：页面里点一下就能加减（最多 8 个，选择会记住）

# 2) 只看离线演示页（不联网、不装任何东西）
open web/index.html

# 3) 只跑回测，打印数字
python3 scripts/backtest.py --list
python3 scripts/backtest.py --strategy donchian_atr --db data/tradeloupe.db
```

需要 Python 3.9 或更新版本（macOS 自带的 `python3` 就是 3.9.6，能直接跑；装了 3.11/3.12 也一样，`start.command` 会自动挑一个够新的）。不需要 Docker、不需要 pip install、不需要 API Key、不需要注册账号。

第一次运行会从 Binance 公开接口下载 4h K 线（两个标的，约 8700 根，几秒到一分钟），存到 `data/tradeloupe.db`；之后再启动只补缺口。

## 现在是什么状态（v1.0 · 多策略 + 制度开关）

| 部分 | 状态 |
|---|---|
| 需求基线、六条判据、方案定稿 | ✅ 已完成 |
| 撮合引擎（与策略解耦） | ✅ 已通，回归数字与 v0.2 一致 |
| 策略接口 + 注册表 | ✅ 已通：**2 个可交易策略（`donchian_atr` 突破、`dip_buyer_atr` 回调）+ 1 个不动对照组（`always_flat`）** |
| live runner：一条命令启动、自动补数、SQLite、端口顺延 | ✅ 已通（P1） |
| 页面三档状态灯（绿/黄/红）、1.5 秒活动流 + 5 秒状态 + 1 秒时钟、断网降级 | ✅ 已通 |
| v0.4 信号带 + 全量漏斗 | ✅ 已通，独立复跑验收 |
| v0.5 亏损归集（按出场原因分组已落袋交易） | ✅ 已通，与漏斗数字对账一致 |
| v0.6 页面自选多标的（1~8 个、按需补历史、选择持久化） | ✅ 已通，Chrome 实测加/切/移除；离线页明示不可用 |
| v0.7 风控检查说真话（第 3 步由真实筛选结果驱动，不再写死"通过") | ✅ 已通，与撮合共用同一份判断 |
| v0.8 运行控制台（六器官流水线、焦点卡、实时事件流、`/api/activity`） | ✅ 已通：Chrome 实测在线页时钟在跳/拍数递增/事件逐条滑入，离线页明确"非实时"且不倒计时；116 条测试（3.9.6 与 3.11 双跑） |
| v0.9 仪器台（8 块真实数据微型图，手写 SVG/CSS，无外部库） | ✅ 已通：1500 与 1280 宽真实 Chrome 实测无 JS 错、无横向溢出，离线页心跳格照实写"没有心跳"；118 条测试（3.9.6 与 3.11 双跑） |
| v0.10 真的会自己动（新 K 线入库后页面自动换数字，不用刷新；成本口径由 `meta.cost` 下发；一个标的取不到行情不拖停整轮；`kill` 也走完整收尾） | ✅ 已通：Chrome 实测"服务端重建快照后，页面在不刷新、不点击的情况下自己从 22:20 跳到 22:21"；136 条测试（3.9.6 与 3.11 双跑） |
| v0.11 第二个 edge（`dip_buyer_atr`：均线上方、超卖后收回前高才买）+ 策略验伪流程（参数邻域、样本外切分、费率分层） | ✅ 已通：Donchian 96 组参数在 2026 年 **0 组**正收益；Dip Buyer 零成本盈亏比 1.29 / 1.40，真实费率下 −2.0% / +5.9%；147 条测试（3.9.6 与 3.11 双跑） |
| v0.12 曲线抽点（`CURVE_POINTS=720`，首尾必留，末点等于最终净值） | ✅ 已通：8 标的 `/api/state` 4184KB → 1232KB（−71%），离线页 1102KB → 377KB；末点与 `metrics.final` 逐位相等；156 条测试 |
| v0.13 制度开关（`regime.py`：按**每个标的自己的**已收盘日线判 trend_up/range/trend_down/high_vol）+ 制度闸门（`regime_portfolio`：只在自己擅长的市况出手） | ✅ 已通：BTC trend_down 38%/trend_up 37%/range 15%；8 标的里 ETH **+33.15%**、BNB **+7.78%** 为正，其余 6 个为负，**合计 −8.63%**（211 笔）；192 条测试 |
| v1.0 多策略观测台（`/api/state` 增 `regime` 与 `books`；页面顶部制度条 + 策略矩阵，大字给当前标的、小字给多标的合计） | ✅ 已通：Chrome 实测离线页与 8090 实时页，切换标的时矩阵与六器官数字同步；`books` 与 `symbols` 由同一次 `engine.run` 产出（`tests/test_books.py` 钉住逐位相等） |
| 连续 7 天无人值守 | 🚧 正在记录，**未满 7 天一律算"未验证"**；进度以 `python3 scripts/uptime_report.py` 当时的输出为准，文档里不写死拍数 |
| 真人新手计时试跑（≤30 分钟） | ⚠️ **用户 2026-12-24 决定跳过，状态保持"未验证"**（不写作通过；唯一验收判据因此永远停在待验证） |
| 策略有效性（找有正期望的策略） | 🚧 **仍不是"已验证"**。8 标的合计 **−8.63%**，只有 ETH（+33.15%/26 笔）和 BNB（+7.78%/21 笔）为正；ETH 两段样本外都为正（+17.60% / +13.36%）但只有 26 笔，远低于 100 笔门槛 —— 身份是"唯一两段都为正的候选"，不是"已证明" |

**当前主策略合计仍是亏的，页面照实写。** v1.0 默认跑 `regime_portfolio`（制度闸门 + 回调买入），2025-01→2026-11 的 4h 数据上 8 标的合计 −8.63%（211 笔），逐笔可查。被换下来的 Donchian 20 也在页面上留着当对照组：BTC −39.49%（买入持有 −36.47%）、ETH −25.53%（买入持有 −50.36%），逐笔与原因记录在 [docs/回测-2026-12-24-Donchian基线.md](docs/回测-2026-12-24-Donchian基线.md)。它亏损的原因是换手高、成本贵、震荡市反复被止损（BTC 82 笔里 76 笔是止损，占已落袋亏损 91%），不是代码 bug —— 这也正是 v1.0 加制度开关、让它别全天候上班的直接原因。

v0.5 把这句话变成了可核对的数字：BTC 的 82 笔已落袋里，**76 笔是触发止损**，合计 −3,587.21，占已落袋亏损的 91%；策略主动离场只有 6 笔、合计 −361.72。ETH 同型（72 笔止损 −2,519.16，6 笔离场 −33.99）。也就是说钱主要不是被手续费吃掉的（BTC 手续费+滑点合计 1,578.14，占 40%），而是**在震荡里被反复止损**。**策略优化排在系统之后**，这正好是"可插拔"要解决的问题。

v0.11 按流程验了一轮（参数邻域 96 组 + 2025/2026 样本外切分 + 费率分层），结论在 [docs/回测-2026-12-24-策略对照.md](docs/回测-2026-12-24-策略对照.md)。两条硬结论：**Donchian 96 组参数里 2026 年 0 组正收益，把手续费和滑点全部归零后盈亏比也只有 0.74** —— 负期望，不是调参能救的；新加的 `dip_buyer_atr` 零成本盈亏比 1.29 / 1.40、样本外两段都为正，但真实费率下被打回 −2.0% / +5.9%，**差的那 10 个点正好是 42 笔 × 往返 0.24%**。

v1.0 换了个思路：**问题不在参数，在于只有一个 edge、却全天候上班**。加了制度开关之后，每个标的先按**它自己的**已收盘日线判市况（趋势向上 / 横盘 / 趋势向下 / 极端波动），只在允许的市况里让回调策略上场，趋势向下直接不开新仓。

8 个标的从 2025-01 跑到 2026-11 的真实结果（含手续费 0.1%/边 + 滑点 2bp/边）：

| 标的 | 全期 | 笔数 | 胜率 | 最大回撤 |
|---|---|---|---|---|
| ETHUSDT | **+33.15%** | 26 | 61.5% | −4.25% |
| BNBUSDT | **+7.78%** | 21 | 52.4% | −4.35% |
| BTCUSDT | −4.94% | 33 | 42.4% | −8.04% |
| XRPUSDT | −12.61% | 15 | 26.7% | −15.01% |
| LTCUSDT | −15.20% | 25 | 36.0% | −25.31% |
| SOLUSDT | −16.68% | 33 | 30.3% | −26.50% |
| DOGEUSDT | −18.61% | 28 | 32.1% | −32.48% |
| ADAUSDT | −41.91% | 30 | 26.7% | −44.92% |
| **合计** | **−8.63%** | 211 | 38.4% | −44.92% |

**这张表不好看，但它就是全部。** 8 个标的只有 2 个正、6 个负，合计 −8.63% —— 这只比 Donchian 的 −35.04%（632 笔）好，谈不上能赚钱。制度闸门在 ETH 上把裸跑的回调策略从 +5.92% 抬到 +33.15%，在 BTC 上略有伤害；但**它同时也在 SOL/DOGE/ADA 上放行了大量亏损单**（ADA −41.91%、30 笔），说明"回调买入"这个 edge 在这些标的上根本不存在，闸门只能挡一半。

页面上大字是"当前标的"那本账、小字是多标的合计，芯片那一排是逐标的的累计收益 —— **一个数字都没藏**。ETH 26 笔、BNB 21 笔都远低于 100 笔门槛，所以身份仍然只是"候选"。

## 策略是可插拔的

回测、撮合、统计、页面都不知道"你在用什么策略"。换策略只动一个参数：

```bash
python3 scripts/backtest.py --list                 # 看有哪些策略
python3 scripts/backtest.py --strategy always_flat # 换一个，对比"什么都不做"
python3 scripts/build_page.py --strategy always_flat
```

新增一个策略 = 在 `tradeloupe/strategies/` 下加一个文件，导出 `STRATEGY_CLASS`：

```python
from .base import Decision, Strategy

class MyStrategy(Strategy):
    name = "my_strategy"          # 命令行里的名字
    label = "我的一句话策略"        # 页面上显示的名字
    rules = "收盘价连涨 3 根就买，跌破 10 日均线就卖。"  # 人话规则，直接上页面
    p = {"lookback": 3}

    def on_bar(self, bars, i, has_position, cache):
        # 返回 Decision：进/出/止损距离，外加 reason（人话）和 diag（当时数字）
        ...
        return Decision(enter=True, stop_distance=100.0,
                        reason="连涨 3 根成立，触发买入",
                        diag={"upper": 101.0, "atr": 50.0, "gap_pct": 0.8})

STRATEGY_CLASS = MyStrategy
```

**硬约束**：策略除了"买/卖"，必须同时返回 `reason`（人话）和 `diag`（当时的关键数字）。因为页面第二层要回答"为什么没下单"，一个只会返回 True/False 的策略在这里是残缺的。风控不进策略，留在撮合层（`engine.screen()`），所以任何策略都绕不过"同一时刻只持一笔"和"必须给止损距离"这两条。

早期用 freqtrade 做的实验基线（`docker-compose.yml`、`services/`、`user_data/`、`docs/DEPLOYMENT.md`、`docs/MIGRATION.md`、`docs/RESEARCH_GATES.md`）保留作工程参考，**不在新手路径内**，运行它需要 Docker 和 Binance 网络条件。

## 三档状态灯怎么读

页面分三条节奏问本地接口：活动流每 1.5 秒、状态每 5 秒、时钟每秒。新 K 线、成交、平仓、被拦这些真事发生时，会额外拉一次完整快照（只在有事时拉，不盲拉）。只有三种情况会让它变脸：

| 灯 | 含义 | 页面写什么 |
|---|---|---|
| 🟢 绿 | 数据新鲜，最近一次拉取成功 | 最后一根 4h K 线时间 + 距今多久 |
| 🟡 黄 | 进程还活着，但数据超过一个周期没更新，或这次拉取失败 | “行情断了，正在重试，最后一次数据 X 分钟前” |
| 🔴 红 | 后台进程已停 / 页面连不上接口 | “后台进程已停，重新运行 python3 run.py” |

红灯只是"看不见新数据"，本地数据库里的历史不会丢；重新启动就接着跑，不重复记账。

## 当前可验证的部分

```bash
python3 -m unittest discover -s tests -v   # 178 个测试（运行骨架 + 信号带 + 亏损归集 + 活动流 + 仪器台 + 成本口径 + 单标的隔离 + RSI/回调策略 + 制度开关/闸门 + 曲线抽点 + 策略矩阵契约）
python3 run.py --offline                    # 不联网，只看已缓存的数据
python3 run.py --port 9000                  # 换端口（默认 8080，被占会自动顺延）
```

测试覆盖：缺口补数、只认已收盘 K 线、重启不重复记账、三档状态机、端口顺延、`/api/status` 与 `/api/state` 的 HTTP 契约、活动流（首拍只报启动、同状态连续三拍不重复记、新 K 线/信号/放行/拦下/开仓/平仓各记一次、序号单调不重、`since` 增量、坏快照不拖垮主循环、下一拍时刻把这一拍的耗时算进去、`recent_cycles` 有历史时照实返回且没有历史时也不抛）、空库断网时说真话、上游不可达降级、快照契约、信号带（时间顺序、买卖配对、漏斗自洽、毛利−成本=净额、买入行无盈亏、仍持仓不写成已平仓）、亏损归集（分组笔数/净额/手续费与漏斗对得上、按净额从差到好排、仍持仓不进已落袋、未知出场原因归"其他"、结论句只引用派生数字）、`donchian_atr` 数字回归、`recent_bars` 与 `recent_cycles` 的形状。

## 路线

- **P0** 静态单页 + 内置演示数据 ✅
- **P1** 标准库 runner + SQLite：一条命令启动、自动补数、三档状态灯、断网降级 ✅（连续 7 天观察中）
- **P2** 新手文档 + 一次真实新手试跑记录（≤30 分钟，需要真人）
- **v0.4 信号带** ✅：把每一轮"扫描 → 能不能买 → 已买入 → 已平仓/仍持仓"摊开看，带全量漏斗；只新增展示字段，不改 schema、不改撮合
- **v0.5 亏损归集** ✅：按出场原因把已落袋的交易分组（笔数、胜负、合计净额、平均每笔、成本合计），回答"钱主要漏在哪类出场"；仍然只新增派生字段，不改 schema、不改撮合

## 快照契约（页面唯一数据源）

离线页与 live 页由同一个 `snapshot.build_payload()` 生成，字段永远一致；live 只多一个顶层 `live`。

```
meta      strategy / slug / rules / params / timeframe / window / generated_at / symbols
symbols.<SYM>
  metrics       initial final total_return max_dd trades win_rate profit_factor buy_hold alpha fees_total days exposure
  equity         [[ts, 净值], ...]
  bench          [[ts, 买入持有净值], ...]
  drawdown       [[ts, 回撤], ...]
  trades         逐笔：entry_ts entry_px exit_ts exit_px bars gross fees slippage net reason reason_text upper atr
  last_decision  最近一根的四步诊断
    risk_state   idle（这根没信号）/ pass（能买）/ blocked（被拦）；risk_pass 只在 pass 时为 true
    risk_code    blocked 时的拦截码：already_in_position / no_stop_distance
    risk_rules   真实生效的规则清单（页面照它列，改规则要改 engine.SCREEN_RULES）
    risk_limits  明确"没有实现"的部分（全仓 1x、不按 1% 风险反推、无日亏停机）
    action       第 4 步执行结果，按 risk_state 派生，不单看 signal：
                 pass → "下一根开盘买入"；blocked → "不动手（被风控拦下）"；
                 idle → "不动手"；持仓中 → "继续持有，不动"
                 这样第 3 步说"拦截"时第 4 步不会说"买入"
  empty_day      最近一个空仓日"为什么不动"
  tape           rule / funnel / rounds[] / truncated / scan_sample
    funnel       scanned scanned_ready signals bought blocked blocked_detail{...} unfilled closed still_open wins losses net_total fees_total slippage_total
    rounds[i]    signal{ts close upper reason} judge{code text} entry{ts px qty notional fee} exit{...} open{...}
  by_exit        groups[] / total / open_at_end / verdict
    groups[i]    reason label note count wins losses net_total fees slippage cost_total avg_net sample_reason
    total        count wins losses net_total fees slippage cost_total
    open_at_end  count reason label net_if_sold note（样本结束时仍持仓，按收盘估的一笔，不计入合计）
live      state light fresh last_bar_ts stale_minutes next_retry_s message heartbeat_at poll_seconds
```

第二个数据源是活动流（v0.8 新增，只读内存，给页面"看见它在动"用）：

```
GET /api/activity?since=<seq>&limit=<1..200>
  now            现在（毫秒）
  cycles         已经跑过多少拍
  poll_seconds   配置的轮询间隔
  last_cycle_at  这一拍是什么时候开始算的
  cycle_ms       这一拍本身算了多久
  new_bars       这一拍拿到几根新 K 线
  next_cycle_at  下一拍预计开始的绝对时刻（= last_cycle_at + cycle_ms + poll）
  next_cycle_in_s 距下一拍还有几秒（同上的相对值）
  seq            事件序号（页面用它增量拉，不会重复渲染）
  scan           本拍扫描摘要：{ts, cycle, new_bars, bars, per:[{symbol,text,...}], text}
  events         有意义的变化，最多 limit 条：{seq, ts, kind, symbol, text, data}
```

`kind` 只有这几种：`boot` 启动 / `bar` 新 K 线 / `signal` 出信号 / `pass` 风控放行 / `block` 被拦 / `fill` 模拟成交 / `exit` 平仓 / `error` 这拍没数据。**同一个标的、同一个状态不会重复记**（去重键是"K 线时间 + 风控状态 + 有没有仓 + 有没有信号 + 动作"），所以页面不会被每 60 秒一条的"未突破"刷屏；`scan` 摘要则每拍覆盖一次，负责体现"它一直在扫"。

`/api/state` 里每个标的多了 `recent_bars`：最近 96 根 OHLC（`{ts,o,h,l,c}`，价格保留 2 位），只给页面画 K 线小图用。这是 v0.9 唯一新增的快照字段，撮合、指标、回归数字都不受它影响 —— 它只是把库里已经有的 K 线剪一段出来给页面看。

`/api/activity` 另外多了 `recent_cycles`：最近 40 拍的 `{ts, ms, bars}`（这一拍什么时候开始、算了多久、拿到几根新 K 线），只在内存里滚，不落库。页面拿它画"心跳节奏"。

`/api/status` 另外补了三个字段：`last_cycle_at`、`cycle_ms`、`new_bars`，以及 `next_bar_close_at`（下一根 4h K 线的收盘时刻，页面拿它做倒计时；注意 `last_bar_ts` 是这根 K 线的**开盘**时刻，两者差两格）。

第三个数据源是标的列表（v0.6 新增，只给页面选标的用，不影响快照）：

```
GET  /api/symbols   catalog[](10 个常用) watchlist[](用户选的) ready[](已有数据、正在扫)
                    pending[](正在补历史) errors{sym:一句人话} max(8) live
POST /api/symbols   {"symbols": ["BTCUSDT", "SOLUSDT"]} → 200 同样的结构 + message
                    必须带 Content-Type: application/json，否则 415
                    校验：大写化、去重、只收列表、^[A-Z0-9]{2,20}USDT$、1~8 个；离线模式拒绝加新标的
```

`POST` 的顺序是"先全部探活、全过才落盘"：任何一个新标的不存在（Binance 回 400/404）就整单回退，原列表一个字都不动，错误用中文说明。落盘后写 `meta` 表 `watchlist` 键（JSON 数组），下次启动自动沿用；命令行 `--symbols` 显式给出时以命令行为准并覆盖记录。

`/api/status` 里 `symbols` 的含义是"已经有数据、正在扫的"，`watchlist` 才是"用户选的"，两者之差就是还在下载的（也见 `pending`）。

口径三条，改代码前先读：

- **买入行没有盈亏**。`entry` 只有成交价、数量、手续费；正负号只出现在 `exit.net`（已落袋）和 `open.unreal_amount`（未卖出）。
- **成本 = 手续费 + 滑点**，`net = gross − fees − slippage` 必须在浮点误差内成立（有测试盯着）。`metrics.fees_total` 仍然只统计手续费。
- **漏斗按全量算，清单只留最近 400 轮**（`tape.MAX_ROUNDS`），截断时 `truncated` 给出被藏起来的轮数，漏斗数字不随之缩小。

第四条只针对 `by_exit`：

- **只有已落袋的交易进分组。** `open_at_end`（样本结束时仍持仓、按收盘价估出来的那笔）单独放在 `open_at_end` 里，不进 `groups`、不进 `total`，否则"净额"里会混进一个从没卖出的数。对账关系：`groups` 的 `count / net_total / fees` 之和必须分别等于 `funnel` 的 `closed / net_total / fees_total`（有测试盯着）。`verdict` 这句结论由 Python 生成，页面只显示、不重算。

## 关于"上线"（两件事，别混）

- **服务只绑 `127.0.0.1`。** `run.py` 起的是本机页面，同一局域网里的别的机器也访问不到。这是有意为之，不是漏配。
- **离线演示页 `web/index.html` 要不要发布到公网是另一件事。** 那是一个静态文件的分享动作（比如放 GitHub Pages），跟"服务绑定在哪"无关，属于单独的发布决策。

  **这个决定已经有了：用户 2026-12-24 决定暂不发布公网，只本地运行，离线页也不上传。** 想改的时候是用户点头 + 一次发布动作，不需要改代码。

- 仓库里 `docs/DEPLOYMENT.md`、`docs/MIGRATION.md`、`docs/RESEARCH_GATES.md` 是 freqtrade 时代的**历史文件**，文件头已标明"已不适用"，保留只为工程参考。

## 数据与成本口径

- 行情：Binance 公开数据（`data.binance.vision`、`data-api.binance.vision`），只读、不需要 API Key
- 历史 K 线不提交进仓库（`data/klines/`、`data/*.db` 都在 .gitignore），首次运行按缺口下载
- 只用已收盘的 K 线；同一根重复拿到只写一次（主键 `(symbol, open_time)`）
- 成本固定为：手续费 0.1%/边、滑点 2bp/边
- 所有回测与模拟数字仅用于说明机制，不代表未来表现

## 许可

MIT，附加声明见 [LICENSE](LICENSE)。
