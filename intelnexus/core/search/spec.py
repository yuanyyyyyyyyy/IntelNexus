"""
声明式扩展契约（spec）
======================
把「扩展点长什么样」从各消费方的硬编码清单里抽出来，变成一份可自动发现的声明。

当前包含：
  - ``CredField`` / ``ProviderSpec``：站内检索后端（博查 / Brave / Google CSE 等）。
    每个后端在 ``sitesearch/providers/<id>.py`` 里导出一个 ``PROVIDER``，
    ``discover_provider_specs()`` 扫目录收齐——新增后端只加一个文件，
    界面、配置默认值、环境变量映射、缓存键、未配置提示全部自动跟着变。
  - ``SourceSpec``：内置数据源（Web / NVD / 小红书等）。
    每个源在 ``sources/<name>.py`` 里导出一个 ``SOURCE``，
    ``source_specs()`` 扫目录收齐——新增源只加一个文件，
    注册表构造、权重、开关、排序、来源标签、模式覆盖校验全部自动跟着变。

约束：
  - 本模块不依赖 streamlit / 具体后端实现，只做数据与发现；
  - 发现函数懒导入具体包，避免循环导入。
"""
from dataclasses import dataclass
from functools import lru_cache
from typing import Callable, Dict, Optional, Tuple


@dataclass(frozen=True)
class LocalizedText:
    """中英双语展示文本。中文必填，英文缺省回落中文。"""

    zh: str
    en: str = ""

    def resolve(self, lang: str = "zh") -> str:
        return self.en if lang == "en" and self.en else self.zh


@dataclass(frozen=True)
class CredField:
    """一条凭证输入字段（界面按此渲染输入框，配置按此生成默认值与环境变量映射）。"""

    key: str
    label: LocalizedText
    secret: bool = True
    required: bool = True
    env: str = ""
    placeholder: LocalizedText = LocalizedText("")


@dataclass(frozen=True)
class ProviderSpec:
    """站内检索后端声明。

    ``build(cfg) -> SiteSearchBackend``：用配置字典构造后端实例；
    ``on_change()``：保存/清除凭证后的副作用（可选，缺省走统一重置流程）。

    展示职责拆分：``label`` 只放干净名称（下拉/摘要/成功提示统一用它）；
    ``badge`` 放推荐/时效等策略词，只在说明区出现，不混进名称。
    ``error_hints``：按错误类别(kind)给出的后端专属解释（如博查 quota →
    余额不足），界面优先用它覆盖通用 ``site_search_err_{kind}`` 文案。
    """

    id: str
    label: LocalizedText
    priority: int
    fields: Tuple[CredField, ...]
    build: Callable[[Dict], object]
    apply_hint: LocalizedText = LocalizedText("")
    note: LocalizedText = LocalizedText("")
    on_change: Optional[Callable[[], None]] = None
    badge: LocalizedText = LocalizedText("")
    error_hints: Tuple[Tuple[str, LocalizedText], ...] = ()

    @property
    def field_keys(self) -> Tuple[str, ...]:
        return tuple(f.key for f in self.fields)


#: 站内检索后端「自动选择」（按 priority 择一）的特殊取值——界面/工厂/配置统一引用，
#: 不再各写一份字面量。
AUTO_PROVIDER = "auto"

#: 站内检索错误的合法类别（与 SiteSearchError.kind / UI 文案 key 一致）
ALLOWED_ERROR_KINDS = ("auth", "quota", "config", "network", "error", "unconfigured")


def cred_state(spec, cfg: Dict) -> str:
    """按 spec 的字段声明判定凭证状态：``configured`` / ``partial`` / ``unset``。

    ProviderSpec 的运行时真源仍是后端 ``is_configured()``（见
    ``sitesearch.provider_state``）；本函数用于区分「全部必填已填」与
    「只填了部分字段」（如 Google CSE 的 Key + CX 只填一项必须是 ``partial``）。
    """
    vals = [str(cfg.get(f.key, "") or "").strip() for f in spec.fields]
    required = [str(cfg.get(f.key, "") or "").strip()
                for f in spec.fields if f.required]
    if required and all(required):
        return "configured"
    return "partial" if any(vals) else "unset"


def _validate_provider_specs(specs) -> None:
    seen_ids = set()
    seen_field_keys = set()
    for spec in specs:
        if not spec.id:
            raise ValueError("ProviderSpec.id 不能为空")
        if spec.id in seen_ids:
            raise ValueError(f"ProviderSpec.id 重复: {spec.id}")
        seen_ids.add(spec.id)
        if not spec.fields:
            raise ValueError(f"ProviderSpec({spec.id}) 必须声明至少一个 CredField")
        for f in spec.fields:
            if not f.key:
                raise ValueError(f"ProviderSpec({spec.id}) 存在空字段 key")
            if f.key in seen_field_keys:
                raise ValueError(f"CredField.key 跨后端重复: {f.key}")
            seen_field_keys.add(f.key)
        for kind, _text in spec.error_hints:
            if kind not in ALLOWED_ERROR_KINDS:
                raise ValueError(
                    f"ProviderSpec({spec.id}) error_hints 含未知错误类别: {kind!r}")


def discover_provider_specs() -> Tuple[ProviderSpec, ...]:
    """扫描 ``core/search/sitesearch/providers/*.py`` 收集 ``PROVIDER``。

    按 priority 升序（小在前）返回；不维护任何手写清单。
    """
    import importlib
    import pkgutil

    from intelnexus.core.search.sitesearch import providers as pkg

    specs = []
    for mod in sorted(pkgutil.iter_modules(pkg.__path__), key=lambda m: m.name):
        if mod.name.startswith("_"):
            continue
        module = importlib.import_module(f"{pkg.__name__}.{mod.name}")
        spec = getattr(module, "PROVIDER", None)
        if isinstance(spec, ProviderSpec):
            specs.append(spec)
    _validate_provider_specs(specs)
    return tuple(sorted(specs, key=lambda s: (s.priority, s.id)))


# ---------------------------------------------------------------------------
# 数据源声明（SourceSpec）
# ---------------------------------------------------------------------------

#: 合法的源类别（与 core.search.source 的 CATEGORY_* 常量一致）。
_ALLOWED_SOURCE_CATEGORIES = (
    "web", "news", "darkweb", "custom", "threat_intel", "community", "exploit",
)

#: 源可声明的外部依赖（由界面行内提示消费，不参与构造）。
_ALLOWED_REQUIRES_PROVIDER = ("", "site_search")


@dataclass(frozen=True)
class SourceContext:
    """构造数据源实例时由注册表注入的运行时参数（替代各源各自读全局配置）。"""

    news_api_key: Optional[str] = None
    darkweb_advanced: bool = False
    tor_port: int = 9150
    ui_sites: Tuple = ()
    web_threads: int = 5


@dataclass(frozen=True)
class SourceSpec:
    """内置数据源声明。

    每个 ``core/search/sources/<name>.py`` 导出一个 ``SOURCE``；
    注册表、开关默认值、排序权重、来源展示名、模式覆盖校验全部从这里读，
    不再是散落在 registry / search_settings / source_meta / UI 里的手写清单。

    ``factory(ctx)``：用运行时上下文构造源实例（类本身不改）；
    ``toggle_key``：对应 ``config.py`` 的 ENABLE_* 键（空 = 常开无开关）；
    ``always_registered``：开关关闭时仍保留在注册表（暗网：开关语义是
    「是否启用暗网检索」的内部门控，不是从源列表移除）；
    ``en_only``：英文专属源，中文查询时降权；
    ``role``：报告来源角色（Primary / Secondary / Community / Research / Darkweb）。
    """

    name: str
    label: LocalizedText
    category: str
    order: int = 500
    weight: float = 1.0
    toggle_key: str = ""
    default_enabled: bool = False
    factory: Callable[[SourceContext], object] = None
    en_only: bool = False
    always_registered: bool = False
    requires_provider: str = ""
    role: str = ""


def _validate_source_specs(specs) -> None:
    seen_names = set()
    seen_toggles = set()
    for spec in specs:
        if not spec.name:
            raise ValueError("SourceSpec.name 不能为空")
        if spec.name in seen_names:
            raise ValueError(f"SourceSpec.name 重复: {spec.name}")
        seen_names.add(spec.name)
        if not spec.label.zh:
            raise ValueError(f"SourceSpec({spec.name}) 缺少中文展示名")
        if spec.category not in _ALLOWED_SOURCE_CATEGORIES:
            raise ValueError(
                f"SourceSpec({spec.name}) 类别非法: {spec.category!r}")
        if spec.weight <= 0:
            raise ValueError(f"SourceSpec({spec.name}) 权重必须为正数")
        if not callable(spec.factory):
            raise ValueError(f"SourceSpec({spec.name}) 缺少 factory")
        if spec.requires_provider not in _ALLOWED_REQUIRES_PROVIDER:
            raise ValueError(
                f"SourceSpec({spec.name}) 未知依赖: {spec.requires_provider!r}")
        if spec.toggle_key:
            if not spec.toggle_key.startswith("ENABLE_"):
                raise ValueError(
                    f"SourceSpec({spec.name}) toggle_key 须以 ENABLE_ 开头: "
                    f"{spec.toggle_key!r}")
            if spec.toggle_key in seen_toggles:
                raise ValueError(
                    f"SourceSpec.toggle_key 重复: {spec.toggle_key}")
            seen_toggles.add(spec.toggle_key)


@lru_cache(maxsize=1)
def source_specs() -> Tuple[SourceSpec, ...]:
    """扫描 ``core/search/sources/*.py`` 收集 ``SOURCE``（按 order 升序）。

    不维护手写清单：新增一个源只需新增一个导出 ``SOURCE`` 的模块文件。
    发现结果进程内缓存；测试需重新发现时调用 ``reset_source_specs_cache()``。
    """
    import importlib
    import pkgutil

    # 只扫包内模块：包 __init__ 已在首次 import 时加载全部适配器
    from intelnexus.core.search import sources as pkg

    specs = []
    for mod in sorted(pkgutil.iter_modules(pkg.__path__), key=lambda m: m.name):
        if mod.name.startswith("_"):
            continue
        module = importlib.import_module(f"{pkg.__name__}.{mod.name}")
        spec = getattr(module, "SOURCE", None)
        if isinstance(spec, SourceSpec):
            specs.append(spec)
    _validate_source_specs(specs)
    return tuple(sorted(specs, key=lambda s: (s.order, s.name)))


def reset_source_specs_cache() -> None:
    """清空数据源发现缓存（测试/热加载用）。"""
    source_specs.cache_clear()


def source_spec(name: str) -> Optional[SourceSpec]:
    """按源短名取声明；未知返回 None。"""
    for spec in source_specs():
        if spec.name == name:
            return spec
    return None


def source_toggle_defaults() -> Dict[str, bool]:
    """{ENABLE_*: 默认开关}，仅含有开关的源（常开源不出现）。"""
    return {s.toggle_key: bool(s.default_enabled)
            for s in source_specs() if s.toggle_key}
