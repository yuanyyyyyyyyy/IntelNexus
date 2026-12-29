"""
搜索服务配置持久化模块
======================
统一「UI 搜索设置」与「CLI / 调度器」链路的第三方搜索 API 密钥配置来源。

与 email_settings.py 同一约定——合并优先级：默认值 ← 环境变量 ← 配置文件。
即：UI 显式保存的值最权威；环境变量（含 .env 自动加载）仅作引导兜底，
只在文件对应字段为空时生效。密钥轮换后只需在 UI 重新保存即可生效。

本模块的字段清单（站内检索凭证 / 数据源开关）全部从 ``core/search/spec.py``
声明的 spec 推导，且一律**懒发现**——``config.py`` 在导入早期就会导入本模块，
若在这里顶层 import ``core.search``，会连带触发搜索包初始化（加载暗网模块），
使启动时已保存的源开关（尤其 ENABLE_DARKWEB）来不及覆盖。
"""

import os
from functools import lru_cache
from typing import Dict

from intelnexus.core.logger import get_logger
from intelnexus.core.settings.file_lock import (
    read_for_update, safe_read_json, safe_write_json,
)
from intelnexus.config.paths import get_data_dir

logger = get_logger(__name__)

# 统一路径锚点：仓库内 <repo>/data/
SEARCH_SETTINGS_FILE = os.path.join(
    get_data_dir(), "search_settings.json"
)


@lru_cache(maxsize=1)
def _provider_cred_fields():
    """站内检索后端的凭证字段（从 providers/*.py 的 spec 推导）。"""
    from intelnexus.core.search.spec import discover_provider_specs
    return tuple(
        field for spec in discover_provider_specs() for field in spec.fields
    )


@lru_cache(maxsize=1)
def _defaults() -> Dict:
    """搜索设置默认值（站内检索凭证字段由 provider spec 推导）。

    ``news_api_key`` 仅作旧数据/环境变量兼容兜底：NewsAPI Key 的权威配置
    已挂到「新闻(News/RSS)」数据源记录的 config 里（数据源编辑里改）。
    """
    from intelnexus.core.search.spec import AUTO_PROVIDER
    defaults: Dict = {
        # 站内定向检索后端（供小红书等 SiteScopedSource 使用）：
        #   site_search_provider: auto（按 spec.priority 择一）| <provider id>
        "site_search_provider": AUTO_PROVIDER,
        # 旧版全局 NewsAPI Key（兼容 search_settings.json / NEWS_API_KEY 环境变量）
        "news_api_key": "",
    }
    for field in _provider_cred_fields():
        defaults[field.key] = ""
    return defaults


@lru_cache(maxsize=1)
def _env_map() -> Dict:
    """字段 → 环境变量名映射（凭证字段由 spec.env 推导，不再写死）。"""
    env = {
        "site_search_provider": "SITE_SEARCH_PROVIDER",
        "news_api_key": "NEWS_API_KEY",
    }
    for field in _provider_cred_fields():
        if field.env:
            env[field.key] = field.env
    return env


def __getattr__(name):
    """兼容旧引用 ``_DEFAULTS`` / ``_ENV_MAP`` / ``_SOURCE_TOGGLE_DEFAULTS``。

    返回副本，调用方改动不会污染缓存；同时避免模块导入期就触发 spec 发现。
    """
    if name == "_DEFAULTS":
        return dict(_defaults())
    if name == "_ENV_MAP":
        return dict(_env_map())
    if name == "_SOURCE_TOGGLE_DEFAULTS":
        return dict(_source_toggle_defaults())
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def get_search_settings() -> Dict:
    """读取合并后的搜索配置（默认值 ← 环境变量 ← 文件；文件中已保存的字段最优先）。"""
    defaults = _defaults()
    cfg = dict(defaults)

    # 1) 环境变量作为引导兜底
    for key, env_name in _env_map().items():
        val = os.getenv(env_name)
        if val:
            cfg[key] = val.strip()

    # 2) UI/调用方显式保存到文件的字段最权威，覆盖环境变量
    stored = safe_read_json(SEARCH_SETTINGS_FILE)
    if isinstance(stored, dict):
        for key in defaults:
            if key in stored and stored[key] not in (None, ""):
                cfg[key] = str(stored[key]).strip()

    # 占位符值（模板残留 your_xxx 等）一律视为未配置
    for key in defaults:
        if cfg[key].lower().startswith("your_"):
            cfg[key] = ""

    return cfg


def save_search_settings(cfg: Dict) -> bool:
    """持久化搜索配置到 data/search_settings.json（字段级合并写入）。"""
    if not isinstance(cfg, dict):
        return False

    clean = {}
    for key in _defaults():
        if key in cfg:
            clean[key] = str(cfg[key] or "").strip()

    if not clean:
        return False

    existing = read_for_update(SEARCH_SETTINGS_FILE)
    if existing is None:
        # 读失败时不让 clean 单独落盘，否则同文件里的 news_api_key /
        # site_search_provider / bocha_api_key 会被一并抹掉
        logger.warning("读取 search_settings.json 失败，放弃保存搜索配置（防止字段被覆盖）")
        return False
    if isinstance(existing, dict):
        existing.update(clean)
        clean = existing

    ok = safe_write_json(SEARCH_SETTINGS_FILE, clean)
    if ok:
        saved_keys = ", ".join(clean.keys())
        logger.info("Search settings saved (%s) to %s", saved_keys, SEARCH_SETTINGS_FILE)
    return ok


def get_news_api_key() -> str:
    """当前生效的 NewsAPI key：文件(UI 显式保存) > 环境变量(.env 兜底) > 空。

    返回空串表示未配置；NewsSearchSource 收到空 key 时自动跳过 NewsAPI，
    行为与历史「config.NEWS_API_KEY 为空」完全一致。
    """
    return get_search_settings().get("news_api_key", "")


def get_site_search_config() -> Dict:
    """站内检索后端配置（供 ``core.search.sitesearch`` 工厂与 UI 使用）。

    字段由各 provider spec 的 ``CredField.key`` 推导：新增后端/字段自动出现，
    无需回改本函数。
    """
    from intelnexus.core.search.spec import AUTO_PROVIDER
    cfg = get_search_settings()
    out: Dict = {
        "site_search_provider": cfg.get("site_search_provider", AUTO_PROVIDER)
        or AUTO_PROVIDER,
    }
    for field in _provider_cred_fields():
        out[field.key] = cfg.get(field.key, "")
    return out


# ============================================================================
# 搜索源开关（source toggles）
# ============================================================================
# 键 = 各数据源 SOURCE spec 声明的 toggle_key（即 config.py 的 ENABLE_* 名）；
# 值为 bool。默认值取自 spec.default_enabled——新增/删除源无需回改本文件。
# 合并优先级与上方一致：spec 默认值 <- 环境变量 <- 本文件保存值。


@lru_cache(maxsize=1)
def _source_toggle_defaults() -> Dict[str, bool]:
    """{ENABLE_*: 默认开关}（从 sources/*.py 的 SOURCE spec 推导）。"""
    from intelnexus.core.search.spec import source_toggle_defaults
    return source_toggle_defaults()


def peek_saved_source_toggles() -> Dict[str, bool]:
    """只读 ``search_settings.json`` 里已保存的 source_toggles（不触发源发现）。

    ``config.py`` 的 ENABLE_* 兼容别名在导入期使用本函数：若此处调用
    ``get_source_toggles()``，会触发 sources 发现并提前导入暗网模块，
    使保存的 ENABLE_DARKWEB 在启动时被导入期默认值锁死（R16a 回归）。
    """
    stored = safe_read_json(SEARCH_SETTINGS_FILE)
    if not isinstance(stored, dict):
        return {}
    raw = stored.get("source_toggles")
    if not isinstance(raw, dict):
        return {}
    return {str(k): bool(v) for k, v in raw.items()}


def get_source_toggles() -> Dict:
    """返回合并后的源开关 {ENABLE_*: bool}。"""
    merged = dict(_source_toggle_defaults())

    # 1) 环境变量兜底
    for key in merged:
        val = os.getenv(key)
        if val is not None and val != "":
            merged[key] = str(val).strip().lower() == "true"

    # 2) 文件保存值最权威
    stored = safe_read_json(SEARCH_SETTINGS_FILE)
    if isinstance(stored, dict):
        toggles = stored.get("source_toggles")
        if isinstance(toggles, dict):
            for key in merged:
                if key in toggles:
                    merged[key] = bool(toggles[key])

    return merged


def save_source_toggles(toggles: Dict) -> bool:
    """保存源开关到配置文件（仅写入与默认值不同的项，保持文件精简）。"""
    # 本函数会把整份设置文件写回，读失败绝不能就地新建一个只含
    # source_toggles 的文件——那会连带抹掉 news_api_key / site_search_provider
    # / bocha_api_key（且没有 password 字段提示，用户毫无察觉）。
    data = read_for_update(SEARCH_SETTINGS_FILE)
    if data is None:
        logger.warning("读取 search_settings.json 失败，放弃保存源开关（防止 API key 被覆盖）")
        return False
    if not isinstance(data, dict):
        data = {}
    defaults = _source_toggle_defaults()
    clean = {}
    for key, default in defaults.items():
        if key in toggles:
            v = bool(toggles[key])
            if v != default:
                clean[key] = v
    # 全部等于默认值时写空 dict，显式表达「用户确认过默认」
    data["source_toggles"] = clean
    return safe_write_json(SEARCH_SETTINGS_FILE, data)


def apply_source_toggles(toggles: Dict) -> None:
    """源开关落盘后的运行时副作用：同步 config 兼容别名并清空缓存。

    权威开关状态在 ``get_source_toggles()``（注册表与界面每次读取最新值）；
    这里只同步 ``config.ENABLE_*`` 旧别名（供尚未改造的模块如简报采集读取），
    并清注册表/UI 缓存使下次取源按新开关重建。
    """
    try:
        import config as _app_cfg
        for key, val in toggles.items():
            setattr(_app_cfg, key, bool(val))
    except Exception as e:
        logger.warning(f"同步 config 源开关失败: {e}")
    # 预置源记录是 v2 的权威 enabled 字段：把旧开关值同步进记录（Phase 1 兼容桥）
    try:
        from intelnexus.config.sources import sync_preset_toggles
        sync_preset_toggles(toggles)
    except Exception as e:
        logger.warning(f"同步预置源开关失败: {e}")
    try:
        from intelnexus.core.search.registry import reset_registry_cache
        reset_registry_cache()
    except Exception:
        pass
    try:
        from intelnexus.ui._caches import cached_registry
        cached_registry.clear()
    except Exception:
        pass


def set_source_toggle(key: str, value: bool) -> bool:
    """切换单个源开关并立即生效（数据源列表行内开关与侧边栏「源开关」共用）。"""
    if key not in _source_toggle_defaults():
        logger.warning(f"未知的源开关: {key}")
        return False
    toggles = get_source_toggles()
    toggles[key] = bool(value)
    if not save_source_toggles(toggles):
        return False
    apply_source_toggles(toggles)
    return True
