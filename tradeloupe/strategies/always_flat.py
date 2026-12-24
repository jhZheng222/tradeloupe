"""示例策略：从不交易。

存在的意义不是赚钱，而是证明"插拔"是真的：
把它放进这个目录，不改撮合代码、不改页面，就能跑出一份"零交易"的结果。
"""
from __future__ import annotations


from .base import Decision, Strategy


class AlwaysFlat(Strategy):
    name = "always_flat"
    label = "从不交易（对照组）"
    rules = "永远空仓。用来对照：策略到底有没有跑赢'什么都不做'。"
    scan_note = "每 4 小时扫一次，但本策略永远不动手 —— 扫描结果为 0 才是它该有的样子。"
    params = {}

    def on_bar(self, bars, i, has_position, cache):
        return Decision(reason=f"空仓是默认动作，第 {i} 根不动")


STRATEGY_CLASS = AlwaysFlat
