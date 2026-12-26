"""制度闸门：把策略按"今天允不允许开新仓"编排起来。只做多、纸面、单仓位。

它不是一个新 edge，是**调度层**。v0.13 实测它的价值在 ETH 上很硬：
dip_buyer 裸跑全期 +5.92%，加了闸门（趋势向下/极端波动不开仓）后 +24.18%，
且 2025（+9.68%、PF 1.69）与 2026（+13.36%、PF 2.14）两段都为正。
BTC 上相反（裸跑 −2.02% → 加闸门 −4.94%），因为 BTC 的 dip 信号大多落在允许开仓的
日子里，闸门只拦掉了几笔本来就赚的 —— 这个差异不藏，页面照实写。

为什么只放一个策略进来：
dip_buyer_atr 是唯一通过 v0.11 验证的（零成本盈亏比 1.29/1.40、样本外两段为正）；
donchian_atr 被证伪（96 组参数 2026 年 0 组正收益、零成本 PF 0.74），放在这里当"对照组"，
由 regime.REGIME_ALLOWED 决定它永远不上场。等第二个 edge 也通过验证，再往 members 里加。

参数沿用 v0.11 验证过的那一组（ma200 / RSI<40 / 持 12 根），不是现场挑的：
`docs/回测-2026-12-24-策略对照.md` 第 4 节有那张"四格三正一平"的表。
"""
from __future__ import annotations

import bisect

from .base import Decision, Strategy
from .. import indicators, regime
from .dip_buyer_atr import DipBuyerATR

DEFAULT_DIP_PARAMS = {"trend_ma": 200, "rsi_entry": 40, "max_bars": 12}

# 制度判据要 56 天（50 日均线 + 5 天斜率）。根数按**数据自己的间隔**换算（v1.21：
# 4h 是 336 根、15m 是 5376 根），推不出来才退回 4h 的 6 根/天。
_REGIME_DAYS = 56
_REGIME_WARMUP_BARS = _REGIME_DAYS * regime.BARS_PER_DAY


class RegimePortfolio(Strategy):
    name = "regime_portfolio"
    label = "制度闸门 + 回调买入"
    rules = ("每个标的按它自己的已收盘日线判市况：趋势向上或横盘才允许开新仓，趋势向下和极端波动一律不开。"
             "允许开仓时，按回调买入的规则等超卖后的收回；持仓后由它自己的止损和离场规则管到底。")
    scan_note = ("每根 K 线两件事：先看今天允许不允许开仓（制度开关，每天只变一次），"
                 "再看回调条件成不成立（均线上方、超卖过、收回前根高点）。")
    params = dict(DEFAULT_DIP_PARAMS)

    def __init__(self, **overrides):
        super().__init__(**overrides)
        dip_kw = {k: self.p[k] for k in DEFAULT_DIP_PARAMS if k in self.p}
        self.members = {"dip_buyer_atr": DipBuyerATR(**dip_kw)}
        self._state_by_i = {}
        # 制度是"市场级"的：全系统统一看一个参考标的（BTC）的已收盘日线，
        # 不按每个标的自己判。理由与 rules 里写的一致，也保证页面那条制度条
        # 和账本实际用的制度是同一件事。None = 单标的场景，就用自己的日线。
        self.ref_bars = None

    def set_reference(self, bars):
        """注入制度参考标的的决策周期序列（通常是 BTC）。返回 self 方便链式调用。"""
        self.ref_bars = bars or None
        return self

    def prepare(self, bars):
        # v1.21：一天几根从数据自己推（4h=6、15m=96），warmup 跟着走
        self._bars_per_day = indicators.bars_per_day(self.ref_bars or bars)
        self._warmup_bars = _REGIME_DAYS * self._bars_per_day
        daily = regime.daily_bars(self.ref_bars or bars, self._bars_per_day)
        states = [regime.classify(daily[:k + 1])["state"] for k in range(len(daily))]
        day_ts = [d["ts"] for d in daily]
        self._state_by_i = {}
        for i, b in enumerate(bars):
            day0 = (b["ts"] // 86_400_000) * 86_400_000
            pos = bisect.bisect_left(day_ts, day0) - 1
            # 用"上一个完整交易日收盘后"判出来的状态，绝不用当天还没走完的数据
            self._state_by_i[i] = states[pos] if pos >= 0 else "unknown"
        caches = {n: s.prepare(bars) for n, s in self.members.items()}
        return {"_owner": None, "caches": caches}

    def warmup(self):
        base = getattr(self, "_warmup_bars", None) or _REGIME_WARMUP_BARS
        return max([base] + [s.warmup() for s in self.members.values()])

    def state_at(self, i):
        return self._state_by_i.get(i, "unknown")

    def on_bar(self, bars, i, has_position, cache):
        state = self.state_at(i)
        allowed = regime.REGIME_ALLOWED[state]
        caches = cache["caches"]

        if has_position:
            owner = cache.get("_owner")
            if owner is None:
                return Decision(reason=f"【{regime.REGIME_TEXT[state]}】持仓中，但不知道是谁开的（不该发生），先不动")
            d = self.members[owner].on_bar(bars, i, True, caches[owner])
            if d.exit:
                cache["_owner"] = None
            d.diag = {**d.diag, "regime": state, "owner": owner}
            return d

        cache["_owner"] = None
        if not allowed:
            return Decision(reason=f"【{regime.REGIME_TEXT[state]}】今天不允许开新仓 —— {regime.REGIME_NOTE[state]}",
                            diag={"regime": state, "allowed": []})

        waits = []
        for name in allowed:
            d = self.members[name].on_bar(bars, i, False, caches[name])
            if d.enter:
                cache["_owner"] = name
                d.reason = f"【{regime.REGIME_TEXT[state]}】{d.reason}"
                d.diag = {**d.diag, "regime": state, "owner": name}
                return d
            waits.append(f"{name}:{d.reason}")
        return Decision(reason=f"【{regime.REGIME_TEXT[state]}】" + "；".join(waits),
                        diag={"regime": state, "allowed": list(allowed)})


STRATEGY_CLASS = RegimePortfolio
