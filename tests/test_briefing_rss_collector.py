"""简报采集：RSS 订阅源按 <item> 解析成文章条目（不再把 feed 当网页抓）。

回归背景：旧实现把 RSS 订阅源的 feed URL 交给 scrape_multiple 当普通网页抓，
BeautifulSoup 用 html.parser 把 XML 当 HTML 取文本，只得到频道头信息
（源名 + 频道描述 + 更新时间 + generator），每个源产出一条「源本身」的条目；
收藏进知识库后点「查看」打开的就是原始 feed（/feed/ 地址）。
"""

from unittest.mock import MagicMock, patch

import pytest

from intelnexus.briefing.collector import AIBriefingCollector

RSS_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>CyberScoop</title>
    <link>https://cyberscoop.com/</link>
    <description>CyberScoop - CyberScoop</description>
    <item>
      <title>Exposed servers reveal how AI agents are going after US government</title>
      <link>https://cyberscoop.com/exposed-servers-ai-agents/</link>
      <description>Agents are scanning exposed services.</description>
      <pubDate>Thu, 24 Dec 2026 18:55:23 +0000</pubDate>
    </item>
    <item>
      <title>Second article headline</title>
      <link>https://cyberscoop.com/second-article/</link>
      <description>Second summary text.</description>
    </item>
  </channel>
</rss>
"""

ATOM_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>Atom Feed</title>
  <entry>
    <title>Atom entry title</title>
    <link href="https://example.org/atom-entry"/>
    <summary>Atom entry summary.</summary>
    <published>2026-12-24T18:55:23Z</published>
  </entry>
</feed>
"""

EMPTY_FEED = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>Empty</title><link>https://empty.example/</link></channel></rss>
"""


def _fake_response(content: bytes, status: int = 200):
    resp = MagicMock()
    resp.status_code = status
    resp.content = content
    resp.text = content.decode("utf-8", errors="ignore")
    return resp


class TestFetchRssItems:
    """_fetch_rss_items：每条 <item>/<entry> 产出一条文章条目。"""

    def _call(self, content, limit=5):
        collector = AIBriefingCollector()
        session = MagicMock()
        session.get.return_value = _fake_response(content)
        with patch("intelnexus.core.search.get_session", return_value=session), \
                patch("intelnexus.core.search.get_http_proxies_for", return_value=None):
            return collector._fetch_rss_items(
                {"name": "CyberScoop", "url": "https://cyberscoop.com/feed/",
                 "fetch_type": "rss"}, limit)

    def test_rss_items_become_article_entries(self):
        items = self._call(RSS_XML)
        assert len(items) == 2
        first = items[0]
        assert first["title"] == "Exposed servers reveal how AI agents are going after US government"
        assert first["url"] == "https://cyberscoop.com/exposed-servers-ai-agents/"
        assert first["content"] == "Agents are scanning exposed services."
        assert first["source"] == "CyberScoop"
        assert first["published_at"].startswith("Thu, 24 Dec 2026")
        # 关键回归：不再产出 url=feed 地址的「源本身」条目
        assert all(it["url"] != "https://cyberscoop.com/feed/" for it in items)
        assert all(it["title"] != "CyberScoop" for it in items)

    def test_limit_applies(self):
        items = self._call(RSS_XML, limit=1)
        assert len(items) == 1

    def test_atom_entry_link_href(self):
        items = self._call(ATOM_XML)
        assert len(items) == 1
        assert items[0]["title"] == "Atom entry title"
        assert items[0]["url"] == "https://example.org/atom-entry"
        assert items[0]["content"] == "Atom entry summary."

    def test_empty_feed_returns_no_feed_level_entry(self):
        assert self._call(EMPTY_FEED) == []

    def test_http_error_returns_empty(self):
        collector = AIBriefingCollector()
        session = MagicMock()
        session.get.return_value = _fake_response(b"", status=503)
        with patch("intelnexus.core.search.get_session", return_value=session), \
                patch("intelnexus.core.search.get_http_proxies_for", return_value=None):
            assert collector._fetch_rss_items(
                {"name": "X", "url": "https://x.example/feed/", "fetch_type": "rss"}, 5) == []


class TestCollectForCategoryRouting:
    """collect_for_category：RSS 直采解析；不支持简报的抓取方式跳过。"""

    def test_rss_sources_parsed_and_unsupported_web_skipped(self):
        collector = AIBriefingCollector()
        sources = [
            {"id": "src_rss", "name": "CyberScoop", "url": "https://cyberscoop.com/feed/",
             "fetch_type": "rss", "category": "cyber_vuln", "enabled": True,
             "purposes": ["briefing"]},
            {"id": "src_web", "name": "Security Blog", "url": "https://blog.example/post",
             "fetch_type": "web_engine", "category": "cyber_vuln", "enabled": True,
             "purposes": ["briefing"]},
        ]
        session = MagicMock()
        session.get.return_value = _fake_response(RSS_XML)

        with patch("intelnexus.briefing.collector._resolve_categories",
                   return_value={"cyber_vuln": {"search_queries": []}}), \
                patch("intelnexus.briefing.collector.get_sources_by_category",
                      return_value=sources), \
                patch("intelnexus.briefing.collector.consume_drafts", return_value={}), \
                patch.object(AIBriefingCollector, "_search_by_keywords", return_value=[]), \
                patch("intelnexus.core.search.get_session", return_value=session), \
                patch("intelnexus.core.search.get_http_proxies_for", return_value=None):
            results = collector.collect_for_category("cyber_vuln")

        urls = [r["url"] for r in results]
        assert "https://cyberscoop.com/exposed-servers-ai-agents/" in urls
        assert "https://cyberscoop.com/feed/" not in urls
        assert "https://blog.example/post" not in urls


class TestBriefingDedup:
    """双用途（检索+简报）RSS：本关注点直采源从关键词搜索中排除，不重复抓。"""

    def test_collect_excludes_direct_sources_from_keyword_search(self):
        collector = AIBriefingCollector()
        sources = [{"id": "src_dual", "name": "Dual", "url": "https://example.com/feed.xml",
                    "fetch_type": "rss", "category": "cyber_vuln", "enabled": True,
                    "purposes": ["search", "briefing"]}]
        with patch("intelnexus.briefing.collector._resolve_categories",
                   return_value={"cyber_vuln": {"search_queries": ["q1", "q2"]}}), \
                patch("intelnexus.briefing.collector.get_sources_by_category",
                      return_value=sources), \
                patch("intelnexus.briefing.collector.consume_drafts", return_value={}), \
                patch.object(AIBriefingCollector, "_search_by_keywords",
                             return_value=[]) as mock_search, \
                patch.object(AIBriefingCollector, "_collect_rss_sources",
                             return_value=[]):
            collector.collect_for_category("cyber_vuln")
        assert mock_search.call_args.kwargs["exclude_source_ids"] == {"src_dual"}

    def test_search_by_keywords_passes_exclude_ids_to_registry(self):
        collector = AIBriefingCollector()
        fake_registry = MagicMock()
        fake_registry.collect.return_value = []
        with patch("intelnexus.core.search.registry.get_registry",
                   return_value=fake_registry), \
                patch("intelnexus.briefing.collector.NEWS_API_KEY", return_value=None):
            assert collector._search_by_keywords(
                ["q1"], 10, exclude_source_ids={"src_dual"}) == []
        assert fake_registry.collect.call_args.kwargs["exclude_source_ids"] == {"src_dual"}
        assert fake_registry.collect.call_args.kwargs["mode"] == "all"

    def test_empty_queries_returns_empty_without_registry(self):
        collector = AIBriefingCollector()
        with patch("intelnexus.core.search.registry.get_registry") as mock_get:
            assert collector._search_by_keywords([], 10) == []
        mock_get.assert_not_called()
