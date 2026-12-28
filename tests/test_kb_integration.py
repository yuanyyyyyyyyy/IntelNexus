"""知识库闭环集成点测试：RAG 注入搜索报告 / 简报 prompt 注入 kb_context。"""

from unittest.mock import patch

from intelnexus.briefing.analyzer import AIBriefingAnalyzer
from intelnexus.briefing.prompts import get_prompt
from intelnexus.core.llm.core import _build_augmented_content


class TestSearchReportKbContext:
    def test_augmented_content_appends_kb_section(self):
        out = _build_augmented_content("正文", kb_context="- 历史收藏条目")
        assert "=== 历史知识库参考" in out
        assert "- 历史收藏条目" in out

    def test_no_kb_context_unchanged(self):
        out = _build_augmented_content("正文", kb_context="")
        assert "历史知识库参考" not in out


class TestBriefingKbContext:
    def test_get_prompt_appends_kb_block(self):
        prompt = get_prompt("top3", search_results="结果", kb_context="- 旧收藏")
        assert "用户历史知识库收藏" in prompt
        assert "- 旧收藏" in prompt
        assert "结果" in prompt

    def test_get_prompt_without_kb_unchanged(self):
        prompt = get_prompt("top3", search_results="结果")
        assert "历史知识库收藏" not in prompt

    def test_run_prompt_forwards_kb_context(self, mock_llm):
        analyzer = AIBriefingAnalyzer(mock_llm)
        analyzer._kb_context = "- 旧收藏上下文"

        captured = {}

        def fake_get_prompt(prompt_name, **kwargs):
            captured.update(kwargs)
            return "生成内容占位"

        with patch("intelnexus.briefing.analyzer.get_prompt", side_effect=fake_get_prompt):
            analyzer._run_prompt(
                "ai_dynamic",
                [{"title": "t", "url": "u", "source": "s"}],
                mock_llm, "system")

        assert captured.get("kb_context") == "- 旧收藏上下文"
        assert captured.get("search_results")


class TestBriefingRecallPerTitle:
    """简报召回按本期标题逐条查询（旧做法：30 条标题拼成一个 query，质心稀释）。"""

    COLLECTED = {
        "ai": [{"title": "标题A", "url": "u1"}, {"title": "标题B", "url": "u2"}, {"title": "  ", "url": "u3"}],
        "cyber": [{"title": "标题A", "url": "u1"}, {"title": " 标题C ", "url": "u4"}],
    }

    def test_queries_are_individual_titles_deduped(self, mock_llm):
        analyzer = AIBriefingAnalyzer(mock_llm)
        captured = {}

        def fake_many(queries, top_k=5, min_similarity=0.45):
            captured["queries"] = list(queries)
            captured["top_k"] = top_k
            return [{"id": "kb_1", "title": "旧收藏", "created_at": "2026-08-01T10:00:00",
                     "type": "note", "kb_similarity": 0.8, "kb_matched_query": "标题A"}]

        with patch("intelnexus.knowledge.retrieval.retrieve_relevant_many", fake_many):
            ctx = analyzer._build_kb_recall_context(self.COLLECTED)

        assert captured["queries"] == ["标题A", "标题B", "标题C"], "应逐条去重，而不是拼接串"
        assert captured["top_k"] == 8
        assert "- 旧收藏（2026-08-01，笔记）" in ctx
        assert "关联本期: 标题A" in ctx
        assert [h["id"] for h in analyzer.kb_hits] == ["kb_1"]

    def test_failure_resets_hits_and_degrades(self, mock_llm):
        analyzer = AIBriefingAnalyzer(mock_llm)
        analyzer._kb_hits = [{"id": "stale"}]
        with patch("intelnexus.knowledge.retrieval.retrieve_relevant_many",
                   side_effect=RuntimeError("encoder down")):
            assert analyzer._build_kb_recall_context(self.COLLECTED) == ""
        assert analyzer.kb_hits == [], "检索失败不能残留上一期的命中"

    def test_no_titles_clears_hits(self, mock_llm):
        analyzer = AIBriefingAnalyzer(mock_llm)
        analyzer._kb_hits = [{"id": "stale"}]
        assert analyzer._build_kb_recall_context({"ai": [{"title": "", "url": "u"}]}) == ""
        assert analyzer.kb_hits == []

    def test_kb_hits_is_a_copy(self, mock_llm):
        analyzer = AIBriefingAnalyzer(mock_llm)
        analyzer._kb_hits = [{"id": "kb_1"}]
        hits = analyzer.kb_hits
        hits.append({"id": "injected"})
        assert len(analyzer.kb_hits) == 1
