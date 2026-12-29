"""简报中心「设置」区 5 个分区背后的服务层（JSON 存储读写）单测。

覆盖 数据源 / 关注点 / 推送日志 / 反馈统计 / 邮件设置 五个 store 模块，
全部落到 tmp_path，绝不触碰开发机 data/。

对应的 UI 层（Streamlit AppTest 逐控件）用例见 tests/test_settings_tabs_apptest.py。
"""

import json
import socket
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
import requests

from intelnexus.briefing.config import WATCH_CATEGORIES
from intelnexus.config import email_settings
from intelnexus.config import feedback
from intelnexus.config import push_log
from intelnexus.config import sources as src
from intelnexus.config import subscriptions
from intelnexus.config import watch_categories as wc
from intelnexus.core.security import url_guard

PUBLIC_IP = "93.184.216.34"
RSS_URL = "https://example.com/feed.xml"
EMPTY_SOURCES = {"subscription_sources": [], "custom_sources": []}


def _fake_addr(ip):
    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    return [(family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, 0))]


def _read(path):
    return json.loads(path.read_text("utf-8")) if path.exists() else None


@pytest.fixture(autouse=True)
def dns_public(monkeypatch):
    """域名一律解析到公网 IP：离线且确定（同 tests/test_url_guard.py 的做法）。"""
    monkeypatch.setattr(url_guard.socket, "getaddrinfo",
                        lambda host, port, proto=None: _fake_addr(PUBLIC_IP))


@pytest.fixture
def files(tmp_path, monkeypatch):
    """把各 store 的文件常量指到 tmp_path，并清掉 SMTP_* 环境变量（.env 会泄漏进测试进程）。"""
    paths = SimpleNamespace(
        root=tmp_path,
        sources=tmp_path / "sources.json",
        subs=tmp_path / "subscriptions.json",
        watch=tmp_path / "watch_categories.json",
        push=tmp_path / "push_log.json",
        feedback=tmp_path / "feedback.json",
        behavior=tmp_path / "user_behavior.json",
        email=tmp_path / "email_settings.json",
    )
    monkeypatch.setattr(src, "SOURCES_FILE", str(paths.sources))
    monkeypatch.setattr(subscriptions, "SUBSCRIPTIONS_FILE", str(paths.subs))
    monkeypatch.setattr(wc, "WATCH_CATEGORIES_FILE", str(paths.watch))
    monkeypatch.setattr(push_log, "PUSH_LOG_FILE", str(paths.push))
    monkeypatch.setattr(feedback, "FEEDBACK_FILE", str(paths.feedback))
    monkeypatch.setattr(feedback, "BEHAVIOR_FILE", str(paths.behavior))
    monkeypatch.setattr(feedback, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(email_settings, "EMAIL_SETTINGS_FILE", str(paths.email))
    for env_name in email_settings._ENV_MAP.values():
        monkeypatch.delenv(env_name, raising=False)
    return paths


# ===========================================================================
# 数据源 intelnexus.config.sources
# ===========================================================================

class TestSourcesStore:

    def test_first_read_creates_empty_structure(self, files):
        assert not files.sources.exists()
        # 旧视图（自建源两段）为空；磁盘为 v2 存储并已播种预置源记录
        assert src.get_all_sources() == EMPTY_SOURCES
        stored = _read(files.sources)
        assert stored["version"] == 2
        assert stored["presets_seeded"]
        assert all(r["origin"] == "preset" for r in stored["sources"])

    def test_add_rss_lands_in_subscription_sources(self, files):
        assert src.add_source("rss", "示例RSS", RSS_URL, "cyber_vuln") is True
        data = src.get_all_sources()
        assert data["custom_sources"] == []
        rec = data["subscription_sources"][0]
        assert rec["name"] == "示例RSS" and rec["url"] == RSS_URL
        assert rec["type"] == "rss" and rec["fetch_type"] == "rss"
        assert rec["category"] == "cyber_vuln" and rec["enabled"] is True
        assert rec["id"].startswith("src_")

    def test_add_web_lands_in_custom_sources_with_web_engine(self, files):
        assert src.add_source("web", "门户", "https://example.com/search?q={query}", "ai_news") is True
        data = src.get_all_sources()
        assert data["subscription_sources"] == []
        assert data["custom_sources"][0]["fetch_type"] == "web_engine"

    def test_add_keeps_explicit_fetch_type(self, files):
        assert src.add_source("web", "混合", "https://example.com/a?q={query}", "ai_news",
                              fetch_type="rss") is True
        assert src.get_all_sources()["custom_sources"][0]["fetch_type"] == "rss"

    @pytest.mark.parametrize("name,url", [
        ("", RSS_URL), ("N", ""), ("N", None), (None, RSS_URL),
    ])
    def test_add_rejects_missing_name_or_url(self, files, name, url):
        assert src.add_source("rss", name, url, "cyber_vuln") is False
        assert src.get_all_sources() == EMPTY_SOURCES

    @pytest.mark.parametrize("url", [
        "ftp://example.com/x", "file:///etc/passwd", "javascript:alert(1)",
        "example.com/feed", "//example.com/feed",
    ])
    def test_add_rejects_non_http_scheme(self, files, url):
        assert src.add_source("rss", "N", url, "cyber_vuln") is False
        assert src.get_all_sources() == EMPTY_SOURCES

    @pytest.mark.parametrize("url", [
        "http://127.0.0.1/rss", "http://127.0.0.1:8080/rss", "http://localhost/rss",
        "http://10.1.2.3/", "http://192.168.0.10/", "http://169.254.169.254/latest",
        "http://0.0.0.0/", "http://[::1]/x",
    ])
    def test_add_rejects_loopback_and_private_targets(self, files, url):
        assert src.add_source("rss", "内网", url, "cyber_vuln") is False
        assert src.get_all_sources() == EMPTY_SOURCES

    @pytest.mark.parametrize("variant", [
        "https://EXAMPLE.com/feed.xml",
        "https://example.com/feed.xml/",
        "https://example.com/feed.xml?utm=1",
        "https://example.com/feed.xml#top",
        "https://example.com/feed.xml/?x=1",
    ])
    def test_add_dedups_normalized_url(self, files, variant):
        assert src.add_source("rss", "A", RSS_URL, "cyber_vuln") is True
        assert src.add_source("rss", "B", variant, "ai_news") is False
        assert [s["name"] for s in src.get_all_sources()["subscription_sources"]] == ["A"]

    def test_add_dedup_across_both_tables(self, files):
        assert src.add_source("rss", "A", RSS_URL, "cyber_vuln") is True
        # web 调用显式 fetch_type="rss"，避开「检索用途网页模板必须含 {query}」校验，
        # 专注验证跨表 URL 去重
        assert src.add_source("web", "B", RSS_URL, "cyber_vuln", fetch_type="rss") is False
        assert src.get_all_sources()["custom_sources"] == []

    def test_add_allows_same_host_with_different_paths(self, files):
        assert src.add_source("rss", "A", "https://example.com/a.xml", "cyber_vuln")
        assert src.add_source("rss", "B", "https://example.com/b.xml", "cyber_vuln")
        assert len(src.get_all_sources()["subscription_sources"]) == 2

    def test_get_sources_by_category_returns_only_enabled_matches(self, files):
        src.add_source("rss", "A", "https://example.com/a", "cyber_vuln")
        src.add_source("rss", "B", "https://example.com/b", "cyber_vuln")
        src.add_source("rss", "C", "https://example.com/c", "ai_news")
        sid_b = [s for s in src.get_all_sources()["subscription_sources"]
                 if s["name"] == "B"][0]["id"]
        src.toggle_source(sid_b, False)
        assert [s["name"] for s in src.get_sources_by_category("cyber_vuln")] == ["A"]

    def test_get_enabled_sources_skips_disabled(self, files):
        src.add_source("rss", "A", "https://example.com/a", "cyber_vuln")
        src.add_source("web", "B", "https://example.com/b?q={query}", "cyber_vuln")
        sid_b = [s for s in src.get_all_sources()["custom_sources"]
                 if s["name"] == "B"][0]["id"]
        src.toggle_source(sid_b, False)
        user_enabled = [s["name"] for s in src.get_enabled_sources()
                        if s.get("origin") == "user"]
        assert user_enabled == ["A"]

    def test_update_merges_only_given_fields(self, files):
        src.add_source("rss", "A", RSS_URL, "cyber_vuln")
        sid = src.get_all_sources()["subscription_sources"][0]["id"]
        assert src.update_source(sid, {"name": "A2", "category": "ai_news"}) is True
        rec = src.get_all_sources()["subscription_sources"][0]
        assert rec["name"] == "A2" and rec["category"] == "ai_news"
        assert rec["url"] == RSS_URL and rec["enabled"] is True

    def test_update_rejects_unsafe_url_and_keeps_original(self, files):
        src.add_source("rss", "A", RSS_URL, "cyber_vuln")
        sid = src.get_all_sources()["subscription_sources"][0]["id"]
        assert src.update_source(sid, {"url": "http://192.168.1.5/x"}) is False
        assert src.get_all_sources()["subscription_sources"][0]["url"] == RSS_URL

    def test_update_and_remove_unknown_id_return_false(self, files):
        assert src.update_source("src_missing", {"name": "x"}) is False
        assert src.remove_source("src_missing") is False

    def test_toggle_persists_enabled_flag(self, files):
        src.add_source("rss", "A", RSS_URL, "cyber_vuln")
        sid = src.get_all_sources()["subscription_sources"][0]["id"]
        assert src.toggle_source(sid, False) is True
        assert src.get_all_sources()["subscription_sources"][0]["enabled"] is False
        assert src.toggle_source(sid, True) is True
        assert src.get_all_sources()["subscription_sources"][0]["enabled"] is True

    def test_remove_deletes_only_target(self, files):
        src.add_source("rss", "A", "https://example.com/a", "cyber_vuln")
        src.add_source("web", "B", "https://example.com/b?q={query}", "cyber_vuln")
        sid_a = src.get_all_sources()["subscription_sources"][0]["id"]
        assert src.remove_source(sid_a) is True
        data = src.get_all_sources()
        assert data["subscription_sources"] == []
        assert [s["name"] for s in data["custom_sources"]] == ["B"]


OPML = """<?xml version="1.0" encoding="UTF-8"?>
<opml version="2.0"><head><title>t</title></head><body>
  <outline text="g" title="g">
    <outline type="rss" text="Feed One" xmlUrl="https://one.example.com/rss"/>
    <outline type="rss" text="Feed Two" xmlUrl="https://two.example.com/rss"/>
    <outline type="rss" text="No Url"/>
  </outline>
</body></opml>"""


class TestOpmlImport:

    def test_imports_valid_outlines(self, files):
        assert src.import_sources_opml(OPML, "cyber_vuln") == {
            "imported": 2, "duplicates": 0, "invalid": 0}
        recs = src.get_all_sources()["subscription_sources"]
        assert [s["name"] for s in recs] == ["Feed One", "Feed Two"]
        assert all(s["category"] == "cyber_vuln" and s["fetch_type"] == "rss"
                   for s in recs)

    def test_second_import_counts_duplicates_only(self, files):
        src.import_sources_opml(OPML, "cyber_vuln")
        assert src.import_sources_opml(OPML, "cyber_vuln") == {
            "imported": 0, "duplicates": 2, "invalid": 0}
        assert len(src.get_all_sources()["subscription_sources"]) == 2

    def test_broken_xml_reports_invalid_minus_one(self, files):
        r = src.import_sources_opml("<<< not xml", "cyber_vuln")
        assert r["invalid"] == -1 and r["imported"] == 0
        assert src.get_all_sources() == EMPTY_SOURCES

    def test_missing_title_falls_back_to_url(self, files):
        opml = ('<opml><body><outline type="rss" '
                'xmlUrl="https://only.example.com/rss"/></body></opml>')
        src.import_sources_opml(opml, "ai_news")
        rec = src.get_all_sources()["subscription_sources"][0]
        assert rec["name"] == "https://only.example.com/rss"


FEED = '<?xml version="1.0"?><rss version="2.0"><channel></channel></rss>'


def _resp(status=200, text=""):
    return SimpleNamespace(status_code=status, text=text)


class _HttpStub:
    """替换 sources.http_get：按序返回预设响应，并记录每次调用的参数。"""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, url, **kwargs):
        self.calls.append((url, kwargs))
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


@pytest.fixture
def http(monkeypatch):
    stub = _HttpStub([])
    monkeypatch.setattr(src, "http_get", stub)
    monkeypatch.setattr("intelnexus.core.search.get_http_proxies", lambda: None)
    return stub


class TestTestSource:

    def test_rss_feed_ok(self, http):
        http.responses = [_resp(200, FEED)]
        r = src.test_source(RSS_URL, "rss")
        assert r["success"] is True and r["latency_ms"] >= 0
        assert "RSS 源可用" in r["message"]

    def test_rss_200_but_not_feed_fails_without_retry(self, http):
        http.responses = [_resp(200, "<html>not a feed</html>")]
        r = src.test_source(RSS_URL, "rss")
        assert r["success"] is False
        assert "不是 RSS/Atom" in r["message"]
        assert len(http.calls) == 1

    def test_web_ok(self, http):
        http.responses = [_resp(200, "<html>ok</html>")]
        r = src.test_source("https://example.com/", "web_engine")
        assert r["success"] is True and "网页可达" in r["message"]

    def test_forbidden_retries_with_browser_user_agent(self, http):
        http.responses = [_resp(403, ""), _resp(200, FEED)]
        r = src.test_source(RSS_URL, "rss")
        assert r["success"] is True
        assert http.calls[0][1]["headers"]["User-Agent"] == "IntelNexus/1.0"
        assert http.calls[1][1]["headers"]["User-Agent"].startswith("Mozilla/5.0")

    def test_forbidden_twice_reports_retry_hint(self, http):
        http.responses = [_resp(403, ""), _resp(403, "")]
        r = src.test_source(RSS_URL, "rss")
        assert r["success"] is False and "浏览器 UA" in r["message"]
        assert len(http.calls) == 2

    @pytest.mark.parametrize("status", [404, 500, 503])
    def test_other_error_status_is_reported(self, http, status):
        http.responses = [_resp(status, ""), _resp(status, "")]
        r = src.test_source(RSS_URL, "rss")
        assert r["success"] is False and str(status) in r["message"]

    def test_timeout(self, http):
        http.responses = [requests.Timeout(), requests.Timeout()]
        r = src.test_source(RSS_URL, "rss", timeout=3)
        assert r["success"] is False and "超时" in r["message"] and "3" in r["message"]

    def test_connection_error(self, http):
        http.responses = [requests.ConnectionError(), requests.ConnectionError()]
        r = src.test_source(RSS_URL, "rss")
        assert r["success"] is False and "连接失败" in r["message"]

    def test_unexpected_exception_is_named(self, http):
        http.responses = [ValueError("boom"), ValueError("boom")]
        r = src.test_source(RSS_URL, "rss")
        assert r["success"] is False and "ValueError" in r["message"]

    def test_bad_scheme_short_circuits_without_http(self, http):
        r = src.test_source("ftp://example.com/x", "rss")
        assert r["success"] is False and "http://" in r["message"]
        assert http.calls == []

    def test_intranet_short_circuits_without_http(self, http):
        r = src.test_source("http://127.0.0.1/x", "rss")
        assert r["success"] is False and "内网" in r["message"]
        assert http.calls == []

    def test_uses_collector_proxy_policy(self, http, monkeypatch):
        proxies = {"https": "http://127.0.0.1:7890"}
        monkeypatch.setattr("intelnexus.core.search.get_http_proxies", lambda: proxies)
        monkeypatch.setattr(src, "_proxy_reachable", lambda _u: True)
        http.responses = [_resp(200, FEED)]
        src.test_source(RSS_URL, "rss")
        kwargs = http.calls[0][1]
        assert kwargs["policy"] == "explicit"
        assert kwargs["proxies"] == proxies
        assert kwargs["timeout"] == 10

    def test_dead_proxy_falls_back_to_direct_and_says_so(self, http, monkeypatch):
        proxies = {"https": "http://127.0.0.1:7890"}
        monkeypatch.setattr("intelnexus.core.search.get_http_proxies", lambda: proxies)
        monkeypatch.setattr(src, "_proxy_reachable", lambda _u: False)
        http.responses = [_resp(200, FEED)]
        r = src.test_source(RSS_URL, "rss")
        assert r["success"] is True
        assert http.calls[0][1]["proxies"] is None
        assert "127.0.0.1:7890" in r["message"] and "直连" in r["message"]

    def test_dead_proxy_failure_reports_proxy_first(self, http, monkeypatch):
        proxies = {"https": "http://127.0.0.1:7890"}
        monkeypatch.setattr("intelnexus.core.search.get_http_proxies", lambda: proxies)
        monkeypatch.setattr(src, "_proxy_reachable", lambda _u: False)
        http.responses = [_resp(403, ""), _resp(403, "")]
        r = src.test_source(RSS_URL, "rss")
        assert r["success"] is False
        assert r["message"].startswith("代理 http://127.0.0.1:7890 无法连接")


# ===========================================================================
# 关注点 intelnexus.config.watch_categories
# ===========================================================================

DEFAULT_IDS = list(WATCH_CATEGORIES.keys())


class TestWatchCategories:

    def test_defaults_listed_when_no_override_file(self, files):
        assert not files.watch.exists()
        assert list(wc.get_all_categories()) == DEFAULT_IDS
        assert _read(files.watch) == {}

    def test_add_custom_category_defaults_to_enabled(self, files):
        assert wc.add_category("cloud_sec", {"name": "云安全", "search_queries": ["cloud"]}) is True
        cats = wc.get_all_categories()
        assert cats["cloud_sec"]["enabled"] is True
        assert wc.get_category("cloud_sec")["name"] == "云安全"
        assert wc.get_category_ids() == DEFAULT_IDS + ["cloud_sec"]

    def test_generate_category_id_derives_from_ascii_or_falls_back(self, files):
        assert wc.generate_category_id("Cloud Security") == "custom_cloud_security"
        assert wc.generate_category_id("云安全") == "custom"
        assert wc.generate_category_id("   ") == "custom"

    def test_generate_category_id_avoids_collisions(self, files):
        assert wc.generate_category_id("云安全") == "custom"
        wc.add_category("custom", {"name": "云安全", "search_queries": ["q"]})
        assert wc.generate_category_id("云安全") == "custom_2"
        wc.add_category("custom_2", {"name": "云安全", "search_queries": ["q"]})
        assert wc.generate_category_id("云安全") == "custom_3"
        wc.add_category("custom_cloud", {"name": "Cloud", "search_queries": ["q"]})
        assert wc.generate_category_id("Cloud!") == "custom_cloud_2"
        # 被停用（enabled=false）的键同样占位，不会生成一个把它灌回来的 ID
        wc.update_category("custom_cloud", {"enabled": False})
        wc.remove_category("custom")
        assert wc.generate_category_id("Cloud") == "custom_cloud_2"
        # 内置 ID 也占位
        assert wc.generate_category_id("Cyber Vuln") == "custom_cyber_vuln"

    def test_get_disabled_categories_reports_names(self, files):
        wc.update_category("cyber_vuln", {"enabled": False})
        wc.add_category("custom_y", {"name": "云安全", "search_queries": ["q"]})
        wc.update_category("custom_y", {"enabled": False})
        assert wc.get_disabled_categories() == [
            {"id": "cyber_vuln", "name": WATCH_CATEGORIES["cyber_vuln"]["name"]},
            {"id": "custom_y", "name": "云安全"},
        ]

    @pytest.mark.parametrize("cid,cfg", [("", {"name": "x"}), ("x", None), ("x", "oops")])
    def test_add_rejects_empty_id_or_non_dict(self, files, cid, cfg):
        assert wc.add_category(cid, cfg) is False

    def test_update_default_merges_into_default_fields(self, files):
        before = wc.get_all_categories()["cyber_vuln"]
        assert wc.update_category("cyber_vuln", {"name": "新名"}) is True
        after = wc.get_all_categories()["cyber_vuln"]
        assert after["name"] == "新名"
        assert after["search_queries"] == before["search_queries"]
        assert _read(files.watch) == {"cyber_vuln": {"name": "新名"}}

    def test_remove_default_writes_enabled_false_and_hides_it(self, files):
        assert wc.remove_category("cyber_vuln") is True
        assert "cyber_vuln" not in wc.get_all_categories()
        assert wc.get_disabled_default_ids() == ["cyber_vuln"]
        assert _read(files.watch) == {"cyber_vuln": {"enabled": False}}

    def test_restore_default_clears_override(self, files):
        wc.remove_category("cyber_vuln")
        assert wc.restore_default("cyber_vuln") is True
        assert "cyber_vuln" in wc.get_all_categories()
        assert wc.get_disabled_default_ids() == []
        assert _read(files.watch) == {}

    def test_restore_rejects_custom_and_unknown_ids(self, files):
        wc.add_category("cloud_sec", {"name": "云", "search_queries": []})
        assert wc.restore_default("cloud_sec") is False
        assert wc.restore_default("nope") is False

    def test_remove_custom_deletes_it(self, files):
        wc.add_category("cloud_sec", {"name": "云", "search_queries": []})
        assert wc.remove_category("cloud_sec") is True
        assert "cloud_sec" not in wc.get_all_categories()
        assert _read(files.watch) == {}

    def test_null_override_hides_default(self, files):
        files.watch.write_text(json.dumps({"cyber_vuln": None}), "utf-8")
        assert "cyber_vuln" not in wc.get_all_categories()

    def test_disabled_custom_is_hidden(self, files):
        wc.add_category("cloud_sec", {"name": "云", "search_queries": []})
        wc.update_category("cloud_sec", {"enabled": False})
        assert "cloud_sec" not in wc.get_all_categories()

    def test_default_edited_then_disabled_stays_disabled(self, files):
        wc.update_category("cyber_vuln", {"name": "改名"})
        assert wc.remove_category("cyber_vuln") is True
        assert "cyber_vuln" not in wc.get_all_categories()
        assert "cyber_vuln" in wc.get_disabled_default_ids()
        assert _read(files.watch) == {"cyber_vuln": {"name": "改名", "enabled": False}}

    def test_restore_edited_default_keeps_the_edit(self, files):
        wc.update_category("cyber_vuln", {"name": "改名"})
        wc.remove_category("cyber_vuln")
        assert wc.restore_default("cyber_vuln") is True
        assert _read(files.watch) == {"cyber_vuln": {"name": "改名"}}
        assert wc.get_category("cyber_vuln")["name"] == "改名"
        assert wc.get_disabled_default_ids() == []

    def test_remove_unknown_id_writes_nothing(self, files):
        wc.add_category("cloud_sec", {"name": "云", "search_queries": ["x"]})
        before = _read(files.watch)
        assert wc.remove_category("nope") is False
        assert _read(files.watch) == before

    def test_disabled_custom_is_listed_and_restorable(self, files):
        wc.add_category("cloud_sec", {"name": "云", "search_queries": ["cloud"]})
        wc.update_category("cloud_sec", {"enabled": False})
        assert wc.get_disabled_category_ids() == ["cloud_sec"]
        assert wc.restore_category("cloud_sec") is True
        assert wc.get_category("cloud_sec") == {"name": "云", "search_queries": ["cloud"], "enabled": True}
        assert wc.get_disabled_category_ids() == []

    def test_disabled_default_listed_among_all_disabled(self, files):
        wc.add_category("cloud_sec", {"name": "云", "search_queries": []})
        wc.update_category("cloud_sec", {"enabled": False})
        wc.remove_category("cyber_vuln")
        assert wc.get_disabled_category_ids() == ["cyber_vuln", "cloud_sec"]

    def test_restore_category_rejects_enabled_or_unknown(self, files):
        wc.add_category("cloud_sec", {"name": "云", "search_queries": []})
        before = _read(files.watch)
        assert wc.restore_category("cloud_sec") is False   # 未停用，无可恢复
        assert wc.restore_category("cyber_vuln") is False  # 内置且未停用
        assert wc.restore_category("nope") is False
        assert _read(files.watch) == before


# ===========================================================================
# 推送日志 intelnexus.config.push_log
# ===========================================================================

def _push_entry(ts, **channels):
    return {"briefing_id": "b", "subscriber_id": "sub_x",
            "channels": channels, "timestamp": ts.isoformat()}


def _write_push(files, entries):
    files.push.write_text(json.dumps({"entries": entries}), "utf-8")


class TestPushLog:

    def test_record_appends_entry_with_timestamp(self, files):
        push_log.record_push_result("b1", "sub_a", {"email": True})
        entries = push_log.get_push_entries()
        assert len(entries) == 1
        assert entries[0]["briefing_id"] == "b1" and entries[0]["timestamp"]

    def test_record_caps_at_500_keep_newest(self, files):
        for i in range(503):
            push_log.record_push_result(f"b{i}", "sub_a", {"email": True})
        entries = push_log.get_push_entries(limit=1000)
        assert len(entries) == 500
        assert entries[0]["briefing_id"] == "b3"
        assert entries[-1]["briefing_id"] == "b502"

    def test_stats_empty(self, files):
        assert push_log.get_push_stats(7) == {
            "total_sends": 0, "success_sends": 0, "success_rate": None,
            "channel_failures": {}, "recent_failures": []}

    def test_stats_mixed_channels(self, files):
        now = datetime.now()
        _write_push(files, [
            _push_entry(now, email=True, wecom=True),
            _push_entry(now, email=True, wecom=False),
            _push_entry(now, email=False, wecom=False),
        ])
        s = push_log.get_push_stats(7)
        assert s["total_sends"] == 3 and s["success_sends"] == 2
        assert s["success_rate"] == pytest.approx(2 / 3)
        # 渠道失败按「渠道 × 次数」计：全失败那条同样贡献 email 失败
        assert s["channel_failures"] == {"wecom": 2, "email": 1}
        assert [e["channels"] for e in s["recent_failures"]] == [{"email": False, "wecom": False}]

    def test_stats_window_excludes_older_entries(self, files):
        _write_push(files, [
            _push_entry(datetime.now() - timedelta(days=10), email=True),
            _push_entry(datetime.now(), email=True),
        ])
        assert push_log.get_push_stats(7)["total_sends"] == 1
        assert push_log.get_push_stats(30)["total_sends"] == 2

    def test_recent_failures_newest_first_capped_at_five(self, files):
        now = datetime.now()
        _write_push(files, [
            _push_entry(now - timedelta(minutes=10 - i), email=False) for i in range(8)
        ])
        fails = push_log.get_push_stats()["recent_failures"]
        assert len(fails) == 5
        assert fails[0]["timestamp"] >= fails[-1]["timestamp"]

    def test_get_push_entries_filters_dirty_entries(self, files):
        _write_push(files, [
            _push_entry(datetime.now(), email=True),
            "junk",
            {"channels": {}},
            {"timestamp": datetime.now().isoformat(), "channels": None},
        ])
        assert len(push_log.get_push_entries()) == 1

    def test_stats_survive_dirty_entries(self, files):
        _write_push(files, [_push_entry(datetime.now(), email=True), "junk"])
        s = push_log.get_push_stats(7)
        assert s["total_sends"] == 1 and s["success_sends"] == 1

    @pytest.mark.parametrize("dirty", [
        {"channels": "not-a-dict", "timestamp": datetime.now().isoformat()},  # channels 类型错
        {"timestamp": 12345},                                                 # 时间戳类型错
        None,
    ])
    def test_stats_survive_malformed_fields(self, files, dirty):
        _write_push(files, [_push_entry(datetime.now(), email=True), dirty])
        s = push_log.get_push_stats(7)
        assert s["total_sends"] == 1
        assert s["channel_failures"] == {} and s["recent_failures"] == []

    def test_stats_survive_entries_not_a_list(self, files):
        files.push.write_text(json.dumps({"entries": {"oops": True}}), "utf-8")
        assert push_log.get_push_stats(7)["total_sends"] == 0


# ===========================================================================
# 反馈统计 intelnexus.config.feedback
# ===========================================================================

class TestFeedbackStats:

    def test_change_vote_updates_summary(self, files):
        feedback.save_briefing_feedback("cyber_vuln", "https://x/1", "up", "s1")
        feedback.save_briefing_feedback("cyber_vuln", "https://x/1", "down", "s1")
        feedback.save_briefing_feedback("cyber_vuln", "https://x/1", "up", "s2")
        assert feedback.get_category_feedback_summary("cyber_vuln") == {
            "up": 1, "down": 1, "total": 2, "score": 0.5}

    def test_feedback_stats_aggregates(self, files):
        feedback.save_briefing_feedback("a", "u1", "up", "s1")
        feedback.save_briefing_feedback("b", "u2", "down", "s1")
        feedback.save_search_feedback("u3", "up", "s1")
        feedback.track_click("u1", "briefing", "s1")
        feedback.track_feedback("u2", "up", "search", "s1")
        feedback.track_click("u4", "search", "anonymous")
        stats = feedback.get_feedback_stats()
        assert stats["briefing"]["total_up"] == 1 and stats["briefing"]["total_down"] == 1
        assert stats["search"] == {"total": 1}
        assert stats["users"] == {"count": 2, "total_clicks": 2, "total_feedback": 1}

    def test_top_categories_sorted_by_up_with_limit(self, files):
        votes = {"a": (3, 0), "b": (1, 2), "c": (2, 0)}
        for cat, (up, down) in votes.items():
            for i in range(up):
                feedback.save_briefing_feedback(cat, f"u-{cat}-{i}", "up", "s1")
            for i in range(down):
                feedback.save_briefing_feedback(cat, f"d-{cat}-{i}", "down", "s1")
        top = feedback.get_top_categories(2)
        assert [c["category"] for c in top] == ["a", "c"]
        assert top[0]["up"] == 3 and top[0]["score"] == pytest.approx(1.0)

    def test_recent_feedback_with_names(self, files):
        sid = subscriptions.add_subscriber("张三", "z@example.com", {}, {"enabled": False}, [])
        feedback.save_briefing_feedback("a", "u1", "up", sid)
        feedback.save_briefing_feedback("a", "u2", "down", "sub_unknown")
        feedback.save_briefing_feedback("a", "u3", "up", "anonymous")
        recent = feedback.get_recent_feedback_with_names(10)
        assert {e["url"]: e["subscriber_name"] for e in recent} == {
            "u1": "张三", "u2": "匿名", "u3": "匿名"}

    def test_behavior_retention_drops_entries_older_than_30_days(self, files):
        old = (datetime.now() - timedelta(days=31)).isoformat()
        recent = (datetime.now() - timedelta(days=29)).isoformat()
        files.behavior.write_text(json.dumps({"s1": {
            "clicks": [{"url": "old", "timestamp": old}, {"url": "keep", "timestamp": recent}],
            "feedback": [{"url": "old-vote", "timestamp": old}],
        }}), "utf-8")
        feedback.track_click("new", "search", "s1")
        behavior = feedback.get_user_behavior("s1")
        assert [c["url"] for c in behavior["clicks"]] == ["keep", "new"]
        assert behavior["feedback"] == []   # clicks 与 feedback 两个列表都参与清理

    def test_behavior_retention_keeps_fresh_entries_of_other_users(self, files):
        files.behavior.write_text(json.dumps({
            "s1": {"clicks": [], "feedback": []},
            "s2": {"clicks": [{"url": "u2", "timestamp": datetime.now().isoformat()}], "feedback": []},
        }), "utf-8")
        feedback.track_click("new", "briefing", "s1")
        assert [c["url"] for c in feedback.get_user_behavior("s2")["clicks"]] == ["u2"]

    def test_behavior_retention_supports_legacy_flat_lists(self, files):
        """顶层直接是列表的旧结构：清理函数自身仍能处理（track_click 的写路径只认新结构）。"""
        old = (datetime.now() - timedelta(days=40)).isoformat()
        fresh = datetime.now().isoformat()
        cleaned = feedback._cleanup_old_data({
            "s1": [{"url": "old", "timestamp": old}, {"url": "keep", "timestamp": fresh}, "junk"],
            "meta": {"owner": "x"},
        })
        assert cleaned == {"s1": [{"url": "keep", "timestamp": fresh}], "meta": {"owner": "x"}}


# ===========================================================================
# 邮件设置 intelnexus.config.email_settings
# ===========================================================================

class TestEmailSettings:

    def test_defaults_without_env_and_file(self, files):
        assert email_settings.get_email_settings() == email_settings._DEFAULTS
        assert email_settings.get_active_email_config() is None

    def test_env_fills_defaults(self, files, monkeypatch):
        monkeypatch.setenv("SMTP_SERVER", "smtp.example.com")
        monkeypatch.setenv("SMTP_PORT", "465")
        monkeypatch.setenv("SMTP_USERNAME", "u")
        monkeypatch.setenv("SMTP_PASSWORD", "p")
        monkeypatch.setenv("SMTP_USE_TLS", "false")
        cfg = email_settings.get_email_settings()
        assert cfg["smtp_server"] == "smtp.example.com" and cfg["smtp_port"] == 465
        assert cfg["username"] == "u" and cfg["password"] == "p"
        assert cfg["use_tls"] is False
        assert email_settings.get_active_email_config() == cfg

    def test_invalid_port_env_keeps_default(self, files, monkeypatch):
        monkeypatch.setenv("SMTP_PORT", "abc")
        assert email_settings.get_email_settings()["smtp_port"] == 587

    @pytest.mark.parametrize("raw,expected", [("TRUE", True), (" true ", True), ("0", False), ("yes", False)])
    def test_use_tls_env_parsing(self, files, monkeypatch, raw, expected):
        monkeypatch.setenv("SMTP_USE_TLS", raw)
        assert email_settings.get_email_settings()["use_tls"] is expected

    def test_saved_file_overrides_env(self, files, monkeypatch):
        """界面保存的文件优先于 .env——与界面提示文案「会被 .env 中的密码覆盖」相反。"""
        monkeypatch.setenv("SMTP_PASSWORD", "from-env")
        monkeypatch.setenv("SMTP_SERVER", "env.example.com")
        assert email_settings.save_email_settings(
            {"smtp_server": "file.example.com", "username": "u", "password": "from-file"}) is True
        cfg = email_settings.get_email_settings()
        assert cfg["smtp_server"] == "file.example.com" and cfg["password"] == "from-file"

    def test_save_merges_fields_and_coerces_types(self, files):
        email_settings.save_email_settings({"smtp_server": "a.com", "smtp_port": "abc", "use_tls": 1})
        email_settings.save_email_settings({"password": "pw", "junk": "dropped"})
        stored = _read(files.email)
        assert stored == {"smtp_server": "a.com", "smtp_port": 587, "use_tls": True, "password": "pw"}

    @pytest.mark.parametrize("cfg", [None, "x", 42])
    def test_save_rejects_non_dict(self, files, cfg):
        assert email_settings.save_email_settings(cfg) is False
        assert not files.email.exists()

    def test_save_aborts_when_file_unreadable(self, files, monkeypatch):
        email_settings.save_email_settings({"password": "keep-me"})
        monkeypatch.setattr(email_settings, "read_for_update", lambda path: None)
        assert email_settings.save_email_settings({"password": "new"}) is False
        assert _read(files.email)["password"] == "keep-me"
