"""
站内定向检索后端
================
按 ``search_settings`` 的配置解析出可用的 Provider（博查 / Brave / Google CSE），
并以模块级缓存复用实例；凭证变更后由 ``reset_site_search_backend()`` 失效。

Provider 声明（id / 展示名 / 字段 / 优先级 / 构造函数）全部来自
``sitesearch/providers/*.py`` 的 ``PROVIDER``，由 ``discover_provider_specs()``
自动发现——本模块不再维护手写清单、缓存键字段与提示文案。

Provider 选择：
- ``site_search_provider`` 为 ``auto``（默认）时，按 spec 的 priority 升序
  择第一个「已配置」的 Provider；
- 显式指定某 Provider 但该 Provider 凭证不全时，视为不可用（不静默回退到另一家，
  避免用户以为在用 A 实际在用 B）；
- 传入**未知**的 Provider 串（如拼写错误）时记 warning 并按 ``auto`` 处理，
  避免静默行为，也避免一个拼写错误让功能整体不可用。

**扩展点**：新增 Provider 只需在 ``sitesearch/providers/`` 加一个文件并导出
``PROVIDER = ProviderSpec(...)``；界面、配置、缓存、提示自动跟着变，
核心系统与 ``SiteScopedSource`` 均无需改动。
"""
import threading
import time
from typing import Dict, List, Optional, Tuple, Union

from intelnexus.core.logger import get_logger
from intelnexus.core.search.spec import (
    AUTO_PROVIDER, CredField, ProviderSpec, cred_state, discover_provider_specs,
)
from intelnexus.core.search.sitesearch.base import (
    SiteSearchBackend, SiteSearchError, redact_secrets,
)
# 向后兼容再导出（非注册清单；真正的注册来源是 providers/*.py 的 PROVIDER）
from intelnexus.core.search.sitesearch.bocha import BochaBackend
from intelnexus.core.search.sitesearch.brave import BraveBackend
from intelnexus.core.search.sitesearch.google_cse import GoogleCSEBackend

logger = get_logger(__name__)

__all__ = [
    "SiteSearchBackend", "SiteSearchError",
    "BochaBackend", "GoogleCSEBackend", "BraveBackend",
    "PROVIDER_PRIORITY", "resolve_provider", "available_providers",
    "get_site_search_backend", "reset_site_search_backend", "probe_site_search",
    "provider_specs", "provider_spec", "provider_fields", "provider_label",
    "provider_state", "provider_missing_fields",
]

#: 自动发现的后端声明（按 priority 升序）。模块级缓存：目录扫描只在导入时一次。
_PROVIDER_SPECS: Tuple[ProviderSpec, ...] = discover_provider_specs()

#: auto 模式下的选择优先级（由 spec.priority 排序推导，不再手写）。
#: 博查优先（国内直连免代理，当前推荐路径）；Google CSE 排末位——已声明
#: 「不再向新客户开放」，仅保留给存量 Key。优先级顺序由各 spec 的 priority 决定。
PROVIDER_PRIORITY = tuple(s.id for s in _PROVIDER_SPECS)

#: Provider 名 → 构造函数（由 spec.build 推导；保留模块级变量以便测试替换）。
_BUILDERS = {s.id: s.build for s in _PROVIDER_SPECS}

_backend_cache: Optional[SiteSearchBackend] = None
_backend_cache_key = None
_backend_cache_lock = threading.Lock()


def provider_specs() -> Tuple[ProviderSpec, ...]:
    """所有已发现的后端声明（按 priority 升序）。"""
    return _PROVIDER_SPECS


def provider_spec(provider_id: str) -> Optional[ProviderSpec]:
    """按 id 取后端声明；未知返回 None。"""
    for spec in _PROVIDER_SPECS:
        if spec.id == provider_id:
            return spec
    return None


def provider_fields(provider_id: str) -> Tuple[CredField, ...]:
    """该后端的凭证字段声明；未知后端返回空元组。"""
    spec = provider_spec(provider_id)
    return spec.fields if spec else ()


def provider_label(provider_id: str, lang: str = "zh") -> str:
    """后端展示名（按当前语言，干净名称不含策略词）；未知 id 原样返回。"""
    spec = provider_spec(provider_id)
    return spec.label.resolve(lang) if spec else provider_id


def provider_state(spec: Union[ProviderSpec, str], cfg: Optional[Dict] = None) -> str:
    """后端凭证状态：``configured`` / ``partial`` / ``unset``。

    以后端 ``is_configured()`` 为唯一真源（与工厂选后端同一口径），不再由界面
    按「任一字段非空」自算——多字段后端（Google CSE 的 Key + CX）只填一项时
    返回 ``partial``，避免「显示已配置却实际不可用」。
    """
    if isinstance(spec, str):
        spec = provider_spec(spec)
    cfg = _load_config() if cfg is None else cfg
    if spec is None:
        return "unset"
    builder = _BUILDERS.get(spec.id) or getattr(spec, "build", None)
    configured = False
    if builder is not None:
        try:
            configured = bool(builder(cfg).is_configured())
        except Exception as e:
            logger.warning(f"判断后端 {spec.id} 配置状态失败: {e}")
    if configured:
        return "configured"
    # 有凭证但未通过 is_configured()（缺字段/校验未过）→ partial；全空 → unset
    return "unset" if cred_state(spec, cfg) == "unset" else "partial"


def provider_missing_fields(spec: Union[ProviderSpec, str],
                            cfg: Optional[Dict] = None) -> Tuple[str, ...]:
    """该后端尚未填写的必填字段 key（按 spec 声明顺序）；spec 可为 id。"""
    if isinstance(spec, str):
        spec = provider_spec(spec)
    cfg = _load_config() if cfg is None else cfg
    if spec is None or cfg is None:
        return ()
    return tuple(f.key for f in spec.fields
                 if f.required and not str(cfg.get(f.key, "") or "").strip())


def _cred_key(cfg: Dict, provider: str) -> Tuple:
    """后端缓存键：按该后端 spec 声明的字段名拼元组（新增字段无需改缓存逻辑）。"""
    keys = tuple(f.key for f in provider_fields(provider))
    return (provider,) + tuple(str(cfg.get(k, "") or "") for k in keys)


def _load_config() -> Dict:
    """读取站内检索配置；模块不可用时记 warning 并返回空配置（不抛出）。"""
    try:
        from intelnexus.config.search_settings import get_site_search_config
        return get_site_search_config() or {}
    except Exception as e:
        logger.warning(f"站内检索配置读取失败，按未配置处理: {e}")
        return {}


def _build(provider: str, cfg: Dict) -> SiteSearchBackend:
    return _BUILDERS[provider](cfg)


def resolve_provider(cfg: Optional[Dict] = None) -> str:
    """返回当前应使用的 Provider 名；无可用时返回空串。"""
    cfg = _load_config() if cfg is None else cfg
    wanted = str(cfg.get("site_search_provider", AUTO_PROVIDER)
                 or AUTO_PROVIDER).strip().lower()
    if wanted not in _BUILDERS and wanted != AUTO_PROVIDER:
        logger.warning(f"未知的站内检索 Provider {wanted!r}，按 auto 处理")
        wanted = AUTO_PROVIDER
    candidates = [wanted] if wanted in _BUILDERS else list(PROVIDER_PRIORITY)
    for name in candidates:
        if _build(name, cfg).is_configured():
            return name
    return ""


def available_providers(cfg: Optional[Dict] = None) -> List[str]:
    """返回已配置（凭证齐备）的 Provider 名列表。"""
    cfg = _load_config() if cfg is None else cfg
    return [n for n in PROVIDER_PRIORITY if _build(n, cfg).is_configured()]


def get_site_search_backend(cfg: Optional[Dict] = None) -> Optional[SiteSearchBackend]:
    """获取可用的站内检索后端实例（双检锁缓存）；未配置时返回 None。"""
    global _backend_cache, _backend_cache_key
    cfg = _load_config() if cfg is None else cfg
    provider = resolve_provider(cfg)
    if not provider:
        return None
    key = _cred_key(cfg, provider)
    with _backend_cache_lock:
        if _backend_cache is not None and _backend_cache_key == key:
            return _backend_cache
        _backend_cache = _build(provider, cfg)
        _backend_cache_key = key
        return _backend_cache


def probe_site_search(cfg: Optional[Dict] = None, domain: str = "") -> Dict:
    """最小成本自检：只回答「后端能不能通、Key 有没有效」。

    Args:
        domain: 自检目标域名。**强烈建议传站内源自己的域名**（如
            ``xiaohongshu.com``）：若留空会回落到占位域 ``example.com``，
            那么「该站点被后端限制 / include 限定失效」这类只在召回层可见的
            故障会被漏掉——自检照样 ok，源却始终取不到站内内容。

    不做端到端召回验证（那是「试搜」的职责、成本更高）——自检只发一次最小请求
    （1 条结果、不取摘要），且绕过缓存以保证结论来自当次真实请求。

    Returns:
        ``{"provider", "configured", "ok", "kind", "latency_ms", "message"}``。
        ``kind`` 取 ``ok`` / ``unconfigured`` / ``auth`` / ``quota`` / ``config`` /
        ``network`` / ``error``；``message`` 已 ``redact_secrets`` 脱敏
        （Google CSE 的 Key 走 query，异常消息会带出完整 URL）。

    成本提示：凭证有效时，博查等充值制后端会**消耗 1 次查询额度**；凭证无效
    （HTTP 401）不产生有效检索。UI 须在触发前向用户明示。
    """
    cfg = _load_config() if cfg is None else cfg
    provider = resolve_provider(cfg)
    if not provider:
        names = " / ".join(provider_label(s.id) for s in _PROVIDER_SPECS)
        return {"provider": "", "configured": False, "ok": False,
                "kind": "unconfigured", "latency_ms": 0.0,
                "message": f"未配置任何站内检索后端（{names}）"}

    def _result(ok: bool, kind: str, message: str, started: float) -> Dict:
        return {"provider": provider, "configured": True, "ok": ok, "kind": kind,
                "latency_ms": round((time.monotonic() - started) * 1000, 1),
                "message": redact_secrets(message)[:200]}

    backend = _build(provider, cfg)
    t0 = time.monotonic()
    try:
        backend.probe(domain)
    except SiteSearchError as e:
        logger.info(f"站内检索自检失败({e.kind}): {e}")
        return _result(False, e.kind, str(e), t0)
    except Exception as e:
        logger.warning(f"站内检索自检异常: {e}")
        return _result(False, "error", f"{type(e).__name__}: {e}", t0)
    return _result(True, "ok", "", t0)


def reset_site_search_backend() -> None:
    """清空后端实例缓存（凭证或 Provider 变更后调用，使下次重建）。"""
    global _backend_cache, _backend_cache_key
    with _backend_cache_lock:
        _backend_cache = None
        _backend_cache_key = None
