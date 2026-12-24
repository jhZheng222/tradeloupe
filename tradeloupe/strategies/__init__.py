"""策略注册表：放进 strategies/ 目录、暴露 STRATEGY_CLASS，就自动可用。

换策略 = 加一个文件 + 改一行 --strategy 参数；撮合、统计、页面都不用动。
"""
from __future__ import annotations


import importlib
import os
import pkgutil

_PKG = __name__


def _discover():
    found = {}
    folder = os.path.dirname(__file__)
    for info in pkgutil.iter_modules([folder]):
        if info.name.startswith("_") or info.name == "base":
            continue
        mod = importlib.import_module(f"{_PKG}.{info.name}")
        cls = getattr(mod, "STRATEGY_CLASS", None)
        if cls is None:
            continue
        found[cls.name] = cls
    return found


_REGISTRY = None


def registry():
    global _REGISTRY
    if _REGISTRY is None:
        _REGISTRY = _discover()
    return _REGISTRY


def load(name: str, **params):
    reg = registry()
    if name not in reg:
        raise KeyError(f"没有这个策略：{name}｜可选：{', '.join(sorted(reg))}")
    return reg[name](**params)


def describe_all():
    return [{"name": c.name, "label": c.label, "rules": c.rules, "params": c.params}
            for c in sorted(registry().values(), key=lambda x: x.name)]
