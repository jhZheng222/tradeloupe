"""策略接口：所有策略只需实现 on_bar，并且必须能说人话。

为什么接口里要带 reason / diag：
这个项目的承诺是"每一笔都能解释"，所以策略不只输出信号，还要输出
当时的数字（通道上沿、ATR、差多少）和一句人话理由，页面直接拿来展示。
不返回理由的策略 = 页面无法解释 = 不符合本项目要求。
"""
from __future__ import annotations


from dataclasses import dataclass, field


@dataclass
class Decision:
    enter: bool = False                 # 空仓时：是否在下一根开盘买入
    exit: bool = False                  # 持仓时：是否在下一根开盘卖出
    # 持仓时：是否要**加仓**。必须显式说"加"，不能拿 enter 代替 ——
    # 老口径里持仓时的 enter 只是"我还想买"，从来没被当成加仓命令；
    # 把两者混在一起会让同一份判断在升级前后干出不同的事。
    add: bool = False
    stop_distance: float | None = None  # 进场时：止损距离（价格单位）
    trailing_stop: float | None = None  # 持仓时：新的止损价（只会抬高）
    reason: str = ""                    # 一句话人话，页面直接展示
    diag: dict = field(default_factory=dict)  # 当时的数字，页面用来解释


class Strategy:
    name = "base"
    label = "未命名策略"
    rules = "一句话说清规则"
    # 页面"从扫描到平仓"的副标题：策略每个周期到底在比什么。写不出就留空，页面退回 rules。
    scan_note = ""
    params: dict = {}

    def __init__(self, **overrides):
        self.p = {**self.params, **overrides}
        self._atr = None

    def prepare(self, bars):
        """一次性预计算指标，返回被 on_bar 使用的缓存。"""
        return {}

    def warmup(self):
        """至少需要多少根 K 线才能出第一个判断。"""
        return 0

    def on_bar(self, bars, i, has_position, cache):
        """第 i 根收盘后的判断。必须返回 Decision，且 reason 不能为空。"""
        raise NotImplementedError

    def diagnostics(self, bars, i, cache):
        """给页面用的诊断数字（可复用 on_bar 的 diag）。"""
        d = self.on_bar(bars, i, False, cache)
        return d.diag, d.reason
