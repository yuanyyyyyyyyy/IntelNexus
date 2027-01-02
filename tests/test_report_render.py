"""P2 渲染一致性回归。

审计背景（报告 INTEL-20260916-001）：
- 报告头部输出「分析模式：smart_general」—— 内部模式名未汉化（mode_labels
  只登记了 "smart"，而 resolve_mode 实际返回 "smart_general"）；
- 舆情趋势的 45/40/15 把异址主体（Courtyard Waldorf）的负面观点计入分母，
  报告自己在方法论声明里承认却仍保留比例。
"""

import pytest


class TestModeLabel:
    def test_smart_general_translated(self):
        from intelnexus.export.report_builder import build_report_overview
        out = build_report_overview("q", "smart_general", "m", {"Bing": 1}, 1)
        assert "**分析模式**：智能通用" in out
        assert "smart_general" not in out

    def test_all_mode_translated(self):
        from intelnexus.export.report_builder import build_report_overview
        out = build_report_overview("q", "all", "m", {"Bing": 1}, 1)
        assert "**分析模式**：全部来源" in out

    def test_unknown_mode_falls_back_to_raw_value(self):
        """未登记的模式名必须原样出现，而不是被误映射成「全部来源」。"""
        from intelnexus.export.report_builder import build_report_overview
        out = build_report_overview("q", "some_future_mode", "m", {"Bing": 1}, 1)
        assert "**分析模式**：some_future_mode" in out

    def test_mode_description_covers_smart_general(self):
        from intelnexus.core.search.modes import get_mode_description
        assert "全部来源" != get_mode_description("smart_general")


class TestSentimentProgrammatic:
    """舆情分布已改为程序化统计（analysis.stance），LLM 不再产出百分比。"""

    def test_prompt_no_longer_asks_for_sentiment_percentages(self):
        from intelnexus.core.llm.core import _build_system_prompt
        prompt = _build_system_prompt("q", "all")
        assert "舆情趋势" not in prompt
        assert "正面：[XX]%" not in prompt

    def test_report_does_not_render_llm_invented_percentage(self):
        from intelnexus.export.report_builder import build_intelligence_report
        llm_output = (
            "## 二、核心摘要\n\n事实\n\n"
            "## 六、证据链\n\n结论\n\n"
            "## 八、舆情趋势\n\n正面 45%，中性 40%，负面 15%\n\n"
            "## 九、影响评估\n\n无\n"
        )
        report = build_intelligence_report(
            query="q", search_mode="all", model="m", llm_output=llm_output,
            results=[], source_counts={}, source_stats={},
        )
        section = report.split("## 九、舆情与主题分布")[1].split("## 十、")[0]
        assert "45%" not in section and "40%" not in section and "15%" not in section
        assert "不输出舆情比例" in section
