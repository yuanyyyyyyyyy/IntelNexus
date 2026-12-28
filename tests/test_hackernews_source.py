"""HackerNews 搜索源测试（现行契约：经共享 Session，输出统一 url 键）。"""
import pytest
from unittest.mock import patch, MagicMock


class TestHackerNewsSource:
    def test_search_normalization(self):
        from intelnexus.core.search.sources.hackernews_source import HackerNewsSource
        mock_resp = MagicMock()
        mock_resp.json.return_value = {
            "hits": [
                {
                    "title": "Show HN: New Security Tool",
                    "url": "https://github.com/tool",
                    "author": "pg",
                    "points": 150,
                    "num_comments": 42,
                    "objectID": "12345"
                }
            ]
        }
        mock_resp.raise_for_status = MagicMock()
        mock_session = MagicMock()
        mock_session.get.return_value = mock_resp
        with patch("intelnexus.core.search.sources.hackernews_source.get_session",
                   return_value=mock_session):
            src = HackerNewsSource()
            results = src.search("security tool")
        assert len(results) == 1
        r = results[0]
        assert r["title"] == "Show HN: New Security Tool"
        assert r["url"] == "https://github.com/tool"
        assert r["source"] == "HackerNews"
        assert "pg" in r["description"]

    def test_story_text_merged_into_description(self):
        """Show HN 帖文正文并入 description（收藏进知识库后即本地内容，原站下线也读得到）。"""
        from intelnexus.core.search.sources.hackernews_source import HackerNewsSource
        mock_resp = MagicMock()
        mock_resp.json.return_value = {
            "hits": [
                {
                    "title": "Show HN: NSED v0.5.1",
                    "url": "https://blog.example/nsed/",
                    "author": "t_peersky",
                    "points": 2,
                    "num_comments": 0,
                    "objectID": "47404043",
                    "story_text": "Most AI agent frameworks give you automation.<p>NSED ships "
                                  "the human-in-the-loop control plane.",
                }
            ]
        }
        mock_resp.raise_for_status = MagicMock()
        mock_session = MagicMock()
        mock_session.get.return_value = mock_resp
        with patch("intelnexus.core.search.sources.hackernews_source.get_session",
                   return_value=mock_session):
            results = HackerNewsSource().search("NSED")
        desc = results[0]["description"]
        assert desc.startswith("Most AI agent frameworks give you automation."), "帖文正文应排在摘要位"
        assert "NSED ships the human-in-the-loop control plane." in desc
        assert "<p>" not in desc and "<" not in desc, "HTML 标签应清洗为纯文本"
        assert "by t_peersky" in desc and "2 points" in desc, "原有元信息保留"

    def test_story_text_is_truncated(self):
        from intelnexus.core.search.sources.hackernews_source import _STORY_TEXT_LIMIT, _clean_story_text
        cleaned = _clean_story_text("x" * (_STORY_TEXT_LIMIT + 100))
        assert len(cleaned) == _STORY_TEXT_LIMIT + 1 and cleaned.endswith("…")

    def test_empty_response(self):
        from intelnexus.core.search.sources.hackernews_source import HackerNewsSource
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"hits": []}
        mock_resp.raise_for_status = MagicMock()
        mock_session = MagicMock()
        mock_session.get.return_value = mock_resp
        with patch("intelnexus.core.search.sources.hackernews_source.get_session",
                   return_value=mock_session):
            src = HackerNewsSource()
            results = src.search("nothing")
        assert results == []
