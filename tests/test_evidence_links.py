"""证据角标 ↔ 证据链面板联动测试。

三个被测契约：
1. build_ref_index：角标编号唯一权威（与 annotate_report 同过滤、同顺序、同计数）
2. transform_badges：显示层转换（存储文本不动，<sup>[n]</sup> → 锚点，代码块内不动）
3. build_claim_entry_html：面板条目锚点 id / 编号芯片 / URL 安全降级
"""
import re

from intelnexus.analysis.evidence_annotator import annotate_report, build_ref_index
from intelnexus.ui.evidence_links import (
    build_claim_entry_html,
    claim_ref_map,
    transform_badges,
)


_DEFAULT_EV = object()


def _claim(text, url="https://example.com/a", conf=0.8, ev_conf=0.85,
           unsupported=False, evidence=_DEFAULT_EV):
    return {
        "text": text,
        "confidence": conf,
        "is_unsupported": unsupported,
        "evidence": [{"url": url, "confidence": ev_conf}]
        if evidence is _DEFAULT_EV else evidence,
    }


def _evidence(claims):
    return {"claims": claims, "coverage": 0.5}


class TestBuildRefIndex:
    """编号唯一权威：过滤、顺序、计数与 annotate_report 完全同口径。"""

    def test_numbering_matches_annotator(self):
        claims = [
            _claim("结论甲引用源A。", url="https://a.com"),
            _claim("结论乙也引用源A。", url="https://a.com"),
            _claim("结论丙引用源B。", url="https://b.com"),
        ]
        report = "结论甲引用源A。结论乙也引用源A。结论丙引用源B。"
        annotated = annotate_report(report, _evidence(claims))
        refs = build_ref_index(_evidence(claims))

        assert [r["no"] for r in refs] == [1, 2]
        assert [r["url"] for r in refs] == ["https://a.com", "https://b.com"]
        assert [r["count"] for r in refs] == [2, 1]
        assert refs[0]["claim_indices"] == [0, 1]
        assert refs[1]["claim_indices"] == [2]
        # 注入器输出与索引同源：<sup>[1]</sup> 出现两次（同源共享编号）
        assert annotated.count("<sup>[1]</sup>") == 2
        assert annotated.count("<sup>[2]</sup>") == 1
        # 证据参考行数与编号数一致
        ref_lines = re.findall(r"^\[(\d+)\] ", annotated, flags=re.M)
        assert ref_lines == ["1", "2"]

    def test_filters_unsupported_low_conf_no_evidence(self):
        claims = [
            _claim("无证据结论。", evidence=[]),
            _claim("低置信结论。", conf=0.4),
            _claim("不支持结论。", unsupported=True),
            _claim("", url="https://a.com"),
            _claim("有效结论。", url="https://a.com"),
        ]
        refs = build_ref_index(_evidence(claims))
        assert len(refs) == 1
        assert refs[0]["claim_indices"] == [4]

    def test_single_evidence_dict_form(self):
        # 兼容 evidence 为单对象形态（非列表）
        claims = [{"text": "单对象形态。", "confidence": 0.8,
                   "is_unsupported": False,
                   "evidence": {"url": "https://a.com", "confidence": 0.9}}]
        refs = build_ref_index(_evidence(claims))
        assert len(refs) == 1 and refs[0]["no"] == 1

    def test_empty_and_none_inputs(self):
        assert build_ref_index(None) == []
        assert build_ref_index({}) == []
        assert build_ref_index({"claims": []}) == []


class TestTransformBadges:
    """显示层转换：只改渲染文本，编号不在索引内/代码块内一律保持原样。"""

    def test_converts_known_refs_to_anchors(self):
        claims = [
            _claim("结论甲引用源A。", url="https://a.com"),
            _claim("结论乙也引用源A。", url="https://a.com"),
        ]
        report = annotate_report("结论甲引用源A。结论乙也引用源A。",
                                 _evidence(claims))
        out = transform_badges(report, _evidence(claims))
        assert '<a class="ev-ref-link" href="#ev-claim-0"' in out
        # 原 <sup>[n]</sup> 均被转换，无裸角标残留
        assert "<sup>[1]</sup>" not in out

    def test_unknown_ref_kept_verbatim(self):
        report = "文本 <sup>[9]</sup> 不在索引内。"
        assert transform_badges(report, _evidence([_claim("有效。")])) == report

    def test_code_block_untouched(self):
        claims = [_claim("有效结论。", url="https://a.com")]
        report = "```\n示例 <sup>[1]</sup>\n``` 正文 <sup>[1]</sup>"
        out = transform_badges(report, _evidence(claims))
        assert "示例 <sup>[1]</sup>" in out      # 围栏代码块内保持原样
        assert '<a class="ev-ref-link" href="#ev-claim-0"' in out  # 正文处转换

    def test_empty_inputs_passthrough(self):
        assert transform_badges("", {"claims": []}) == ""
        report = "文本 <sup>[1]</sup>"
        assert transform_badges(report, None) == report
        assert transform_badges(report, {"claims": []}) == report

    def test_does_not_mutate_stored_text(self):
        claims = [_claim("有效结论。", url="https://a.com")]
        stored = "有效结论。<sup>[1]</sup>"
        out = transform_badges(stored, _evidence(claims))
        assert out != stored and "ev-ref-link" in out
        assert stored == "有效结论。<sup>[1]</sup>"


class TestClaimRefMap:
    def test_maps_annotated_claims_only(self):
        claims = [
            _claim("甲。", url="https://a.com"),
            _claim("乙。", url="https://a.com"),
            _claim("无证据。", evidence=False),
        ]
        m = claim_ref_map(_evidence(claims))
        assert m == {0: 1, 1: 1}


class TestClaimEntryHtml:
    """面板条目：锚点 id 与 transform_badges 的 href 成对；URL 不合法时降级。"""

    def test_supported_entry_with_ref_chip(self):
        claim = _claim("结论甲引用源A。", url="https://a.com")
        html_out = build_claim_entry_html(claim, 3, ref_no=1)
        assert 'id="ev-claim-3"' in html_out
        assert 'class="ev-ref-chip"' in html_out and "[1]" in html_out
        assert 'href="https://a.com"' in html_out
        assert 'target="_blank"' in html_out
        assert "0.85" in html_out

    def test_supported_entry_without_ref_no_chip(self):
        claim = _claim("无角标结论。", url="https://a.com")
        html_out = build_claim_entry_html(claim, 0)
        assert 'id="ev-claim-0"' in html_out
        assert "ev-ref-chip" not in html_out

    def test_unsafe_url_degrades_to_plain_text(self):
        claim = _claim("结论。", url="javascript:alert(1)")
        html_out = build_claim_entry_html(claim, 0)
        assert "<a " not in html_out

    def test_unsupported_entry(self):
        claim = _claim("无支撑结论。", unsupported=True)
        claim["evidence"] = []
        html_out = build_claim_entry_html(claim, 2)
        assert 'id="ev-claim-2"' in html_out
        assert "<a " not in html_out
        # 无直接证据文案（i18n 默认中文）出现
        assert "证据" in html_out or "直接" in html_out

    def test_claim_text_escaped(self):
        claim = _claim('结论<script>alert(1)</script>。', url="https://a.com")
        html_out = build_claim_entry_html(claim, 0)
        assert "<script>" not in html_out
        assert "&lt;script&gt;" in html_out

    def test_claim_text_bold_converted(self):
        claim = _claim("结论**样本不足**。", url="https://a.com")
        html_out = build_claim_entry_html(claim, 0)
        assert "<strong>样本不足</strong>" in html_out
        assert "**" not in html_out


class TestEvidenceAnchorClickFix:
    """角标跳转修复脚本必须存在并覆盖关键动作（2027-01-01 用户实测修复）。

    原生 fragment 导航展开的 Streamlit expander 不在 React 展开状态里，
    内容可见却无法命中点击（点「查看原文」无反应）。脚本需拦截角标点击、
    用 summary 点击让 React 展开、再滚动并加高亮类。
    """

    def test_injected_script_intercepts_badge_click(self):
        from intelnexus.core.ui.styles import _EVIDENCE_ANCHOR_FIX_JS
        js = _EVIDENCE_ANCHOR_FIX_JS
        assert "a.ev-ref-link" in js
        assert "#ev-claim-" in js
        assert "preventDefault()" in js
        assert "closest('details')" in js and "summary" in js
        assert "scrollIntoView" in js
        assert "ev-flash" in js  # replaceState 不刷新 :target，靠类触发高亮

    def test_click_fix_injected_next_to_global_scripts(self):
        import inspect
        from intelnexus.core.ui import styles
        src = inspect.getsource(styles.render_hermes_theme_css)
        assert "_EVIDENCE_ANCHOR_FIX_JS" in src
