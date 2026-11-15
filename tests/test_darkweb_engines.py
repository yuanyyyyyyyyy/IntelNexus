"""R10f：OnionLand / Tor66 引擎接线回归（高级模式）。

批次F2（2026-10-22）：实现经统一出口层（net.make_session → requests.Session），
patch 目标从 requests.get 改为 requests.Session，tor 代理断言落到会话属性上。
"""
from unittest.mock import MagicMock, patch

import requests

from intelnexus.search_app import darkweb as dw


def _resp(html):
    return MagicMock(status_code=200, text=html)


def test_fetch_onionland_parses_onion_links():
    html = '<a href="http://abc.onion/page">Market Item</a>'
    with patch.object(requests, "Session") as session_cls:
        session_cls.return_value.request.return_value = _resp(html)
        results = dw.fetch_onionland_search("query", tor_port=2080)
    assert results and results[0]["source"] == "OnionLand"
    assert results[0]["link"] == "http://abc.onion/page"
    # tor 代理必须落在会话上（socks5h + 指定端口）——R17b 语义：显式代理权威
    proxies = session_cls.return_value.proxies
    assert "socks5h://127.0.0.1:2080" in proxies["http"]


def test_fetch_tor66_parses_onion_links():
    html = '<a href="http://def.onion/x">Shop Entry</a>'
    with patch.object(requests, "Session") as session_cls:
        session_cls.return_value.request.return_value = _resp(html)
        results = dw.fetch_tor66_search("query", tor_port=2080)
    assert results and results[0]["source"] == "Tor66"
    assert "socks5h://127.0.0.1:2080" in session_cls.return_value.proxies["http"]


def test_advanced_mode_calls_new_engines(monkeypatch):
    monkeypatch.setattr(dw, "ENABLE_DARKWEB", True)
    with patch.object(dw, "fetch_ahmia_results", return_value=[]), \
         patch.object(dw, "fetch_onionlink_search", return_value=[]), \
         patch.object(dw, "fetch_tordex_search", return_value=[]), \
         patch.object(dw, "fetch_onionland_search",
                      return_value=[{"title": "X", "link": "http://x.onion",
                                     "source": "OnionLand"}]), \
         patch.object(dw, "fetch_tor66_search", return_value=[]), \
         patch.object(dw, "get_custom_onion_sites", return_value=[]):
        results = dw.get_darkweb_results("q", advanced_mode=True)
    assert any(r["source"] == "OnionLand" for r in results)
