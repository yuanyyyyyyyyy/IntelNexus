"""用户自助「JSON 接口数据源」：路径解析、抓取适配、配置写入、注册表与探活。"""
import json
from urllib.parse import quote

import pytest

from intelnexus.config import sources as src_store
from intelnexus.core.json_path import extract_json_items, resolve_json_path
from intelnexus.core.search.registry import SearchSourceRegistry
from intelnexus.core.search.sources.user_source import UserSource


@pytest.fixture
def sources_file(tmp_path, monkeypatch):
    path = tmp_path / "sources.json"
    monkeypatch.setattr(src_store, "SOURCES_FILE", str(path))
    return path


@pytest.fixture(autouse=True)
def _allow_test_urls(monkeypatch):
    """单测不依赖外网 DNS：默认放行测试用的 api.example.com（guard 用例自行覆盖）。"""
    from intelnexus.core.security import url_guard
    monkeypatch.setattr(url_guard, "validate_external_url",
                        lambda url, **kw: (True, "ok"))


# ----------------------------------------------------------------------
# 路径解析
# ----------------------------------------------------------------------
def test_resolve_json_path_nested_and_index():
    data = {"data": {"items": [{"title": "A", "meta": {"date": "2026-01-01"}}]}}
    assert resolve_json_path(data, "data.items[0].title") == "A"
    assert resolve_json_path(data, "data.items[0].meta.date") == "2026-01-01"
    assert resolve_json_path(data, "author.name") is None
    assert resolve_json_path(data, "data.items[5]") is None
    # 空路径 / $ 返回整体
    assert resolve_json_path(data, "$") is data
    assert resolve_json_path(data, "$.data") == data["data"]


def test_extract_json_items_root_or_path():
    payload = {"data": {"items": [{"id": 1}]}}
    assert extract_json_items(payload, "data.items") == [{"id": 1}]
    assert extract_json_items(payload, "") is None
    assert extract_json_items([{"id": 1}], "") == [{"id": 1}]
    assert extract_json_items(payload, "data.missing") is None


# ----------------------------------------------------------------------
# 抓取适配
# ----------------------------------------------------------------------
class _FakeResp:
    def __init__(self, payload=None, status=200, content=None, bad_json=False):
        self.status_code = status
        self._payload = payload
        self._bad_json = bad_json
        if content is not None:
            self.content = content
        elif payload is not None:
            self.content = json.dumps(payload).encode("utf-8")
        else:
            self.content = b""
        self.text = self.content.decode("utf-8", errors="replace")

    def json(self):
        if self._bad_json:
            raise ValueError("not json")
        return self._payload


class _FakeSession:
    def __init__(self, resp):
        self.resp = resp
        self.calls = []

    def get(self, url, headers=None, timeout=None, **kw):
        self.calls.append({"url": url, "headers": headers or {}, "timeout": timeout})
        return self.resp


def _user_source(monkeypatch, resp, **overrides):
    cfg = {
        "id": "src_j1", "name": "演练接口",
        "url": "https://api.example.com/search?q={query}",
        "fetch_type": "json_api", "category": "custom", "enabled": True,
        "json_items": "data.items", "json_title": "title",
        "json_url": "link", "json_summary": "summary",
        "json_date": "published_at",
    }
    cfg.update(overrides)
    session = _FakeSession(resp)
    monkeypatch.setattr(
        "intelnexus.core.search.sources.user_source.get_session",
        lambda proxies: session)
    return UserSource(cfg), session


def test_json_api_maps_fields_and_builds_absolute_urls(monkeypatch):
    payload = {"data": {"items": [
        {"title": "AI 安全周报", "link": "/news/1",
         "summary": "本周 AI 安全动态", "published_at": "2026-12-28"},
        {"title": "", "link": "https://other.example.com/2",
         "summary": "", "published_at": ""},
        {"title": "缺链接条目", "summary": "no link"},
    ]}}
    src, session = _user_source(monkeypatch, _FakeResp(payload))
    raw = src._fetch_json_api("AI 安全", 10)
    assert len(raw) == 2
    assert raw[0]["url"] == "https://api.example.com/news/1"
    assert raw[0]["title"] == "AI 安全周报"
    assert raw[0]["description"] == "本周 AI 安全动态"
    assert raw[0]["published_at"] == "2026-12-28"
    # 标题为空时回退到链接
    assert raw[1]["title"] == "https://other.example.com/2"
    call = session.calls[0]
    assert "q=" + quote("AI 安全", safe="") in call["url"]
    assert "Authorization" not in call["headers"]


def test_json_api_sends_optional_bearer_token(monkeypatch):
    payload = {"data": {"items": []}}
    src, session = _user_source(monkeypatch, _FakeResp(payload), json_token="sk-demo")
    src._fetch_json_api("hello", 5)
    assert session.calls[0]["headers"]["Authorization"] == "Bearer sk-demo"


def test_json_api_failures_are_reported_via_last_error(monkeypatch):
    # 非 200
    src, _ = _user_source(monkeypatch, _FakeResp({}, status=503))
    assert src._fetch_json_api("q", 5) == []
    assert "503" in (src.last_error or "")

    # 非 JSON
    src, _ = _user_source(
        monkeypatch, _FakeResp(None, status=200, content=b"<html>", bad_json=True))
    assert src._fetch_json_api("q", 5) == []
    assert "JSON" in (src.last_error or "")

    # 数组路径未匹配
    src, _ = _user_source(monkeypatch, _FakeResp({"data": {"items": {}}}))
    assert src._fetch_json_api("q", 5) == []
    assert "数组" in (src.last_error or "")

    # 响应过大
    big = b"x" * (2 * 1024 * 1024 + 1)
    src, _ = _user_source(monkeypatch, _FakeResp({"a": 1}, content=big))
    assert src._fetch_json_api("q", 5) == []
    assert "过大" in (src.last_error or "")


def test_json_api_requires_query_placeholder_and_skips_http(monkeypatch):
    src, session = _user_source(
        monkeypatch, _FakeResp({"data": {"items": []}}),
        url="https://api.example.com/search?q=fixed")
    assert src._fetch_json_api("q", 5) == []
    assert session.calls == []
    assert "{query}" in (src.last_error or "")


def test_json_api_search_filters_by_relevance(monkeypatch):
    payload = {"data": {"items": [
        {"title": "AI 安全 威胁情报", "link": "https://news.example.com/a",
         "summary": "AI 安全 事件分析"},
        {"title": "天气预报", "link": "https://news.example.com/b",
         "summary": "今日晴"},
    ]}}
    src, _ = _user_source(monkeypatch, _FakeResp(payload))
    out = src.search("AI 安全", max_results=10)
    assert [r["url"] for r in out] == ["https://news.example.com/a"]
    assert out[0]["source"] == "演练接口"


# ----------------------------------------------------------------------
# 配置层
# ----------------------------------------------------------------------
def test_add_json_source_writes_mapping_and_hides_token_when_empty(sources_file):
    assert src_store.add_json_source(
        "演练接口", "https://api.example.com/search?q={query}",
        items="data.items", title="title", url_field="link",
        summary="summary", date="published_at")
    data = src_store.get_all_sources()
    assert data["subscription_sources"] == []
    rec = data["custom_sources"][0]
    assert rec["fetch_type"] == "json_api"
    assert rec["purposes"] == ["search"]
    assert rec["json_items"] == "data.items"
    assert rec["json_url"] == "link"
    assert rec["json_summary"] == "summary"
    assert rec["json_date"] == "published_at"
    assert rec["json_title"] == "title"
    assert "json_token" not in rec


def test_add_json_source_keeps_optional_token(sources_file):
    assert src_store.add_json_source(
        "带令牌", "https://api.example.com/search?q={query}", url_field="link",
        token="sk-secret")
    rec = src_store.get_all_sources()["custom_sources"][0]
    assert rec["json_token"] == "sk-secret"


def test_add_json_source_rejects_bad_inputs_and_duplicates(sources_file):
    assert not src_store.add_json_source("缺占位符", "https://api.example.com/search")
    assert not src_store.add_json_source("", "https://api.example.com/search?q={query}")
    assert not src_store.add_json_source("内网", "http://127.0.0.1/search?q={query}")
    assert src_store.add_json_source("接口", "https://api.example.com/search?q={query}")
    # 同一 URL 模板重复添加被拒
    assert not src_store.add_json_source("接口二", "https://api.example.com/search?q={query}")
    assert len(src_store.get_all_sources()["custom_sources"]) == 1


def test_add_json_source_respects_url_guard(sources_file, monkeypatch):
    from intelnexus.core.security import url_guard
    monkeypatch.setattr(url_guard, "validate_external_url",
                        lambda url: (False, "blocked_internal"))
    assert not src_store.add_json_source("坏接口", "https://api.example.com/search?q={query}")
    assert src_store.get_all_sources()["custom_sources"] == []


def test_registry_builds_user_source_for_json_api(monkeypatch):
    cfg = {"id": "src_j2", "name": "演练接口",
           "url": "https://api.example.com/search?q={query}",
           "fetch_type": "json_api", "category": "custom", "enabled": True,
           "json_items": "data.items", "json_title": "title",
           "json_url": "link", "json_summary": "", "json_date": "",
           "purposes": ["search"]}
    monkeypatch.setattr(src_store, "get_all_sources",
                        lambda: {"subscription_sources": [], "custom_sources": [cfg]})
    reg = SearchSourceRegistry.__new__(SearchSourceRegistry)
    reg._user_sources = []
    reg._load_user_sources()
    assert len(reg._user_sources) == 1
    src = reg._user_sources[0]
    assert isinstance(src, UserSource)
    assert src.fetch_type == "json_api" and src.category == "custom"
    assert src.config["json_url"] == "link"


# ----------------------------------------------------------------------
# 测试按钮（探活）
# ----------------------------------------------------------------------
class _FakeHttpResp:
    status_code = 200

    def __init__(self, payload=None, bad_json=False):
        self._payload = payload
        self._bad_json = bad_json
        self.text = ""

    def json(self):
        if self._bad_json:
            raise ValueError("not json")
        return self._payload


def _patch_http(monkeypatch, resp):
    import intelnexus.core.search as cs
    monkeypatch.setattr(cs, "get_http_proxies", lambda: None)
    monkeypatch.setattr(src_store, "http_get",
                        lambda *a, **kw: resp)


def test_test_source_json_api_success_and_errors(monkeypatch):
    _patch_http(monkeypatch, _FakeHttpResp({"data": {"items": [{"a": 1}, {"a": 2}]}}))
    res = src_store.test_source(
        "https://api.example.com/search?q={query}", "json_api",
        json_cfg={"json_items": "data.items"})
    assert res["success"] is True
    assert "2 条" in res["message"]

    _patch_http(monkeypatch, _FakeHttpResp(bad_json=True))
    bad = src_store.test_source("https://api.example.com/search?q={query}", "json_api",
                                json_cfg={"json_items": "data.items"})
    assert bad["success"] is False and "JSON" in bad["message"]

    _patch_http(monkeypatch, _FakeHttpResp({"data": {}}))
    miss = src_store.test_source("https://api.example.com/search?q={query}", "json_api",
                                 json_cfg={"json_items": "data.items"})
    assert miss["success"] is False and "data.items" in miss["message"]
