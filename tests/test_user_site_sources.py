"""用户自助「站内检索域名源」：域名规范化、配置写入、注册表构造与探活。"""
import pytest

from intelnexus.config import sources as src_store
from intelnexus.core.search.registry import SearchSourceRegistry
from intelnexus.core.search.sources.site_scoped_source import SiteScopedSource


@pytest.fixture
def sources_file(tmp_path, monkeypatch):
    path = tmp_path / "sources.json"
    monkeypatch.setattr(src_store, "SOURCES_FILE", str(path))
    return path


@pytest.mark.parametrize("raw, expected", [
    ("zhihu.com", "zhihu.com"),
    ("https://www.zhihu.com/question/1", "zhihu.com"),
    ("WWW.Weibo.com/", "weibo.com"),
    ("sub.domain.co.uk", "sub.domain.co.uk"),
    ("weibo.com:443", ""),
    ("http://user@zhihu.com", ""),
    ("127.0.0.1", ""),
    ("localhost", ""),
    ("8.8.8.8", ""),
    ("知乎", ""),
    ("zhihu", ""),
    ("", ""),
])
def test_normalize_site_domain(raw, expected):
    assert src_store.normalize_site_domain(raw) == expected


def test_add_domain_source_writes_search_only_record(sources_file):
    assert src_store.add_domain_source("知乎", "https://www.zhihu.com/question/1")
    data = src_store.get_all_sources()
    assert data["subscription_sources"] == []
    rec = data["custom_sources"][0]
    assert rec["name"] == "知乎"
    assert rec["url"] == "https://zhihu.com"
    assert rec["fetch_type"] == "site_scoped"
    assert rec["site_domain"] == "zhihu.com"
    assert rec["purposes"] == ["search"]
    assert rec["enabled"] is True


def test_add_domain_source_rejects_invalid_and_duplicate(sources_file):
    assert not src_store.add_domain_source("知乎", "not a domain")
    assert not src_store.add_domain_source("本地", "localhost")
    assert not src_store.add_domain_source("", "zhihu.com")
    assert src_store.add_domain_source("知乎", "zhihu.com")
    # 同一站点的不同写法（www / 整段 URL）视为重复
    assert not src_store.add_domain_source("知乎二", "https://www.zhihu.com/")
    assert len(src_store.get_all_sources()["custom_sources"]) == 1


def test_add_domain_source_respects_url_guard(sources_file, monkeypatch):
    from intelnexus.core.security import url_guard
    monkeypatch.setattr(url_guard, "validate_external_url",
                        lambda url: (False, "blocked_internal"))
    assert not src_store.add_domain_source("坏站", "zhihu.com")
    assert src_store.get_all_sources()["custom_sources"] == []


def test_registry_builds_site_scoped_source(monkeypatch):
    cfg = {"id": "src_1", "name": "知乎", "url": "https://zhihu.com",
           "fetch_type": "site_scoped", "site_domain": "zhihu.com",
           "enabled": True, "purposes": ["search"]}
    monkeypatch.setattr(src_store, "get_all_sources",
                        lambda: {"subscription_sources": [], "custom_sources": [cfg]})
    reg = SearchSourceRegistry.__new__(SearchSourceRegistry)
    reg._user_sources = []
    reg._load_user_sources()
    assert len(reg._user_sources) == 1
    src = reg._user_sources[0]
    assert isinstance(src, SiteScopedSource)
    assert src.name == "知乎" and src.category == "custom"
    assert src.domains == ("zhihu.com",)
    assert src.allowed_hosts == ("zhihu.com",)


def test_registry_skips_disabled_duplicate_name_and_bad_config(monkeypatch):
    good = {"id": "s1", "name": "知乎", "url": "https://zhihu.com",
            "fetch_type": "site_scoped", "site_domain": "zhihu.com", "enabled": True}
    disabled = {"id": "s2", "name": "微博", "url": "https://weibo.com",
                "fetch_type": "site_scoped", "site_domain": "weibo.com", "enabled": False}
    bad = {"id": "s3", "name": "缺域名", "url": "", "fetch_type": "site_scoped",
           "enabled": True}
    monkeypatch.setattr(src_store, "get_all_sources",
                        lambda: {"subscription_sources": [],
                                 "custom_sources": [good, disabled, bad]})
    reg = SearchSourceRegistry.__new__(SearchSourceRegistry)
    reg._user_sources = []
    reg._load_user_sources()
    by_name = {s.name: s for s in reg._user_sources}
    assert set(by_name) == {"知乎", "微博"}   # 缺域名的被跳过并记 warning
    assert by_name["微博"].enabled is False


class _StubBackend:
    def __init__(self, rows):
        self.rows = rows
        self.calls = []

    def is_configured(self):
        return True

    def search(self, query, domain, max_results=10):
        self.calls.append((query, domain, max_results))
        return list(self.rows)


def test_site_scoped_user_source_searches_via_backend(monkeypatch):
    backend = _StubBackend([
        {"title": "数据泄露讨论", "url": "https://www.zhihu.com/question/1",
         "description": "数据泄露 事件分析", "source": "backend"},
        {"title": "站外结果", "url": "https://evil.com/x",
         "description": "数据泄露 无关", "source": "backend"},
    ])
    monkeypatch.setattr("intelnexus.core.search.sitesearch.get_site_search_backend",
                        lambda cfg=None: backend)
    src = SearchSourceRegistry._build_user_source({
        "name": "知乎", "url": "https://zhihu.com",
        "fetch_type": "site_scoped", "site_domain": "zhihu.com", "enabled": True})
    out = src.search("数据泄露", max_results=5)
    assert backend.calls == [("数据泄露", "zhihu.com", 5)]
    assert [r["url"] for r in out] == ["https://www.zhihu.com/question/1"]
    assert out[0]["source"] == "知乎"
    assert src.last_error is None


def test_test_source_delegates_domain_probe(monkeypatch):
    from intelnexus.core.search import sitesearch

    seen = {}

    def _probe(cfg=None, domain=""):
        seen["domain"] = domain
        return {"provider": "bocha", "configured": True, "ok": True,
                "kind": "ok", "latency_ms": 12.4, "message": ""}

    monkeypatch.setattr(sitesearch, "probe_site_search", _probe)
    res = src_store.test_source("https://zhihu.com", "site_scoped")
    assert seen["domain"] == "zhihu.com"
    assert res["success"] is True
    assert "bocha" in res["message"] or "博查" in res["message"]

    monkeypatch.setattr(sitesearch, "probe_site_search",
                        lambda cfg=None, domain="": {"configured": False})
    res2 = src_store.test_source("https://zhihu.com", "site_scoped")
    assert res2["success"] is False
    assert "未配置" in res2["message"]

    monkeypatch.setattr(sitesearch, "probe_site_search",
                        lambda cfg=None, domain="": {
                            "provider": "bocha", "configured": True, "ok": False,
                            "kind": "quota", "latency_ms": 5, "message": "quota exceeded"})
    res3 = src_store.test_source("https://zhihu.com", "site_scoped")
    assert res3["success"] is False
    assert "quota exceeded" in res3["message"]
