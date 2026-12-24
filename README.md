# 交易放大镜 · TradeLoupe

> 把每一笔交易放大到新手看得懂。
> 不是黑箱，是玻璃盒。

**这不是投资建议，也不是赚钱机器。** 项目默认只跑模拟盘（dry-run），不接真钱，不承诺任何收益。

## 这是什么

一个在本机跑的单页交易模拟台，目标是：**完全没接触过量化的人，不问人、不查资料，30 分钟内跑起来，并看懂"这笔为什么买、为什么卖、亏在哪"。**

三条设计红线：

- 每个数字都有人话解释，页面上不出现裸术语
- 每根 K 线都能看到决策链：有没有信号 → 过没过风控 → 为什么没下单（空仓也给原因）
- 出错说人话，断网、缺数据、进程挂了，都写"发生了什么 + 该怎么办"

完整需求与判据见 [docs/需求-新手友好-v1.md](docs/需求-新手友好-v1.md)。

## 长什么样

第一层：现在有没有事（数据新旧、有没有仓位、净值、回撤），第二层：最近一次决策的四步链（数据检查 → 信号判断 → 风控 → 执行），每步都带当时的数字。

![第一层与决策链](docs/images/page-top.png)

第三层：每一笔的账，点开一行能看到毛利、成本、净额怎么算出来的，以及出场原因。

![逐笔交易与成本拆解](docs/images/page-trades.png)

## 现在是什么状态（v0.2 · 系统骨架已通，策略可插拔）

说清楚，避免误会：

| 部分 | 状态 |
|---|---|
| 需求基线、六条判据、方案定稿 | ✅ 已完成 |
| 回测撮合引擎（与策略解耦，历史 K 线 → 逐笔成交 → 统计） | ✅ 已通，BTC/ETH 4h 全程可复现 |
| 策略接口 + 注册表（加一个文件就是一个新策略） | ✅ 已通，现有 `donchian_atr`、`always_flat` 两个 |
| 新手版单页看板（三层结构、人话解释、成本拆解） | ✅ 已可用，`web/index.html` 双击即开 |
| 纸面 runner + SQLite（P1） | 🚧 未开始 |
| 一键跑起来的版本 | ❌ 现在还没有（需要手动跑两条命令） |

**当前演示策略是亏的，页面照实写。** Donchian 20 在 2025-01→2026-11 的 4h 数据上：BTC −39.49%（买入持有 −36.47%），ETH −25.53%（买入持有 −50.36%），逐笔与原因记录在 [docs/回测-2026-12-24-Donchian基线.md](docs/回测-2026-12-24-Donchian基线.md)。亏损原因是换手高、成本贵、震荡市反复被止损，不是代码 bug。**策略优化排在系统之后**，这正好是"可插拔"要解决的问题。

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

**硬约束**：策略除了"买/卖"，必须同时返回 `reason`（人话）和 `diag`（当时的关键数字）。因为页面第二层要回答"为什么没下单"，一个只会返回 True/False 的策略在这里是残缺的。风控不进策略，留在撮合层，所以任何策略都不可能绕过仓位与止损上限。

早期用 freqtrade 做的实验基线（`docker-compose.yml`、`services/`、`user_data/`、`docs/DEPLOYMENT.md`、`docs/MIGRATION.md`、`docs/RESEARCH_GATES.md`）保留作工程参考，**不在新手路径内**，运行它需要 Docker 和 Binance 网络条件。

## 当前可验证的部分

```bash
python3 scripts/backtest.py --list                  # 策略清单
python3 scripts/backtest.py --strategy donchian_atr # 回测，打印逐标的统计
python3 scripts/build_page.py                       # 生成 web/index.html（双击即开）
python3 -m unittest discover -s tests -v            # 项目结构与市场上下文脚本的测试
```

需要 Python 3.11+。不需要 Docker。回测需要本地有 4h K 线 zip（`--data-dir` 指定，默认指向本机已有目录；P1 会改成自动下载）。

## 路线

- **P0** 静态单页 + 内置演示数据：三层信息架构（有没有事 → 为什么这样 → 这笔怎么来的）、指标解释层、降级提示
- **P1** 标准库纸面 runner + SQLite：`urllib` + `sqlite3` + `http.server`，双击启动，连续 7 天无人值守
- **P2** 新手文档 + 一次真实新手试跑记录（≤30 分钟）

## 数据与成本口径

- 行情：Binance 公开数据（`data.binance.vision`、`data-api.binance.vision`），只读、不需要 API Key
- 历史 K 线不提交进仓库，首次运行按缺口下载
- 成本固定为：手续费 0.1%/边、滑点 2bp/边
- 所有回测与模拟数字仅用于说明机制，不代表未来表现

## 许可

MIT，附加声明见 [LICENSE](LICENSE)。
