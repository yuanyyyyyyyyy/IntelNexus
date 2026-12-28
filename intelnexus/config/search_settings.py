"""
搜索服务配置持久化模块
======================
统一「UI 搜索设置」与「CLI / 调度器」链路的第三方搜索 API 密钥配置来源。

与 email_settings.py 同一约定——合并优先级：默认值 ← 环境变量 ← 配置文件。
即：UI 显式保存的值最权威；环境变量（含 .env 自动加载）仅作引导兜底，
只在文件对应字段为空时生效。密钥轮换后只需在 UI 重新保存即可生效。
"""

import os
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

_DEFAULTS: Dict = {
    "news_api_key": "",
    # 站内定向检索后端（供小红书等 SiteScopedSource 使用）：
    #   site_search_provider: auto（按 博查 > Brave > Google CSE 择一）
    #                         | bocha | brave | google_cse
    "site_search_provider": "auto",
    "bocha_api_key": "",
    "google_cse_api_key": "",
    "google_cse_id": "",
    "brave_api_key": "",
}

# 环境变量 → 字段映射（兼容原 config.py 的 NEWS_API_KEY 命名）
_ENV_MAP = {
    "news_api_key": "NEWS_API_KEY",
    "site_search_provider": "SITE_SEARCH_PROVIDER",
    "bocha_api_key": "BOCHA_API_KEY",
    "google_cse_api_key": "GOOGLE_CSE_API_KEY",
    "google_cse_id": "GOOGLE_CSE_ID",
    "brave_api_key": "BRAVE_API_KEY",
}


def get_search_settings() -> Dict:
    """读取合并后的搜索配置（默认值 ← 环境变量 ← 文件；文件中已保存的字段最优先）。"""
    cfg = dict(_DEFAULTS)

    # 1) 环境变量作为引导兜底
    for key, env_name in _ENV_MAP.items():
        val = os.getenv(env_name)
        if val:
            cfg[key] = val.strip()

    # 2) UI/调用方显式保存到文件的字段最权威，覆盖环境变量
    stored = safe_read_json(SEARCH_SETTINGS_FILE)
    if isinstance(stored, dict):
        for key in _DEFAULTS:
            if key in stored and stored[key] not in (None, ""):
                cfg[key] = str(stored[key]).strip()

    # 占位符值（模板残留 your_xxx 等）一律视为未配置
    for key in _DEFAULTS:
        if cfg[key].lower().startswith("your_"):
            cfg[key] = ""

    return cfg


def save_search_settings(cfg: Dict) -> bool:
    """持久化搜索配置到 data/search_settings.json（字段级合并写入）。"""
    if not isinstance(cfg, dict):
        return False

    clean = {}
    for key in _DEFAULTS:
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
    return get_search_settings()["news_api_key"]


def get_site_search_config() -> Dict:
    """站内检索后端配置（供 ``core.search.sitesearch`` 工厂与 UI 使用）。

    字段沿用设置文件的原始命名：``site_search_provider`` / ``bocha_api_key`` /
    ``google_cse_api_key`` / ``google_cse_id`` / ``brave_api_key``。
    """
    cfg = get_search_settings()
    return {
        "site_search_provider": cfg.get("site_search_provider", "auto") or "auto",
        "bocha_api_key": cfg.get("bocha_api_key", ""),
        "google_cse_api_key": cfg.get("google_cse_api_key", ""),
        "google_cse_id": cfg.get("google_cse_id", ""),
        "brave_api_key": cfg.get("brave_api_key", ""),
    }


# ============================================================================
# 搜索源开关（source toggles）
# ============================================================================
# 键 = config.py 的 ENABLE_* 环境变量名；值为 bool。
# 合并优先级与上方一致：config.py 默认值 <- 环境变量 <- 本文件保存值。
_SOURCE_TOGGLE_DEFAULTS: Dict = {
    "ENABLE_NVD": False,
    "ENABLE_CISA_KEV": False,
    "ENABLE_CNVD": False,
    "ENABLE_ARXIV": False,
    "ENABLE_HUGGINGFACE": False,
    "ENABLE_EXPLOITDB": False,
    "ENABLE_OTX": False,
    "ENABLE_DARKWEB": False,
    "ENABLE_HN": True,
    "ENABLE_XIAOHONGSHU": False,
}


def get_source_toggles() -> Dict:
    """返回合并后的源开关 {ENV_NAME: bool}。"""
    merged = dict(_SOURCE_TOGGLE_DEFAULTS)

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
    clean = {}
    for key, default in _SOURCE_TOGGLE_DEFAULTS.items():
        if key in toggles:
            v = bool(toggles[key])
            if v != default:
                clean[key] = v
    # 全部等于默认值时写空 dict，显式表达「用户确认过默认」
    data["source_toggles"] = clean
    return safe_write_json(SEARCH_SETTINGS_FILE, data)


def apply_source_toggles(toggles: Dict) -> None:
    """源开关落盘后的运行时副作用：同步模块常量并清空注册表缓存。

    开关值被三处读取，缺一处就会出现「界面关了、检索还开着」：
      - ``config.ENABLE_*``：运行期读 config 属性的模块；
      - ``registry.ENABLE_*``：registry 导入时 ``from config import ENABLE_*``
        拷贝了值，只改 config 不影响它构造内置源（此前侧边栏开关须重启生效的原因）；
      - 注册表单例与 UI 缓存：清掉后下次取源按新开关重建。
    """
    try:
        import config as _app_cfg
        for key, val in toggles.items():
            setattr(_app_cfg, key, bool(val))
    except Exception as e:
        logger.warning(f"同步 config 源开关失败: {e}")
    try:
        from intelnexus.core.search import registry as _reg_mod
        for key, val in toggles.items():
            if hasattr(_reg_mod, key):
                setattr(_reg_mod, key, bool(val))
    except Exception as e:
        logger.warning(f"同步 registry 源开关失败: {e}")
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
    if key not in _SOURCE_TOGGLE_DEFAULTS:
        logger.warning(f"未知的源开关: {key}")
        return False
    toggles = get_source_toggles()
    toggles[key] = bool(value)
    if not save_source_toggles(toggles):
        return False
    apply_source_toggles(toggles)
    return True
