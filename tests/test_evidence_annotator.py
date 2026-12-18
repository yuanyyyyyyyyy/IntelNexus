"""证据角标注入器测试。"""
import pytest

from intelnexus.analysis.evidence_annotator import annotate_report


class TestEvidenceAnnotator:
    def test_annotate_injects_footnote(self):
        report = "这是一段测试文本，用于验证角标注入功能。"
        evidence = {
            "claims": [{
                "text": "这是一段测试文本，用于验证角标注入功能",
                "confidence": 0.8,
                "is_unsupported": False,
                "evidence": [{"url": "https://example.com/article", "confidence": 0.85}],
            }]
        }
        result = annotate_report(report, evidence)
        assert "<sup>[1]</sup>" in result
        assert "证据参考" in result

    def test_annotate_no_evidence(self):
        report = "没有证据数据"
        result = annotate_report(report, {})
        assert result == "没有证据数据"

    def test_annotate_reference_section(self):
        report = "关键发现：系统存在漏洞。"
        evidence = {
            "claims": [{
                "text": "关键发现：系统存在漏洞",
                "confidence": 0.6,
                "is_unsupported": False,
                "evidence": [{"url": "https://security.com/vuln", "confidence": 0.7}],
            }]
        }
        result = annotate_report(report, evidence)
        assert "## 证据参考" in result
        assert "Security" in result
        assert "查看原文" in result

    def test_annotate_low_confidence_skip(self):
        report = "低置信度内容。"
        evidence = {
            "claims": [{
                "text": "低置信度内容",
                "confidence": 0.3,
                "is_unsupported": False,
                "evidence": [{"url": "https://x.com", "confidence": 0.3}],
            }]
        }
        result = annotate_report(report, evidence)
        assert "<sup>" not in result
        assert result == "低置信度内容。"

    def test_annotate_empty_report(self):
        result = annotate_report("", {"claims": []})
        assert result == ""

    # ---- 2026-12-18 回归：插入点不得越过换行 / 不得插进数字中间 ----

    def _one_claim(self, text: str) -> dict:
        return {"claims": [{
            "text": text,
            "confidence": 0.8,
            "is_unsupported": False,
            "evidence": [{"url": "https://example.com/a", "confidence": 0.9}],
        }]}

    def test_badge_never_lands_on_next_line_start(self):
        # 行尾无句末标点：角标必须落在本行行尾，而不是下一行行首
        report = "来源可信度较高\n- 列表项一\n- 列表项二"
        result = annotate_report(report, self._one_claim("来源可信度较高"))
        assert "来源可信度较高<sup>[1]</sup>\n- 列表项一" in result

    def test_badge_not_before_bullet_line(self):
        report = "数据来源可靠\n• 卡巴斯基将勒索软件定义为恶意软件"
        result = annotate_report(report, self._one_claim("数据来源可靠"))
        assert not result.split("\n")[1].startswith("<sup>")

    def test_badge_not_inside_decimal_number(self):
        # 句中含小数（19.8%）：`.` 不算句末，角标落在整句末尾
        report = "占比达到19.8%的水平。后续内容。"
        result = annotate_report(report, self._one_claim("占比达到19.8%"))
        assert "19.<sup>" not in result
        assert "19.8%" in result
        assert "的水平。<sup>[1]</sup>" in result

    def test_badge_alone_on_line_fixed(self):
        # 角标独占一行的历史病灶：插入点应贴回上一行行尾
        report = "今日共发现：**278 条**新增情报\n★★★★★ 高关注：**2 条**"
        result = annotate_report(report, self._one_claim("今日共发现：**278 条**新增情报"))
        assert "<sup>[1]</sup>" in result.split("\n")[0]
        assert result.split("\n")[1].strip() == "★★★★★ 高关注：**2 条**"
