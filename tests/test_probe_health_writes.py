"""「测试」结论写健康表的闸门：``exercised_search``。

背景（2027-01-02 审计）：数据源管理的行内「测试」/「批量测试」与健康面板的
「联网检测」写同一张健康表，但前者的预置源探针只做前置条件 / HTTP 可达性检查
（``web`` / ``news`` 零网络直接成功）。健康表是检索管线熔断的依据，弱结论当
成功写入会把 down 源刷回 healthy 并清零失败链。

钉住四件事，全部离线：
1. 预置源探针 ``probe_source`` 恒 ``exercised_search=False``；
2. 自建源 ``test_source`` 的标志与被动口径等价（成功≈真实检索取到结果 /
   失败≈真实检索报错；被动只记观测的结果为 False）；
3. 面板闸门 ``_record_probe_if_exercised``：注册表内 + 标志为真才写，缺一不写；
4. 数据源管理的「异常」判定 ``_source_is_abnormal``：注册表内的源只认健康表，
   其余源只认上次测试——两处面板的异常数因此对得上；
5. onion 源的测试走 ``UserSource._fetch_onion`` 同款链路（Tor 回退 + 认证），
   不再对 .onion 地址裸 ``http_get``。
"""

from datetime import datetime
from types import SimpleNamespace

import pytest
import requests

from intelnexus.config import sources as src
from intelnexus.core.search import adapters as ad
from intelnexus.core.search import health

FEED = '<?xml version="1.0"?><rss version="2.0"><channel></channel></rss>'
LIST_HTML = ('<html><body><ul><li><a href="/x1">t1</a></li>'
             '<li><a href="/x2">t2</a></li></ul></body></html>')
ITEMS = [{"title": "t", "url": "https://e.com/1"}]


class _Resp:
    def __init__(self, status_code=200, text="", payload=None):
        self.status_code = status_code
        self.text = text
        self._payload = payload

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


def _http(resp, calls=None):
    """``http_get`` 桩：返回固定响应，可选记录请求过的 URL。"""
    def _stub(url, **kwargs):
        if calls is not None:
            calls.append(url)
        return resp
    return _stub


def _boom(url, **kwargs):
    raise requests.Timeout("slow")


@pytest.fixture(autouse=True)
def _offline(monkeypatch, tmp_path):
    monkeypatch.setattr("intelnexus.core.search.get_http_proxies", lambda: None)
    monkeypatch.setattr(health, "HEALTH_FILE", str(tmp_path / "source_health.json"))


# ---------------------------------------------------------------------------
# 1. 预置源探针：恒不写健康表
# ---------------------------------------------------------------------------

class TestPresetProbeNeverExercisesSearch:

    @pytest.mark.parametrize("typ", ["web", "news"])
    def test_composite_sources_succeed_without_network(self, typ, monkeypatch):
        calls = []
        monkeypatch.setattr("intelnexus.core.net.http_get", _http(_Resp(500), calls))
        r = ad.probe_source({"type": typ, "name": typ})
        assert r["success"] is True and r["latency_ms"] == 0
        assert r["exercised_search"] is False
        assert calls == []

    @pytest.mark.parametrize("typ,ok", [("darkweb", True), ("darkweb", False),
                                        ("xiaohongshu", False)])
    def test_readiness_checks_do_not_exercise_search(self, typ, ok, monkeypatch):
        # is_available 是 search_app.darkweb 里真实存在的名字；此前探针误导入裸名
        # darkweb_available，ImportError 被吞，暗网「测试」恒报不可用
        monkeypatch.setattr("intelnexus.search_app.darkweb.is_available", lambda: ok)
        monkeypatch.setattr("intelnexus.config.search_settings.get_site_search_config",
                            lambda: {})
        r = ad.probe_source({"type": typ, "name": typ})
        assert r["success"] is ok
        assert r["exercised_search"] is False

    @pytest.mark.parametrize("record", [
        {"type": "secrss"},
        {"type": "nvd"},
        {"type": "otx", "config": {"api_key": "k"}},
    ])
    def test_http_reachability_does_not_exercise_search(self, record, monkeypatch):
        monkeypatch.setattr("intelnexus.core.net.http_get", _http(_Resp(200)))
        r = ad.probe_source(record)
        assert r["success"] is True
        assert r["exercised_search"] is False

    def test_unsupported_probe(self):
        r = ad.probe_source({"type": "no-such-adapter"})
        assert r["success"] is False and r["exercised_search"] is False

    def test_custom_adapter_probe_defaults_to_false(self, monkeypatch):
        """适配器自定义 probe 未显式声明时按 False（fail-closed）。"""
        class _Adapter:
            probe = staticmethod(lambda rec, timeout=8: {"success": True, "latency_ms": 1,
                                                         "message": "自定义探针"})
        monkeypatch.setattr(ad, "adapter_spec", lambda typ: _Adapter())
        r = ad.probe_source({"type": "whatever"})
        assert r["success"] is True and r["exercised_search"] is False


# ---------------------------------------------------------------------------
# 2. 自建源 test_source：标志与被动口径等价
# ---------------------------------------------------------------------------

class TestUserSourceFlagMatchesPassiveSemantics:

    def _run(self, monkeypatch, resp, fetch_type, **kw):
        monkeypatch.setattr(src, "http_get", _http(resp))
        return src.test_source("https://example.com/x", fetch_type, **kw)

    def test_rss_feed_ok(self, monkeypatch):
        r = self._run(monkeypatch, _Resp(200, FEED), "rss")
        assert r["success"] is True and r["exercised_search"] is True

    def test_rss_200_but_not_feed_only_records_observation(self, monkeypatch):
        # 真实抓取对同一响应只得到空列表且无 last_error：被动不记失败
        r = self._run(monkeypatch, _Resp(200, "<html>ok</html>"), "rss")
        assert r["success"] is False and r["exercised_search"] is False

    def test_rss_http_error_only_records_observation(self, monkeypatch):
        r = self._run(monkeypatch, _Resp(503), "rss")
        assert r["success"] is False and r["exercised_search"] is False

    def test_rss_timeout_only_records_observation(self, monkeypatch):
        monkeypatch.setattr(src, "http_get", _boom)
        r = src.test_source("https://example.com/x", "rss")
        assert r["success"] is False and r["exercised_search"] is False

    def test_web_engine_is_reachability_only(self, monkeypatch):
        r = self._run(monkeypatch, _Resp(200, "<html>ok</html>"), "web_engine")
        assert r["success"] is True and r["exercised_search"] is False

    @pytest.mark.parametrize("payload,success,exercised", [
        ({"items": ITEMS}, True, True),      # 取到结果 ≈ 真实检索成功
        ({"items": []}, True, False),        # 路径正确但 0 条：被动只记观测
        ({"data": []}, False, True),         # 路径不匹配：真实抓取置 last_error
    ])
    def test_json_api_200(self, monkeypatch, payload, success, exercised):
        r = self._run(monkeypatch, _Resp(200, payload=payload), "json_api",
                      json_cfg={"json_items": "items"})
        assert r["success"] is success and r["exercised_search"] is exercised

    def test_json_api_invalid_json(self, monkeypatch):
        r = self._run(monkeypatch, _Resp(200, text="nope"), "json_api",
                      json_cfg={"json_items": "items"})
        assert r["success"] is False and r["exercised_search"] is True

    @pytest.mark.parametrize("fetch_type,kwargs", [
        ("json_api", {"json_cfg": {"json_items": "items"}}),
        ("css_list", {"css_cfg": {"css_item": "li"}}),
    ])
    def test_json_and_css_http_errors_are_passive_failures(self, monkeypatch, fetch_type, kwargs):
        r = self._run(monkeypatch, _Resp(503), fetch_type, **kwargs)
        assert r["success"] is False and r["exercised_search"] is True

    def test_json_timeout_is_passive_failure(self, monkeypatch):
        monkeypatch.setattr(src, "http_get", _boom)
        r = src.test_source("https://example.com/x", "json_api", json_cfg={"json_items": "items"})
        assert r["success"] is False and r["exercised_search"] is True

    def test_css_missing_selector_is_passive_failure(self, monkeypatch):
        r = self._run(monkeypatch, _Resp(200, "<html></html>"), "css_list", css_cfg={})
        assert r["success"] is False and r["exercised_search"] is True

    def test_css_selector_hit(self, monkeypatch):
        r = self._run(monkeypatch, _Resp(200, LIST_HTML), "css_list",
                      css_cfg={"css_item": "li", "css_title": "a", "css_link": "a"})
        assert r["success"] is True and r["exercised_search"] is True

    def test_css_selector_miss_only_records_observation(self, monkeypatch):
        r = self._run(monkeypatch, _Resp(200, LIST_HTML), "css_list",
                      css_cfg={"css_item": "article"})
        assert r["success"] is False and r["exercised_search"] is False

    @pytest.mark.parametrize("res,success,exercised", [
        ({"ok": True, "configured": True, "provider": "bocha", "latency_ms": 88}, True, True),
        ({"ok": False, "configured": True, "kind": "auth", "message": "bad key",
          "latency_ms": 30}, False, True),
        ({"ok": False, "configured": False, "kind": "unconfigured", "latency_ms": 0},
         False, False),   # 没发起查询：未配置不是检索路径的观测
    ])
    def test_site_scoped(self, monkeypatch, res, success, exercised):
        monkeypatch.setattr("intelnexus.config.search_settings.get_site_search_config", lambda: {})
        monkeypatch.setattr("intelnexus.core.search.sitesearch.probe_site_search",
                            lambda cfg, domain=None: res)
        r = src.test_source("https://example.com/x", "site_scoped")
        assert r["success"] is success and r["exercised_search"] is exercised

    @pytest.mark.parametrize("url", ["ftp://example.com/x", "http://127.0.0.1/x"])
    def test_rejected_before_any_request(self, monkeypatch, url):
        calls = []
        monkeypatch.setattr(src, "http_get", _http(_Resp(200), calls))
        r = src.test_source(url, "json_api", json_cfg={"json_items": "items"})
        assert r["success"] is False and r["exercised_search"] is False
        assert calls == []

    def test_record_normalizes_flag_for_preset(self):
        r = src.test_source_record({"origin": "preset", "type": "web", "name": "Web"})
        assert r["exercised_search"] is False

    def test_record_fallback_when_probe_raises(self, monkeypatch):
        def _raise(rec, timeout=8):
            raise RuntimeError("boom")
        monkeypatch.setattr(ad, "probe_source", _raise)
        r = src.test_source_record({"origin": "preset", "type": "web"})
        assert r["success"] is False and r["exercised_search"] is False


# ---------------------------------------------------------------------------
# 3. 面板闸门：注册表内 + exercised_search 才写
# ---------------------------------------------------------------------------

class TestPanelGate:

    def _seed_down(self, name="Web"):
        health.save_health(health.SourceHealth(
            source_name=name, status="down", consecutive_failures=6, fail_count=12))

    def test_preset_probe_success_cannot_clear_down_breaker(self):
        """审计 P1：零网络的「成功」曾把熔断中的源刷回 healthy。"""
        from intelnexus.ui import briefing_viewer as bv
        self._seed_down("Web")
        result = ad.probe_source({"type": "web", "name": "Web"})
        assert result["success"] is True
        assert bv._record_probe_if_exercised({"name": "Web"}, result, {"Web"}) is False
        after = health.get_health("Web")
        assert after.status == "down" and after.consecutive_failures == 6

    def test_exercised_result_in_registry_writes(self):
        from intelnexus.ui import briefing_viewer as bv
        self._seed_down("Web")
        ok = {"success": True, "latency_ms": 120.0, "exercised_search": True}
        assert bv._record_probe_if_exercised({"name": "Web"}, ok, {"Web"}) is True
        after = health.get_health("Web")
        assert after.status == "healthy" and after.consecutive_failures == 0

    def test_exercised_failure_in_registry_writes(self):
        from intelnexus.ui import briefing_viewer as bv
        bad = {"success": False, "latency_ms": 30.0, "message": "HTTP 503",
               "exercised_search": True}
        assert bv._record_probe_if_exercised({"name": "Alpha"}, bad, {"Alpha"}) is True
        assert health.get_health("Alpha").status == "degraded"

    def test_source_outside_registry_never_writes(self):
        """简报源 / 已停用预置源：即便走了检索路径也不写，避免制造僵尸条目。"""
        from intelnexus.ui import briefing_viewer as bv
        bad = {"success": False, "latency_ms": 5, "message": "x", "exercised_search": True}
        assert bv._record_probe_if_exercised({"name": "Ghost"}, bad, {"Web"}) is False
        ghost = health.get_health("Ghost")
        assert ghost.success_count == 0 and ghost.fail_count == 0

    def test_registry_unavailable_writes_nothing(self):
        from intelnexus.ui import briefing_viewer as bv
        ok = {"success": True, "latency_ms": 1.0, "exercised_search": True}
        assert bv._record_probe_if_exercised({"name": "Web"}, ok, None) is False

    def test_write_failure_does_not_raise(self, monkeypatch):
        from intelnexus.ui import briefing_viewer as bv
        def _raise(*args, **kwargs):
            raise OSError("disk full")
        monkeypatch.setattr(health, "record_probe_result", _raise)
        ok = {"success": True, "latency_ms": 1.0, "exercised_search": True}
        assert bv._record_probe_if_exercised({"name": "Web"}, ok, {"Web"}) is False


# ---------------------------------------------------------------------------
# 4. 「异常」口径：按注册表归属只认一个真源
# ---------------------------------------------------------------------------

def _entry(name, status, streak=0, ok=0):
    return health.SourceHealth(source_name=name, status=status,
                               consecutive_failures=streak, success_count=ok,
                               last_attempt=datetime.now().isoformat())


class TestAbnormalSingleSourceOfTruth:

    HEALTHY = {"NVD": _entry("NVD", "healthy", ok=3)}
    DOWN = {"Web": _entry("Web", "down", streak=6)}

    def test_registry_source_ignores_failed_last_test_when_healthy(self):
        """健康面板说正常，数据源管理不能因一条旧的 last_test=False 说异常。"""
        from intelnexus.ui import briefing_viewer as bv
        rec = {"name": "NVD", "purposes": ["search"], "last_test": {"success": False}}
        assert bv._source_is_abnormal(rec, self.HEALTHY, {"NVD"}) is False

    def test_registry_source_follows_health_even_if_last_test_ok(self):
        from intelnexus.ui import briefing_viewer as bv
        rec = {"name": "Web", "last_test": {"success": True}}
        assert bv._source_is_abnormal(rec, self.DOWN, {"Web"}) is True

    def test_registry_source_without_health_entry_is_not_abnormal(self):
        from intelnexus.ui import briefing_viewer as bv
        rec = {"name": "Web", "last_test": {"success": False}}
        assert bv._source_is_abnormal(rec, {}, {"Web"}) is False

    def test_feed_source_follows_last_test_only(self):
        """简报源不在注册表内：健康表里即便有同名条目也不看。"""
        from intelnexus.ui import briefing_viewer as bv
        failed = {"name": "Feed", "purposes": ["briefing"], "last_test": {"success": False}}
        passed = {"name": "Feed", "purposes": ["briefing"], "last_test": {"success": True}}
        registry = {"Web", "NVD"}
        assert bv._source_is_abnormal(
            failed, {"Feed": _entry("Feed", "healthy", ok=1)}, registry) is True
        assert bv._source_is_abnormal(
            passed, {"Feed": _entry("Feed", "down", streak=6)}, registry) is False

    def test_falls_back_to_purpose_when_registry_unavailable(self):
        from intelnexus.ui import briefing_viewer as bv
        search_rec = {"name": "Web", "purposes": ["search"], "last_test": {"success": False}}
        assert bv._source_is_abnormal(search_rec, {}, None) is False
        feed_rec = {"name": "Feed", "purposes": ["briefing"], "last_test": {"success": False}}
        assert bv._source_is_abnormal(feed_rec, {}, None) is True


# ---------------------------------------------------------------------------
# 5. onion 源测试：走真实链路，不再裸 http_get
# ---------------------------------------------------------------------------

ONION_REC = {"id": "src_on", "name": "Hidden", "type": "web", "fetch_type": "onion",
             "url": "http://hidden.onion/search", "requires_proxy": True}
TOR_FALLBACK = {"http": "socks5h://127.0.0.1:9150", "https": "socks5h://127.0.0.1:9150"}


class TestOnionSourceProbe:

    def _patch(self, monkeypatch, result=None, error=None, raise_exc=None):
        """``_fetch_onion`` 换成桩并记录调用；通用 ``http_get`` 桩记录是否被绕过。"""
        from intelnexus.core.search.sources import user_source as us

        calls, generic = [], []

        def _fetch(self, query, max_results):
            calls.append((query, max_results, self.url))
            if raise_exc is not None:
                raise raise_exc
            if error:
                self.last_error = error
            return list(result or [])

        monkeypatch.setattr(us.UserSource, "_fetch_onion", _fetch)
        monkeypatch.setattr(src, "http_get", _http(_Resp(200), generic))
        return calls, generic

    def test_results_mean_reachable_and_exercise_search(self, monkeypatch):
        calls, generic = self._patch(
            monkeypatch, result=[{"title": "t", "url": "http://hidden.onion/a"}])
        r = src.test_source_record(ONION_REC)
        assert r["success"] is True and r["exercised_search"] is True
        assert "洋葱站可用" in r["message"] and "1 条" in r["message"]
        assert calls == [("test", 5, ONION_REC["url"])]
        assert generic == []          # 不再对 .onion 地址裸 http_get

    def test_last_error_is_a_passive_failure(self, monkeypatch):
        self._patch(monkeypatch, error="onion: ConnectionError: Tor 未运行")
        r = src.test_source_record(ONION_REC)
        assert r["success"] is False and r["exercised_search"] is True
        assert r["message"] == "onion: ConnectionError: Tor 未运行"

    def test_exception_is_a_passive_failure(self, monkeypatch):
        self._patch(monkeypatch, raise_exc=RuntimeError("socks refused"))
        r = src.test_source_record(ONION_REC)
        assert r["success"] is False and r["exercised_search"] is True
        assert "RuntimeError" in r["message"]

    def test_reachable_without_links_only_records_observation(self, monkeypatch):
        self._patch(monkeypatch, result=[])
        r = src.test_source_record(ONION_REC)
        assert r["success"] is False and r["exercised_search"] is False

    def test_real_chain_uses_tor_fallback_and_record_auth(self, monkeypatch):
        """不打桩 _fetch_onion：无全局代理时建 Tor SOCKS5 会话，认证随记录生效。"""
        from intelnexus.core.search.sources import user_source as us

        captured = {}

        class _FakeSession:
            def __init__(self):
                self.headers = {}
                self.auth = None
                self.cookies = self

            def set(self, k, v):          # 兼作 cookies 对象
                captured["cookie"] = (k, v)

            def get(self, url, timeout):
                captured["url"], captured["timeout"] = url, timeout
                return SimpleNamespace(
                    status_code=200,
                    text='<html><a href="http://hidden.onion/post/1">A long title</a></html>')

        def _make_session(policy, proxies=None, retries=None):
            captured["policy"], captured["proxies"] = policy, proxies
            return _FakeSession()

        monkeypatch.setattr(us, "make_session", _make_session)
        monkeypatch.setattr(us, "get_tor_proxy_port", lambda: 9150)
        generic = []
        monkeypatch.setattr(src, "http_get", _http(_Resp(200), generic))
        rec = dict(ONION_REC, auth={"type": "cookie", "cookies": {"sid": "abc"}})
        r = src.test_source_record(rec)
        assert r["success"] is True and r["exercised_search"] is True
        assert captured["proxies"] == TOR_FALLBACK            # Tor SOCKS5 回退
        assert captured["policy"] == "explicit"
        assert captured["cookie"] == ("sid", "abc")           # 认证随记录生效
        assert captured["url"] == "http://hidden.onion/search?search=test"
        assert generic == []
