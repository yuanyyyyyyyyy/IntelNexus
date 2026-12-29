"""数据源声明式 spec（SourceSpec）回归测试。

保障「加一个数据源只加一个文件」：
  - 所有内置源都在各自 sources/*.py 里导出 SOURCE，且被发现按 order 排序；
  - 注册表的构造、权重、开关过滤、英文源降权全部从 spec 读取；
  - 开关默认值 / 校验 / 来源展示名 / 模式覆盖都从 spec 推导；
  - 临时多一个 SOURCE 声明即可被注册表自动接纳（无需改 registry）；
  - 导入 search_settings 不得提前加载搜索包（否则暗网开关启动期被锁死）。
"""
import subprocess
import sys
from pathlib import Path

import pytest

from intelnexus.config import search_settings as ss
from intelnexus.core.search import spec as spec_mod
from intelnexus.core.search.registry import SearchSourceRegistry
from intelnexus.core.search.spec import (
    LocalizedText, SourceContext, SourceSpec, source_spec, source_specs,
)

ROOT = Path(__file__).resolve().parents[1]

EXPECTED_BUILTIN_NAMES = {
    "Web", "News", "DarkWeb", "SecRSS", "TechCommunity", "Qianxin",
    "NVD", "CISA_KEV", "CNVD", "arXiv", "HuggingFace",
    "AlienVault_OTX", "HackerNews", "ExploitDB", "Xiaohongshu",
}


def _patch_toggles(monkeypatch, overrides=None):
    base = dict(ss.get_source_toggles())
    base.update(overrides or {})
    monkeypatch.setattr(ss, "get_source_toggles", lambda: dict(base))
    return base


# ---------------------------------------------------------------------------
# 声明与发现
# ---------------------------------------------------------------------------

def test_every_builtin_source_declares_spec():
    names = {s.name for s in source_specs()}
    assert EXPECTED_BUILTIN_NAMES <= names
    assert len(source_specs()) == len(EXPECTED_BUILTIN_NAMES)


def test_specs_are_sorted_by_order_and_unique():
    specs = source_specs()
    assert [s.order for s in specs] == sorted(s.order for s in specs)
    assert len({s.name for s in specs}) == len(specs)
    assert len({s.toggle_key for s in specs if s.toggle_key}) == len(
        [s for s in specs if s.toggle_key])


def test_spec_validation_rejects_bad_declarations():
    from intelnexus.core.search.spec import _validate_source_specs

    good = dict(
        name="X", label=LocalizedText("测试"), category="web",
        factory=lambda ctx: object(),
    )
    with pytest.raises(ValueError, match="类别非法"):
        _validate_source_specs([SourceSpec(**{**good, "category": "nope"})])
    with pytest.raises(ValueError, match="name 重复"):
        _validate_source_specs([SourceSpec(**good), SourceSpec(**good)])
    with pytest.raises(ValueError, match="toggle_key"):
        _validate_source_specs([SourceSpec(**good, toggle_key="NOT_ENABLE")])
    with pytest.raises(ValueError, match="缺少 factory"):
        _validate_source_specs([SourceSpec(**{**good, "factory": None})])
    with pytest.raises(ValueError, match="未知依赖"):
        _validate_source_specs([SourceSpec(**good, requires_provider="nope")])


def test_factory_builds_source_matching_spec_identity():
    ctx = SourceContext()
    for spec in source_specs():
        src = spec.factory(ctx)
        assert src.name == spec.name, f"{spec.name} 构造出的源名不一致"
        assert src.category == spec.category, f"{spec.name} 类别与 spec 不一致"


def test_source_spec_lookup_by_name():
    assert source_spec("NVD").weight == 2.0
    assert source_spec("Xiaohongshu").requires_provider == "site_search"
    assert source_spec("不存在") is None


# ---------------------------------------------------------------------------
# 开关：默认值 / 往返 / 校验
# ---------------------------------------------------------------------------

def test_toggle_defaults_derived_from_specs():
    from intelnexus.core.search.spec import source_toggle_defaults
    defaults = source_toggle_defaults()
    assert defaults == {
        "ENABLE_DARKWEB": False,
        "ENABLE_NVD": False,
        "ENABLE_CISA_KEV": False,
        "ENABLE_CNVD": False,
        "ENABLE_ARXIV": False,
        "ENABLE_HUGGINGFACE": False,
        "ENABLE_OTX": False,
        "ENABLE_HN": True,
        "ENABLE_EXPLOITDB": False,
        "ENABLE_XIAOHONGSHU": False,
    }
    # 常开源（Web/News/SecRSS/TechCommunity/Qianxin）不产生开关
    assert "ENABLE_WEB" not in defaults


def test_toggle_save_and_read_roundtrip(tmp_path, monkeypatch):
    path = tmp_path / "search_settings.json"
    monkeypatch.setattr(ss, "SEARCH_SETTINGS_FILE", str(path))
    monkeypatch.setattr(ss, "apply_source_toggles", lambda toggles: None)
    for env in ss.get_source_toggles():
        monkeypatch.delenv(env, raising=False)

    assert ss.set_source_toggle("ENABLE_NVD", True) is True
    assert ss.get_source_toggles()["ENABLE_NVD"] is True
    # 与默认值不同的项才落盘（HN 默认 True 显式保存 False 才写入）
    assert ss.set_source_toggle("ENABLE_HN", False) is True
    stored = __import__("json").loads(path.read_text(encoding="utf-8"))
    assert stored["source_toggles"] == {"ENABLE_NVD": True, "ENABLE_HN": False}


def test_unknown_toggle_key_rejected(monkeypatch):
    monkeypatch.setattr(ss, "apply_source_toggles", lambda toggles: None)
    assert ss.set_source_toggle("ENABLE_NOT_A_SOURCE", True) is False


# ---------------------------------------------------------------------------
# 注册表：构造 / 权重 / 过滤全部来自 spec
# ---------------------------------------------------------------------------

def _preset_records(enabled=True):
    from intelnexus.core.search.adapters import adapter_specs
    return [{
        "id": f"preset_{a.type}", "type": a.type, "name": a.preset_name,
        "category": a.category, "enabled": enabled, "purposes": ["search"],
        "origin": "preset", "weight": a.weight,
    } for a in adapter_specs() if a.preset]


def test_registry_builds_sources_from_specs_and_weights(monkeypatch):
    from intelnexus.config import sources as sources_cfg
    monkeypatch.setattr(sources_cfg, "list_source_records",
                        lambda: _preset_records(enabled=True))
    reg = SearchSourceRegistry(news_api_key=None)
    builtin_names = {type(s).__name__ for s in reg._builtin}
    assert "NVDSearchSource" in builtin_names
    assert "XiaohongshuSource" in builtin_names
    for spec in source_specs():
        assert reg._source_weights[spec.name] == spec.weight


def test_registry_skips_disabled_records_but_keeps_always_registered(monkeypatch):
    from intelnexus.config import sources as sources_cfg
    monkeypatch.setattr(sources_cfg, "list_source_records",
                        lambda: _preset_records(enabled=False))
    reg = SearchSourceRegistry(news_api_key=None)
    names = {s.name for s in reg._builtin}
    # 统一存储 enabled=False 的预置源不注册；只有暗网 always_registered 保留实例
    # （其记录开关是内部检索门控，实例保留用于门控语义）
    assert "DarkWeb" in names
    for n in ("Web", "News", "SecRSS", "TechCommunity", "Qianxin", "NVD",
              "Xiaohongshu"):
        assert n not in names


def test_adding_a_spec_file_register_auto_includes_source(monkeypatch, tmp_path):
    """只追加一个 SourceSpec 声明，适配器发现/预置播种/注册表/权重全自动跟随。"""
    from intelnexus.config import sources as sources_cfg
    from intelnexus.core.search.adapters import reset_adapter_cache
    from intelnexus.core.search.source import BaseSearchSource

    class FakeSource(BaseSearchSource):
        def __init__(self):
            super().__init__(name="Fake", category="web")

        def search(self, query, max_results=20):
            return []

    fake = SourceSpec(
        name="Fake",
        label=LocalizedText("演练源", "Fake"),
        category="web",
        order=999,
        weight=1.7,
        toggle_key="ENABLE_FAKE",
        default_enabled=True,
        factory=lambda ctx: FakeSource(),
    )
    base = spec_mod.source_specs()
    monkeypatch.setattr(spec_mod, "source_specs", lambda: base + (fake,))
    monkeypatch.setattr(sources_cfg, "SOURCES_FILE", str(tmp_path / "sources.json"))
    _patch_toggles(monkeypatch, {"ENABLE_FAKE": True})
    reset_adapter_cache()
    try:
        reg = SearchSourceRegistry(news_api_key=None)
        fake_src = next((s for s in reg._builtin if s.name == "Fake"), None)
        assert fake_src is not None
        assert reg._source_weights["Fake"] == 1.7
        # 关闭该预置记录即不再注册（走统一记录的 enabled，无需改 registry 代码）
        assert sources_cfg.toggle_source("preset_fake", False) is True
        reg2 = SearchSourceRegistry(news_api_key=None)
        assert all(s.name != "Fake" for s in reg2._builtin)
    finally:
        reset_adapter_cache()


# ---------------------------------------------------------------------------
# 模式覆盖 / 展示名 / 启动顺序
# ---------------------------------------------------------------------------

def test_modes_cover_every_spec_category():
    from intelnexus.core.search.modes import assert_all_categories_covered
    assert_all_categories_covered()  # 不抛即通过


def test_source_labels_derived_from_spec_labels():
    from intelnexus.core.search.source_meta import SOURCE_LABELS, source_label
    for spec in source_specs():
        assert SOURCE_LABELS[spec.name] == spec.label.zh
    assert source_label("HackerNews") == "Hacker News"
    assert source_label("Unregistered") == "Unregistered"


def test_import_search_settings_does_not_preload_search_package():
    """search_settings 必须懒发现：顶层 import core.search 会在 config 导入期
    提前加载暗网模块，把启动时已保存的 ENABLE_DARKWEB 锁死为导入期默认值。"""
    code = (
        "import sys; import intelnexus.config.search_settings as s; "
        "print('PRELOADED' if 'intelnexus.core.search' in sys.modules "
        "else 'CLEAN')"
    )
    out = subprocess.run([sys.executable, "-c", code], cwd=str(ROOT),
                         capture_output=True, text=True, timeout=60)
    assert "CLEAN" in out.stdout, out.stdout + out.stderr


def test_saved_darkweb_toggle_applies_before_darkweb_imports(tmp_path):
    """启动顺序回归：data/search_settings.json 里保存的 ENABLE_DARKWEB=true
    必须生效到 darkweb.ENABLE_DARKWEB（即使环境变量为 false）。"""
    (tmp_path / "search_settings.json").write_text(
        '{"source_toggles": {"ENABLE_DARKWEB": true}}', encoding="utf-8")
    env = dict(**__import__("os").environ)
    env["INTELNEXUS_DATA_DIR"] = str(tmp_path)
    env["ENABLE_DARKWEB"] = "false"
    code = (
        "import config; import intelnexus.search_app.darkweb as dw; "
        "print('GATES', bool(config.ENABLE_DARKWEB), bool(dw.ENABLE_DARKWEB))"
    )
    out = subprocess.run([sys.executable, "-c", code], cwd=str(ROOT),
                         capture_output=True, text=True, timeout=90, env=env)
    assert "GATES True True" in out.stdout, out.stdout + out.stderr
