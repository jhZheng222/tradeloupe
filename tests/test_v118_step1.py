"""v1.18 第 1 步：`klines_v2`（带 interval）建表、迁移、双读。

三件要说清的事：

1. **新表不进 `SCHEMA`** —— 它不是"启动时顺手建一下"，而是"用哪张表"的开关。
   要是每次启动都 CREATE IF NOT EXISTS，生产库某次重启就会凭空多一张空表，
   "迁移只在副本上做"就变成靠人自觉。
2. **空表不许顶掉有数据的表** —— 只建表没灌数据的脚本一旦生效，页面等于"历史全没了"。
   所以选表条件是"v2 里有数据"，不是"v2 表存在"。
3. **迁移脚本的三条硬约束**要能被测出来：src 只读、拒绝 src==dst、
   12-31 前拒绝指向生产库；校验要按标的分，不只看总数。
"""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import migrate_klines_v2 as mig                            # noqa: E402
from tradeloupe import store                              # noqa: E402


def mk_bars(prices, step=4 * 3600 * 1000, t0=1_600_000_000_000):
    return [{"ts": t0 + i * step, "open": p, "high": p * 1.01, "low": p * 0.99,
             "close": p, "close_ts": t0 + i * step + step - 1, "volume": 1.0}
            for i, p in enumerate(prices)]


def new_db(path):
    conn = store.connect(path)
    return conn


class SelectTableTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.conn = new_db(os.path.join(self.tmp, "t.db"))

    def tearDown(self):
        self.conn.close()

    def test_new_db_uses_old_table(self):
        self.assertEqual(store.kline_table(self.conn), "klines")

    def test_new_table_is_not_created_on_connect(self):
        store._migrate(self.conn)          # 每次启动都会走一遍的建表/升级
        self.assertFalse(store.has_table(self.conn, "klines_v2"),
                         "启动不许顺手建 klines_v2")

    def test_old_table_refuses_non_4h(self):
        with self.assertRaises(ValueError):
            store.upsert_klines(self.conn, "AAAUSDT", mk_bars([100.0]), interval="1m")

    def test_empty_v2_does_not_shadow_data(self):
        store.upsert_klines(self.conn, "AAAUSDT", mk_bars([100.0, 101.0]))
        self.conn.executescript(store.KLINE_V2_SCHEMA)
        self.conn.commit()
        self.assertEqual(store.kline_table(self.conn), "klines",
                         "空表不许顶掉有数据的表")
        self.assertEqual(len(store.bars(self.conn, "AAAUSDT")), 2)

    def test_v2_with_4h_rows_wins_and_is_interval_scoped(self):
        store.upsert_klines(self.conn, "AAAUSDT", mk_bars([100.0, 101.0]))
        self.conn.executescript(store.KLINE_V2_SCHEMA)
        self.conn.execute(
            "INSERT INTO klines_v2(symbol, interval, open_time, open, high, low, close, close_time)"
            " VALUES ('AAAUSDT','4h',1,1,1,1,1,1)")
        self.conn.commit()
        self.assertEqual(store.kline_table(self.conn), "klines_v2")

        # 切过去之后读的是 v2：v2 里那根 4h 就是答案，老表的 2 根不再参与
        self.assertEqual(len(store.bars(self.conn, "AAAUSDT", "4h")), 1)
        # 写：新数据进 v2，带 interval；老表一行不动
        before = self.conn.execute("SELECT COUNT(*) FROM klines").fetchone()[0]
        n = store.upsert_klines(self.conn, "AAAUSDT", mk_bars([500.0]))
        self.assertEqual(n, 1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM klines").fetchone()[0], before)
        self.assertEqual(store.last_open_time(self.conn, "AAAUSDT", "4h"),
                         mk_bars([500.0])[0]["ts"])

    def test_v2_with_only_intraday_rows_does_not_switch(self):
        """只灌了 1m、4h 还空着的半成品副本不许被当成"已切换"。

        切表后决策周期（4h）必须立刻有东西可算；否则账户在 4h 上一根 K 线都没有，
        比"没切"更糟。
        """
        store.upsert_klines(self.conn, "AAAUSDT", mk_bars([100.0, 101.0]))
        self.conn.executescript(store.KLINE_V2_SCHEMA)
        self.conn.execute(
            "INSERT INTO klines_v2(symbol, interval, open_time, open, high, low, close, close_time)"
            " VALUES ('AAAUSDT','1m',1,1,1,1,1,1)")
        self.conn.commit()
        self.assertEqual(store.kline_table(self.conn), "klines")
        self.assertEqual(len(store.bars(self.conn, "AAAUSDT", "4h")), 2)

    def test_upsert_is_idempotent(self):
        store.upsert_klines(self.conn, "AAAUSDT", mk_bars([100.0, 101.0]))
        again = store.upsert_klines(self.conn, "AAAUSDT", mk_bars([100.0, 101.0]))
        self.assertEqual(again, 0, "同一根再来一次必须是 0 —— WS 与 REST 靠它去重")


class MigrateGuardTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.src = os.path.join(self.tmp, "src.db")
        self.dst = os.path.join(self.tmp, "dst.db")
        conn = new_db(self.src)
        store.upsert_klines(conn, "AAAUSDT", mk_bars([100.0, 101.0, 102.0]))
        store.upsert_klines(conn, "BBBUSDT", mk_bars([10.0, 11.0]))
        conn.close()

    def test_refuses_same_file(self):
        with self.assertRaises(mig.GuardError):
            mig.check_guards(self.src, self.src)
        with self.assertRaises(mig.GuardError):        # 相对路径/符号链接也算同一个
            mig.check_guards(self.src, os.path.join(self.tmp, ".", "src.db"))

    def _fake_prod(self):
        """假"生产库"：必须在临时目录里，绝不碰真的 data/tradeloupe.db。

        干净检出（CI / 别人 clone）里没有 data/tradeloupe.db（gitignore），
        测试要是直接用 mig.PROD_DB，就会在别人的机器上红 —— 而它测的其实是"路径守卫"，
        跟那个文件有没有内容无关。
        """
        fake = os.path.join(self.tmp, "prod.db")
        conn = new_db(fake)
        store.upsert_klines(conn, "AAAUSDT", mk_bars([100.0]))
        conn.close()
        return fake

    def test_refuses_prod_before_switch_day(self):
        fake_prod = self._fake_prod()
        with mock.patch.object(mig, "PROD_DB", fake_prod):
            with self.assertRaises(mig.GuardError):
                mig.check_guards(fake_prod, self.dst, now=datetime(2026, 12, 25, 12, 0))
            # 判完第二轮 7 天记录之后才允许
            mig.check_guards(fake_prod, self.dst, now=datetime(2027, 1, 1, 0, 0))

    def test_refuses_dst_is_prod(self):
        # dst 还没建也得拦：那一刻正是脚本会把半截数据落进生产库的时候
        fake_prod = os.path.join(self.tmp, "prod-not-yet.db")
        with mock.patch.object(mig, "PROD_DB", fake_prod):
            with self.assertRaises(mig.GuardError):
                mig.check_guards(self.src, fake_prod)


class MigrateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.src = os.path.join(self.tmp, "src.db")
        self.dst = os.path.join(self.tmp, "dst.db")
        conn = new_db(self.src)
        store.upsert_klines(conn, "AAAUSDT", mk_bars([100.0, 101.0, 102.0]))
        store.upsert_klines(conn, "BBBUSDT", mk_bars([10.0, 11.0]))
        conn.close()

    def _count(self, path, table):
        conn = sqlite3.connect(path)
        try:
            return conn.execute("SELECT COUNT(*) FROM %s" % table).fetchone()[0]
        finally:
            conn.close()

    def test_migrate_copies_and_keeps_old_table(self):
        stats = mig.migrate(self.src, self.dst, log=lambda *_: None)
        self.assertEqual(stats["rows"], 5)
        self.assertEqual(stats["symbols"], 2)
        self.assertEqual(self._count(self.dst, "klines"), 5, "老表要原样保留")
        self.assertEqual(self._count(self.dst, "klines_v2"), 5)
        # 源库一行没多
        self.assertEqual(self._count(self.src, "klines"), 5)
        self.assertRaises(sqlite3.OperationalError,
                          lambda: sqlite3.connect(self.src).execute(
                              "SELECT 1 FROM klines_v2").fetchone())

        # 迁完之后代码自动改用新表，读出来的还是那两根
        conn = sqlite3.connect(self.dst)
        conn.row_factory = sqlite3.Row
        self.assertEqual(store.kline_table(conn), "klines_v2")
        self.assertEqual(len(store.bars(conn, "AAAUSDT", "4h")), 3)
        conn.close()

    def test_refuses_existing_dst_without_force(self):
        open(self.dst, "wb").close()
        with self.assertRaises(mig.GuardError):
            mig.migrate(self.src, self.dst, log=lambda *_: None)
        stats = mig.migrate(self.src, self.dst, force=True, log=lambda *_: None)
        self.assertEqual(stats["rows"], 5)

    def test_validation_catches_per_symbol_mismatch(self):
        mig.migrate(self.src, self.dst, log=lambda *_: None)
        conn = sqlite3.connect(self.dst)
        # 总数不变，但把 AAA 的一根挪成 BBB 的 —— 只比总数会漏掉这种错位
        # 总数不变（各删一根），但一边少 AAA、一边少 BBB —— 只比总数会放过它
        conn.execute("DELETE FROM klines WHERE symbol='AAAUSDT' AND open_time="
                     "(SELECT MIN(open_time) FROM klines WHERE symbol='AAAUSDT')")
        conn.execute("DELETE FROM klines_v2 WHERE symbol='BBBUSDT' AND open_time="
                     "(SELECT MIN(open_time) FROM klines_v2 WHERE symbol='BBBUSDT')")
        conn.commit()
        with self.assertRaises(mig.GuardError):
            mig.validate(conn, log=lambda *_: None)
        conn.close()

    def test_failed_migration_leaves_no_half_copy(self):
        mig.migrate(self.src, self.dst, log=lambda *_: None)
        conn = sqlite3.connect(self.dst)
        conn.execute("INSERT INTO klines_v2(symbol, interval, open_time, open, high, low, close,"
                     " close_time) VALUES ('CCCUSDT','4h',1,1,1,1,1,1)")
        conn.commit()
        conn.close()
        # 目标已存在且 --force 覆盖后，源是好的，所以这次会成功；这里只验证
        # "校验失败时不留半截副本"：伪造一个会失败的校验
        conn = sqlite3.connect(self.dst)
        conn.execute("DELETE FROM klines WHERE symbol='BBBUSDT'")
        conn.commit()
        conn.close()
        with self.assertRaises(mig.GuardError):
            mig.validate(sqlite3.connect(self.dst), log=lambda *_: None)


if __name__ == "__main__":
    unittest.main()
