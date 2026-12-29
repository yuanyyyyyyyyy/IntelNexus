"""数据源用途标签（搜索 / 简报）与统一 sources.json 两段语义的回归。

覆盖：
- 用途决定段位：含 search → custom_sources（registry 只读这段）；仅 briefing → subscription_sources
- 检索用途的网页模板必须含 {query}
- 去重归一化保留模板 query 串（`?q={query}` 不被吞掉）
- update_source 用途变更跨段迁移（id 不变）；record_test_result 落 last_test
- get_sources_by_category 排除「仅搜索」源（不泄漏进简报抓取）
- test_source 探测模板 URL 前替换 {query}（防假阳性 200）
- 智能路由类别表纳入 custom（否则新检索源在默认模式下搜不到）
"""

import socket

import pytest

from intelnexus.config import sources as src
from intelnexus.core.security import url_guard

PUBLIC_IP = "93.184.216.34"
RSS_URL = "https://example.com/feed.xml"
TEMPLATE_URL = "https://example.com/search?q={query}"


def _fake_addr(ip):
    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    return [(family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, 0))]


@pytest.fixture(autouse=True)
def dns_public(monkeypatch):
    monkeypatch.setattr(url_guard.socket, "getaddrinfo",
                        lambda host, port, proto=None: _fake_addr(PUBLIC_IP))


@pytest.fixture
def files(tmp_path, monkeypatch):
    monkeypatch.setattr(src, "SOURCES_FILE", str(tmp_path / "sources.json"))
    return tmp_path


class TestAddSourcePurposes:

    def test_legacy_rss_default_is_briefing_only_in_subscription(self, files):
        assert src.add_source("rss", "RSS", RSS_URL, "cyber_vuln") is True
        data = src.get_all_sources()
        assert data["custom_sources"] == []
        rec = data["subscription_sources"][0]
        assert rec["purposes"] == ["briefing"]

    def test_legacy_web_default_is_search_only_in_custom(self, files):
        assert src.add_source("web", "W", TEMPLATE_URL, "ai_news") is True
        data = src.get_all_sources()
        assert data["subscription_sources"] == []
        assert data["custom_sources"][0]["purposes"] == ["search"]

    def test_both_purposes_lands_in_custom_sources(self, files):
        assert src.add_source("rss", "R", RSS_URL, "cyber_vuln",
                              purposes=["search", "briefing"]) is True
        data = src.get_all_sources()
        assert data["subscription_sources"] == []
        assert sorted(data["custom_sources"][0]["purposes"]) == ["briefing", "search"]

    def test_rss_with_search_purpose_lands_in_custom_sources(self, files):
        assert src.add_source("rss", "R", RSS_URL, "cyber_vuln",
                              purposes=["search"]) is True
        assert src.get_all_sources()["subscription_sources"] == []
        assert src.get_all_sources()["custom_sources"][0]["purposes"] == ["search"]

    def test_empty_or_invalid_purposes_rejected(self, files):
        assert src.add_source("rss", "R", RSS_URL, "cyber_vuln", purposes=[]) is False
        assert src.add_source("rss", "R", RSS_URL, "cyber_vuln", purposes=["bogus"]) is False
        assert src.get_all_sources()["subscription_sources"] == []

    def test_search_web_template_requires_query_placeholder(self, files):
        assert src.add_source("web", "W", "https://example.com/search", "ai_news",
                              purposes=["search"]) is False
        assert src.add_source("web", "W", "https://example.com/search", "ai_news",
                              purposes=["search", "briefing"]) is False
        assert src.get_all_sources()["custom_sources"] == []

    def test_search_web_template_with_placeholder_accepted(self, files):
        assert src.add_source("web", "W", TEMPLATE_URL, "ai_news",
                              purposes=["search"]) is True
        assert src.get_all_sources()["custom_sources"][0]["url"] == TEMPLATE_URL

    def test_briefing_only_web_rejected_by_capability(self, files):
        # 网页模板不支持简报用途：界面不再给出勾选，数据层也拒绝入库
        assert src.add_source("web", "W", "https://example.com/page", "ai_news",
                              purposes=["briefing"]) is False
        assert src.get_all_sources()["subscription_sources"] == []
        assert src.get_all_sources()["custom_sources"] == []

    def test_briefing_only_rss_does_not_require_query(self, files):
        assert src.add_source("rss", "R", "https://example.com/page", "ai_news",
                              purposes=["briefing"]) is True
        assert src.get_all_sources()["subscription_sources"][0]["purposes"] == ["briefing"]

    def test_onion_gets_requires_proxy_and_auth(self, files):
        assert src.add_source("web", "O", "http://abcd.onion/", "cyber_vuln",
                              fetch_type="onion", purposes=["search"],
                              auth={"type": "basic", "username": "u", "password": "cA=="}) is True
        rec = src.get_all_sources()["custom_sources"][0]
        assert rec["fetch_type"] == "onion"
        assert rec["requires_proxy"] is True
        assert rec["auth"] == {"type": "basic", "username": "u", "password": "cA=="}


class TestDedupTemplateUrls:

    def test_template_query_is_kept_for_dedup(self, files):
        assert src.add_source("web", "A", "https://bing.example.com/search?q={query}",
                              "ai_news", purposes=["search"]) is True
        # 只有 query 不同（lang 参数）的另一个模板不应被当成重复
        assert src.add_source("web", "B", "https://bing.example.com/search?q={query}&lang=zh",
                              "ai_news", purposes=["search"]) is True
        # 无 query 的普通页面也不与模板判重（用 css_list 静态列表源承载普通页面）
        assert src.add_source("web", "C", "https://bing.example.com/search",
                              "ai_news", fetch_type="css_list",
                              purposes=["search"],
                              extra_fields={"css_item": "article"}) is True
        assert len(src.get_all_sources()["custom_sources"]) == 3
        assert src.get_all_sources()["subscription_sources"] == []

    def test_same_template_still_dedups(self, files):
        assert src.add_source("web", "A", TEMPLATE_URL, "ai_news", purposes=["search"]) is True
        assert src.add_source("web", "B", TEMPLATE_URL + "&x=1", "ai_news",
                              purposes=["search"]) is True  # query 串不同 → 不判重
        assert src.add_source("web", "C", TEMPLATE_URL, "ai_news", purposes=["search"]) is False


class TestUpdateSourcePurposes:

    def test_purpose_change_migrates_bucket_keeping_id(self, files):
        assert src.add_source("rss", "A", RSS_URL, "cyber_vuln") is True
        sid = src.get_all_sources()["subscription_sources"][0]["id"]
        assert src.update_source(sid, {"purposes": ["search", "briefing"]}) is True
        data = src.get_all_sources()
        assert data["subscription_sources"] == []
        rec = data["custom_sources"][0]
        assert rec["id"] == sid
        assert sorted(rec["purposes"]) == ["briefing", "search"]

        # 再切回仅简报 → 回到 subscription_sources，id 仍不变
        assert src.update_source(sid, {"purposes": ["briefing"]}) is True
        data = src.get_all_sources()
        assert data["custom_sources"] == []
        assert data["subscription_sources"][0]["id"] == sid

    def test_update_rejects_invalid_purposes(self, files):
        assert src.add_source("rss", "A", RSS_URL, "cyber_vuln") is True
        sid = src.get_all_sources()["subscription_sources"][0]["id"]
        assert src.update_source(sid, {"purposes": []}) is False
        assert src.update_source(sid, {"purposes": ["nope"]}) is False
        assert len(src.get_all_sources()["subscription_sources"]) == 1

    def test_update_rejects_search_web_template_without_placeholder(self, files):
        assert src.add_source("rss", "A", RSS_URL, "cyber_vuln") is True
        sid = src.get_all_sources()["subscription_sources"][0]["id"]
        assert src.update_source(sid, {
            "fetch_type": "web_engine", "url": "https://example.com/search",
            "purposes": ["search"],
        }) is False
        rec = src.get_all_sources()["subscription_sources"][0]
        assert rec["fetch_type"] == "rss" and rec["url"] == RSS_URL

    def test_record_test_result_writes_last_test(self, files):
        assert src.add_source("rss", "A", RSS_URL, "cyber_vuln") is True
        sid = src.get_all_sources()["subscription_sources"][0]["id"]
        assert src.record_test_result(sid, True, 123, "RSS 源可用 (123ms)") is True
        rec = src.get_all_sources()["subscription_sources"][0]
        lt = rec["last_test"]
        assert lt["success"] is True and lt["latency_ms"] == 123
        assert lt["message"] == "RSS 源可用 (123ms)" and lt["ts"]
        # 简报源的 last_test 写入不改变用途与段位
        assert rec["purposes"] == ["briefing"]


class TestPurposeCapabilities:
    """能力矩阵（fetch_type × 用途）：入库校验、更新校验、读取过滤。"""

    def test_web_engine_rejects_briefing(self, files):
        assert src.add_source("web", "W", TEMPLATE_URL, "ai_news",
                              purposes=["search", "briefing"]) is False
        assert src.add_source("web", "W", "https://example.com/page", "ai_news",
                              purposes=["briefing"]) is False
        assert src.get_all_sources()["custom_sources"] == []
        assert src.get_all_sources()["subscription_sources"] == []

    def test_onion_rejects_briefing(self, files):
        assert src.add_source("web", "O", "https://example.com/", "cyber_vuln",
                              fetch_type="onion", purposes=["search", "briefing"]) is False
        assert src.get_all_sources()["custom_sources"] == []

    def test_update_fetch_type_rejects_unsupported_purpose_combo(self, files):
        assert src.add_source("rss", "R", RSS_URL, "cyber_vuln",
                              purposes=["search", "briefing"]) is True
        sid = src.get_all_sources()["custom_sources"][0]["id"]
        assert src.update_source(sid, {"fetch_type": "web_engine"}) is False
        rec = src.get_all_sources()["custom_sources"][0]
        assert rec["fetch_type"] == "rss"
        assert sorted(rec["purposes"]) == ["briefing", "search"]

    def test_update_rejects_adding_briefing_to_onion(self, files):
        assert src.add_source("web", "O", "https://example.com/", "cyber_vuln",
                              fetch_type="onion", purposes=["search"]) is True
        sid = src.get_all_sources()["custom_sources"][0]["id"]
        assert src.update_source(sid, {"purposes": ["search", "briefing"]}) is False
        assert src.get_all_sources()["custom_sources"][0]["purposes"] == ["search"]

    def test_legacy_briefing_web_source_skipped_by_category(self, files):
        import json
        data = {"subscription_sources": [{
            "id": "src_legacy", "name": "LegacyWeb",
            "url": "https://example.com/page", "type": "web",
            "fetch_type": "web_engine", "category": "cyber_vuln",
            "enabled": True, "purposes": ["briefing"],
        }], "custom_sources": []}
        files.joinpath("sources.json").write_text(json.dumps(data), encoding="utf-8")
        assert src.get_sources_by_category("cyber_vuln") == []
        # 只改启停不触碰用途/抓取方式：存量脏数据仍可操作（不被锁死）
        assert src.toggle_source("src_legacy", False) is True


class TestRegistryPurposeLoading:
    """registry 按 purposes 加载用户源（两段都读）、并按 id 排除直采源。"""

    def test_loads_both_buckets_by_purposes(self, files):
        import json
        data = {
            "custom_sources": [
                {"id": "c_brief", "name": "InCustomButBrief",
                 "url": "https://example.com/f.xml", "type": "rss",
                 "fetch_type": "rss", "category": "cyber_vuln",
                 "enabled": True, "purposes": ["briefing"]},
                {"id": "c_search", "name": "CustomSearch", "url": TEMPLATE_URL,
                 "type": "web", "fetch_type": "web_engine", "category": "custom",
                 "enabled": True, "purposes": ["search"]},
            ],
            "subscription_sources": [
                {"id": "s_search", "name": "SubSearch", "url": TEMPLATE_URL,
                 "type": "web", "fetch_type": "web_engine", "category": "custom",
                 "enabled": True, "purposes": ["search"]},
                {"id": "s_brief", "name": "BriefOnly", "url": RSS_URL,
                 "type": "rss", "fetch_type": "rss", "category": "cyber_vuln",
                 "enabled": True, "purposes": ["briefing"]},
            ],
        }
        files.joinpath("sources.json").write_text(json.dumps(data), encoding="utf-8")
        from intelnexus.core.search.registry import SearchSourceRegistry
        reg = SearchSourceRegistry(news_api_key=None, darkweb_advanced=False, tor_port=9150)
        assert {s.source_id for s in reg._user_sources} == {"c_search", "s_search"}

    def test_get_sources_by_mode_excludes_source_ids(self, files):
        import json
        data = {
            "custom_sources": [
                {"id": "src_x", "name": "DualRss", "url": RSS_URL,
                 "type": "rss", "fetch_type": "rss", "category": "custom",
                 "enabled": True, "purposes": ["search", "briefing"]},
            ],
            "subscription_sources": [],
        }
        files.joinpath("sources.json").write_text(json.dumps(data), encoding="utf-8")
        from intelnexus.core.search.registry import SearchSourceRegistry
        reg = SearchSourceRegistry(news_api_key=None, darkweb_advanced=False, tor_port=9150)
        assert any(getattr(s, "source_id", None) == "src_x"
                   for s in reg.get_sources_by_mode("all"))
        names = [getattr(s, "source_id", None)
                 for s in reg.get_sources_by_mode("all", exclude_source_ids={"src_x"})]
        assert "src_x" not in names


class TestBriefingCategoryFilter:

    def test_search_only_source_excluded_from_briefing_categories(self, files):
        assert src.add_source("web", "仅检索", TEMPLATE_URL, "cyber_vuln",
                              purposes=["search"]) is True
        assert src.add_source("rss", "仅简报", RSS_URL, "cyber_vuln",
                              purposes=["briefing"]) is True
        assert src.add_source("rss", "两者", "https://example.com/feed2.xml", "cyber_vuln",
                              purposes=["search", "briefing"]) is True
        names = [s["name"] for s in src.get_sources_by_category("cyber_vuln")]
        assert names == ["仅简报", "两者"]
        assert names == [s["name"] for s in src.get_sources_by_category("cyber_vuln")]

    def test_legacy_bucket_defaults(self, files):
        assert src.source_purposes({"id": "x"}, "custom_sources") == ["search"]
        assert src.source_purposes({"id": "x"}, "subscription_sources") == ["briefing"]
        assert src.source_purposes({"purposes": ["briefing"]}, "custom_sources") == ["briefing"]


class TestTestSourceTemplate:

    def test_query_placeholder_replaced_before_request(self, files, monkeypatch):
        calls = []

        class _Resp:
            status_code = 200
            text = "<html>ok</html>"

        def _stub(url, **kwargs):
            calls.append(url)
            return _Resp()

        monkeypatch.setattr(src, "http_get", _stub)
        monkeypatch.setattr("intelnexus.core.search.get_http_proxies", lambda: None)
        r = src.test_source(TEMPLATE_URL, "web_engine")
        assert r["success"] is True
        assert calls == ["https://example.com/search?q=test"]


class TestSmartRoutingCategories:

    def test_custom_category_in_smart_and_threat_modes(self):
        from intelnexus.core.search.modes import GENERAL_CATEGORIES, get_mode_categories
        assert "custom" in GENERAL_CATEGORIES
        assert "custom" in get_mode_categories("smart_general")
        assert "custom" in get_mode_categories("threat")
        assert "custom" in get_mode_categories("all")


class TestHealthBriefingSection:

    def test_lists_only_briefing_sources(self, files):
        """源健康页「简报订阅源」小节只列仅简报用途的源（含检索用途的不重复）。"""
        src.add_source("rss", "BriefOnly", RSS_URL, "cyber_vuln", purposes=["briefing"])
        src.add_source("web", "SearchOnly", TEMPLATE_URL, "custom", purposes=["search"])
        src.add_source("rss", "Both", "https://example.com/both.xml", "cyber_vuln",
                       purposes=["search", "briefing"])
        from intelnexus.ui import health_dashboard as hd
        assert [s["name"] for s in hd._briefing_only_sources()] == ["BriefOnly"]

    def test_last_test_cell_states(self):
        from intelnexus.ui import health_dashboard as hd
        assert "source_never_tested" not in hd._briefing_last_test_html({})
        assert "status-dot muted" in hd._briefing_last_test_html({})
        ok = hd._briefing_last_test_html({"last_test": {
            "ts": "2026-12-27T10:00:00", "success": True, "latency_ms": 321}})
        assert "status-dot active" in ok and "321ms" in ok
        bad = hd._briefing_last_test_html({"last_test": {
            "ts": "2026-12-27T10:00:00", "success": False, "latency_ms": 0}})
        assert "status-dot error" in bad
