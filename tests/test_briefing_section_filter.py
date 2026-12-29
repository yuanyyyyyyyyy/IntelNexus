"""关注点→推送板块映射与裁剪行为回归测试（2026-12-28）

映射由生成器实际分组（briefing/config 的 AI_DYNAMIC_CATS / CVE_CATS 等）派生，
界面不暴露、用户不可配置。覆盖：
1. 内置关注点与分组常量一致，ai_data_leak 多归属同时解锁两个板块；
2. 内置关注点裁剪结果正确（网安不被误裁、分类情报详情按需裁剪、公共板块始终保留）；
3. 无归属（自定义/未知）关注点不触发裁剪；
4. 用户历史覆盖文件里的 section 字段不再影响映射。
"""

from intelnexus.briefing import config as briefing_config
from intelnexus.briefing import notifier
from intelnexus.briefing.config import (
    AI_DYNAMIC_CATS,
    BRIEFING_SECTIONS,
    CVE_CATS,
    WATCH_CATEGORIES,
    get_topic_section_map,
)

BRIEFING = (
    "## 简报概览\n概览\n\n"
    "## 今日核心摘要\n摘要\n\n"
    "## TOP3 重点情报\nTOP3\n\n"
    "## 分类情报详情\nAI 类内容\n\n"
    "## 网络安全威胁区\n网安内容\n\n"
    "## 热点趋势分析\n趋势内容\n\n"
    "## 风险提醒\n风险\n"
)

OMIT = "本板块已省略"


def _part(out, sec):
    return out.split(f"## {sec}", 1)[1].split("## ", 1)[0]


class TestDerivedSectionMap:
    def test_map_covers_exactly_builtin_categories(self):
        mapping = get_topic_section_map()
        assert set(mapping) == set(WATCH_CATEGORIES)

    def test_every_mapped_section_is_controllable(self):
        for cid, secs in get_topic_section_map().items():
            assert secs, cid
            for sec in secs:
                assert sec in BRIEFING_SECTIONS, (cid, sec)

    def test_ai_group_maps_to_category_intel(self):
        mapping = get_topic_section_map()
        for cid in AI_DYNAMIC_CATS:
            assert "分类情报详情" in mapping[cid]

    def test_cve_group_maps_to_cyber_threat(self):
        mapping = get_topic_section_map()
        for cid in CVE_CATS:
            assert "网络安全威胁区" in mapping[cid]

    def test_data_leak_belongs_to_both_sections(self):
        assert set(get_topic_section_map()["ai_data_leak"]) == set(BRIEFING_SECTIONS)

    def test_user_override_file_does_not_change_mapping(self, monkeypatch):
        """历史覆盖文件里的 section 字段不再参与映射（防止改错板块把内容裁掉）。"""
        monkeypatch.setattr(briefing_config, "get_all_categories",
                            lambda: {"custom_x": {"name": "X", "section": "网络安全威胁区"}})
        mapping = notifier._get_topic_to_section()
        assert all(isinstance(v, list) for v in mapping.values())
        assert "custom_x" not in mapping
        assert set(mapping) == set(AI_DYNAMIC_CATS) | set(CVE_CATS)


class TestFilterBriefingByInterests:
    def test_all_builtin_interests_keep_all_sections(self):
        out = notifier.filter_briefing_by_interests(BRIEFING, list(WATCH_CATEGORIES))
        assert OMIT not in out
        assert "AI 类内容" in _part(out, "分类情报详情")
        assert "网安内容" in _part(out, "网络安全威胁区")

    def test_only_cyber_interest_keeps_cyber_section(self):
        out = notifier.filter_briefing_by_interests(BRIEFING, ["cyber_vuln"])
        assert "网安内容" in _part(out, "网络安全威胁区")
        assert OMIT not in _part(out, "网络安全威胁区")
        assert OMIT in _part(out, "分类情报详情")

    def test_only_ai_interest_keeps_category_intel_section(self):
        out = notifier.filter_briefing_by_interests(BRIEFING, ["ai_legislation"])
        assert "AI 类内容" in _part(out, "分类情报详情")
        assert OMIT not in _part(out, "分类情报详情")
        assert OMIT in _part(out, "网络安全威胁区")

    def test_data_leak_unlocks_both_sections(self):
        out = notifier.filter_briefing_by_interests(BRIEFING, ["ai_data_leak"])
        assert OMIT not in _part(out, "分类情报详情")
        assert OMIT not in _part(out, "网络安全威胁区")

    def test_non_controllable_sections_always_kept(self):
        out = notifier.filter_briefing_by_interests(BRIEFING, ["cyber_vuln"])
        for sec, body in [("简报概览", "概览"), ("今日核心摘要", "摘要"),
                          ("TOP3 重点情报", "TOP3"), ("热点趋势分析", "趋势内容"),
                          ("风险提醒", "风险")]:
            part = _part(out, sec)
            assert body in part and OMIT not in part

    def test_unmapped_custom_interest_does_not_filter(self):
        out = notifier.filter_briefing_by_interests(BRIEFING, ["custom_x"])
        assert out == BRIEFING

    def test_unmapped_interest_mixed_with_mapped_uses_mapped(self):
        out = notifier.filter_briefing_by_interests(BRIEFING, ["custom_x", "cyber_vuln"])
        assert "网安内容" in _part(out, "网络安全威胁区")
        assert OMIT in _part(out, "分类情报详情")

    def test_empty_interests_returns_unchanged(self):
        assert notifier.filter_briefing_by_interests(BRIEFING, []) == BRIEFING
