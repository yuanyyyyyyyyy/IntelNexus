"""站内检索后端 spec 声明与自动发现单测。

存在动机：验收「加一个新后端 = 只加 providers/<id>.py 一个文件」——
发现必须来自目录扫描、配置/缓存/优先级必须从 spec 推导，不能退回手写清单。
"""
import pkgutil
from unittest.mock import patch

import pytest

from intelnexus.config import search_settings as settings
from intelnexus.core.search import spec as spec_mod
from intelnexus.core.search.sitesearch import (
    PROVIDER_PRIORITY, get_site_search_backend, probe_site_search,
    provider_fields, provider_label, provider_spec, provider_specs,
    reset_site_search_backend,
)
from intelnexus.core.search.spec import (
    CredField, LocalizedText, ProviderSpec, discover_provider_specs,
)


def _cfg(**over):
    base = {"site_search_provider": "auto", "bocha_api_key": "",
            "google_cse_api_key": "", "google_cse_id": "",
            "brave_api_key": ""}
    base.update(over)
    return base


def test_discovered_specs_cover_three_backends_in_priority_order():
    ids = [s.id for s in provider_specs()]
    assert ids == ["bocha", "brave", "google_cse"]
    assert list(PROVIDER_PRIORITY) == ids


def test_google_cse_spec_declares_two_credential_fields():
    assert [f.key for f in provider_fields("google_cse")] == [
        "google_cse_api_key", "google_cse_id"]
    assert [f.key for f in provider_fields("bocha")] == ["bocha_api_key"]
    assert provider_fields("nonexistent") == ()
    assert provider_spec("nonexistent") is None


def test_provider_label_localized_and_falls_back_to_id():
    assert provider_label("bocha", "zh").startswith("博查")
    assert "Bocha" in provider_label("bocha", "en")
    assert provider_label("unknown-backend") == "unknown-backend"


def test_config_defaults_and_env_map_are_derived_from_specs():
    for s in provider_specs():
        for f in s.fields:
            assert f.key in settings._DEFAULTS
            if f.env:
                assert settings._ENV_MAP[f.key] == f.env
    assert "google_cse_id" in settings._DEFAULTS
    assert settings._ENV_MAP["google_cse_id"] == "GOOGLE_CSE_ID"


def test_backend_cache_key_follows_spec_fields():
    """改动 spec 声明的任一凭证字段都应重建实例（缓存键不再写死字段名）。"""
    reset_site_search_backend()
    a = get_site_search_backend(_cfg(
        site_search_provider="google_cse",
        google_cse_api_key="k", google_cse_id="cx-1"))
    b = get_site_search_backend(_cfg(
        site_search_provider="google_cse",
        google_cse_api_key="k", google_cse_id="cx-2"))
    assert a is not None and b is not None and a is not b
    reset_site_search_backend()


def test_unconfigured_probe_message_lists_every_spec_label():
    out = probe_site_search(_cfg())
    assert out["kind"] == "unconfigured"
    assert "博查" in out["message"] and "Brave" in out["message"]


def _fake_module_with_provider(spec):
    class _Mod:
        PROVIDER = spec
    return _Mod()


def test_discovery_picks_up_module_from_directory_scan(monkeypatch):
    """新增 providers/xxx.py 只要导出 PROVIDER 就会被发现，无需登记清单。"""
    fake = ProviderSpec(
        id="fake_backend",
        label=LocalizedText("假后端", "Fake"),
        priority=99,
        fields=(CredField(key="fake_api_key", label=LocalizedText("Fake Key"),
                          env="FAKE_API_KEY"),),
        build=lambda cfg: object(),
    )
    real_iter = pkgutil.iter_modules

    def fake_iter(path=None, prefix=""):
        real = list(real_iter(path, prefix))
        return real + [pkgutil.ModuleInfo(
            module_finder=None, name="fake_backend", ispkg=False)]

    real_import = __import__("importlib").import_module

    def fake_import(name, package=None):
        if name.endswith(".fake_backend"):
            return _fake_module_with_provider(fake)
        return real_import(name, package)

    monkeypatch.setattr(pkgutil, "iter_modules", fake_iter)
    monkeypatch.setattr("importlib.import_module", fake_import)

    ids = [s.id for s in spec_mod.discover_provider_specs()]
    assert ids[-1] == "fake_backend"
    assert "bocha" in ids


def test_duplicate_provider_id_is_rejected_at_discovery():
    a = ProviderSpec(id="dup", label=LocalizedText("A"), priority=1,
                     fields=(CredField(key="a_key", label=LocalizedText("a")),),
                     build=lambda cfg: object())
    b = ProviderSpec(id="dup", label=LocalizedText("B"), priority=2,
                     fields=(CredField(key="b_key", label=LocalizedText("b")),),
                     build=lambda cfg: object())

    def fake_import(name, package=None):
        return _fake_module_with_provider(b if name.endswith(".b") else a)

    with patch("pkgutil.iter_modules") as mock_iter, \
            patch("importlib.import_module", fake_import):
        mock_iter.return_value = [
            pkgutil.ModuleInfo(module_finder=None, name="a", ispkg=False),
            pkgutil.ModuleInfo(module_finder=None, name="b", ispkg=False),
        ]
        with pytest.raises(ValueError, match="重复"):
            spec_mod.discover_provider_specs()
