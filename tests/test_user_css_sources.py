"""用户自助「网页列表 CSS 选择器数据源」：抽取 / 探测 / 抓取 / 配置 / 探活 / 预览。"""
from urllib.parse import quote

import pytest

from intelnexus.config import source_preview as preview_mod
from intelnexus.config import sources as src_store
from intelnexus.core.html_list import detect_list_candidates, extract_css_items
from intelnexus.core.search.registry import SearchSourceRegistry
from intelnexus.core.search.sources.user_source import UserSource

SAMPLE_HTML = """<html><body>
<nav><a href="/home">首页导航链接</a><a href="/about">关于我们页面</a>
<a href="/contact">联系我们页面</a></nav>
<div class="news-list">
  <article class="item"><h2><a href="/n/1">人工智能新进展：模型能力提升</a></h2>
    <p class="summary">本周模型发布汇总</p><span class="date">2026-01-01</span></article>
  <article class="item"><h2><a href="https://other.example.com/n/2">安全周报：漏洞汇总</a></h2>
    <p class="summary">安全动态</p><span class="date">2026-01-02</span></article>
  <article class="item"><h2><a href="/n/3">开源项目推荐与评测</a></h2>
    <p class="summary">开源动态</p><span class="date">2026-01-03</span></article>
  <article class="item"><h2><a href="/n/4">第四条新闻标题也很完整</a></h2>
    <p class="summary">更多</p><span class="date">2026-01-04</span></article>
</div></body></html>"""


@pytest.fixture
def sources_file(tmp_path, monkeypatch):
    path = tmp_path / "sources.json"
    monkeypatch.setattr(src_store, "SOURCES_FILE", str(path))
    return path


@pytest.fixture(autouse=True)
def _allow_test_urls(monkeypatch):
    from intelnexus.core.security import url_guard
    monkeypatch.setattr(url_guard, "validate_external_url",
                        lambda url, **kw: (True, "ok"))


# ----------------------------------------------------------------------
# HTML 抽取
# ----------------------------------------------------------------------
def test_extract_css_items_relative_urls_and_fields():
    items = extract_css_items(
        SAMPLE_HTML, "https://example.com/list", item="article.item",
        title="h2 a", summary=".summary", date=".date", max_items=3)
    assert len(items) == 3
    assert items[0]["url"] == "https://example.com/n/1"
    assert items[0]["title"].startswith("人工智能新进展")
    assert items[0]["description"] == "本周模型发布汇总"
    assert items[0]["published_at"] == "2026-01-01"
    assert items[1]["url"] == "https://other.example.com/n/2"


def test_extract_css_items_default_selectors_and_skips_bad_links():
    html = """<div class="l">
      <div class="c"><a href="/a">第一条有效标题</a></div>
      <div class="c"><a href="#top">锚点链接不要</a></div>
      <div class="c"><a href="javascript:void(0)">脚本链接不要</a></div>
      <div class="c"><span>没有链接</span></div>
      <div class="c"><a href="/b">第二条有效标题</a></div>
    </div>"""
    items = extract_css_items(html, "https://example.com/", item="div.c")
    assert [i["url"] for i in items] == ["https://example.com/a", "https://example.com/b"]
    assert items[0]["title"] == "第一条有效标题"


def test_extract_css_items_bad_selector_or_empty():
    assert extract_css_items(SAMPLE_HTML, "", item="") == []
    assert extract_css_items("", "", item="article.item") == []
    assert extract_css_items(SAMPLE_HTML, "", item="article[") == []


# ----------------------------------------------------------------------
# 自动探测
# ----------------------------------------------------------------------
def test_detect_list_candidates_finds_content_list_and_skips_nav():
    cands = detect_list_candidates(SAMPLE_HTML, "https://example.com/list")
    assert cands, "应探测到新闻列表"
    top = cands[0]
    assert top["selector"] == "article.item"
    assert top["count"] == 4
    assert top["samples"][0]["url"] == "https://example.com/n/1"
    assert len(top["samples"]) == 3
    # 导航栏（3 个链接的 nav）不应排在内容列表之前
    assert all(c["selector"] != "nav" for c in cands)
    # 探测到的选择器可直接用于抽取
    got = extract_css_items(
        SAMPLE_HTML, "https://example.com/list", item=top["selector"],
        title=top["title_selector"], link=top["link_selector"])
    assert len(got) == 4


def test_detect_list_candidates_no_list_returns_empty():
    assert detect_list_candidates("<html><body><p>一</p><p>二</p></body></html>") == []
    assert detect_list_candidates("") == []


# ----------------------------------------------------------------------
# 抓取适配
# ----------------------------------------------------------------------
class _FakeResp:
    def __init__(self, text="", status=200):
        self.status_code = status
        self.text = text
        self.content = text.encode("utf-8")


class _FakeSession:
    def __init__(self, resp):
        self.resp = resp
        self.calls = []

    def get(self, url, headers=None, timeout=None, **kw):
        self.calls.append({"url": url, "headers": headers or {}})
        return self.resp


def _user_source(monkeypatch, resp, **overrides):
    cfg = {
        "id": "src_c1", "name": "新闻列表",
        "url": "https://example.com/list",
        "fetch_type": "css_list", "category": "custom", "enabled": True,
        "css_item": "article.item", "css_title": "h2 a",
        "css_link": "", "css_summary": ".summary", "css_date": ".date",
    }
    cfg.update(overrides)
    session = _FakeSession(resp)
    monkeypatch.setattr(
        "intelnexus.core.search.sources.user_source.get_session",
        lambda proxies: session)
    return UserSource(cfg), session


def test_css_list_fetch_static_page_and_template(monkeypatch):
    src, session = _user_source(monkeypatch, _FakeResp(SAMPLE_HTML))
    raw = src._fetch_css_list("AI", 10)
    assert len(raw) == 4
    assert session.calls[0]["url"] == "https://example.com/list"
    assert raw[0]["source"] == "新闻列表"

    src2, session2 = _user_source(
        monkeypatch, _FakeResp(SAMPLE_HTML),
        url="https://example.com/search?q={query}")
    src2._fetch_css_list("AI 安全", 10)
    assert "q=" + quote("AI 安全", safe="") in session2.calls[0]["url"]


def test_css_list_search_filters_by_relevance(monkeypatch):
    html = """<div class="l">
      <div class="c"><a href="https://example.com/a">人工智能安全事件分析</a></div>
      <div class="c"><a href="https://example.com/b">天气预报与出行建议</a></div>
    </div>"""
    src, _ = _user_source(
        monkeypatch, _FakeResp(html), css_item="div.c", css_title="",
        css_summary="", css_date="")
    out = src.search("人工智能安全", max_results=10)
    assert [r["url"] for r in out] == ["https://example.com/a"]
    assert out[0]["source"] == "新闻列表"


def test_css_list_failures_via_last_error(monkeypatch):
    src, _ = _user_source(monkeypatch, _FakeResp("", status=503))
    assert src._fetch_css_list("q", 5) == []
    assert "503" in (src.last_error or "")

    src, session = _user_source(monkeypatch, _FakeResp(SAMPLE_HTML), css_item="")
    assert src._fetch_css_list("q", 5) == []
    assert "选择器" in (src.last_error or "")
    assert session.calls == []


# ----------------------------------------------------------------------
# 试抓预览
# ----------------------------------------------------------------------
def test_user_source_preview_returns_items_without_relevance_filter(monkeypatch):
    html = """<div class="l">
      <div class="c"><a href="https://example.com/x">与关键词无关的标题</a></div>
      <div class="c"><a href="https://example.com/y">另一条完全无关内容</a></div>
    </div>"""
    src, _ = _user_source(
        monkeypatch, _FakeResp(html), css_item="div.c", css_summary="", css_date="")
    res = src.preview(query="人工智能", max_items=3)
    assert res["success"] is True
    assert len(res["items"]) == 2
    assert res["items"][0]["url"] == "https://example.com/x"


def test_user_source_preview_reports_errors(monkeypatch):
    src, _ = _user_source(monkeypatch, _FakeResp("", status=500))
    res = src.preview()
    assert res["success"] is False and "500" in res["message"]

    src, _ = _user_source(monkeypatch, _FakeResp("<html><body>空页面</body></html>"))
    res = src.preview()
    assert res["success"] is False and "0 条" in res["message"]

    # 网页模板缺少 {query}：预览直接报错，不发请求
    src, session = _user_source(
        monkeypatch, _FakeResp(SAMPLE_HTML), fetch_type="web_engine",
        url="https://example.com/search?q=fixed")
    res = src.preview()
    assert res["success"] is False and "{query}" in res["message"]
    assert session.calls == []
    src_scoped = UserSource({"name": "知乎", "url": "https://zhihu.com",
                             "fetch_type": "site_scoped", "site_domain": "zhihu.com"})
    assert src_scoped.preview()["success"] is False


def test_preview_source_and_detect_candidates(monkeypatch):
    import intelnexus.core.search.sources.user_source as us_mod
    session = _FakeSession(_FakeResp(SAMPLE_HTML))
    monkeypatch.setattr(us_mod, "get_session", lambda proxies: session)
    res = preview_mod.preview_source({
        "url": "https://example.com/list", "fetch_type": "css_list",
        "css_item": "article.item", "css_title": "h2 a"})
    assert res["success"] is True and len(res["items"]) == 3

    monkeypatch.setattr("intelnexus.core.net.http_get",
                        lambda *a, **kw: _FakeResp(SAMPLE_HTML))
    det = preview_mod.detect_css_candidates("https://example.com/list")
    assert det["success"] is True
    assert det["candidates"][0]["selector"] == "article.item"

    # 非 http 协议与内网地址直接拒绝，不发请求
    assert preview_mod.detect_css_candidates("file:///etc/passwd")["success"] is False
    assert preview_mod.detect_css_candidates("http://127.0.0.1/a")["success"] is False


# ----------------------------------------------------------------------
# 配置层与注册表
# ----------------------------------------------------------------------
def test_add_css_source_writes_fields(sources_file):
    assert src_store.add_css_source(
        "新闻列表", "https://example.com/list", item="article.item",
        title="h2 a", summary=".summary", date=".date")
    rec = src_store.get_all_sources()["custom_sources"][0]
    assert rec["fetch_type"] == "css_list"
    assert rec["purposes"] == ["search"]
    assert rec["css_item"] == "article.item"
    assert rec["css_title"] == "h2 a"
    assert rec["css_summary"] == ".summary"
    assert rec["css_date"] == ".date"
    assert "css_link" in rec


def test_add_css_source_rejects_bad_inputs_and_duplicates(sources_file):
    assert not src_store.add_css_source("缺选择器", "https://example.com/list", item="")
    assert not src_store.add_css_source("", "https://example.com/list", item="div.c")
    assert not src_store.add_css_source("内网", "http://127.0.0.1/list", item="div.c")
    assert src_store.add_css_source("列表", "https://example.com/list", item="div.c")
    assert not src_store.add_css_source("列表二", "https://example.com/list/", item="div.c")
    assert len(src_store.get_all_sources()["custom_sources"]) == 1


def test_registry_builds_user_source_for_css_list(monkeypatch):
    cfg = {"id": "src_c2", "name": "新闻列表",
           "url": "https://example.com/list", "fetch_type": "css_list",
           "category": "custom", "enabled": True, "css_item": "article.item",
           "purposes": ["search"]}
    monkeypatch.setattr(src_store, "get_all_sources",
                        lambda: {"subscription_sources": [], "custom_sources": [cfg]})
    reg = SearchSourceRegistry.__new__(SearchSourceRegistry)
    reg._user_sources = []
    reg._load_user_sources()
    assert len(reg._user_sources) == 1
    assert reg._user_sources[0].fetch_type == "css_list"


# ----------------------------------------------------------------------
# 测试按钮（探活）
# ----------------------------------------------------------------------
class _FakeHttpResp:
    status_code = 200

    def __init__(self, text=""):
        self.text = text


def _patch_http(monkeypatch, resp):
    import intelnexus.core.search as cs
    monkeypatch.setattr(cs, "get_http_proxies", lambda: None)
    monkeypatch.setattr(src_store, "http_get", lambda *a, **kw: resp)


def test_test_source_css_list_success_and_errors(monkeypatch):
    _patch_http(monkeypatch, _FakeHttpResp(SAMPLE_HTML))
    res = src_store.test_source(
        "https://example.com/list", "css_list",
        css_cfg={"css_item": "article.item"})
    assert res["success"] is True and "4 条" in res["message"]

    miss = src_store.test_source(
        "https://example.com/list", "css_list",
        css_cfg={"css_item": "div.not-exist"})
    assert miss["success"] is False and "未命中" in miss["message"]

    empty = src_store.test_source(
        "https://example.com/list", "css_list", css_cfg={})
    assert empty["success"] is False and "列表项选择器" in empty["message"]
