"""知识库条目一键转关注点（watch_categories）的单元测试。"""

import pytest

from intelnexus.config import watch_categories as wc


@pytest.fixture
def cat_file(tmp_path, monkeypatch):
    """把关注点覆盖存储指向临时文件；代码默认关注点照常合并。"""
    f = tmp_path / "watch_categories.json"
    monkeypatch.setattr(wc, "WATCH_CATEGORIES_FILE", str(f))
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


def _kb_items():
    """返回从覆盖文件写出的 kb_item 关注点（origin=kb_item）。"""
    return {
        cid: cfg for cid, cfg in wc.get_all_categories().items()
        if isinstance(cfg, dict) and cfg.get("origin") == "kb_item"
    }


class TestConvertItemToCategory:
    def test_creates_category(self, cat_file):
        topic_id = _convert(_item())
        assert topic_id and topic_id.startswith("topic_")
        created = _kb_items()
        assert list(created) == [topic_id]
        cfg = created[topic_id]
        assert cfg["name"] == "GPT-5 安全风险分析"
        assert cfg["search_queries"] == ["GPT-5 安全风险分析"]
        # 标签并入中文关键词
        assert "AI" in cfg["keywords_zh"]
        # 描述走 i18n 词条（不再硬编码中文前缀）
        from intelnexus.ui.i18n import get_text
        assert cfg["description"] == get_text("kb_convert_desc").format(
            title="GPT-5 安全风险分析")
        assert cfg.get("enabled", True) is True

    def test_convert_desc_key_in_both_languages(self):
        from intelnexus.ui.i18n import _BRIEFING_EN, _BRIEFING_ZH
        assert "kb_convert_desc" in _BRIEFING_ZH and "kb_convert_desc" in _BRIEFING_EN

    def test_idempotent_when_exists(self, cat_file):
        first = _convert(_item())
        assert first is not None
        # 已存在同类关注点时返回 None（UI 显示"已在巡防中"）
        assert _convert(_item()) is None
        assert list(_kb_items()) == [first]

    def test_different_titles_create_distinct_categories(self, cat_file):
        a = _convert(_item("主题A"))
        b = _convert(_item("主题B"))
        assert a and b and a != b
        assert set(_kb_items()) == {a, b}

    def test_empty_title_returns_none(self, cat_file):
        assert _convert(_item(title="  ")) is None


class TestFindCategoryByQueryExactMatch:
    """回归：子串包含曾导致短查询误命中、长标题漏报重复建题。"""

    PRESET_NAME = "测试关注点"

    @pytest.fixture
    def seeded(self, cat_file):
        assert wc.add_category("preset_1", {
            "name": self.PRESET_NAME,
            "description": "",
            "search_queries": ["独特查询词动态"],
            "keywords_zh": ["独特关键词"],
            "keywords_en": ["Unique keyword phrase"],
            "origin": "preset",
        })
        return self.PRESET_NAME

    def test_short_substring_does_not_match(self, seeded):
        """查询 "AI" 不是任何关注点的整串匹配，不应命中。"""
        assert wc.find_category_by_query("AI") is None

    def test_longer_title_does_not_match(self, seeded):
        """标题比关注点名长时不应命中——旧实现只在「query 是 name 子串」时命中。"""
        assert wc.find_category_by_query("测试关注点深度报告") is None

    def test_exact_name_matches_normalized(self, seeded):
        """整串相等（忽略首尾空白与大小写）仍应命中。"""
        hit = wc.find_category_by_query("  测试关注点  ")
        assert hit == "preset_1"

    def test_search_queries_and_keywords_match_normalized(self, seeded):
        assert wc.find_category_by_query("独特查询词动态") == "preset_1"
        assert wc.find_category_by_query("独特关键词") == "preset_1"
        assert wc.find_category_by_query("unique keyword phrase".upper()) == "preset_1"
        assert wc.find_category_by_query("独特查询词动态报告") is None

    @pytest.mark.parametrize("query", ["", "  ", None])
    def test_blank_query_never_matches(self, seeded, query):
        assert wc.find_category_by_query(query) is None

    def test_convert_short_title_is_not_swallowed_by_preset(self, seeded):
        """条目标题 "AI" 不应被任何关注点的子串匹配拦下（返回 None）。"""
        assert _convert(_item(title="AI")) is not None

    def test_convert_longer_title_creates_category(self, seeded):
        """条目标题比关注点名长时不应误判为「已在巡防中」。"""
        assert _convert(_item(title="测试关注点深度报告")) is not None

    def test_convert_exact_preset_name_is_still_rejected(self, seeded):
        """标题与既有名称整串相等时仍应拦下，避免重复建关注点。"""
        assert _convert(_item(title=self.PRESET_NAME)) is None
