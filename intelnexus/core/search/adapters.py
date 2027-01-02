"""
数据源适配器注册表（AdapterSpec）
=================================
把「源类型/抓取与解析逻辑（代码）」与「源实例配置（数据）」分开：

- ``AdapterSpec`` 描述一种适配器：type（稳定标识）、展示名、类别、支持的用途、
  可编辑配置字段（Phase 3 起使用）、是否提供预置实例（preset）、构造函数等；
- 预置源（原内置通道）不再是特殊实体：首次启用时由 ``config.sources`` 播种成
  ``sources.json`` 中的普通记录（origin="preset"）；
- 用户自建源使用 ``rss`` / ``web_engine`` / ``onion`` / ``json_api`` / ``css_list``
  / ``site_scoped`` 六种适配器（无预置实例）。

本模块只负责声明与发现，不读写磁盘、不依赖 streamlit。
"""
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Callable, Dict, Optional, Tuple

from intelnexus.core.logger import get_logger
from intelnexus.core.search.source import BaseSearchSource
from intelnexus.core.search.spec import LocalizedText, SourceContext

logger = get_logger(__name__)

#: 用途标签（与 config.sources 的 PURPOSE_* 同值；此处独立定义避免循环依赖）
PURPOSE_SEARCH = "search"
PURPOSE_BRIEFING = "briefing"

#: 现有 SourceSpec.name → 适配器稳定 type 的显式映射。
#: 未登记的新源按 name.lower() 兜底，仍可自动发现（新增源无需回改本表）。
_BUILTIN_TYPE_BY_NAME: Dict[str, str] = {
    "Web": "web",
    "News": "news",
    "DarkWeb": "darkweb",
    "SecRSS": "secrss",
    "TechCommunity": "tech_community",
    "Qianxin": "qianxin",
    "NVD": "nvd",
    "CISA_KEV": "cisa_kev",
    "CNVD": "cnvd",
    "arXiv": "arxiv",
    "HuggingFace": "huggingface",
    "AlienVault_OTX": "otx",
    "HackerNews": "hackernews",
    "ExploitDB": "exploitdb",
    "Xiaohongshu": "xiaohongshu",
}


@dataclass(frozen=True)
class ConfigField:
    """适配器可编辑配置字段声明（界面按此生成编辑表单；Phase 3 起逐源使用）。"""

    key: str
    label: LocalizedText
    kind: str = "text"          # text / url / secret / number / list / json
    default: Any = ""
    required: bool = False
    advanced: bool = False
    help: LocalizedText = LocalizedText("")


@dataclass(frozen=True)
class AdapterSpec:
    """一种数据源适配器（代码侧"怎么做"）。"""

    type: str
    label: LocalizedText
    category: str
    order: int = 500
    weight: float = 1.0
    role: str = ""
    en_only: bool = False
    requires_provider: str = ""
    purposes_supported: Tuple[str, ...] = (PURPOSE_SEARCH,)
    config_fields: Tuple[ConfigField, ...] = ()
    #: 是否有预置实例（内置通道为 True；纯用户自建类型为 False）
    preset: bool = False
    #: 预置记录在注册表/健康表中的短名（如 "Web"、"NVD"），仅 preset=True 使用
    preset_name: str = ""
    #: 旧版兼容字段：用于迁移旧 source_toggles / 暗网 always_registered 语义
    toggle_key: str = ""
    default_enabled: bool = False
    always_registered: bool = False
    #: 构造源实例：build(record_config, ctx) -> BaseSearchSource
    build: Optional[Callable[[Dict, SourceContext], BaseSearchSource]] = None


def preset_id_for(adapter: AdapterSpec) -> str:
    """预置实例的稳定记录 id。"""
    return f"preset_{adapter.type}"


def _adapter_type_for_name(name: str) -> str:
    return _BUILTIN_TYPE_BY_NAME.get(name) or str(name).strip().lower() or "unknown"


def _build_preset_source(spec, cfg: Dict, ctx: SourceContext) -> BaseSearchSource:
    """用旧 SourceSpec 的 factory 构造实例，并应用记录上的身份与配置覆写。"""
    src = spec.factory(ctx)
    typ = _adapter_type_for_name(spec.name)
    apply_preset_config(src, typ, (cfg or {}).get("config"))
    if cfg.get("name"):
        src.name = str(cfg["name"])
    if cfg.get("category"):
        src.category = str(cfg["category"])
    if cfg.get("id") and not getattr(src, "source_id", None):
        src.source_id = cfg.get("id")
    return src


@lru_cache(maxsize=1)
def _preset_config_fields() -> Dict[str, Tuple[ConfigField, ...]]:
    """预置适配器的可编辑配置字段（默认值直接取各源模块常量，避免漂移）。"""
    from intelnexus.core.search.sources.arxiv_source import ARXIV_CATEGORIES, ArxivSource
    from intelnexus.core.search.sources.cisa_kev_source import KEV_URL
    from intelnexus.core.search.sources.cnvd_source import CNVDSource
    from intelnexus.core.search.sources.exploitdb_source import CSV_URL
    from intelnexus.core.search.sources.hackernews_source import HackerNewsSource
    from intelnexus.core.search.sources.huggingface_source import HuggingFaceSource
    from intelnexus.core.search.sources.nvd_source import NVDSearchSource
    from intelnexus.core.search.sources.otx_source import AlienVaultOTXSource
    from intelnexus.core.search.sources.qianxin_source import QianxinSource
    from intelnexus.core.search.sources.security_news_source import SecurityNewsSource
    from intelnexus.core.search.sources.tech_community_source import TECH_RSS_SOURCES

    base_lbl = LocalizedText("站点地址", "Base URL")
    key_lbl = LocalizedText("API Key（覆盖环境变量）", "API key (overrides env)")
    return {
        "news": (
            ConfigField(
                "news_api_key",
                LocalizedText("NewsAPI Key（可选，用于新闻检索增强）",
                              "NewsAPI key (optional, enhances news retrieval)"),
                kind="secret", default="",
                help=LocalizedText(
                    "未填时新闻源自动跳过 NewsAPI 通道（RSS / Bing / Google News 照常）；"
                    "填入后优先于 NEWS_API_KEY 环境变量",
                    "Empty = NewsAPI channel is skipped (RSS / Bing / Google News still run); "
                    "a saved key overrides the NEWS_API_KEY env var"),
            ),
        ),
        "secrss": (
            ConfigField("base_url", base_lbl, kind="url",
                        default=SecurityNewsSource.BASE_URL),
        ),
        "qianxin": (
            ConfigField("base_url", base_lbl, kind="url",
                        default=QianxinSource.BASE_URL),
        ),
        "cnvd": (
            ConfigField("base_url", base_lbl, kind="url",
                        default=CNVDSource.BASE_URL),
        ),
        "tech_community": (
            ConfigField("feeds", LocalizedText("RSS 子源列表（JSON）", "Feeds (JSON)"),
                        kind="json", default=[dict(x) for x in TECH_RSS_SOURCES]),
        ),
        "nvd": (
            ConfigField("base_url", LocalizedText("NVD API 地址", "NVD API URL"),
                        kind="url", default=NVDSearchSource.BASE_URL),
            ConfigField("api_key", key_lbl, kind="secret", default=""),
        ),
        "cisa_kev": (
            ConfigField("feed_url", LocalizedText("KEV JSON 地址", "KEV JSON URL"),
                        kind="url", default=KEV_URL),
        ),
        "exploitdb": (
            ConfigField("csv_url", LocalizedText("CSV 地址", "CSV URL"),
                        kind="url", default=CSV_URL),
        ),
        "otx": (
            ConfigField("base_url", LocalizedText("OTX API 地址", "OTX API URL"),
                        kind="url", default=AlienVaultOTXSource.BASE_URL),
            ConfigField("api_key", key_lbl, kind="secret", default=""),
        ),
        "arxiv": (
            ConfigField("base_url", LocalizedText("arXiv RSS 地址", "arXiv RSS URL"),
                        kind="url", default=ArxivSource.BASE_URL),
            ConfigField("categories",
                        LocalizedText("关键词→分类映射（JSON）", "Keyword to category map (JSON)"),
                        kind="json", default=dict(ARXIV_CATEGORIES)),
        ),
        "huggingface": (
            ConfigField("rss_url", LocalizedText("RSS 地址", "RSS URL"),
                        kind="url", default=HuggingFaceSource.RSS_URL),
        ),
        "hackernews": (
            ConfigField("base_url", LocalizedText("Algolia API 地址", "Algolia API URL"),
                        kind="url", default=HackerNewsSource.BASE_URL),
        ),
    }


#: 配置字段 key → 预置源实例属性名
_CONFIG_ATTR = {
    "base_url": "BASE_URL",
    "rss_url": "RSS_URL",
    "feed_url": "kev_url",
    "csv_url": "csv_url",
    "feeds": "feeds",
    "categories": "categories",
    "api_key": "_api_key",
    "news_api_key": "api_key",
}


def _normalize_config_value(key: str, value: Any):
    """规范化一条配置值；None 表示无效或留空（保留源码默认）。"""
    if key == "feeds":
        if not isinstance(value, list):
            return None
        out = []
        for item in value:
            if not isinstance(item, dict):
                continue
            url = str(item.get("url") or "").strip()
            if not url:
                continue
            out.append({
                "name": str(item.get("name") or url)[:40],
                "url": url,
                "type": str(item.get("type") or "rss")[:30],
            })
        return out or None
    if key == "categories":
        if not isinstance(value, dict):
            return None
        out = {str(k).strip(): str(v).strip() for k, v in value.items()
               if str(k).strip() and str(v).strip()}
        return out or None
    if key in ("api_key", "news_api_key"):
        val = str(value or "").strip()
        return val or None
    if key in ("base_url", "rss_url", "feed_url", "csv_url"):
        val = str(value or "").strip()
        return val.rstrip("/") if val else None
    return value


def apply_preset_config(src: BaseSearchSource, type_id: str,
                        config: Optional[Dict]) -> None:
    """把记录 config 的已声明字段写到预置源实例上（无效/留空保留默认）。"""
    if not isinstance(config, dict):
        return
    for f in _preset_config_fields().get(type_id, ()):
        if f.key not in config:
            continue
        val = _normalize_config_value(f.key, config.get(f.key))
        if val is None:
            continue
        attr = _CONFIG_ATTR.get(f.key, f.key)
        try:
            setattr(src, attr, val)
        except Exception as e:
            logger.warning(f"应用适配器配置失败 {type_id}.{f.key}: {e}")


def _preset_adapter_from_spec(spec) -> AdapterSpec:
    typ = _adapter_type_for_name(spec.name)
    return AdapterSpec(
        type=typ,
        label=spec.label,
        category=spec.category,
        order=spec.order,
        weight=spec.weight,
        role=spec.role,
        en_only=spec.en_only,
        requires_provider=spec.requires_provider,
        purposes_supported=(PURPOSE_SEARCH,),
        config_fields=_preset_config_fields().get(typ, ()),
        preset=True,
        preset_name=spec.name,
        toggle_key=spec.toggle_key,
        default_enabled=spec.default_enabled,
        always_registered=spec.always_registered,
        build=(lambda cfg, ctx, _spec=spec: _build_preset_source(_spec, cfg, ctx)),
    )


# ---------------------------------------------------------------------------
# 用户自建源适配器（无预置实例；由用户在「添加数据源」里创建记录）
# ---------------------------------------------------------------------------

def _build_user_source(cfg: Dict, ctx: SourceContext = None) -> BaseSearchSource:
    """按用户源记录构造实例（site_scoped 走 SiteScopedSource，其余走 UserSource）。"""
    typ = str(cfg.get("type") or cfg.get("fetch_type") or "rss")
    if typ == "site_scoped":
        from urllib.parse import urlparse
        from intelnexus.core.search.sources.site_scoped_source import SiteScopedSource

        name = str(cfg.get("name") or "SiteScoped")
        domain = str(cfg.get("site_domain") or "").strip().lower()
        if not domain:
            domain = (urlparse(str(cfg.get("url") or "")).hostname or "").lower()
        if not domain:
            raise ValueError("site_scoped 源缺少域名")
        src = SiteScopedSource(
            name=name, domains=(domain,), allowed_hosts=(domain,),
            display_source=name, enabled=bool(cfg.get("enabled", True)),
            max_results=int(cfg.get("max_results") or 10))
        src.source_id = cfg.get("id", "")
        return src

    from intelnexus.core.search.sources.user_source import UserSource

    merged = dict(cfg)
    merged["fetch_type"] = typ
    return UserSource(merged)


def _user_adapter(type_id: str, label: LocalizedText, purposes: Tuple[str, ...],
                  requires_provider: str = "") -> AdapterSpec:
    return AdapterSpec(
        type=type_id,
        label=label,
        category="custom",
        order=900,
        weight=1.0,
        requires_provider=requires_provider,
        purposes_supported=purposes,
        preset=False,
        config_fields=(),
        build=_build_user_source,
    )


_USER_ADAPTERS: Tuple[AdapterSpec, ...] = (
    _user_adapter("rss", LocalizedText("RSS 订阅源", "RSS feed"),
                  (PURPOSE_SEARCH, PURPOSE_BRIEFING)),
    _user_adapter("web_engine", LocalizedText("网页搜索模板", "Web search template"),
                  (PURPOSE_SEARCH,)),
    _user_adapter("onion", LocalizedText("洋葱站点", "Onion site"),
                  (PURPOSE_SEARCH,)),
    _user_adapter("json_api", LocalizedText("JSON 接口", "JSON API"),
                  (PURPOSE_SEARCH,)),
    _user_adapter("css_list", LocalizedText("网页列表", "Web list"),
                  (PURPOSE_SEARCH,)),
    _user_adapter("site_scoped", LocalizedText("站内检索", "Site search"),
                  (PURPOSE_SEARCH,), requires_provider="site_search"),
)


def _validate_adapters(adapters) -> None:
    seen_types = set()
    seen_toggles = set()
    for a in adapters:
        if not a.type:
            raise ValueError("AdapterSpec.type 不能为空")
        if a.type in seen_types:
            raise ValueError(f"AdapterSpec.type 重复: {a.type}")
        seen_types.add(a.type)
        if not a.label.zh:
            raise ValueError(f"AdapterSpec({a.type}) 缺少中文展示名")
        if not callable(a.build):
            raise ValueError(f"AdapterSpec({a.type}) 缺少 build")
        if a.weight <= 0:
            raise ValueError(f"AdapterSpec({a.type}) 权重必须为正数")
        if a.preset and not a.preset_name:
            raise ValueError(f"AdapterSpec({a.type}) 预置适配器缺少 preset_name")
        if a.toggle_key:
            if not a.toggle_key.startswith("ENABLE_"):
                raise ValueError(
                    f"AdapterSpec({a.type}) toggle_key 须以 ENABLE_ 开头: "
                    f"{a.toggle_key!r}")
            if a.toggle_key in seen_toggles:
                raise ValueError(f"AdapterSpec.toggle_key 重复: {a.toggle_key}")
            seen_toggles.add(a.toggle_key)


@lru_cache(maxsize=1)
def adapter_specs() -> Tuple[AdapterSpec, ...]:
    """返回全部适配器声明：用户源适配器 + 由各 sources/*.py 的 SOURCE 自动转换的预置适配器。"""
    # 动态取 spec.source_specs，便于测试 monkeypatch 源发现结果
    from intelnexus.core.search import spec as spec_mod

    preset_adapters = [_preset_adapter_from_spec(s) for s in spec_mod.source_specs()]
    adapters = tuple(preset_adapters) + _USER_ADAPTERS
    _validate_adapters(adapters)
    return tuple(sorted(adapters, key=lambda a: (a.preset is False, a.order, a.type)))


def reset_adapter_cache() -> None:
    """清空适配器发现缓存（测试/热加载用）。"""
    adapter_specs.cache_clear()


def adapter_spec(type_id: str) -> Optional[AdapterSpec]:
    for a in adapter_specs():
        if a.type == type_id:
            return a
    return None


def adapter_by_toggle_key(toggle_key: str) -> Optional[AdapterSpec]:
    for a in adapter_specs():
        if a.toggle_key and a.toggle_key == toggle_key:
            return a
    return None


def build_source_from_record(record: Dict, ctx: SourceContext = None) -> BaseSearchSource:
    """按一条源记录（预置或用户自建）构造对应的搜索源实例。"""
    rec = record or {}
    type_id = str(rec.get("type") or rec.get("fetch_type") or "").strip()
    if not type_id:
        type_id = "rss" if rec.get("source_type") == "rss" else "web_engine"
    adapter = adapter_spec(type_id)
    if adapter is None or not callable(adapter.build):
        raise ValueError(f"未知的数据源适配器类型: {type_id!r}")
    return adapter.build(rec, ctx if ctx is not None else SourceContext())


# ---------------------------------------------------------------------------
# 预置源探针（让所有行都能「测试」；端点按记录 config 覆写，缺省用各源默认值）
# ---------------------------------------------------------------------------

def _http_probe(url: str, timeout: int = 8, headers: Dict = None) -> Dict:
    import time
    t0 = time.time()
    try:
        from intelnexus.core.search import get_http_proxies
        proxies = get_http_proxies()
    except Exception:
        proxies = None
    try:
        from intelnexus.core.net import http_get
        resp = http_get(
            url, timeout=timeout,
            headers=headers or {"User-Agent": "IntelNexus/1.0", "Accept": "*/*"},
            policy="explicit", proxies=proxies)
        ms = int((time.time() - t0) * 1000)
        if 200 <= resp.status_code < 400:
            return {"success": True, "latency_ms": ms,
                    "message": f"可达 (HTTP {resp.status_code}, {ms}ms)"}
        return {"success": False, "latency_ms": ms,
                "message": f"响应状态码 {resp.status_code}"}
    except Exception as e:
        return {"success": False, "latency_ms": int((time.time() - t0) * 1000),
                "message": f"连接失败: {type(e).__name__}: {str(e)[:120]}"}


def probe_source(record: Dict, timeout: int = 8) -> Dict:
    """对一条预置源记录做轻量可用性测试（返回 test_source 同款结构）。

    返回值恒带 ``exercised_search``：本函数的各个分支只做**前置条件 / HTTP
    可达性**检查，不执行检索（``web`` / ``news`` 更是零网络直接返回成功），
    因此恒为 False——适配器自定义 ``probe`` 未显式声明时同样按 False 处理。
    调用方据此只写 ``last_test``，不经 ``record_probe_result`` 写健康表：
    健康表是检索管线熔断（``registry.get_sources_by_mode``）的依据，一次没测
    任何东西的「成功」会把 down 源刷回 healthy 并清零失败链。预置源的真实
    连通性由「源健康检查 → 联网检测」（``core.search.probe``）给出。
    """
    result = _probe_preset_source(record, timeout)
    result["exercised_search"] = bool(result.get("exercised_search", False))
    return result


def _probe_preset_source(record: Dict, timeout: int = 8) -> Dict:
    """``probe_source`` 的判定主体（各分支自返回，``exercised_search`` 由外层补齐）。"""
    typ = str((record or {}).get("type") or "")
    adapter = adapter_spec(typ)
    if adapter is not None and callable(getattr(adapter, "probe", None)):
        return adapter.probe(record, timeout)
    if typ in ("web", "news"):
        return {"success": True, "latency_ms": 0,
                "message": "复合来源：随实际检索自动验证并写入健康统计，无需单独测试"}
    if typ == "darkweb":
        try:
            # 与 probe.py / darkweb_source.py 同款别名：此前误写裸名 darkweb_available
            # （模块里不存在），ImportError 被下方 except 吞掉，测试恒报「不可用」
            from intelnexus.search_app.darkweb import is_available as darkweb_available
            ok = bool(darkweb_available())
        except Exception:
            ok = False
        return {"success": ok, "latency_ms": 0,
                "message": "暗网可用（Tor/Ahmia 就绪）" if ok
                else "暗网不可用：未启用或 Tor/Ahmia 未就绪"}
    if typ == "xiaohongshu":
        try:
            from intelnexus.config.search_settings import get_site_search_config
            from intelnexus.core.search.sitesearch import available_providers, provider_label
            providers = available_providers(get_site_search_config())
            if providers:
                return {"success": True, "latency_ms": 0,
                        "message": f"站内检索后端可用（{provider_label(providers[0])}）"}
            return {"success": False, "latency_ms": 0,
                    "message": "未配置站内检索服务（在数据源编辑里填写站内检索服务的 Key）"}
        except Exception as e:
            return {"success": False, "latency_ms": 0,
                    "message": f"站内检索自检失败: {type(e).__name__}"}
    rec = record or {}
    cfg = rec.get("config") or {}
    if typ == "otx":
        import os
        key = str(cfg.get("api_key") or "").strip() or (os.getenv("OTX_API_KEY") or "").strip()
        if not key:
            return {"success": False, "latency_ms": 0,
                    "message": "未配置 OTX_API_KEY（可在数据源编辑里填写或写入 .env）"}
        _base = str(cfg.get("base_url") or "").strip().rstrip("/") \
            or "https://otx.alienvault.com/api/v1/search/pulses"
        return _http_probe(
            f"{_base}?q=test&limit=1",
            timeout=timeout, headers={"X-OTX-API-KEY": key})
    _defaults = {
        "secrss": "https://www.secrss.com",
        "qianxin": "https://ti.qianxin.com",
        "cnvd": "https://www.cnvd.org.cn",
        "cisa_kev": "https://www.cisa.gov/sites/default/files/feeds/known_exploited_vulnerabilities.json",
        "exploitdb": "https://gitlab.com/exploit-database/exploitdb/-/raw/main/files_exploits.csv",
        "arxiv": "https://rss.arxiv.org/rss/cs.AI",
        "huggingface": "https://huggingface.co/blog/feed.xml",
        "hackernews": "https://hn.algolia.com/api/v1/search?query=security&hitsPerPage=1",
        "nvd": "https://services.nvd.nist.gov/rest/json/cves/2.0?resultsPerPage=1",
    }
    url = ""
    if typ == "tech_community":
        from intelnexus.core.search.sources.tech_community_source import TECH_RSS_SOURCES
        feeds = _normalize_config_value("feeds", cfg.get("feeds")) \
            or [dict(x) for x in TECH_RSS_SOURCES]
        url = feeds[0]["url"]
    elif typ == "secrss":
        url = str(cfg.get("base_url") or "").strip().rstrip("/") + "/" \
            if str(cfg.get("base_url") or "").strip() else _defaults[typ] + "/"
    elif typ == "qianxin":
        url = str(cfg.get("base_url") or "").strip().rstrip("/") + "/" \
            if str(cfg.get("base_url") or "").strip() else _defaults[typ] + "/"
    elif typ == "cnvd":
        url = str(cfg.get("base_url") or "").strip().rstrip("/") + "/" \
            if str(cfg.get("base_url") or "").strip() else _defaults[typ] + "/"
    elif typ == "nvd":
        _base = str(cfg.get("base_url") or "").strip().rstrip("/")
        url = f"{_base}?resultsPerPage=1" if _base else _defaults[typ]
    elif typ == "arxiv":
        _base = str(cfg.get("base_url") or "").strip().rstrip("/")
        url = f"{_base}/cs.AI" if _base else _defaults[typ]
    elif typ == "huggingface":
        url = str(cfg.get("rss_url") or "").strip() or _defaults[typ]
    elif typ == "hackernews":
        _base = str(cfg.get("base_url") or "").strip().rstrip("/")
        url = f"{_base}?query=security&hitsPerPage=1" if _base else _defaults[typ]
    elif typ == "cisa_kev":
        url = str(cfg.get("feed_url") or "").strip() or _defaults[typ]
    elif typ == "exploitdb":
        url = str(cfg.get("csv_url") or "").strip() or _defaults[typ]
    else:
        url = _defaults.get(typ, "")
    if url:
        return _http_probe(url, timeout=timeout)
    return {"success": False, "latency_ms": 0,
            "message": "该适配器暂不支持独立测试"}
