"""v1.11 起累积的页面契约：资金站 C 位 + 换大脑不穿帮。

两件事钉死：
① 钱要在首屏（顶栏资金条），且所有数字只有一个来源 payload.account；
② 换掉内置策略、改用大脑时，页面不许出现"离场线 — / 还差 Infinity% / 20 根最高 —"这种
   把 Donchian 专有字段硬套上去的文案 —— 用户一眼就会觉得系统是坏的。
"""
from __future__ import annotations

import os
import re
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def page_html():
    with open(os.path.join(ROOT, "web", "template.html"), encoding="utf-8") as fh:
        return fh.read()


class MoneyOnFirstScreenTest(unittest.TestCase):
    """账户五数必须在首屏（topbar 里），不能只躺在中栏卡片里要人往下滚。"""

    def setUp(self):
        self.html = page_html()

    def test_money_strip_exists_with_all_five_numbers(self):
        for el_id in ("money", "topBalance", "topCash", "topPos", "topFloat", "topReal"):
            self.assertIn('id="%s"' % el_id, self.html, "首屏资金条缺 %s" % el_id)

    def test_net_value_says_it_includes_positions(self):
        # 大数字不能孤零零一个 $10,150.99 让人以为全是现金
        self.assertIn("账户净值", self.html)
        self.assertIn("含持仓估值", self.html)

    def test_strip_is_inside_the_header_not_the_middle_column(self):
        head = self.html[self.html.index('<header class="top">'):]
        head = head[:head.index("</header>")]
        for el_id in ("topCash", "topPos", "topFloat", "topReal"):
            self.assertIn('id="%s"' % el_id, head, "%s 必须在 header 里（首屏）" % el_id)

    def test_numbers_come_from_payload_account_only(self):
        # 全页同一数字只从 DATA.account 取一次，页面不各算一遍
        fn = self.html[self.html.index("function renderTop(){"):]
        fn = fn[:fn.index("function renderResult(){")]
        self.assertIn("DATA && DATA.account", fn)
        for field in ("a.cash", "a.positions_value", "a.unrealized_pnl", "a.realized_pnl",
                      "a.equity_now"):
            self.assertIn(field, fn, "顶栏没读 payload.account.%s" % field.split(".")[1])
        # 顶栏自己乘除凑净值 = 两本账
        self.assertNotIn("cash + pos", fn)

    def test_narrow_screen_keeps_money_visible(self):
        css = self.html[:self.html.index("</style>")]
        self.assertRegex(css, r"@media \(max-width:1000px\)\{[\s\S]{0,400}\.money\{")
        block = css[css.index(".money{"):]
        self.assertIn("grid-column:1/-1", block, "资金条要占满整行，窄屏才不会被挤出去")


class BrainModeCopyTest(unittest.TestCase):
    """换大脑之后不许出现 Donchian 专有字段的假话。"""

    def setUp(self):
        self.html = page_html()

    def test_no_bare_exit_line_math(self):
        # 直接拿 exit_line 算百分比就是 Infinity% 的来源
        self.assertNotIn("(d.close-d.exit_line)/d.exit_line", self.html)
        self.assertNotIn("(d.close-d.upper)/d.upper", self.html)

    def test_single_helper_decides_whether_a_line_exists(self):
        self.assertIn("function lineInfo(", self.html)
        self.assertIn("function lineGapPct(", self.html)
        body = self.html[self.html.index("function lineGapPct("):]
        body = body[:body.index("function ", 10)]
        self.assertIn("isFinite(g) ? g : null", body, "算不出来就必须给 null，不能给 Infinity")

    def test_says_out_loud_when_brain_gave_no_stop(self):
        self.assertIn("这套判断没给止损线", self.html)
        self.assertIn("离场听大脑的", self.html)

    def test_holding_position_never_reads_no_buy_signal(self):
        # 持仓中写"这根没有买入信号"是自相矛盾的
        block = self.html[self.html.index("第 3 步"):]
        block = block[:block.index("第 4 步")]
        self.assertIn("已经在持仓里，这根不重复买入", block)

    def test_waiting_symbols_are_named_in_the_banner(self):
        self.assertIn("st.waiting", self.html)
        self.assertIn("的历史行情到位", self.html)


class NoBrokenRenderingTest(unittest.TestCase):
    def test_page_has_no_js_placeholder_tokens(self):
        """模板里漏掉的 ${} 会被原样渲染成字面量 —— 用户看得见。"""
        html = page_html()
        for bad in ("undefined%", "NaN%", "Infinity%"):
            self.assertNotIn(bad, html)

    def test_every_template_string_is_balanced(self):
        """` 数量必须是偶数：多一个少一个整页白屏。"""
        html = page_html()
        script = re.findall(r"<script>(.*?)</script>", html, re.S)[0]
        self.assertEqual(script.count("`") % 2, 0, "模板字符串的 ` 没配对")

    def test_books_row_can_shrink_below_330(self):
        """320 宽的 iPhone SE：`.bookrow` 的 minmax(330px,…) 会把整页撑出 39px 横向滚动。

        minmax 的下限必须能被视口压下去（min(330px,100%)），否则 305 的视口里
        永远有一张 330 的卡伸到屏幕外面。
        """
        html = page_html()
        rule = re.search(r"\.bookrow\{([^}]*)\}", html).group(1)
        self.assertIn("minmax(min(330px,100%),1fr)", rule)
        self.assertNotIn("minmax(330px,1fr)", rule)

    def test_narrow_override_is_last(self):
        """断点块必须按宽度从宽到窄排列：<=400 的块要是排在 <=760 之前，
        760 块里的 repeat(2,1fr) 会反过来盖住它，窄屏修复就失效了。"""
        html = page_html()
        style = re.findall(r"<style>(.*?)</style>", html, re.S)[0]
        self.assertLess(style.index("@media (max-width:760px)"),
                        style.index("@media (max-width:400px)"))
        self.assertGreater(style.index("@media (max-width:400px)"),
                           style.index("@media (max-width:1000px)"))


    def test_focus_risk_cell_never_says_idle_while_holding(self):
        """持仓中还写"无事可做 / 这根没有买入信号"是穿帮：这一拍本来就不该再买。"""
        html = page_html()
        self.assertIn('(has?"持仓中":"无事可做")', html)
        self.assertIn("已经在持仓里，这根不重复买入", html)

    def test_position_line_falls_back_to_position_stop(self):
        """大脑入场时 diag 里没有 low10 —— 此时止损线要读仓位自己的 stop。"""
        html = page_html()
        self.assertRegex(html, r"d\.stop\s*!=\s*null")


    def test_ticks_cards_share_one_line_source(self):
        """同一页不许两个地方各算一条线：焦点卡说 1,462.33、旁边小卡说"没给止损线"。"""
        html = page_html()
        self.assertIn("lineInfo(d).key", html)
        self.assertNotIn("hasPos ? d.exit_line : d.upper", html)
        self.assertIn("lineGapPct(d, key)", html)

    def test_risk_stat_never_says_idle_while_holding(self):
        html = page_html()
        self.assertIn("最近：持仓中，不重复买", html)

    # ---------- v1.15：ZCode 体检剩下的 8 条 ----------

    def test_narrow_header_is_not_sticky(self):
        """390 宽顶栏会折成一整屏（866px），再 sticky 就永远滚不上来。"""
        html = page_html()
        self.assertRegex(html, r"@media \(max-width:1200px\)\{[^}]*header\.top\{position:static\}")
        self.assertIn("header.top{position:sticky", html)      # 宽屏仍然粘顶

    def test_focus_card_says_it_is_not_your_account(self):
        """焦点卡的 10,000 是单标的独立回测，不是账户净值 —— 必须说清。"""
        html = page_html()
        self.assertIn("不是你的账户", html)
        self.assertIn("单独回测", html)
        self.assertNotIn('<div class="k">净值 / 累计</div>', html)

    def test_book_organ_uses_equity_not_final(self):
        """账本器官叫"账户净值"就必须是 equity_now；final 只能作为"假设全卖掉"的注脚。"""
        html = page_html()
        self.assertIn("AC.equity_now != null ? AC.equity_now : AC.final", html)
        self.assertIn("假设此刻全卖掉", html)
        self.assertIn("账户净值 · 含持仓估值（起点", html)

    def test_offline_copy_distinguishes_cache_from_no_data(self):
        html = page_html()
        self.assertIn('st.last_bar_ts ? "离线模式 · 看的是缓存的 K 线"', html)

    def test_first_beat_shows_backend_hint(self):
        """推送式大脑首拍要等 agent 回话：页面要说"大脑思考中"+后端 hint，不是"离线快照"。"""
        html = page_html()
        self.assertIn("WAITING_BACKEND", html)
        self.assertIn("大脑思考中", html)
        self.assertIn("payload.hint", html)
        self.assertIn("算完这里就能增删标的", html)

    def test_modal_has_focus_trap(self):
        html = page_html()
        for fn in ("cfgFocusables", "cfgOpenModal", "cfgCloseModal"):
            self.assertIn("function " + fn, html)
        self.assertIn("document.body.classList.add('modal-open')", html)
        self.assertIn("body.modal-open{overflow:hidden}", html)
        # 关闭要还原焦点，ESC 仍然只是关弹窗
        self.assertIn("back.focus()", html)
        self.assertIn("if(e.key === 'Escape'){ cfgCloseModal(); return; }", html)

    def test_small_text_meets_wcag_aa(self):
        """10.5–11.5px 的小字对比度必须 ≥4.5:1（深底 #0e141c 上 #8b9bb0 ≈ 6.1）。"""
        html = page_html()
        for dead in ("#5f7086", "#63748a", "#556479"):
            self.assertNotIn(dead, html.lower(), "低对比度颜色又回来了：%s" % dead)
        self.assertIn(".ev .t{font-family:var(--mono);font-size:11px;color:#8b9bb0", html)
        self.assertIn(".ins .ic{font-size:10.5px;color:#8b9bb0", html)

    def test_sticky_header_collapses_to_money_only(self):
        """宽屏粘顶不能吃掉半屏：滚过首屏只留资金条，其余行收起。"""
        html = page_html()
        self.assertIn("body.scrolled header.top .brand", html)
        self.assertIn("body.scrolled header.top .topbar2", html)
        self.assertIn("body.scrolled header.top .pickrow", html)
        self.assertIn("classList.toggle('scrolled'", html)
        # 窄屏仍然完全不粘顶
        self.assertRegex(html, r"@media \(max-width:1200px\)\{[^}]*header\.top\{position:static\}")

    def test_banner_names_the_proxy_when_configured(self):
        """配了代理页面要说出来（只说 host:port），不然用户不知道行情从哪出去。"""
        html = page_html()
        self.assertIn("行情经本机代理", html)
        self.assertIn("st.proxy", html)

    def test_hidden_attribute_really_hides(self):
        """离线页曾经顶着一个"实时"胶囊：.pill 的 display 盖掉了 [hidden]。"""
        html = page_html()
        self.assertIn("[hidden]{display:none !important}", html)

    def test_version_pill_matches_current(self):
        html = page_html()
        self.assertIn('id="vertag">v1.22', html)


if __name__ == "__main__":
    unittest.main()
