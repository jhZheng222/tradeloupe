"""v1.22「活的运行台」：只出真实事实，动效只由真实事件触发。

逐条钉住 leader seq633 拍的方案（默认暗色、候选条不轮播、只闪真变化），
并用 node 跑 symScanState 的行为（有 node 才跑，没有就跳过）。
"""

import os
import re
import shutil
import subprocess
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TEMPLATE = os.path.join(ROOT, "web", "template.html")


def _tpl():
    with open(TEMPLATE, encoding="utf-8") as fh:
        return fh.read()


def _js_fn(src, header):
    """从模板里抠一个函数（从 header 到配平的右花括号）。"""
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


class ReducerIsTheOnlyDoor(unittest.TestCase):
    """一个写入点、一个渲染点：三个轮询不许再各自 setText 同一件事。"""

    def test_reduce_and_render_exist(self):
        src = _tpl()
        self.assertIn("const VIEW = {", src)
        self.assertIn("function reduceMsg(kind, payload)", src)
        self.assertIn("function renderView(kind)", src)

    def test_pollers_go_through_reducer(self):
        src = _tpl()
        for fn in ("async function pollLight()", "async function pollActivity()"):
            i = src.index(fn)
            j = src.index("\n}\n", i)
            body = src[i:j]
            self.assertIn('reduceMsg("light", j)' if "Light" in fn else 'reduceMsg("activity", a)', body)
            self.assertIn("renderView(", body)
        # loadState 也不许再直接 DATA = payload
        i = src.index("async function loadState()")
        body = src[i:src.index("\n}\n", i)]
        self.assertIn('reduceMsg("state", payload)', body)
        self.assertNotIn("DATA = payload", body)


class CandidateBarStaysQuiet(unittest.TestCase):
    def test_only_watchlist_chips_carry_state(self):
        src = _tpl()
        body = _js_fn(src, "function paintChipStates()")
        # 没选中的目录标的没有"这一拍"，不许挂角标
        self.assertIn("contains('on')", body)
        self.assertIn("remove()", body)

    def test_no_rotation_timer(self):
        src = _tpl()
        # 不做"每 5 秒轮着亮"的假轮播：没有给候选条单独起定时器
        self.assertNotIn("setInterval(paintChipStates", src)
        self.assertNotIn("setInterval(rotateChips", src)


class LogIsTailFivePlusFull(unittest.TestCase):
    def test_tail_keeps_five_rows(self):
        src = _tpl()
        body = _js_fn(src, "function appendEvents(events)")
        self.assertIn("length > 5) list.lastElementChild.remove()", body)
        self.assertIn("length > 200) full.lastElementChild.remove()", body)

    def test_line_number_lives_in_time_cell(self):
        src = _tpl()
        body = _js_fn(src, "function evHtml(e, fresh)")
        # .ev 是三列网格，行号必须是时间格里的一行，不能当第四个格子（会整行错位）
        self.assertIn('<i class="ln">#${e.seq}</i>', body)

    def test_scroll_not_jumped_when_reading_history(self):
        src = _tpl()
        body = _js_fn(src, "function appendEvents(events)")
        self.assertIn("atTop", body)
        self.assertIn("full.scrollTop = atTop ? 0 : keep", body)


class FocusHasEntryAndExit(unittest.TestCase):
    def test_two_columns_present(self):
        src = _tpl()
        self.assertIn("function focusIO(d, has)", src)
        self.assertIn("进场 ENTRY", src)
        self.assertIn("出场 EXIT", src)
        body = _js_fn(src, "function renderFocus()")
        self.assertIn("${fio}", body)

    def test_no_money_math_in_page(self):
        src = _tpl()
        body = _js_fn(src, "function focusIO(d, has)")
        # 页面不算账：净额、花掉、出场价都直接印服务端字段
        self.assertNotIn("* 0.999", body)
        self.assertNotIn("costs.fee", body)
        self.assertIn("closed.net", body)


class SkinIsOptional(unittest.TestCase):
    def test_default_still_dark(self):
        src = _tpl()
        # 默认皮肤是暗色：取不到偏好就 dark，浅色只能靠 ?theme=light 或按钮
        self.assertIn('return localStorage.getItem("tl_theme") || "dark"', src)
        self.assertIn('html[data-theme="light"]{', src)
        self.assertIn('id="themeBtn"', src)

    def test_light_does_not_touch_numbers(self):
        src = _tpl()
        # 浅色段只许换颜色变量，不许改值/改文案
        i = src.index('html[data-theme="light"]{')
        seg = src[i:src.index("}", i)]
        self.assertIn("--bg:", seg)
        self.assertNotIn("px2", seg)
        self.assertNotIn("innerHTML", seg)


class _NodeCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.node = shutil.which("node")

    def run_js(self, code):
        if not self.node:
            self.skipTest("这台机器没有 node，跳过 JS 行为测试")
        tmp = tempfile.mkdtemp(prefix="tl_p122_js_")
        path = os.path.join(tmp, "t.js")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(code)
        out = subprocess.run([self.node, path], capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        return out.stdout.strip()


class ChipStateBehaviour(_NodeCase):
    """symScanState 只读真实字段：持仓 > 被拦 > 信号 > 已评估 > 等数据。"""

    def _harness(self, data, live_status, sym):
        src = _tpl()
        fn = _js_fn(src, "function symScanState(sym)")
        return ("var DATA = %s; var LIVE_STATUS = %s;\n%s\nconsole.log(symScanState(%r).t);"
                % (data, live_status, fn, sym))

    def test_hold_wins(self):
        out = self.run_js(self._harness(
            '{"account":{"last_eval":{"AAA":{"has_position":true,"risk_state":"pass"}}},"symbols":{}}',
            'null', "AAA"))
        self.assertEqual(out, "持仓")

    def test_blocked_before_signal(self):
        out = self.run_js(self._harness(
            '{"account":{"last_eval":{"AAA":{"has_position":false,"risk_state":"blocked","signal":true}}}}',
            'null', "AAA"))
        self.assertEqual(out, "被拦")

    def test_signal_alone(self):
        out = self.run_js(self._harness(
            '{"account":{"last_eval":{"AAA":{"has_position":false,"risk_state":"pass","signal":true}}}}',
            'null', "AAA"))
        self.assertEqual(out, "信号")

    def test_evaluated_flat(self):
        out = self.run_js(self._harness(
            '{"account":{"last_eval":{"AAA":{"has_position":false,"risk_state":"idle","signal":false}}},"symbols":{"AAA":{"last_decision":{"close":1.0}}}}',
            'null', "AAA"))
        self.assertEqual(out, "已评估")

    def test_unknown_symbol_is_waiting(self):
        out = self.run_js(self._harness('{"account":null,"symbols":{}}', 'null', "ZZZ"))
        self.assertEqual(out, "等数据")

    def test_live_position_counts_even_without_state(self):
        out = self.run_js(self._harness(
            '{"account":null,"symbols":{"AAA":{"last_decision":{}}}}',
            '{"positions":{"AAA":{"has_position":true}}}', "AAA"))
        self.assertEqual(out, "持仓")


if __name__ == "__main__":
    unittest.main()
