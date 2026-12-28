"""内置示例模板库：只做填表预填的合法数据（不直接落库）。"""
import pytest

from intelnexus.config import source_templates as tpl_mod


def test_templates_library_is_valid():
    tpls = tpl_mod.list_templates()
    keys = [t["key"] for t in tpls]
    assert keys == ["google_news_rss", "hackernews_algolia", "github_repos", "zhihu_site"]
    for tpl in tpls:
        assert tpl["label"] and tpl["payload"]["name"] and tpl["payload"]["fetch_type"]
    gh = next(t for t in tpls if t["key"] == "github_repos")
    assert gh["payload"]["fetch_type"] == "json_api"
    assert gh["payload"]["json_items"] == "items"
    assert gh["payload"]["json_url"] == "html_url"
    zh = next(t for t in tpls if t["key"] == "zhihu_site")
    assert zh["payload"]["fetch_type"] == "site_scoped"
    assert zh["payload"]["site_domain"] == "zhihu.com"


def test_normalize_template_rejects_invalid_entries():
    with pytest.raises(ValueError):
        tpl_mod._normalize_template({"name": "x", "fetch_type": "onion",
                                     "url": "https://example.com"})
    with pytest.raises(ValueError):
        tpl_mod._normalize_template({"name": "", "fetch_type": "rss",
                                     "url": "https://example.com/rss"})
    with pytest.raises(ValueError):
        tpl_mod._normalize_template({"name": "x", "fetch_type": "rss", "url": ""})
    with pytest.raises(ValueError):
        tpl_mod._normalize_template({"name": "x", "fetch_type": "site_scoped"})
    ok = tpl_mod._normalize_template({
        "name": " 新闻列表 ", "fetch_type": "css_list",
        "url": " https://example.com/list ", "css_item": "article.item",
        "css_title": "h2 a", "auth": "should-be-dropped", "json_token": "nope"})
    assert ok == {"name": "新闻列表", "fetch_type": "css_list",
                  "url": "https://example.com/list",
                  "css_item": "article.item", "css_title": "h2 a"}


def test_list_templates_skips_invalid_and_handles_missing_file(tmp_path, monkeypatch):
    monkeypatch.setattr(tpl_mod, "PROJECT_ROOT", str(tmp_path))
    presets = tmp_path / "presets"
    presets.mkdir()
    (presets / "source_templates.json").write_text(
        '{"templates": [{"key": "ok", "label": "OK", "source": '
        '{"name": "RSS", "fetch_type": "rss", "url": "https://e.com/rss"}},'
        ' {"key": "bad", "source": {"name": "x", "fetch_type": "onion", '
        '"url": "https://e.com"}}]}',
        encoding="utf-8")
    tpls = tpl_mod.list_templates()
    assert [t["key"] for t in tpls] == ["ok"]
    assert tpls[0]["payload"]["fetch_type"] == "rss"
    (presets / "source_templates.json").unlink()
    assert tpl_mod.list_templates() == []
