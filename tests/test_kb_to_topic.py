"""知识库条目一键转 Topic 的单元测试。"""

import pytest

from intelnexus.topics import store as topic_store


@pytest.fixture
def topics_file(tmp_path, monkeypatch):
    """把 Topic 存储指向临时文件。"""
    f = tmp_path / "topics.json"
    monkeypatch.setattr(topic_store, "TOPICS_FILE", str(f))
    yield f


def _convert(item):
    # 与 ui/knowledge_base._convert_item_to_topic 相同的导入路径
    from intelnexus.ui.knowledge_base import _convert_item_to_topic
    return _convert_item_to_topic(item)


def _item(title="GPT-5 安全风险分析", tags=None):
    return {
        "id": "kb_1", "type": "search_result", "title": title,
        "url": "https://a.com", "content": "内容", "tags": tags or ["AI"],
        "metadata": {},
    }


class TestConvertItemToTopic:
    def test_creates_topic(self, topics_file):
        topic_id = _convert(_item())
        assert topic_id and topic_id.startswith("topic_")
        kb_topics = [t for t in topic_store.get_all_topics() if t.origin == "kb_item"]
        assert len(kb_topics) == 1
        assert kb_topics[0].search_queries == ["GPT-5 安全风险分析"]
        # 标签并入中文关键词
        assert "AI" in kb_topics[0].keywords_zh
        # 描述走 i18n 词条（不再硬编码中文前缀）
        from intelnexus.ui.i18n import get_text
        assert kb_topics[0].description == get_text("kb_convert_desc").format(
            title="GPT-5 安全风险分析")

    def test_convert_desc_key_in_both_languages(self):
        from intelnexus.ui.i18n import _BRIEFING_EN, _BRIEFING_ZH
        assert "kb_convert_desc" in _BRIEFING_ZH and "kb_convert_desc" in _BRIEFING_EN

    def test_idempotent_when_exists(self, topics_file):
        first = _convert(_item())
        assert first is not None
        # 已存在同类 Topic 时返回 None（UI 显示"已在巡防中"）
        assert _convert(_item()) is None
        kb_topics = [t for t in topic_store.get_all_topics() if t.origin == "kb_item"]
        assert len(kb_topics) == 1

    def test_different_titles_create_distinct_topics(self, topics_file):
        assert _convert(_item("主题A"))
        assert _convert(_item("主题B"))
        kb_topics = [t for t in topic_store.get_all_topics() if t.origin == "kb_item"]
        assert len({t.id for t in kb_topics}) == 2

    def test_empty_title_returns_none(self, topics_file):
        assert _convert(_item(title="  ")) is None


class TestFindByQueryExactMatch:
    """回归：子串包含曾导致短查询误命中、长标题漏报重复建题。"""

    PRESET_NAME = "美欧机构AI应用"

    @pytest.fixture
    def seeded(self, topics_file):
        from intelnexus.topics.registry import Topic
        preset = Topic(
            id="preset_1", name=self.PRESET_NAME, description="",
            search_queries=["AI应用动态"], keywords_zh=["AI应用"],
            keywords_en=["AI application"], origin="preset",
        )
        topic_store._write_topics({preset.id: preset.to_dict()})
        return self.PRESET_NAME

    def test_short_substring_does_not_match(self, seeded):
        """查询 "AI" 是名称子串，但不应命中「美欧机构AI应用」。"""
        assert topic_store.find_by_query("AI") is None

    def test_longer_title_does_not_match(self, seeded):
        """标题比 Topic 名长时不应漏报——旧实现只在「query 是 name 子串」时命中。"""
        assert topic_store.find_by_query("美欧机构AI应用深度报告") is None

    def test_exact_name_matches_normalized(self, seeded):
        """整串相等（忽略首尾空白与大小写）仍应命中。"""
        hit = topic_store.find_by_query("  美欧机构ai应用  ")
        assert hit is not None and hit.id == "preset_1"

    def test_search_queries_and_keywords_match_normalized(self, seeded):
        assert topic_store.find_by_query("ai应用动态".upper()) is not None
        assert topic_store.find_by_query("AI应用") is not None
        assert topic_store.find_by_query("ai application") is not None
        assert topic_store.find_by_query("AI应用动态报告") is None

    @pytest.mark.parametrize("query", ["", "  ", None])
    def test_blank_query_never_matches(self, seeded, query):
        assert topic_store.find_by_query(query) is None

    def test_convert_short_title_is_not_swallowed_by_preset(self, seeded):
        """条目标题 "AI" 不应被预设 Topic 的子串匹配拦下（返回 None）。"""
        assert _convert(_item(title="AI")) is not None

    def test_convert_longer_title_creates_topic(self, seeded):
        """条目标题比预设名长时不应误判为「已在巡防中」。"""
        assert _convert(_item(title="美欧机构AI应用深度报告")) is not None

    def test_convert_exact_preset_name_is_still_rejected(self, seeded):
        """标题与既有 Topic 名整串相等时仍应拦下，避免重复建题。"""
        assert _convert(_item(title=self.PRESET_NAME)) is None
