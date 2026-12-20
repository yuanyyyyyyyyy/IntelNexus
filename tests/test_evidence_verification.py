"""P1-3 证据链可核验性回归。

审计背景（报告 INTEL-20260916-001）：结论 1 的 E2 引用
「Expedia 页面标题显示…（来源：Expedia，来源等级：B，支持度：中）」，
但原始证据清单 14 条中没有任何 Expedia URL —— 该证据无法回溯，
却被赋予 B 级可信度。E3 则依赖 4 条不可溯源的 baidu 跳转链接。

要求：证据链中引用的来源若无法在本次原始证据清单中定位，必须显式标注
「未核验」，不得无声地当作已证实证据。
"""

import pytest

from intelnexus.export.report_builder import build_evidence_chain

# 本次检索的原始证据（摘要形式）：出版方为 agoda.com，检索渠道 Agoda/Baidu
RESULTS = [
    {"title": "华尔道夫酒店-华盛顿特区", "url": "https://www.agoda.com/hotel/a.html",
     "publisher": "agoda.com", "source": "Baidu"},
    {"title": "华盛顿酒店预订", "url": "https://hotels.ctrip.com/hotels/1.html",
     "publisher": "hotels.ctrip.com", "source": "Bing"},
]

# 审计报告中的真实证据链片段（含无法核验的 Expedia 引用）
AUDIT_EVIDENCE = """**结论 1**：华尔道夫酒店华盛顿特区在公开预订与旅游渠道中存在可见信息。
- E1：Agoda 页面标题显示相关预订信息（来源：Agoda，来源等级：B，支持度：中）
- E2：Expedia 页面标题显示点评与优惠（来源：Expedia，来源等级：B，支持度：中）
**综合置信度**：中
"""

# LLM 原始输出的形态：板块带标题
AUDIT_LLM_OUTPUT = "## 六、证据链分析\n\n" + AUDIT_EVIDENCE

# 带数据的可信度结构（字段与 search_worker._credibility_data 对齐）
CRED_DATA = {
    "scores": [
        {"name": "agoda.com", "score": 0.82, "reason": "权威预订平台"},
        {"name": "hotels.ctrip.com", "score": 0.35, "reason": "聚合页信息密度低"},
    ],
    "avg_score": 0.585,
    "high_count": 1,
    "low_count": 1,
    "overall_consistency": 0.75,
}

CONFLICTS = [
    {"type": "数值冲突", "description": "价格口径不一致", "severity": 0.6},
]


class TestCitationVerification:
    def test_unverifiable_ascii_citation_flagged(self):
        out = build_evidence_chain(RESULTS, None, None,
                                   {"evidence_chain": AUDIT_EVIDENCE})
        assert "Expedia" in out
        assert "未核验" in out

    def test_verifiable_citation_not_flagged(self):
        out = build_evidence_chain(RESULTS, None, None,
                                   {"evidence_chain": AUDIT_EVIDENCE})
        warning_block = out.split("未核验")[-1]
        assert "Agoda" not in warning_block

    def test_no_warning_when_all_citations_resolve(self):
        evidence = "**结论 1**：x\n- E1：y（来源：Agoda，来源等级：B，支持度：中）\n"
        out = build_evidence_chain(RESULTS, None, None,
                                   {"evidence_chain": evidence})
        assert "未核验" not in out

    def test_cjk_citation_not_falsely_flagged(self):
        """中文品牌名与域名无法自动比对，宁可漏报也不误报。"""
        evidence = "**结论 1**：x\n- E1：y（来源：携程酒店，来源等级：B，支持度：中）\n"
        out = build_evidence_chain(RESULTS, None, None,
                                   {"evidence_chain": evidence})
        assert "未核验" not in out

    def test_no_results_means_no_verification_claim(self):
        """没有原始证据清单时不产生核验结论。"""
        out = build_evidence_chain([], None, None,
                                   {"evidence_chain": AUDIT_EVIDENCE})
        assert "未核验" not in out

    def test_end_to_end_report_surfaces_warning(self):
        from intelnexus.export.report_builder import build_intelligence_report
        out = build_intelligence_report(
            query="q", search_mode="all", model="m",
            llm_output=AUDIT_LLM_OUTPUT, results=RESULTS,
            source_counts={"Baidu": 1, "Bing": 1}, source_stats={},
            scraped={},
        )
        assert "未核验" in out


class TestConsistencyVisibility:
    """跨源一致性指标两路径可见性回归（毕业答辩演示口径）。

    修复背景：统计块此前只在 LLM 未产出证据链的降级路径输出，
    LLM 正常产出时整块消失；且降级路径在 credibility_data 为空时
    提前 return，连带跳过跨源冲突。
    """

    def test_llm_path_shows_programmatic_stats(self):
        """LLM 正常产出证据链时，统计摘要由程序化确定性输出。"""
        out = build_evidence_chain(RESULTS, CRED_DATA, None,
                                   {"evidence_chain": AUDIT_EVIDENCE})
        assert "跨源一致性" in out
        assert "75%" in out
        assert "总体证据强度" in out

    def test_degradation_path_shows_stats(self):
        """降级路径保留统计摘要（行为与历史版本一致）。"""
        out = build_evidence_chain(RESULTS, CRED_DATA, None, {})
        assert "跨源一致性" in out
        assert "### 来源证据详情" in out

    def test_stats_not_duplicated_in_either_path(self):
        """统计块只输出一次，两路径均无重复。"""
        llm_out = build_evidence_chain(RESULTS, CRED_DATA, None,
                                       {"evidence_chain": AUDIT_EVIDENCE})
        deg_out = build_evidence_chain(RESULTS, CRED_DATA, None, {})
        assert llm_out.count("跨源一致性") == 1
        assert deg_out.count("跨源一致性") == 1

    def test_empty_credibility_data_still_shows_conflicts(self):
        """credibility_data 为空时提示文本不阻断跨源冲突展示。"""
        out = build_evidence_chain(RESULTS, None, CONFLICTS, {})
        assert "无可信度评估数据" in out
        assert "跨源冲突" in out
        assert "数值冲突" in out

    def test_llm_path_without_credibility_data_has_no_stats_block(self):
        """LLM 路径下 credibility_data 为空：静默跳过统计，不输出未定义文案。"""
        out = build_evidence_chain(RESULTS, None, None,
                                   {"evidence_chain": AUDIT_EVIDENCE})
        assert "总体证据强度" not in out
        assert "无可信度评估数据" not in out

    def test_llm_path_with_data_keeps_details_out(self):
        """来源证据详情为降级路径专属，不与 LLM 正文重复堆来源。"""
        out = build_evidence_chain(RESULTS, CRED_DATA, None,
                                   {"evidence_chain": AUDIT_EVIDENCE})
        assert "### 来源证据详情" not in out
