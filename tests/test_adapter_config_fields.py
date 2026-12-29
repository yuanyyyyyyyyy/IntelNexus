"""Phase 3：适配器配置字段（config_fields）与按记录 config 构建/探测的回归。"""
import json

from intelnexus.config import sources as src_store
from intelnexus.core.search import adapters
from intelnexus.core.search.spec import SourceContext


def _preset_record(typ, config=None):
    rec = {"id": f"preset_{typ}", "type": typ, "name": typ, "origin": "preset",
           "enabled": True, "purposes": ["search"]}
    if config is not None:
        rec["config"] = config
    return rec


def test_adapters_declare_config_fields_for_target_sources():
    expected = {
        "secrss": {"base_url"},
        "qianxin": {"base_url"},
        "tech_community": {"feeds"},
        "nvd": {"base_url", "api_key"},
        "cnvd": {"base_url"},
        "cisa_kev": {"feed_url"},
        "exploitdb": {"csv_url"},
        "otx": {"base_url", "api_key"},
        "arxiv": {"base_url", "categories"},
        "huggingface": {"rss_url"},
        "hackernews": {"base_url"},
    }
    for typ, keys in expected.items():
        ad = adapters.adapter_spec(typ)
        assert ad is not None, typ
        assert {f.key for f in ad.config_fields} == keys


def test_preset_record_seeds_defaults_and_backfills_missing(monkeypatch, tmp_path):
    monkeypatch.setattr(src_store, "SOURCES_FILE", str(tmp_path / "sources.json"))
    src_store._invalidate_source_caches()
    recs = {r["id"]: r for r in src_store.list_source_records()}
    assert recs["preset_secrss"]["config"]["base_url"] == "https://www.secrss.com"
    assert recs["preset_tech_community"]["config"]["feeds"][0]["name"] == "V2EX"
    # 旧 v2 文件（记录没有 config 字段）读取时回填默认值
    store = src_store.get_store_state()
    store["sources"] = [r for r in store["sources"] if r["id"] != "preset_secrss"]
    store["sources"].append({
        "id": "preset_secrss", "type": "secrss", "name": "SecRSS",
        "origin": "preset", "enabled": True, "purposes": ["search"],
    })
    (tmp_path / "sources.json").write_text(
        json.dumps(store, ensure_ascii=False), "utf-8")
    recs = {r["id"]: r for r in src_store.list_source_records()}
    assert recs["preset_secrss"]["config"]["base_url"] == "https://www.secrss.com"


def test_secrss_base_url_override_used_by_search(monkeypatch):
    seen = []

    class _Resp:
        text = "<html></html>"
        status_code = 200

        def raise_for_status(self):
            pass

    class _Sess:
        def get(self, url, **kw):
            seen.append(url)
            return _Resp()

    import intelnexus.core.search.sources.security_news_source as mod
    monkeypatch.setattr(mod, "get_session", lambda proxies=None: _Sess())
    rec = _preset_record("secrss", {"base_url": "https://mirror.example.com/"})
    src = adapters.build_source_from_record(rec, SourceContext())
    assert src.BASE_URL == "https://mirror.example.com"
    src.search("x")
    assert seen and seen[0].startswith("https://mirror.example.com/search")


def test_tech_community_feeds_override(monkeypatch):
    seen = []

    class _Resp:
        content = (b"<rss><channel><item><title>Hello AI</title>"
                   b"<link>https://x.example/1</link>"
                   b"<description>hello world</description></item></channel></rss>")
        status_code = 200

        def raise_for_status(self):
            pass

    class _Sess:
        def get(self, url, **kw):
            seen.append(url)
            return _Resp()

    import intelnexus.core.search.sources.tech_community_source as mod
    monkeypatch.setattr(mod, "get_session", lambda proxies=None: _Sess())
    rec = _preset_record("tech_community", {
        "feeds": [{"name": "X", "url": "https://x.example/feed", "type": "rss"}]})
    src = adapters.build_source_from_record(rec, SourceContext())
    assert [x["url"] for x in src.feeds] == ["https://x.example/feed"]
    out = src.search("hello")
    assert seen == ["https://x.example/feed"]
    assert out and out[0]["source"] == "X"


def test_nvd_config_api_key_overrides_env(monkeypatch):
    monkeypatch.setenv("NVD_API_KEY", "env-key")
    rec = _preset_record("nvd", {
        "base_url": "https://nvd.mirror.example/api", "api_key": "rec-key"})
    src = adapters.build_source_from_record(rec, SourceContext())
    assert src._api_key == "rec-key"
    assert src.BASE_URL == "https://nvd.mirror.example/api"
    monkeypatch.delenv("NVD_API_KEY", raising=False)
    plain = adapters.build_source_from_record(
        _preset_record("nvd", {"api_key": ""}), SourceContext())
    assert plain._api_key == ""


def test_otx_config_base_url_and_key(monkeypatch):
    seen = {}

    class _Resp:
        status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            return {"results": []}

    class _Sess:
        def get(self, url, **kw):
            seen["url"] = url
            seen["headers"] = kw.get("headers")
            return _Resp()

    import intelnexus.core.search.sources.otx_source as mod
    monkeypatch.setattr(mod, "get_session", lambda proxies=None: _Sess())
    rec = _preset_record("otx", {
        "base_url": "https://otx.mirror.example/pulses", "api_key": "k"})
    src = adapters.build_source_from_record(rec, SourceContext())
    src.search("x")
    assert seen["url"] == "https://otx.mirror.example/pulses"
    assert seen["headers"]["X-OTX-API-KEY"] == "k"


def test_other_adapters_apply_config_attributes():
    rec = _preset_record("cisa_kev", {"feed_url": "https://kev.example/x.json"})
    assert (adapters.build_source_from_record(rec, SourceContext())
            .kev_url == "https://kev.example/x.json")
    rec = _preset_record("exploitdb", {"csv_url": "https://csv.example/x.csv"})
    assert (adapters.build_source_from_record(rec, SourceContext())
            .csv_url == "https://csv.example/x.csv")
    rec = _preset_record("arxiv", {
        "base_url": "https://arxiv.example/rss",
        "categories": {"security": "cs.CR"}})
    src = adapters.build_source_from_record(rec, SourceContext())
    assert src.BASE_URL == "https://arxiv.example/rss"
    assert src.categories == {"security": "cs.CR"}
    assert src._get_category("security news") == "cs.CR"
    rec = _preset_record("huggingface", {"rss_url": "https://hf.example/feed.xml"})
    assert (adapters.build_source_from_record(rec, SourceContext())
            .RSS_URL == "https://hf.example/feed.xml")
    rec = _preset_record("hackernews", {"base_url": "https://hn.example/search"})
    assert (adapters.build_source_from_record(rec, SourceContext())
            .BASE_URL == "https://hn.example/search")
    rec = _preset_record("qianxin", {"base_url": "https://qx.example"})
    assert (adapters.build_source_from_record(rec, SourceContext())
            .BASE_URL == "https://qx.example")
    rec = _preset_record("cnvd", {"base_url": "https://cnvd.example"})
    assert (adapters.build_source_from_record(rec, SourceContext())
            .BASE_URL == "https://cnvd.example")


def test_probe_uses_record_config(monkeypatch):
    seen = []

    def _stub(url, timeout=8, headers=None):
        seen.append((url, headers))
        return {"success": True, "latency_ms": 1, "message": "ok"}

    monkeypatch.setattr(adapters, "_http_probe", _stub)
    adapters.probe_source(_preset_record("secrss", {"base_url": "https://mirror.example"}))
    adapters.probe_source(_preset_record("tech_community", {
        "feeds": [{"name": "X", "url": "https://x.example/feed"}]}))
    adapters.probe_source(_preset_record("otx", {
        "base_url": "https://otx.example/p", "api_key": "k"}))
    assert seen[0][0] == "https://mirror.example/"
    assert seen[1][0] == "https://x.example/feed"
    assert seen[2][0] == "https://otx.example/p?q=test&limit=1"
    assert seen[2][1]["X-OTX-API-KEY"] == "k"


def test_update_source_config_rejects_unknown_field_and_unsafe_url(monkeypatch, tmp_path):
    import intelnexus.core.security.url_guard as ug
    monkeypatch.setattr(src_store, "SOURCES_FILE", str(tmp_path / "sources.json"))
    src_store._invalidate_source_caches()

    def _fake_validate(url, **kw):
        if "127.0.0.1" in url or "localhost" in url:
            return False, "private_ip"
        return True, "ok"

    monkeypatch.setattr(ug, "validate_external_url", _fake_validate)
    assert src_store.update_source("preset_secrss", {"config": {"evil": "x"}}) is False
    assert src_store.update_source(
        "preset_secrss", {"config": {"base_url": "http://127.0.0.1/x"}}) is False
    assert src_store.update_source(
        "preset_secrss", {"config": {"base_url": "https://mirror.example.com"}}) is True
    rec = next(r for r in src_store.list_source_records() if r["id"] == "preset_secrss")
    assert rec["config"]["base_url"] == "https://mirror.example.com"
