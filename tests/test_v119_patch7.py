"""v1.19 patch7：ZCode 复检 patch6 的 3 个边界问题。

1. P2 `web/template.html` 的 `pollActivity` 用持久化快照 `a.scan.new_bars > 0` 判断
   "这一轮要不要拉全量账本"。4h 收盘后整个 60 秒心跳周期里它都 >0，于是没有新事件也
   每 2 秒拉一次 1.29MB `/api/state`。改成只看这一轮真收到的 `a.events`
   （判定抽成纯函数 `activityWantsState`，下面用 node 跑行为测试）。
2. P3 `store.brain_decision_at` 的 `LIMIT 32` < `max_symbols` 上限 50：前 32 条全是
   被拒、第 33 条才合法时会误判"没有判断"。改成读这一拍全部行、找到就停。
3. P3 `paintMoney({})` 会把"空仓，没有浮动盈亏"写到其实有仓位的页面上：
   空响应/缺关键字段直接返回（同样用 node 跑行为测试）。
"""

import os
import re
import shutil
import subprocess
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TEMPLATE = os.path.join(ROOT, "web", "template.html")


def _template_src():
    with open(TEMPLATE, encoding="utf-8") as fh:
        return fh.read()


def _js_block(src, header):
    """从模板里抠出一段 JS：从 header 开头到配平的右花括号。"""
    i = src.index(header)
    j = src.index("{", i)
    depth = 0
    for k in range(j, len(src)):
        if src[k] == "{":
            depth += 1
        elif src[k] == "}":
            depth -= 1
            if depth == 0:
                return src[i:k + 1]
    raise AssertionError("没找到配平的花括号：%s" % header)


class _NodeCase(unittest.TestCase):
    """跑一段 JS：有 node 就跑，没有就跳过（不能让测试在有/没有 node 的机器上失败）。"""

    @classmethod
    def setUpClass(cls):
        cls.node = shutil.which("node")

    def run_js(self, code):
        if not self.node:
            self.skipTest("这台机器没有 node，跳过 JS 行为测试")
        tmp = tempfile.mkdtemp(prefix="tl_p7_js_")
        path = os.path.join(tmp, "t.js")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(code)
        out = subprocess.run([self.node, path], capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        return out.stdout.strip()


class ActivityWantsState(_NodeCase):
    """P2 的行为测试：这一轮没有新事件时，旧的 scan.new_bars 不许触发拉全量。"""

    def _harness(self, body):
        src = _template_src()
        kinds = re.search(r"const STATE_KINDS = \[[^\]]*\];", src).group(0)
        fn = _js_block(src, "function activityWantsState")
        return "%s\n%s\n%s\n" % (kinds, fn, body)

    def test_stale_scan_new_bars_does_not_trigger(self):
        out = self.run_js(self._harness("""
// 4h 收盘那一刻之后的一整个心跳周期：scan.new_bars 仍是 1，但这一轮没有新事件
const a = {cycles: 7, scan: {new_bars: 1, bars: 10}, events: []};
const r = activityWantsState(a, 7);
console.log(JSON.stringify(r));
"""))
        self.assertIn('"want":false', out)
        self.assertIn('"newBars":false', out)

    def test_real_bar_event_triggers(self):
        out = self.run_js(self._harness("""
const a = {cycles: 7, scan: {new_bars: 0}, events: [{kind: "bar"}]};
console.log(JSON.stringify(activityWantsState(a, 7)));
"""))
        self.assertIn('"want":true', out)
        self.assertIn('"newBars":true', out)

    def test_normal_event_triggers_without_new_bars(self):
        out = self.run_js(self._harness("""
const a = {cycles: 7, scan: {new_bars: 0}, events: [{kind: "fill"}]};
console.log(JSON.stringify(activityWantsState(a, 7)));
"""))
        self.assertIn('"want":true', out)
        self.assertIn('"newBars":false', out)

    def test_cycles_advance_triggers(self):
        out = self.run_js(self._harness("""
const a = {cycles: 8, scan: {new_bars: 0}, events: []};
console.log(JSON.stringify(activityWantsState(a, 7)));
"""))
        self.assertIn('"advanced":true', out)
        self.assertIn('"want":true', out)

    def test_first_poll_does_not_count_as_advance(self):
        out = self.run_js(self._harness("""
const a = {cycles: 8, events: []};
console.log(JSON.stringify(activityWantsState(a, null)));
"""))
        self.assertIn('"advanced":false', out)
        self.assertIn('"want":false', out)

    def test_unknown_kind_alone_does_not_trigger(self):
        out = self.run_js(self._harness("""
const a = {cycles: 7, events: [{kind: "log"}]};
console.log(JSON.stringify(activityWantsState(a, 7)));
"""))
        self.assertIn('"want":false', out)

    def test_poll_activity_no_longer_reads_scan_snapshot(self):
        src = _template_src()
        body = _js_block(src, "async function pollActivity")
        self.assertIn("activityWantsState(", body)
        self.assertNotIn("scan.new_bars", body)
        # 判定函数本身也不许读快照
        fn = _js_block(src, "function activityWantsState")
        self.assertNotIn("scan.new_bars", fn)


class PaintMoneyGuard(_NodeCase):
    """P3：`paintMoney({})` 不许把"空仓"写到有仓位的页面上。"""

    def _harness(self, body):
        src = _template_src()
        fn = _js_block(src, "function paintMoney")
        stubs = """
const CALLS = [];
function setText(id, v){ CALLS.push([id, v]); }
function px2(v){ return String(v); }
function signedMoney(v){ return String(v); }
function moneyTone(){}
const document = {getElementById: () => ({})};
"""
        return "%s\n%s\n%s\nconsole.log(JSON.stringify(CALLS));\n" % (stubs, fn, body)

    def test_empty_object_touches_nothing(self):
        out = self.run_js(self._harness("paintMoney({});"))
        self.assertEqual(out, "[]")

    def test_null_touches_nothing(self):
        out = self.run_js(self._harness("paintMoney(null);"))
        self.assertEqual(out, "[]")

    def test_light_without_money_field_touches_nothing(self):
        # /api/light 降级（没有 money 字段）→ paintLight 传 {}
        out = self.run_js(self._harness("const j = {live: {}}; paintMoney(j.money || {});"))
        self.assertEqual(out, "[]")

    def test_positions_present_still_paints(self):
        out = self.run_js(self._harness("paintMoney({positions: 2, unrealized: 1.5});"))
        self.assertIn("topFloatNote", out)
        self.assertIn("2 个标的在手上", out)

    def test_zero_positions_says_flat(self):
        out = self.run_js(self._harness("paintMoney({positions: 0, unrealized: 0});"))
        self.assertIn("空仓，没有浮动盈亏", out)


class DecisionAtBeyondOldLimit(unittest.TestCase):
    """P3：`LIMIT 32` 那段的一致性（行为测试在 patch6 里，这里守源码不再写死小 LIMIT）。"""

    def test_no_hard_limit_smaller_than_max_symbols(self):
        with open(os.path.join(ROOT, "tradeloupe", "store.py"), encoding="utf-8") as fh:
            src = fh.read()
        seg = src[src.index("def brain_decision_at"):]
        seg = seg[:seg.index("\ndef ", 10)]
        # 只看真 SQL（docstring 里提到旧写法不算）
        sql = re.findall(r'"(SELECT[^"]*)"', seg)
        self.assertTrue(sql)
        for one in sql:
            m = re.search(r"LIMIT\s+(\d+)", one)
            if m:
                self.assertGreaterEqual(int(m.group(1)), 50)   # policy 的 max_symbols 上限
        self.assertIn("__tl_reject__", seg)


if __name__ == "__main__":
    unittest.main()
