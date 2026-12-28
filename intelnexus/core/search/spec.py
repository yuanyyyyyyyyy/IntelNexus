"""
声明式扩展契约（spec）
======================
把「扩展点长什么样」从各消费方的硬编码清单里抽出来，变成一份可自动发现的声明。

当前包含：
  - ``CredField`` / ``ProviderSpec``：站内检索后端（博查 / Brave / Google CSE 等）。
    每个后端在 ``sitesearch/providers/<id>.py`` 里导出一个 ``PROVIDER``，
    ``discover_provider_specs()`` 扫目录收齐——新增后端只加一个文件，
    界面、配置默认值、环境变量映射、缓存键、未配置提示全部自动跟着变。

约束：
  - 本模块不依赖 streamlit / 具体后端实现，只做数据与发现；
  - 发现函数懒导入 ``sitesearch.providers`` 包，避免与 ``sitesearch`` 包初始化成环。
"""
from dataclasses import dataclass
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
    """

    id: str
    label: LocalizedText
    priority: int
    fields: Tuple[CredField, ...]
    build: Callable[[Dict], object]
    apply_hint: LocalizedText = LocalizedText("")
    note: LocalizedText = LocalizedText("")
    on_change: Optional[Callable[[], None]] = None

    @property
    def field_keys(self) -> Tuple[str, ...]:
        return tuple(f.key for f in self.fields)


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
