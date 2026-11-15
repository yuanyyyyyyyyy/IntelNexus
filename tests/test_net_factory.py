"""批次F1：统一 HTTP 出口层（intelnexus/core/net.py）policy 语义测试。

全部离线：不发起真实网络请求，代理合并语义用 requests 自身的
Session.merge_environment_settings 验证——这正是 R17b 事故的机制层。
"""
from unittest.mock import MagicMock, patch

import pytest

from intelnexus.core import net


# ---------------------------------------------------------------------------
# make_session：五种 policy 的会话形态
# ---------------------------------------------------------------------------

def test_env_policy_keeps_requests_default():
    """policy="env"：trust_env=True（跟随环境代理，requests 原生默认）。"""
    s = net.make_session("env")
    assert s.trust_env is True
    assert s.proxies == {}


def test_direct_policy_blocks_env():
    """policy="direct"：trust_env=False，无显式代理。"""
    s = net.make_session("direct")
    assert s.trust_env is False
    assert s.proxies == {}


def test_tor_policy_uses_socks5h():
    """policy="tor"：socks5h + 显式端口。"""
    s = net.make_session("tor", tor_port=2080)
    assert s.trust_env is False
    assert s.proxies == {
        "http": "socks5h://127.0.0.1:2080",
        "https": "socks5h://127.0.0.1:2080",
    }


def test_tor_policy_default_port_from_env(monkeypatch):
    monkeypatch.setenv("TOR_PROXY_PORT", "2080")
    s = net.make_session("tor")
    assert s.proxies["http"] == "socks5h://127.0.0.1:2080"


def test_tor_policy_default_port_fallback_9150(monkeypatch):
    monkeypatch.delenv("TOR_PROXY_PORT", raising=False)
    s = net.make_session("tor")
    assert s.proxies["http"] == "socks5h://127.0.0.1:9150"


def test_explicit_policy_is_authoritative():
    """policy="explicit"：传入的代理必须生效。"""
    p = {"http": "http://127.0.0.1:7890", "https": "http://127.0.0.1:7890"}
    s = net.make_session("explicit", proxies=p)
    assert s.trust_env is False
    assert s.proxies == dict(p)


def test_explicit_policy_without_proxies_is_direct():
    s = net.make_session("explicit", proxies=None)
    assert s.trust_env is False
    assert s.proxies == {}


def test_config_policy_applies_effective_proxy():
    """policy="config"：应用 get_effective_proxy() 的三层合并结果。"""
    p = {"http": "http://127.0.0.1:7891", "https": "http://127.0.0.1:7891"}
    with patch("intelnexus.config.proxy_settings.get_effective_proxy",
               return_value=p):
        s = net.make_session("config")
    assert s.trust_env is False
    assert s.proxies == p


def test_config_policy_unconfigured_is_direct():
    with patch("intelnexus.config.proxy_settings.get_effective_proxy",
               return_value=None):
        s = net.make_session("config")
    assert s.trust_env is False
    assert s.proxies == {}


def test_unknown_policy_raises():
    with pytest.raises(ValueError):
        net.make_session("yolo")


# ---------------------------------------------------------------------------
# 重试适配器：None=裸会话（迁移保行为），int=标准 Retry
# ---------------------------------------------------------------------------

def test_no_retries_by_default_is_bare_session():
    s = net.make_session("direct")
    adapter = s.get_adapter("https://example.com")
    assert adapter.max_retries.total == 0


def test_retries_mounts_standard_retry():
    s = net.make_session("direct", retries=3)
    adapter = s.get_adapter("https://example.com")
    assert adapter.max_retries.total == 3
    assert adapter.max_retries.status_forcelist == [500, 502, 503, 504]


# ---------------------------------------------------------------------------
# R17b 核心回归：env 代理不得压掉显式会话代理
# ---------------------------------------------------------------------------

def test_env_never_overrides_explicit_session_proxy(monkeypatch):
    """R17b 机制层回归：设置了显式代理的会话在 env 代理存在时必须不被覆盖。

    用 requests 自身的 merge_environment_settings 验证合并结果，
    完全离线，不发真实请求。
    """
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:7890")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:7890")

    tor_session = net.make_session("tor", tor_port=2080)
    merged = tor_session.merge_environment_settings(
        "http://example.onion/", proxies={}, stream=False, verify=True, cert=None)
    assert merged["proxies"] == tor_session.proxies

    explicit = {"http": "http://127.0.0.1:7891", "https": "http://127.0.0.1:7891"}
    ex_session = net.make_session("explicit", proxies=explicit)
    merged = ex_session.merge_environment_settings(
        "http://example.com/", proxies={}, stream=False, verify=True, cert=None)
    assert merged["proxies"] == explicit


def test_env_policy_still_follows_environment(monkeypatch):
    """对照组：policy="env" 的会话确实跟随环境代理（保持普通源现状）。"""
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:7890")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:7890")
    s = net.make_session("env")
    merged = s.merge_environment_settings(
        "http://example.com/", proxies={}, stream=False, verify=True, cert=None)
    assert merged["proxies"].get("http") == "http://127.0.0.1:7890"


# ---------------------------------------------------------------------------
# http_request / http_get / http_post：一次性请求包装
# ---------------------------------------------------------------------------

def test_http_request_uses_policy_and_closes_session():
    with patch.object(net.requests, "Session", return_value=MagicMock()) as m:
        net.http_get("http://example.com", policy="tor", tor_port=2080,
                     timeout=5, headers={"User-Agent": "x"})
    session = m.return_value
    session.request.assert_called_once()
    args, kwargs = session.request.call_args
    assert args[0] == "GET"
    assert args[1] == "http://example.com"
    assert kwargs["timeout"] == 5
    assert kwargs["headers"] == {"User-Agent": "x"}
    session.close.assert_called_once()


def test_http_post_passes_json_payload():
    with patch.object(net.requests, "Session", return_value=MagicMock()) as m:
        net.http_post("http://example.com/hook", policy="env", timeout=10,
                      json={"msg": "hi"})
    args, kwargs = m.return_value.request.call_args
    assert args[0] == "POST"
    assert kwargs["json"] == {"msg": "hi"}


def test_http_request_closes_session_even_on_error():
    session = MagicMock()
    session.request.side_effect = ConnectionError("boom")
    with patch.object(net.requests, "Session", return_value=session):
        with pytest.raises(ConnectionError):
            net.http_get("http://example.com", policy="direct", timeout=1)
    session.close.assert_called_once()
