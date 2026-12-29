"""代理主备切换回归测试（proxy_url_backup / _pick_active_proxy）。

覆盖：
- 手动主 + 备用保存与读取
- 主端口通 → 主；主挂备通 → 备；都挂 → 回主
- 只有备用没有主 → 直接用备
- 探测结果 5 秒缓存内不重复探测；保存后缓存清空
- 清空手动设置后备用不再生效
"""

import pytest

from intelnexus.config import proxy_settings as ps


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    """隔离代理配置文件、系统代理检测与环境变量，并清空探测缓存。"""
    monkeypatch.setattr(ps, "PROXY_SETTINGS_FILE", str(tmp_path / "proxy_settings.json"))
    monkeypatch.setattr(ps, "detect_system_proxy", lambda: "")
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.delenv(key, raising=False)
    ps._probe_cache.clear()
    yield tmp_path
    ps._probe_cache.clear()


def test_save_and_read_primary_with_backup(isolated, monkeypatch):
    assert ps.save_proxy_settings({
        "proxy_url": "127.0.0.1:7890",
        "proxy_url_backup": "127.0.0.1:2080",
    })
    monkeypatch.setattr(ps, "_proxy_port_open", lambda u, timeout=0.8: "7890" in u)

    s = ps.get_proxy_settings()
    assert s["proxy_url"] == "http://127.0.0.1:7890"
    assert s["primary_url"] == "http://127.0.0.1:7890"
    assert s["backup_url"] == "http://127.0.0.1:2080"
    assert s["active_source"] == "primary"
    assert s["source"] == "manual"
    assert s["manual_url"] == "127.0.0.1:7890"
    assert s["manual_backup_url"] == "127.0.0.1:2080"


def test_primary_down_switches_to_backup(isolated, monkeypatch):
    ps.save_proxy_settings({
        "proxy_url": "http://127.0.0.1:7890",
        "proxy_url_backup": "http://127.0.0.1:2080",
    })
    monkeypatch.setattr(ps, "_proxy_port_open", lambda u, timeout=0.8: "2080" in u)

    s = ps.get_proxy_settings()
    assert s["proxy_url"] == "http://127.0.0.1:2080"
    assert s["active_source"] == "backup"
    assert ps.get_effective_proxy() == {
        "http": "http://127.0.0.1:2080",
        "https": "http://127.0.0.1:2080",
    }


def test_primary_recovers_after_cache_expires(isolated, monkeypatch):
    ps.save_proxy_settings({
        "proxy_url": "127.0.0.1:7890",
        "proxy_url_backup": "127.0.0.1:2080",
    })
    state = {"primary_up": False}
    monkeypatch.setattr(ps, "_proxy_port_open", lambda u, timeout=0.8: state["primary_up"] if "7890" in u else True)

    assert ps.get_proxy_settings()["active_source"] == "backup"

    # 主恢复：缓存过期后重新探测，自动切回主
    state["primary_up"] = True
    monkeypatch.setattr(ps, "_PROBE_TTL", 0.0)
    s = ps.get_proxy_settings()
    assert s["proxy_url"] == "http://127.0.0.1:7890"
    assert s["active_source"] == "primary"


def test_both_down_keeps_primary(isolated, monkeypatch):
    ps.save_proxy_settings({
        "proxy_url": "127.0.0.1:7890",
        "proxy_url_backup": "127.0.0.1:2080",
    })
    monkeypatch.setattr(ps, "_proxy_port_open", lambda u, timeout=0.8: False)

    s = ps.get_proxy_settings()
    assert s["proxy_url"] == "http://127.0.0.1:7890"
    assert s["active_source"] == "primary"


def test_backup_only_without_primary(isolated):
    # 未配主地址、未检测到系统代理，但填了备用：直接生效
    ps.save_proxy_settings({"proxy_url": "", "proxy_url_backup": "127.0.0.1:2080"})
    s = ps.get_proxy_settings()
    assert s["proxy_url"] == "http://127.0.0.1:2080"
    assert s["active_source"] == "backup"


def test_backup_with_system_proxy_primary(isolated, monkeypatch):
    # 自动检测到的系统代理当主，端口挂了自动切到手动备用
    ps.save_proxy_settings({"proxy_url": "", "proxy_url_backup": "127.0.0.1:2080"})
    monkeypatch.setattr(ps, "detect_system_proxy", lambda: "127.0.0.1:7890")
    monkeypatch.setattr(ps, "_proxy_port_open", lambda u, timeout=0.8: "2080" in u)

    s = ps.get_proxy_settings()
    assert s["source"] == "system"
    assert s["primary_url"] == "http://127.0.0.1:7890"
    assert s["proxy_url"] == "http://127.0.0.1:2080"
    assert s["active_source"] == "backup"


def test_probe_result_cached_within_ttl(isolated, monkeypatch):
    ps.save_proxy_settings({
        "proxy_url": "127.0.0.1:7890",
        "proxy_url_backup": "127.0.0.1:2080",
    })
    calls = []

    def fake_open(u, timeout=0.8):
        calls.append(u)
        return "7890" in u

    monkeypatch.setattr(ps, "_proxy_port_open", fake_open)
    ps.get_proxy_settings()
    ps.get_proxy_settings()
    assert calls == ["http://127.0.0.1:7890"]


def test_save_clears_probe_cache(isolated, monkeypatch):
    ps.save_proxy_settings({
        "proxy_url": "127.0.0.1:7890",
        "proxy_url_backup": "127.0.0.1:2080",
    })
    calls = []

    def fake_open(u, timeout=0.8):
        calls.append(u)
        return True

    monkeypatch.setattr(ps, "_proxy_port_open", fake_open)
    ps.get_proxy_settings()
    assert len(calls) == 1
    ps.save_proxy_settings({"proxy_url": "127.0.0.1:7890"})
    assert ps._probe_cache == {}
    ps.get_proxy_settings()
    assert len(calls) == 2


def test_clear_disables_backup(isolated, monkeypatch):
    ps.save_proxy_settings({
        "proxy_url": "127.0.0.1:7890",
        "proxy_url_backup": "127.0.0.1:2080",
    })
    ps.save_proxy_settings({"proxy_url": "", "proxy_url_backup": ""})
    monkeypatch.setattr(ps, "_proxy_port_open", lambda u, timeout=0.8: False)

    s = ps.get_proxy_settings()
    assert s["backup_url"] == ""
    assert s["proxy_url"] == ""
    assert s["active_source"] == "none"
