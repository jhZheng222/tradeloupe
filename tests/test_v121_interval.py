# -*- coding: utf-8 -*-
"""v1.21：决策周期可配（15m/30m/1h/4h）。

这一版最容易漏、漏了最难发现的三处，各一条钉住：

1. **一天几根**：`regime.daily_bars` 以前写死 6（4h）。15m 数据里"只走了 10 根
   （2.5 小时）"的半截日会被当成整天，制度按一个假的一天判 —— 判错方向比判不出来更糟。
2. **用哪张 K 线表**：`kline_table` 以前只认 v2 里"有 4h"。15m 实例的 v2 里只有 15m，
   按老判据退回老表，随后 `upsert_klines(..., "15m")` 直接 ValueError。
3. **账本是哪一本**：周期进 `run_id`，换周期就是换账本 —— 这条错了，旧账会被新周期
   重算出来的数字覆盖，用户看到"钱莫名其妙变了"。
"""
import os
import shutil
import sqlite3
import tempfile
import unittest

import run as run_mod
from tradeloupe import brain, indicators, regime, rules, store
from tradeloupe.strategies import regime_portfolio

STEP = {"15m": 900_000, "30m": 1_800_000, "1h": 3_600_000, "4h": 14_400_000}
T0 = 1_767_225_600_000          # 2026-01-01T00:00:00Z，正好是 UTC 日界


def _make_v2(conn):
    """建 klines_v2（生产库里这一步只由 scripts/migrate_klines_v2.py 做，测试里直接建）。"""
    conn.executescript(store.KLINE_V2_SCHEMA)
    conn.commit()


def _bars(n, interval="4h", t0=T0, start=100.0):
    step = STEP[interval]
    out = []
    for i in range(n):
        px = start + i
        out.append({"ts": t0 + i * step,
                    "open": px, "high": px + 0.5, "low": px - 0.5,
                    "close": px + 0.1, "close_ts": t0 + i * step + step - 1,
                    "volume": 1.0, "quote_volume": px})
    return out


class BarsPerDayTest(unittest.TestCase):
    def test_inferred_from_spacing(self):
        for iv, want in (("15m", 96), ("30m", 48), ("1h", 24), ("4h", 6)):
            self.assertEqual(indicators.bars_per_day(_bars(10, iv)), want, iv)

    def test_falls_back_to_4h_when_too_few_bars(self):
        # 一根 K 线推不出间隔 —— 退回 4h 的 6，而不是 0 或 1
        self.assertEqual(indicators.bars_per_day(_bars(1, "15m")), 6)
        self.assertEqual(indicators.bars_per_day([]), 6)


class DailyBarsTest(unittest.TestCase):
    def test_15m_partial_day_is_not_a_day(self):
        # 一天 96 根 15m。只给 10 根（2.5 小时）：一天都走不完，不许算成一天。
        bars = _bars(10, "15m")
        self.assertEqual(regime.daily_bars(bars), [])

    def test_15m_two_full_days(self):
        bars = _bars(96 * 2, "15m")
        daily = regime.daily_bars(bars)
        self.assertEqual(len(daily), 2)
        self.assertEqual([d["n"] for d in daily], [96, 96])
        # 日线收盘 = 当天最后一根 15m 的收盘
        self.assertAlmostEqual(daily[0]["close"], bars[95]["close"])

    def test_4h_unchanged(self):
        bars = _bars(6 * 3, "4h")
        daily = regime.daily_bars(bars)
        self.assertEqual(len(daily), 3)
        self.assertEqual(daily[0]["n"], 6)

    def test_explicit_bars_per_day_wins(self):
        # 显式传入就不去推（迁移脚本/回测要固定口径时用）
        self.assertEqual(regime.daily_bars(_bars(6, "4h"), 6)[0]["n"], 6)


class RegimeStrategyWarmupTest(unittest.TestCase):
    def test_warmup_scales_with_interval(self):
        for iv, bpd in (("15m", 96), ("1h", 24), ("4h", 6)):
            s = regime_portfolio.RegimePortfolio()
            s.prepare(_bars(bpd * 60, iv))
            self.assertEqual(s.warmup(), 56 * bpd, iv)


class KlineTableTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tl-k121-")
        self.db = os.path.join(self.tmp, "a.db")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_v2_with_only_15m_is_picked(self):
        st = store.Store(self.db)
        _make_v2(st.conn)
        st.upsert_klines("AAAUSDT", _bars(20, "15m"), "15m")
        # 15m 实例：v2 里没有 4h，但**有本周期的数据**，就必须选 v2
        self.assertEqual(store.kline_table(st.conn, "15m"), "klines_v2")
        self.assertEqual(len(st.bars("AAAUSDT", "15m")), 20)
        # 4h 调用方在"v2 里没有 4h"时仍退回老表（空），不会拿别人周期的数据冒充
        st.close()

    def test_15m_write_does_not_raise(self):
        st = store.Store(self.db)
        _make_v2(st.conn)
        n = st.upsert_klines("AAAUSDT", _bars(5, "15m"), "15m")
        self.assertEqual(n, 5)
        self.assertEqual(st.last_open_time("AAAUSDT", "15m"), _bars(5, "15m")[-1]["ts"])
        st.close()


class RunIdIntervalTest(unittest.TestCase):
    def test_interval_changes_run_id(self):
        tmp = tempfile.mkdtemp(prefix="tl-id121-")
        made = []
        try:
            ids = {}
            for iv in ("4h", "15m"):
                db = os.path.join(tmp, "%s.db" % iv)
                st = store.Store(db)
                _make_v2(st.conn)
                st.upsert_klines("AAAUSDT", _bars(80, iv), iv)
                st.close()
                r = run_mod.Runner(db, ["AAAUSDT"], "donchian_atr", "http://127.0.0.1:1",
                                   offline=True, interval=iv, log=lambda *_: None)
                made.append(r)
                ids[iv] = r._config_run_id()
            self.assertNotEqual(ids["4h"], ids["15m"], "换周期必须换账本")
        finally:
            for r in made:
                try:
                    r.store.close()      # Runner 没有 shutdown()，以前这句被 except 吞掉了
                except Exception:
                    pass
            shutil.rmtree(tmp, ignore_errors=True)


class ResolveIntervalTest(unittest.TestCase):
    """`--interval auto`：重启不换账，换周期必须明写。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tl-rs121-")
        self.db = os.path.join(self.tmp, "a.db")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_explicit_choice_is_kept(self):
        for iv in ("15m", "30m", "1h", "4h"):
            self.assertEqual(run_mod.resolve_interval(self.db, iv)[0], iv)

    def test_new_db_gets_short_default(self):
        self.assertEqual(run_mod.resolve_interval(self.db, "auto")[0], "15m")

    def test_old_4h_ledger_is_not_hijacked(self):
        # 老库只有 klmes（4h）：一定要读回 4h，不能悄悄按 15m 起（那会读到 0 根）
        conn = sqlite3.connect(self.db)
        conn.execute("CREATE TABLE klines (symbol TEXT, open_time INTEGER, open REAL,"
                     " high REAL, low REAL, close REAL, close_time INTEGER,"
                     " PRIMARY KEY (symbol, open_time))")
        conn.execute("INSERT INTO klines VALUES ('AAAUSDT', 1, 1, 1, 1, 1, 1)")
        conn.commit()
        conn.close()
        self.assertEqual(run_mod.resolve_interval(self.db, "auto")[0], "4h")

    def test_v2_library_reports_its_own_interval(self):
        st = store.Store(self.db)
        _make_v2(st.conn)
        st.upsert_klines("AAAUSDT", _bars(20, "15m"), "15m")
        st.close()
        self.assertEqual(run_mod.resolve_interval(self.db, "auto")[0], "15m")


class WordingTest(unittest.TestCase):
    """换周期最容易漏的是"数字对了、解说还按 4h 说"（页面/手册/大脑提示词都算脸）。"""

    def test_rules_manual_speaks_the_instance_interval(self):
        v = rules.rules_view(None, "donchian_atr", poll_seconds=5, interval="15m")
        self.assertEqual(v["interval"], "15m")
        self.assertNotIn("4 小时", v["strategy"]["note"])
        self.assertIn("15m", v["strategy"]["note"])
        joined = " ".join("%s %s" % (r["what"], r["when"]) for r in v["pacing"])
        self.assertNotIn("4h", joined)
        self.assertNotIn("4 小时", v["brain"]["we_give"])

    def test_rules_manual_keeps_4h_wording_on_4h(self):
        v = rules.rules_view(None, "donchian_atr", poll_seconds=60, interval="4h")
        self.assertIn("每 4 小时", v["strategy"]["note"])

    def test_brain_context_tells_the_truth_about_timeframe(self):
        # 提示词里那句「4 小时 K 线」是用户可改的文本，不跟着 --interval 变；
        # 换周期时得靠 timeframe_note 明确纠正，不然大脑按 4h 的节奏想 15m 的图。
        def ctx_for(iv):
            bars = {s: _bars(40, iv) for s in ("AAAUSDT",)}
            return brain.build_context(bars["AAAUSDT"][-1]["ts"], bars,
                                       timeframe=iv, timeout_ms=1000)
        self.assertIsNone(ctx_for("4h")["timeframe_note"])
        c = ctx_for("15m")
        self.assertEqual(c["timeframe"], "15m")
        self.assertIn("15m", c["timeframe_note"])


if __name__ == "__main__":
    unittest.main()
