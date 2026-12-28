"""用户自助源「分享码 + 内置模板库」：编码白名单 / 解码校验 / 导入落库 / 模板。"""
import base64
import json

import pytest

from intelnexus.config import source_share as share
from intelnexus.config import sources as src_store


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


def _raw_payload(code: str) -> dict:
    body = code[len(share.SHARE_PREFIX):]
    pad = "=" * (-len(body) % 4)
    return json.loads(base64.urlsafe_b64decode((body + pad).encode("ascii")).decode("utf-8"))


def test_encode_decode_roundtrip_json_and_token_stripped():
    code = share.encode_source_share({
        "id": "src_1", "name": "演练接口", "fetch_type": "json_api",
        "url": "https://api.example.com/search?q={query}",
        "json_items": "data.items", "json_title": "title", "json_url": "link",
        "json_summary": "summary", "json_date": "published_at",
        "json_token": "sk-secret", "auth": {"type": "basic"},
        "enabled": True, "purposes": ["search"], "last_test": {"success": True},
    })
    assert code.startswith("INX1:")
    raw = _raw_payload(code)
    assert "json_token" not in raw and "auth" not in raw and "last_test" not in raw
    assert raw["schema_version"] == share.SHARE_SCHEMA_VERSION
    payload = share.decode_source_share(code)
    assert payload["name"] == "演练接口"
    assert payload["fetch_type"] == "json_api"
    assert payload["json_items"] == "data.items"
    assert "json_token" not in payload


def test_encode_decode_site_scoped_and_css_roundtrip():
    scoped = share.decode_source_share(share.encode_source_share({
        "name": "知乎", "fetch_type": "site_scoped", "site_domain": "zhihu.com",
        "url": "https://zhihu.com"}))
    assert scoped == {"name": "知乎", "fetch_type": "site_scoped", "site_domain": "zhihu.com"}

    css = share.decode_source_share(share.encode_source_share({
        "name": "新闻列表", "fetch_type": "css_list",
        "url": "https://example.com/list", "css_item": "article.item",
        "css_title": "h2 a"}))
    assert css["fetch_type"] == "css_list"
    assert css["css_item"] == "article.item"
    assert css["css_title"] == "h2 a"


def test_decode_rejects_bad_codes_with_human_reasons():
    with pytest.raises(ValueError, match="INX1"):
        share.decode_source_share("not-a-code")
    with pytest.raises(ValueError, match="为空"):
        share.decode_source_share("INX1:")
    with pytest.raises(ValueError, match="无法解析"):
        share.decode_source_share("INX1:!!!notbase64!!!")
    bad_ver = "INX1:" + base64.urlsafe_b64encode(json.dumps({
        "schema_version": 99, "name": "x", "fetch_type": "rss",
        "url": "https://example.com/rss"}).encode()).decode().rstrip("=")
    with pytest.raises(ValueError, match="版本"):
        share.decode_source_share(bad_ver)
    bad_type = "INX1:" + base64.urlsafe_b64encode(json.dumps({
        "schema_version": 1, "name": "x", "fetch_type": "onion",
        "url": "https://example.com"}).encode()).decode().rstrip("=")
    with pytest.raises(ValueError, match="类型"):
        share.decode_source_share(bad_type)
    no_name = "INX1:" + base64.urlsafe_b64encode(json.dumps({
        "schema_version": 1, "name": "", "fetch_type": "rss",
        "url": "https://example.com/rss"}).encode()).decode().rstrip("=")
    with pytest.raises(ValueError, match="显示名"):
        share.decode_source_share(no_name)


def test_import_share_code_writes_source(sources_file):
    code = share.encode_source_share({
        "name": "导入列表", "fetch_type": "css_list",
        "url": "https://example.com/list", "css_item": "article.item"})
    ok, msg = share.import_share_code(code)
    assert ok is True and msg == "导入列表"
    rec = src_store.get_all_sources()["custom_sources"][0]
    assert rec["fetch_type"] == "css_list" and rec["css_item"] == "article.item"
    # 重复导入同一分享码被拒
    ok2, msg2 = share.import_share_code(code)
    assert ok2 is False and msg2


def test_import_share_code_rejects_bad_and_unsafe(sources_file):
    ok, msg = share.import_share_code("garbage")
    assert ok is False and "INX1" in msg
    unsafe = share.encode_source_share({
        "name": "内网", "fetch_type": "rss", "url": "http://127.0.0.1/rss"})
    ok2, msg2 = share.import_share_code(unsafe)
    assert ok2 is False and msg2
    assert src_store.get_all_sources()["custom_sources"] == []


def test_templates_library_is_valid_and_addable(sources_file):
    tpls = share.list_templates()
    keys = [t["key"] for t in tpls]
    assert keys == ["google_news_rss", "hackernews_algolia", "github_repos", "zhihu_site"]
    for tpl in tpls:
        assert tpl["label"] and tpl["payload"]["name"] and tpl["payload"]["fetch_type"]
    gh = next(t for t in tpls if t["key"] == "github_repos")
    assert share.add_shared_source(gh["payload"]) is True
    rec = src_store.get_all_sources()["custom_sources"][0]
    assert rec["fetch_type"] == "json_api"
    assert rec["json_items"] == "items" and rec["json_url"] == "html_url"
    zh = next(t for t in tpls if t["key"] == "zhihu_site")
    assert share.add_shared_source(zh["payload"]) is True
    domains = [s for s in src_store.get_all_sources()["custom_sources"]
               if s["fetch_type"] == "site_scoped"]
    assert domains[0]["site_domain"] == "zhihu.com"
