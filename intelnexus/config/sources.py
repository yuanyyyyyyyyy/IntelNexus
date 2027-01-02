"""
数据源配置管理模块
=================
管理AI简报的数据源（RSS订阅源、自定义网页等）
"""

import copy
import os
import re
import shutil
from typing import Dict, List, Optional, Tuple
from pathlib import Path
from datetime import datetime
from urllib.parse import urlparse

from intelnexus.core.html_list import extract_css_items
from intelnexus.core.logger import get_logger
from intelnexus.core.net import http_get  # 批次F4：统一 HTTP 出口层
from intelnexus.core.settings.file_lock import (
    read_for_update, safe_read_json, safe_write_json,
)

logger = get_logger(__name__)


from intelnexus.config.paths import get_data_dir

SOURCES_FILE = os.path.join(get_data_dir(), "sources.json")

#: 用途标签：一条数据源可以参与「情报搜索」和/或用于「简报订阅」
PURPOSE_SEARCH = "search"
PURPOSE_BRIEFING = "briefing"
_ALL_PURPOSES = (PURPOSE_SEARCH, PURPOSE_BRIEFING)

#: 网页搜索模板必须带 {query} 占位符（UserSource._fetch_web_engine 依赖它拼查询）
_QUERY_PLACEHOLDER = "{query}"

#: 站内检索域名源的抓取方式（经全局站内检索后端做 site: 限定）
SITE_SCOPED_FETCH_TYPE = "site_scoped"

#: 开放 JSON 接口源的抓取方式（URL 模板 + 结果数组路径 + 字段路径）
JSON_API_FETCH_TYPE = "json_api"

#: 网页列表页源的抓取方式（CSS 选择器抽取条目；URL 可含 {query} 也可为静态页）
CSS_LIST_FETCH_TYPE = "css_list"

#: 抓取方式 → 支持的用途集合（能力矩阵唯一来源：界面勾选、入库校验、读取过滤共用）
PURPOSE_CAPABILITIES: Dict[str, frozenset] = {
    "rss": frozenset({PURPOSE_SEARCH, PURPOSE_BRIEFING}),
    "web_engine": frozenset({PURPOSE_SEARCH}),
    "onion": frozenset({PURPOSE_SEARCH}),
    JSON_API_FETCH_TYPE: frozenset({PURPOSE_SEARCH}),
    CSS_LIST_FETCH_TYPE: frozenset({PURPOSE_SEARCH}),
    SITE_SCOPED_FETCH_TYPE: frozenset({PURPOSE_SEARCH}),
}

#: 未登记的 fetch_type 保守只允许检索
_DEFAULT_CAPABILITIES = frozenset({PURPOSE_SEARCH})

#: 域名合法性：至少两级标签；各标签字母/数字/连字符，首尾不为连字符；TLD 至少两个字母
_DOMAIN_LABEL_RE = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_DOMAIN_RE = re.compile(
    rf"^(?=.{{3,253}}$)(?:{_DOMAIN_LABEL_RE}\.)+[a-z]{{2,63}}$")


def normalize_site_domain(raw: str) -> str:
    """把用户输入的域名规范为裸主机名；无法识别返回空串。

    容忍粘贴整段 URL（``https://www.zhihu.com/question/1``）或带路径/查询串，
    统一取 hostname、转小写并去掉前导 ``www.``（站内检索白名单按后缀匹配子域，
    去掉 www 才能同时命中 zhuanlan.zhihu.com 之类子域）。拒绝 IP 字面量与
    带用户名/端口/空格的输入。
    """
    text = str(raw or "").strip().lower()
    if not text or any(ch.isspace() for ch in text):
        return ""
    if "://" in text:
        parsed = urlparse(text)
    else:
        parsed = urlparse("http://" + text.split("/", 1)[0])
    if parsed.username or parsed.password:
        return ""
    try:
        host = (parsed.hostname or "").strip().lower()
        has_port = parsed.port is not None
    except ValueError:
        return ""
    if not host or has_port:
        return ""
    if host.startswith("www."):
        host = host[4:]
    # IP 字面量（含 IPv6 的方括号）不是域名源的合法目标
    try:
        import ipaddress
        ipaddress.ip_address(host)
        return ""
    except ValueError:
        pass
    if not _DOMAIN_RE.match(host):
        return ""
    return host


def _clean_purposes(purposes) -> Optional[List[str]]:
    """规范化用途标签：只保留合法值并按固定顺序去重；空/非法返回 None。"""
    if purposes is None:
        return None
    if isinstance(purposes, str):
        purposes = [purposes]
    try:
        wanted = set(purposes)
    except TypeError:
        return None
    cleaned = [p for p in _ALL_PURPOSES if p in wanted]
    return cleaned or None


def supported_purposes(fetch_type: str) -> frozenset:
    """返回该抓取方式支持的用途集合（未登记类型保守只允许检索）。"""
    return PURPOSE_CAPABILITIES.get(str(fetch_type or ""), _DEFAULT_CAPABILITIES)


def purposes_supported(fetch_type: str, purposes) -> bool:
    """判断用途标签是否都在该抓取方式的能力范围内。"""
    wanted = _clean_purposes(purposes) or []
    allowed = supported_purposes(fetch_type)
    return all(p in allowed for p in wanted)


def source_purposes(source: Dict, bucket: Optional[str] = None) -> List[str]:
    """读取一条源的用途标签（search / briefing）。

    兼容没有 purposes 字段的旧数据：按存储段位推断——
    ``custom_sources`` 段 = 参与检索（历史语义：该段本就被 registry 读取），
    其它（``subscription_sources``）= 仅简报。
    """
    cleaned = _clean_purposes(source.get("purposes"))
    if cleaned:
        return cleaned
    if bucket == "custom_sources":
        return [PURPOSE_SEARCH]
    return [PURPOSE_BRIEFING]


def source_fetch_type(source: Dict) -> str:
    """读取一条源的有效抓取方式/适配器类型（旧数据缺字段时按 type 推断）。"""
    ft = str(source.get("fetch_type") or "").strip()
    if ft:
        return ft
    typ = str(source.get("type") or "").strip()
    if typ:
        if typ == "web":
            return "web_engine"
        return typ
    return "rss" if source.get("source_type") == "rss" else "web_engine"


def _bucket_for(purposes: List[str]) -> str:
    """用途决定存储段位：含「检索」→ custom_sources，否则 subscription_sources。"""
    return "custom_sources" if PURPOSE_SEARCH in purposes else "subscription_sources"


def _search_template_ok(url: str, fetch_type: str, purposes: List[str]) -> bool:
    """勾选「检索」的模板源必须含 {query}，否则检索时永远空结果。"""
    if PURPOSE_SEARCH not in purposes:
        return True
    if fetch_type not in ("web_engine", JSON_API_FETCH_TYPE):
        return True
    return _QUERY_PLACEHOLDER in (url or "")


# ============================================================================
# 统一存储 v2（sources.json：预置源 + 自建源同表）
# ============================================================================

def _preset_adapters() -> List:
    """返回全部预置适配器声明（按适配器顺序）。"""
    try:
        from intelnexus.core.search.adapters import adapter_specs
        return [a for a in adapter_specs() if a.preset]
    except Exception as e:
        logger.warning(f"读取预置适配器声明失败: {e}")
        return []


def _preset_id(adapter) -> str:
    """预置记录的稳定 id（preset_<type>）。"""
    try:
        from intelnexus.core.search.adapters import preset_id_for
        return preset_id_for(adapter)
    except Exception:
        return f"preset_{getattr(adapter, 'type', 'unknown')}"


def _adapter_default_config(adapter) -> Dict:
    """预置适配器的配置默认值（深拷贝 ConfigField.default）。"""
    cfg: Dict = {}
    for f in (getattr(adapter, "config_fields", ()) or ()):
        try:
            cfg[f.key] = copy.deepcopy(f.default)
        except Exception:
            cfg[f.key] = f.default
    return cfg


def _preset_enabled_default(adapter, toggles: Optional[Dict] = None) -> bool:
    """预置初始启用状态：有旧开关历史取旧开关值，否则按适配器默认（无常开键则常开）。"""
    key = getattr(adapter, "toggle_key", "") or ""
    if not key:
        return True
    if toggles and key in toggles:
        return bool(toggles[key])
    return bool(getattr(adapter, "default_enabled", False))


def _build_preset_record(adapter, enabled: bool = None,
                         toggles: Optional[Dict] = None) -> Dict:
    """从适配器声明构造一条预置源记录。"""
    if enabled is None:
        enabled = _preset_enabled_default(adapter, toggles)
    return {
        "id": _preset_id(adapter),
        "type": adapter.type,
        "name": adapter.preset_name,
        "category": adapter.category,
        "enabled": bool(enabled),
        "purposes": [PURPOSE_SEARCH],
        "origin": "preset",
        "fetch_type": adapter.type,
        "config": _adapter_default_config(adapter),
        "added_at": datetime.now().isoformat(timespec="seconds"),
    }


def _backfill_preset_config(record: Dict) -> bool:
    """旧版 v2 记录缺 config / 缺字段时补齐适配器默认值；不改动用户已保存值。"""
    try:
        from intelnexus.core.search.adapters import adapter_spec
        adapter = adapter_spec(str(record.get("type") or ""))
    except Exception:
        adapter = None
    if adapter is None:
        return False
    defaults = _adapter_default_config(adapter)
    if not defaults:
        return False
    cfg = record.get("config")
    if not isinstance(cfg, dict):
        record["config"] = defaults
        return True
    changed = False
    for k, v in defaults.items():
        if k not in cfg:
            cfg[k] = v
            changed = True
    return changed


def _seed_presets(store: Dict, toggles: Optional[Dict] = None) -> bool:
    """补齐尚未播种的预置记录；已删除（presets_deleted）的不自动复活。"""
    changed = False
    sources = store.setdefault("sources", [])
    seeded = set(store.get("presets_seeded") or [])
    deleted = set(store.get("presets_deleted") or [])
    existing = {r.get("id"): r for r in sources}

    # 旧记录配置回填（不改变已有字段值）
    for rec in sources:
        if rec.get("origin") == "preset" and _backfill_preset_config(rec):
            changed = True

    for adapter in _preset_adapters():
        pid = _preset_id(adapter)
        if pid in existing:
            if pid not in seeded:
                seeded.add(pid)
                changed = True
            continue
        if pid in deleted or pid in seeded:
            continue
        sources.append(_build_preset_record(adapter, toggles=toggles))
        seeded.add(pid)
        changed = True

    if store.get("presets_seeded") != sorted(seeded):
        store["presets_seeded"] = sorted(seeded)
        changed = True
    return changed


def _migrate_v1_store(data: Dict, raw_text: str = "") -> Dict:
    """v1 两段格式（subscription_sources / custom_sources）→ v2 统一 sources 数组。"""
    store: Dict = {"version": 2, "sources": [], "presets_seeded": [], "presets_deleted": []}
    for bucket in ("subscription_sources", "custom_sources"):
        for src in (data.get(bucket) or []):
            if not isinstance(src, dict):
                continue
            rec = copy.deepcopy(src)
            ft = source_fetch_type(rec)
            rec["origin"] = "user"
            rec["fetch_type"] = ft
            rec["type"] = ft
            rec["purposes"] = list(source_purposes(rec, bucket))
            rec.setdefault("enabled", True)
            rec.setdefault("category", "custom")
            store["sources"].append(rec)

    try:
        toggles = None
        from intelnexus.config import search_settings as _ss
        toggles = _ss.get_source_toggles()
    except Exception:
        toggles = None
    _seed_presets(store, toggles=toggles)
    return store


def _initial_store() -> Dict:
    """v2 存储骨架：统一 sources 列表 + 预置播种/已删标记。"""
    return {"version": 2, "sources": [], "presets_seeded": [], "presets_deleted": []}


def _ensure_sources_file():
    """确保数据源配置文件存在（v2 结构）。"""
    Path(get_data_dir()).mkdir(parents=True, exist_ok=True)
    if not os.path.exists(SOURCES_FILE):
        safe_write_json(SOURCES_FILE, _initial_store())


def _normalize_store(store: Dict, raw_text: str = "") -> Tuple[Dict, bool]:
    """把读到的存储整理成 v2：识别 v1 迁移 / 补齐预置 / 回填默认配置。

    返回 ``(store, changed)``。changed 表示需要写回磁盘（含迁移前备份）。
    """
    if not isinstance(store, dict):
        store = _initial_store()
        changed = True
    else:
        changed = False

    # v1 两段格式（无 sources 键，含 custom_sources/subscription_sources）
    if "sources" not in store and ("custom_sources" in store or "subscription_sources" in store):
        if raw_text:
            try:
                bak = Path(SOURCES_FILE).with_suffix(".json.v1.bak")
                if not bak.exists():
                    bak.write_text(raw_text, encoding="utf-8")
            except Exception as e:
                logger.warning(f"备份旧版 sources.json 失败: {e}")
        store = _migrate_v1_store(store, raw_text)
        return store, True

    if "sources" not in store:
        store = _initial_store()
        changed = True
    if store.get("version") != 2:
        store["version"] = 2
        changed = True
    if not isinstance(store.get("sources"), list):
        store["sources"] = []
        changed = True
    if not isinstance(store.get("presets_seeded"), list):
        store["presets_seeded"] = []
        changed = True
    if not isinstance(store.get("presets_deleted"), list):
        store["presets_deleted"] = []
        changed = True
    if _seed_presets(store):
        changed = True
    return store, changed


def _load_store_for_update() -> Optional[Dict]:
    """读-改-写入口：读取失败返回 None（调用方必须放弃写回，防止把整表抹成空表）。"""
    _ensure_sources_file()
    raw = read_for_update(SOURCES_FILE)
    if raw is None:
        return None
    raw_text = ""
    try:
        raw_text = Path(SOURCES_FILE).read_text(encoding="utf-8")
    except Exception:
        pass
    store, changed = _normalize_store(raw, raw_text)
    if changed:
        if not safe_write_json(SOURCES_FILE, store):
            logger.warning("写入规范化后的 sources.json 失败")
    return store


def _read_store() -> Dict:
    """只读路径：返回 v2 存储（读失败时不落盘覆盖，返回内存空结构兜底）。"""
    store = _load_store_for_update()
    if store is None:
        logger.warning("读取 sources.json 失败，使用内存空结构兜底（不改写磁盘）")
        return _initial_store()
    return store


def _invalidate_source_caches() -> None:
    """源数据变更后的缓存失效钩子（读取路径不缓存，保留给调用方语义）。"""
    try:
        from intelnexus.core.search import adapters
        reset = getattr(adapters, "reset_adapter_cache", None)
        if callable(reset):
            reset()
    except Exception:
        pass


def list_source_records() -> List[Dict]:
    """返回统一存储里的全部源记录（预置 + 自建），按存储顺序。"""
    return copy.deepcopy(_read_store().get("sources", []))


def get_store_state() -> Dict:
    """读取完整存储（sources / presets_seeded / presets_deleted），供诊断与测试。"""
    return copy.deepcopy(_read_store())


def restore_presets() -> int:
    """恢复缺失的预置源（按默认配置重新播种），返回恢复条数；已修改的预置不覆盖。"""
    store = _load_store_for_update()
    if store is None:
        logger.warning("读取 sources.json 失败，放弃恢复默认数据源")
        return 0
    existing = {r.get("id") for r in store.get("sources", [])}
    seeded = set(store.get("presets_seeded") or [])
    deleted = set(store.get("presets_deleted") or [])
    restored = 0
    for adapter in _preset_adapters():
        pid = _preset_id(adapter)
        if pid in existing:
            continue
        rec = _build_preset_record(adapter)
        store["sources"].append(rec)
        seeded.add(pid)
        deleted.discard(pid)
        restored += 1
    store["presets_seeded"] = sorted(seeded)
    store["presets_deleted"] = sorted(deleted)
    if restored:
        if not safe_write_json(SOURCES_FILE, store):
            return 0
        _invalidate_source_caches()
    return restored


def sync_preset_toggles(toggles: Dict[str, bool]) -> bool:
    """把旧版 ENABLE_* 开关值同步到预置记录的 enabled（Phase 1 兼容旧界面路径）。"""
    if not toggles:
        return True
    try:
        from intelnexus.core.search.adapters import adapter_specs
        type_to_key = {a.type: a.toggle_key for a in adapter_specs() if a.toggle_key}
    except Exception as e:
        logger.warning(f"读取开关映射失败: {e}")
        return False
    store = _load_store_for_update()
    if store is None:
        return False
    changed = False
    for rec in store.get("sources", []):
        if rec.get("origin") != "preset":
            continue
        key = type_to_key.get(str(rec.get("type") or ""))
        if key and key in toggles:
            val = bool(toggles[key])
            if bool(rec.get("enabled", True)) != val:
                rec["enabled"] = val
                changed = True
    if changed:
        ok = safe_write_json(SOURCES_FILE, store)
        if ok:
            _invalidate_source_caches()
        return ok
    return True


def get_all_sources() -> Dict[str, List[Dict]]:
    """旧版两段视图（仅自建源）：含「检索」用途 → custom_sources，否则 subscription_sources。"""
    out: Dict[str, List[Dict]] = {"subscription_sources": [], "custom_sources": []}
    for rec in list_source_records():
        if rec.get("origin") == "preset":
            continue
        bucket = _bucket_for(source_purposes(rec))
        out[bucket].append(rec)
    return out


def get_sources_by_category(category: str) -> List[Dict]:
    """按类别获取数据源（仅返回含「简报」用途的源）。"""
    result = []
    for source in list_source_records():
        if source.get("category") != category or not source.get("enabled", True):
            continue
        if PURPOSE_BRIEFING not in source_purposes(source):
            continue
        if PURPOSE_BRIEFING not in supported_purposes(source_fetch_type(source)):
            continue
        result.append(source)
    return result


def normalize_source_url(url: str) -> str:
    """URL 归一化（去重用）：忽略大小写 / 末尾斜杠 / 查询串。

    模板 URL（含 {query}）例外：保留 query 串——`?q={query}` 正是模板语义本身，
    丢掉它会把 bing 模板与任何 bing 页面判重，也让两个不同模板撞车。
    """
    from urllib.parse import urlunparse
    raw = url or ""
    p = urlparse(raw)
    query = p.query if _QUERY_PLACEHOLDER in raw else ""
    return urlunparse((p.scheme.lower(), p.netloc.lower(),
                       (p.path or "").rstrip("/"), "", query, ""))


def add_source(source_type: str, name: str, url: str, category: str,
               fetch_type: str = None, purposes: List[str] = None,
               requires_proxy: bool = None, auth: Dict = None,
               extra_fields: Dict = None) -> bool:
    """
    添加数据源

    Args:
        source_type: 数据源类型（rss或web）
        name: 数据源名称
        url: 数据源URL
        category: 分类（简报业务类，如 ai_gov_usage；搜索源类别由 fetch_type 决定）
        fetch_type: 抓取方式（rss / web_engine / onion）。为 None 时按 source_type 推断：
                    rss -> rss，web -> web_engine。
        purposes: 用途标签列表（search / briefing）。为 None 时沿用旧推断：
                  rss -> 仅简报，web -> 仅检索。含 search 的源写入 custom_sources
                  （registry 只读该段），仅简报的源写入 subscription_sources。
        requires_proxy: 是否走代理；onion 类型默认 True。
        auth: onion 站点认证配置（basic / cookie），原样写入源配置。

    Returns:
        bool: 是否添加成功
    """
    _ensure_sources_file()

    if not name or not url:
        return False

    # fetch_type / 用途推断：None 时保持旧行为（rss→仅简报、web→仅检索）
    if fetch_type is None:
        fetch_type = "rss" if source_type == "rss" else "web_engine"
    if purposes is None:
        purposes = [PURPOSE_BRIEFING] if source_type == "rss" else [PURPOSE_SEARCH]
    else:
        raw_purposes = purposes
        purposes = _clean_purposes(raw_purposes)
        if not purposes:
            logger.warning(f"数据源用途无效: {raw_purposes}")
            return False

    # 能力校验：抓取方式不支持的用途直接拒绝（如网页模板/洋葱源不能用于简报）
    if not purposes_supported(fetch_type, purposes):
        logger.warning(
            f"抓取方式 {fetch_type} 不支持用途 {purposes}"
            f"（仅支持 {sorted(supported_purposes(fetch_type))}）: {url}")
        return False

    # 勾选检索的网页搜索模板必须带 {query}
    if not _search_template_ok(url, fetch_type, purposes):
        logger.warning(f"网页搜索模板缺少 {_QUERY_PLACEHOLDER} 占位符: {url}")
        return False

    # 统一安全校验（SSRF 防御）：拒绝非法协议与内网/回环/链路本地目标。
    # 校验器自身不可用时记录日志并回退到下方本地基础校验，不阻塞正常流程。
    try:
        from intelnexus.core.security.url_guard import validate_external_url
        guard_ok, guard_reason = validate_external_url(url)
        if not guard_ok:
            logger.warning(f"数据源 URL 被安全校验拒绝 ({guard_reason}): {url}")
            return False
    except Exception as e:
        logger.warning(f"URL 校验器不可用，回退本地基础校验: {e}")

    # URL 格式校验（本地兜底：协议与内网前缀基础检查）
    from urllib.parse import urlparse
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        logger.warning(f"URL 格式无效: {url} (必须以 http:// 或 https:// 开头)")
        return False

    # 禁止内网地址
    hostname = parsed.hostname or ""
    blocked_prefixes = ("127.", "10.", "192.168.", "169.254.", "0.")
    if hostname in ("localhost", "0.0.0.0") or any(hostname.startswith(p) for p in blocked_prefixes):
        logger.warning(f"禁止添加内网地址: {url}")
        return False

    # 读失败时绝不能落到下方「新建空结构」分支——那会把已有源全部抹掉。
    store = _load_store_for_update()
    if store is None:
        logger.warning("读取 sources.json 失败，放弃添加数据源（防止已有源被覆盖）")
        return False

    # URL 归一化去重（忽略大小写/末尾斜杠/查询串），避免同一源被重复添加后重复抓取。
    # 预置源与自建源一起参与判重：OPML 导入的 feed 与预置源同 URL 时也不应再添一份。
    norm_new = normalize_source_url(url)
    for existing in store.get("sources", []):
        if not existing.get("url"):
            continue
        if normalize_source_url(existing.get("url", "")) == norm_new:
            logger.warning(f"重复数据源，取消添加: {url}")
            return False

    new_source = {
        "id": f"src_{datetime.now().strftime('%Y%m%d%H%M%S%f')}",
        "type": fetch_type,
        "name": name,
        "url": url,
        "source_type": source_type,
        "category": category,
        "enabled": True,
        "fetch_type": fetch_type,
        "purposes": list(purposes),
        "origin": "user",
        "added_at": datetime.now().isoformat()
    }
    if fetch_type == "onion" or requires_proxy is not None:
        new_source["requires_proxy"] = True if requires_proxy is None else bool(requires_proxy)
    if auth:
        new_source["auth"] = auth
    if isinstance(extra_fields, dict):
        # 各类型源的附加字段（如 JSON 接口的字段路径）：只做透传
        new_source.update(extra_fields)

    store["sources"].append(new_source)
    ok = safe_write_json(SOURCES_FILE, store)
    if ok:
        _invalidate_source_caches()
    return ok


def add_domain_source(name: str, domain: str) -> bool:
    """添加站内检索域名源（经已配置的站内检索服务做 site: 定向检索）。

    用户只需给「显示名 + 域名」（如 知乎 / zhihu.com）；检索后端与凭证走全局
    「搜索服务设置」，不随源保存。仅用于情报搜索（不支持简报订阅）。
    域名经规范化与 SSRF 安全校验，并按域名去重；写盘失败不覆盖已有数据。
    """
    _ensure_sources_file()
    clean_name = str(name or "").strip()
    host = normalize_site_domain(domain)
    if not clean_name or not host:
        return False

    # SSRF 防护：与 add_source 同一校验器；校验器不可用时回退本地基础校验
    try:
        from intelnexus.core.security.url_guard import validate_external_url
        guard_ok, guard_reason = validate_external_url(f"https://{host}")
        if not guard_ok:
            logger.warning(f"站内检索域名被安全校验拒绝 ({guard_reason}): {host}")
            return False
    except Exception as e:
        logger.warning(f"URL 校验器不可用，回退本地基础校验: {e}")
        blocked_prefixes = ("127.", "10.", "192.168.", "169.254.", "0.")
        if host in ("localhost", "0.0.0.0") or host.startswith(blocked_prefixes):
            logger.warning(f"禁止添加内网地址: {host}")
            return False

    store = _load_store_for_update()
    if store is None:
        logger.warning("读取 sources.json 失败，放弃添加站内检索源（防止已有源被覆盖）")
        return False

    # 按域名去重：同一站点不重复添加（含历史遗留的 site_scoped 记录）
    for existing in store.get("sources", []):
        if existing.get("fetch_type") != SITE_SCOPED_FETCH_TYPE:
            continue
        prev_host = normalize_site_domain(
            existing.get("site_domain") or existing.get("url", ""))
        if prev_host == host:
            logger.warning(f"重复的站内检索域名源，取消添加: {host}")
            return False

    new_source = {
        "id": f"src_{datetime.now().strftime('%Y%m%d%H%M%S%f')}",
        "type": SITE_SCOPED_FETCH_TYPE,
        "name": clean_name,
        "url": f"https://{host}",
        "source_type": "web",
        "category": "custom",
        "enabled": True,
        "fetch_type": SITE_SCOPED_FETCH_TYPE,
        "site_domain": host,
        "purposes": [PURPOSE_SEARCH],
        "origin": "user",
        "added_at": datetime.now().isoformat(),
    }
    store["sources"].append(new_source)
    ok = safe_write_json(SOURCES_FILE, store)
    if ok:
        _invalidate_source_caches()
    return ok


def add_json_source(name: str, url: str, items: str = "", title: str = "title",
                    url_field: str = "url", summary: str = "", date: str = "",
                    token: str = "") -> bool:
    """添加开放 JSON 接口源（URL 模板 + 结果数组路径 + 字段路径）。

    用户只需填「显示名 + URL 模板（含 {query}）+ 字段路径」；令牌可选，
    仅当填写时附带 ``Authorization: Bearer <token>``，不写入日志。
    仅用于情报搜索（简报采集不识别该 fetch_type）；安全校验与去重复用
    ``add_source``，写盘失败不覆盖已有数据。
    """
    clean_name = str(name or "").strip()
    clean_url = str(url or "").strip()
    clean_url_field = str(url_field or "").strip() or "url"
    if not clean_name or not clean_url:
        return False
    if _QUERY_PLACEHOLDER not in clean_url:
        logger.warning("JSON 接口 URL 模板缺少 {query} 占位符")
        return False

    extra = {
        "json_items": str(items or "").strip(),
        "json_title": str(title or "").strip() or "title",
        "json_url": clean_url_field,
        "json_summary": str(summary or "").strip(),
        "json_date": str(date or "").strip(),
    }
    clean_token = str(token or "").strip()
    if clean_token:
        extra["json_token"] = clean_token

    return add_source("web", clean_name, clean_url, "custom",
                      fetch_type=JSON_API_FETCH_TYPE,
                      purposes=[PURPOSE_SEARCH], extra_fields=extra)


def add_css_source(name: str, url: str, item: str, title: str = "",
                   link: str = "", summary: str = "", date: str = "") -> bool:
    """添加网页列表 CSS 选择器源（列表项 / 标题 / 链接 / 摘要 / 时间选择器）。

    用户只需填「显示名 + 页面地址 + 列表项选择器」，其余字段选择器可选（留空
    按链接文本与条目内首个链接兜底）。URL 可含 ``{query}`` 也可为静态列表页；
    固定仅用于情报搜索，安全校验 / 去重 / 写盘复用 ``add_source``。
    """
    clean_name = str(name or "").strip()
    clean_url = str(url or "").strip()
    clean_item = str(item or "").strip()
    if not clean_name or not clean_url or not clean_item:
        return False
    extra = {
        "css_item": clean_item,
        "css_title": str(title or "").strip(),
        "css_link": str(link or "").strip(),
        "css_summary": str(summary or "").strip(),
        "css_date": str(date or "").strip(),
    }
    return add_source("web", clean_name, clean_url, "custom",
                      fetch_type=CSS_LIST_FETCH_TYPE,
                      purposes=[PURPOSE_SEARCH], extra_fields=extra)


def remove_source(source_id: str) -> bool:
    """删除数据源（预置源亦可删除；删除记录记入 presets_deleted，不会被自动复活）。"""
    _ensure_sources_file()

    store = _load_store_for_update()
    if store is None:
        logger.warning("读取 sources.json 失败，放弃删除数据源（防止误写空表）")
        return False

    target = next((r for r in store.get("sources", []) if r.get("id") == source_id), None)
    if target is None:
        return False

    store["sources"] = [r for r in store.get("sources", []) if r.get("id") != source_id]
    if target.get("origin") == "preset":
        deleted = set(store.get("presets_deleted") or [])
        deleted.add(source_id)
        store["presets_deleted"] = sorted(deleted)

    ok = safe_write_json(SOURCES_FILE, store)
    if ok:
        _invalidate_source_caches()
    return ok


def update_source(source_id: str, updates: Dict) -> bool:
    """更新数据源记录（预置源与自建源同一入口；预置源同样可改名/启停/删除）。"""
    _ensure_sources_file()

    if not isinstance(updates, dict):
        return False

    # url 字段变更走与新增同款的入库安全校验；校验器不可用时放行原流程（仅记日志）
    new_url = updates.get("url")
    if new_url:
        try:
            from intelnexus.core.security.url_guard import validate_external_url
            guard_ok, guard_reason = validate_external_url(new_url)
            if not guard_ok:
                logger.warning(f"数据源 URL 更新被安全校验拒绝 ({guard_reason}): {new_url}")
                return False
        except Exception as e:
            logger.warning(f"URL 校验器不可用，跳过校验: {e}")

    # 读-改-写：必须能区分「读取失败」与「空表」，否则一次失败的读+成功的写会抹掉整表
    store = _load_store_for_update()
    if store is None:
        logger.warning("读取 sources.json 失败，放弃更新数据源（防止已有源被覆盖）")
        return False

    target = next((r for r in store.get("sources", []) if r.get("id") == source_id), None)
    if target is None:
        return False

    # 预置适配器配置字段校验：仅允许该适配器声明过的字段，URL 字段走安全校验
    if "config" in updates:
        cfg_upd = updates.get("config")
        if not isinstance(cfg_upd, dict):
            logger.warning(f"数据源配置格式无效: {cfg_upd!r}")
            return False
        adapter = None
        try:
            from intelnexus.core.search.adapters import adapter_spec
            adapter = adapter_spec(str(target.get("type") or target.get("fetch_type") or ""))
        except Exception:
            adapter = None
        allowed = {f.key for f in (getattr(adapter, "config_fields", ()) or ())}
        for k, v in cfg_upd.items():
            if k not in allowed:
                logger.warning(f"数据源 {source_id} 不支持配置字段: {k!r}")
                return False
            if k in ("base_url", "rss_url", "feed_url", "csv_url"):
                try:
                    from intelnexus.core.security.url_guard import validate_external_url
                    ok, reason = validate_external_url(str(v))
                    if not ok:
                        logger.warning(f"数据源配置 URL 被安全校验拒绝 ({reason}): {v}")
                        return False
                except Exception as e:
                    logger.warning(f"URL 校验器不可用，跳过校验: {e}")
        updates = {**updates, "config": {**(target.get("config") or {}), **cfg_upd}}

    merged = {**target, **updates}
    purposes = source_purposes(merged)
    if "purposes" in updates:
        cleaned = _clean_purposes(updates.get("purposes"))
        if not cleaned:
            logger.warning(f"数据源用途无效: {updates.get('purposes')}")
            return False
        purposes = cleaned

    ft_now = source_fetch_type(merged)
    # 能力校验：本次更新动到了用途或抓取方式时，结果组合必须被能力矩阵支持
    # （只改名称/启停/测试记录时放行存量数据，不把历史脏数据锁死到无法操作）
    if ("purposes" in updates or "fetch_type" in updates or "type" in updates) \
            and not purposes_supported(ft_now, purposes):
        logger.warning(f"抓取方式 {ft_now} 不支持用途 {purposes}，拒绝更新")
        return False

    # 更新后仍须满足「检索用途的网页模板必须有 {query}」
    if not _search_template_ok(merged.get("url", ""), ft_now, purposes):
        logger.warning(f"网页搜索模板缺少 {_QUERY_PLACEHOLDER} 占位符: {merged.get('url')}")
        return False

    target.update(updates)
    if "purposes" in updates or not target.get("purposes"):
        target["purposes"] = list(purposes)

    ok = safe_write_json(SOURCES_FILE, store)
    if ok:
        _invalidate_source_caches()
        if target.get("origin") == "preset" and "enabled" in updates:
            _sync_preset_legacy_toggle(target)
    return ok


def _sync_preset_legacy_toggle(record: Dict) -> None:
    """预置记录 enabled 变化后，同步旧版 ENABLE_* 配置（暗网内部门控/启动期口径需要）。"""
    try:
        from intelnexus.core.search.adapters import adapter_spec
        adapter = adapter_spec(str(record.get("type") or ""))
        key = adapter.toggle_key if adapter else ""
        if not key:
            return
        from intelnexus.config import search_settings as _ss
        _ss.save_source_toggles({key: bool(record.get("enabled", True))})
        _ss.apply_source_toggles({key: bool(record.get("enabled", True))})
    except Exception as e:
        logger.warning(f"同步预置源旧开关失败: {e}")


def record_test_result(source_id: str, success: bool, latency_ms: float = 0,
                       message: str = "") -> bool:
    """记录一次手动「测试」结果到源条目的 last_test 字段。

    独立于搜索健康表（健康表白名单只含参与检索的源）：简报源也能留下
    上次测试痕迹，供数据源列表展示。
    """
    return update_source(source_id, {"last_test": {
        "ts": datetime.now().isoformat(timespec="seconds"),
        "success": bool(success),
        "latency_ms": int(latency_ms or 0),
        "message": str(message or "")[:200],
    }})


def toggle_source(source_id: str, enabled: bool) -> bool:
    """
    启用/禁用数据源

    Args:
        source_id: 数据源ID
        enabled: 是否启用

    Returns:
        bool: 是否操作成功
    """
    return update_source(source_id, {"enabled": enabled})


def get_enabled_sources() -> List[Dict]:
    """获取所有已启用的数据源记录（含预置源与自建源）。"""
    return [r for r in list_source_records() if r.get("enabled", True)]


def _proxy_reachable(proxy_url: str, timeout: float = 1.2) -> bool:
    """TCP 探测代理端口是否在监听：连接被拒/超时都视为不可用。"""
    import socket
    from urllib.parse import urlparse
    try:
        p = urlparse(proxy_url)
        host = p.hostname or ""
        port = p.port or (443 if p.scheme == "https" else 80)
        if not host or not port:
            return False
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def test_source(source_url: str, fetch_type: str = "web_engine", timeout: int = 10,
                json_cfg: Optional[Dict] = None,
                css_cfg: Optional[Dict] = None) -> Dict:
    """
    测试数据源是否可用（与采集链路同款网络策略）

    - 走 get_http_proxies() 代理（与 registry/scraper 一致；境外源直连会被墙）
    - 403/拦截时自动用浏览器 UA 重试一次（部分站点屏蔽非浏览器 UA）

    Args:
        source_url: 数据源URL
        fetch_type: 抓取方式 (rss / web_engine / json_api / site_scoped)
        timeout: 超时时间(秒)
        json_cfg: json_api 源的字段映射（json_items 等），用于验证结果数组可解析
        css_cfg: css_list 源的字段映射（css_item 等），用于验证选择器能命中条目

    Returns:
        dict: {"success": bool, "latency_ms": int, "message": str,
            "exercised_search": bool}

    ``exercised_search``——本次结论能否作为检索路径的健康观测写入健康表
    （数据源管理的「测试」据此决定是否调用 ``record_probe_result``）。
    取值原则是**与被动口径等价**：True 表示「成功 ≈ 真实检索取到结果 / 失败 ≈
    真实检索报错」，被动路径会分别记成功 / 失败；False 表示本次没走到检索路径，
    或真实抓取对同一情况只返回空列表且无 last_error（被动只记观测、不记成败），
    测试结论不得改写熔断状态。因此只查状态码的 web_engine、URL 非法、RSS
    「200 但不是 feed」、JSON/CSS「路径正确但 0 条」等均为 False。
    """
    import time
    import requests
    from urllib.parse import urlparse

    # URL 格式校验
    parsed = urlparse(source_url)
    if parsed.scheme not in ("http", "https"):
        return {"success": False, "latency_ms": 0, "exercised_search": False,
                "message": "URL 必须以 http:// 或 https:// 开头"}

    # 禁止内网地址
    hostname = parsed.hostname or ""
    blocked_prefixes = ("127.", "10.", "192.168.", "169.254.", "0.")
    if hostname in ("localhost", "0.0.0.0") or any(hostname.startswith(p) for p in blocked_prefixes):
        return {"success": False, "latency_ms": 0, "exercised_search": False,
                "message": "禁止访问内网地址"}

    if fetch_type == SITE_SCOPED_FETCH_TYPE:
        # 域名源的真实可用性取决于站内检索后端（不是站点首页能否打开）
        try:
            from intelnexus.config.search_settings import get_site_search_config
            from intelnexus.core.search.sitesearch import probe_site_search, provider_label
            res = probe_site_search(get_site_search_config(), domain=hostname)
        except Exception as e:
            return {"success": False, "latency_ms": 0, "exercised_search": False,
                    "message": f"站内检索自检失败: {type(e).__name__}"}
        latency = int(round(float(res.get("latency_ms") or 0)))
        if res.get("ok"):
            prov = provider_label(str(res.get("provider") or ""))
            return {"success": True, "latency_ms": latency, "exercised_search": True,
                    "message": f"站内检索可用（{prov}，{latency}ms）"}
        if not res.get("configured"):
            # 没发起查询：未配置不是检索路径的观测
            return {"success": False, "latency_ms": 0, "exercised_search": False,
                    "message": "未配置站内检索服务（在侧边栏「搜索服务设置」填写 Key）"}
        return {"success": False, "latency_ms": latency, "exercised_search": True,
                "message": f"站内检索不可用: {res.get('message') or res.get('kind') or '未知错误'}"}

    # 与采集器同款代理策略（未配置代理时为 None，行为同直连）
    try:
        from intelnexus.core.search import get_http_proxies
        proxies = get_http_proxies()
    except Exception:
        proxies = None

    # 代理端口没在监听（代理软件没开/端口变了）时，所有请求都会 ConnectionError，
    # 连国内源也会被一起判死；这里先探测 TCP，代理不可用就改直连并在结果里点明。
    proxy_note = ""
    if proxies:
        _purl = str(proxies.get("https") or proxies.get("http") or "")
        if _purl and not _proxy_reachable(_purl):
            proxy_note = f"代理 {_purl} 无法连接（请确认代理软件已启动且端口正确）"
            proxies = None

    header_sets = [
        {"User-Agent": "IntelNexus/1.0"},
        {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                       "(KHTML, like Gecko) Chrome/126.0 Safari/537.36",
         "Accept": "*/*"},
    ]

    def _looks_like_feed(text_head: str) -> bool:
        h = text_head[:300].lstrip().lower()
        return h.startswith("<?xml") or "<rss" in h or "<feed" in h

    # 模板 URL（含 {query}）探测前替换成样例词：
    # 否则字面量 {query} 会被 HTTP 层编码成 %7Bquery%7D，搜索页多半仍返回 200
    # 错误页，被误判为「网页可达」。
    probe_url = source_url
    if _QUERY_PLACEHOLDER in probe_url:
        from urllib.parse import quote
        probe_url = probe_url.replace(_QUERY_PLACEHOLDER, quote("test"))

    # 共用收尾（非 200 / 换 UA 重试仍被拒 / 超时 / 连接失败）是否等价于被动口径的
    # 失败：json_api / css_list 的真实抓取在同类情况下会置 last_error（被动记失败）；
    # rss / web_engine 只返回空列表且无 last_error（被动只记观测，不记失败）。
    exercised_on_fail = fetch_type in (JSON_API_FETCH_TYPE, CSS_LIST_FETCH_TYPE)
    last_msg = "测试失败"
    for headers in header_sets:
        try:
            start = time.time()
            # 批次F4：统一出口层 explicit policy——显式代理权威（trust_env=False，
            # 不再可能被 env 压掉）；proxies 为 None 时等价直连。
            resp = http_get(probe_url, timeout=timeout, headers=headers,
                            policy="explicit", proxies=proxies)
            elapsed = int((time.time() - start) * 1000)
            if fetch_type == "rss":
                if resp.status_code == 200 and _looks_like_feed(resp.text):
                    msg = f"RSS 源可用 ({elapsed}ms)"
                    if proxy_note:
                        msg += f"；{proxy_note}，本次直连"
                    return {"success": True, "latency_ms": elapsed, "message": msg,
                            "exercised_search": True}
                if resp.status_code == 200:
                    # 内容确定不是 feed，换 UA 也无意义，直接返回。
                    # 真实抓取对同一响应只得到空列表且无 last_error（被动只记观测）
                    return {"success": False, "latency_ms": elapsed,
                            "exercised_search": False,
                            "message": "响应 200 但内容不是 RSS/Atom 格式"}
            elif fetch_type == JSON_API_FETCH_TYPE:
                if resp.status_code == 200:
                    from intelnexus.core.json_path import extract_json_items
                    try:
                        payload = resp.json()
                    except Exception:
                        # 真实抓取对同一响应置 last_error（被动记失败）
                        return {"success": False, "latency_ms": elapsed,
                                "exercised_search": True,
                                "message": "响应 200 但内容不是有效 JSON"}
                    cfg = json_cfg if isinstance(json_cfg, dict) else {}
                    items = extract_json_items(payload, cfg.get("json_items", ""))
                    if items is None:
                        _ip = str(cfg.get("json_items") or "").strip()
                        return {"success": False, "latency_ms": elapsed,
                                "exercised_search": True,
                                "message": (f"JSON 结果数组路径未匹配到数组: {_ip}"
                                            if _ip else "响应 JSON 不是数组，请填写结果数组路径")}
                    msg = f"JSON 接口可用（{len(items)} 条，{elapsed}ms）"
                    if proxy_note:
                        msg += f"；{proxy_note}，本次直连"
                    # 路径正确但 0 条：真实检索同样得到空结果且无错误（被动只记观测）
                    return {"success": True, "latency_ms": elapsed, "message": msg,
                            "exercised_search": bool(items)}
            elif fetch_type == CSS_LIST_FETCH_TYPE:
                if resp.status_code == 200:
                    cfg = css_cfg if isinstance(css_cfg, dict) else {}
                    item_sel = str(cfg.get("css_item") or "").strip()
                    if not item_sel:
                        # 真实抓取对同一配置置 last_error（被动记失败）
                        return {"success": False, "latency_ms": elapsed,
                                "exercised_search": True,
                                "message": "未填写列表项选择器"}
                    got = extract_css_items(
                        getattr(resp, "text", "") or "", probe_url,
                        item=item_sel,
                        title=str(cfg.get("css_title") or ""),
                        link=str(cfg.get("css_link") or ""),
                        summary=str(cfg.get("css_summary") or ""),
                        date=str(cfg.get("css_date") or ""),
                        max_items=5)
                    if not got:
                        # 选择器未命中：真实抓取得到空列表且无 last_error（被动只记观测）
                        return {"success": False, "latency_ms": elapsed,
                                "exercised_search": False,
                                "message": f"CSS 选择器未命中任何条目: {item_sel}"}
                    msg = f"网页列表可用（{len(got)} 条，{elapsed}ms）"
                    if proxy_note:
                        msg += f"；{proxy_note}，本次直连"
                    return {"success": True, "latency_ms": elapsed, "message": msg,
                            "exercised_search": True}
            else:
                if resp.status_code == 200:
                    msg = f"网页可达 ({elapsed}ms)"
                    if proxy_note:
                        msg += f"；{proxy_note}，本次直连"
                    # 只查了状态码、没解析结果：不代表检索能取到条目
                    return {"success": True, "latency_ms": elapsed, "message": msg,
                            "exercised_search": False}
            if resp.status_code in (401, 403):
                last_msg = f"HTTP {resp.status_code}（站点拒绝访问），尝试浏览器 UA 重试…"
            else:
                last_msg = f"响应状态码 {resp.status_code}"
        except requests.Timeout:
            last_msg = f"请求超时 ({timeout}s)"
        except requests.ConnectionError:
            last_msg = "连接失败，请检查 URL 或代理配置"
        except Exception as e:
            last_msg = f"测试失败: {type(e).__name__}"

    if proxy_note:
        last_msg = f"{proxy_note}；{last_msg}"
    return {"success": False, "latency_ms": 0, "message": last_msg,
            "exercised_search": exercised_on_fail}


def _test_onion_record(record: Dict, timeout: int = 8) -> Dict:
    """onion 源测试：走 ``UserSource._fetch_onion`` 同款链路真实抓一次。

    旧实现让 .onion URL 落入 ``test_source`` 的通用分支直接 ``http_get``——
    没有 Tor SOCKS5 回退、不带认证，能正常检索的洋葱站也会被判「连接失败」，
    再经 ``record_probe_result`` 写成 degraded。这里直接复用源自身的抓取方法
    （全局代理优先、未配置时回退本地 Tor；basic / cookie 认证随记录生效），
    所以结论与被动口径天然等价。

    ``timeout`` 不生效：``_fetch_onion`` 自带 30s 请求超时（Tor 建链慢）。
    """
    import time
    try:
        from intelnexus.core.search.sources.user_source import UserSource
    except Exception as e:
        return {"success": False, "latency_ms": 0, "exercised_search": False,
                "message": f"洋葱源测试不可用: {type(e).__name__}"}
    try:
        source = UserSource(dict(record))
    except Exception as e:
        return {"success": False, "latency_ms": 0, "exercised_search": False,
                "message": f"洋葱源配置无效: {type(e).__name__}: {str(e)[:80]}"}
    source.last_error = None
    t0 = time.time()
    try:
        # 直接调用源对象的私有抓取方法：它就是检索时走的那条链路，不另造一份
        items = source._fetch_onion("test", 5)
    except Exception as e:
        return {"success": False, "latency_ms": int((time.time() - t0) * 1000),
                "exercised_search": True,
                "message": f"连接失败: {type(e).__name__}: {str(e)[:120]}"}
    elapsed = int((time.time() - t0) * 1000)
    if items:
        return {"success": True, "latency_ms": elapsed, "exercised_search": True,
                "message": f"洋葱站可用（{len(items)} 条，{elapsed}ms）"}
    err = str(getattr(source, "last_error", "") or "").strip()
    if err:
        # 真实抓取对同一情况置 last_error（被动记失败）
        return {"success": False, "latency_ms": elapsed, "exercised_search": True,
                "message": err}
    # 可达但没解析到结果链接：真实检索同样得到空结果且无错误（被动只记观测）
    return {"success": False, "latency_ms": elapsed, "exercised_search": False,
            "message": "洋葱站未返回结果链接（非 200 响应或页面结构不符）"}


def test_source_record(record: Dict, timeout: int = 8) -> Dict:
    """统一的数据源测试入口：预置源走适配器探针，自建源沿用 test_source。

    返回值恒带 ``exercised_search``（语义见 ``test_source`` / ``probe_source``）；
    探针自身异常时的兜底结论没有走过检索路径，按 False。
    """
    rec = record or {}
    if rec.get("origin") == "preset":
        try:
            from intelnexus.core.search.adapters import probe_source
            return probe_source(rec, timeout=timeout)
        except Exception as e:
            return {"success": False, "latency_ms": 0, "exercised_search": False,
                    "message": f"内置源测试失败: {type(e).__name__}"}
    ft = source_fetch_type(rec)
    url = str(rec.get("url") or "")
    if ft == "onion":
        return _test_onion_record(rec, timeout=timeout)
    if ft == JSON_API_FETCH_TYPE:
        return test_source(url, ft, timeout=timeout, json_cfg=rec)
    if ft == CSS_LIST_FETCH_TYPE:
        return test_source(url, ft, timeout=timeout, css_cfg=rec)
    return test_source(url, ft, timeout=timeout)


#: OPML 导入的上限：防止超大/恶意文件拖垮解析
OPML_MAX_BYTES = 2 * 1024 * 1024
OPML_MAX_ENTRIES = 500


def decode_opml_bytes(raw: bytes) -> str:
    """按 BOM / XML 声明探测编码解码 OPML 字节；全部失败时回退 UTF-8(replace)。"""
    if not raw:
        return ""
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        for enc in ("utf-16", "utf-16-le", "utf-16-be"):
            try:
                return raw.decode(enc)
            except UnicodeDecodeError:
                continue
    if raw.startswith(b"\xef\xbb\xbf"):
        try:
            return raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            pass
    candidates: List[str] = []
    m = re.search(rb'encoding=["\']([A-Za-z0-9._-]+)["\']', raw[:200])
    if m:
        candidates.append(m.group(1).decode("ascii", errors="ignore"))
    candidates.extend(["utf-8", "gb18030"])
    for enc in candidates:
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace")


def parse_opml_feeds(opml_content: str) -> Tuple[List[Dict[str, str]], Optional[str]]:
    """解析 OPML 文本为 feed 列表 ``[{name, url}]``。

    返回 ``(entries, error)``；error 为 ``"parse"`` 表示 XML 解析失败，
    ``"too_many"`` 表示条目数超过 ``OPML_MAX_ENTRIES``。
    """
    import xml.etree.ElementTree as ET

    try:
        root = ET.fromstring(opml_content)
    except ET.ParseError as e:
        logger.warning(f"OPML 解析失败: {e}")
        return [], "parse"

    entries: List[Dict[str, str]] = []
    for outline in root.iter("outline"):
        xml_url = (outline.get("xmlUrl") or "").strip()
        if not xml_url:
            continue
        title = (outline.get("title") or outline.get("text") or xml_url).strip()
        entries.append({"name": title[:100] or xml_url[:100], "url": xml_url})
        if len(entries) > OPML_MAX_ENTRIES:
            return entries, "too_many"
    return entries, None


def _preview_opml_reason(title: str, url: str, purposes, known_urls: set) -> Tuple[str, str]:
    """分类单条 OPML feed：返回 ``(status, reason)``，status ∈ ok/duplicate/invalid。"""
    norm = normalize_source_url(url)
    if norm in known_urls:
        return "duplicate", "duplicate"
    if not purposes_supported("rss", purposes):
        return "invalid", "purpose_unsupported"
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        return "invalid", "invalid_scheme"
    try:
        from intelnexus.core.security.url_guard import validate_external_url
        ok, reason = validate_external_url(url)
        if not ok:
            return "invalid", reason or "rejected"
    except Exception as e:
        logger.warning(f"URL 校验器不可用，回退本地基础校验: {e}")
        hostname = parsed.hostname or ""
        blocked_prefixes = ("127.", "10.", "192.168.", "169.254.", "0.")
        if hostname in ("localhost", "0.0.0.0") or any(
                hostname.startswith(p) for p in blocked_prefixes):
            return "invalid", "internal"
    return "ok", ""


def preview_opml_import(opml_content: str, purposes=None) -> Dict:
    """解析 + 预检 OPML（不写盘）：给 UI 展示可导入 / 重复 / 无效明细。

    ``purposes`` 为 None 时沿用历史默认（RSS → 简报订阅）；UI 显式传入用途。
    """
    entries, error = parse_opml_feeds(opml_content)
    if error:
        return {"parse_error": error, "total": 0, "importable": 0,
                "duplicates": 0, "invalid": 0, "items": []}

    try:
        known_urls = {
            normalize_source_url(r.get("url", ""))
            for r in _read_store().get("sources", []) if r.get("url")
        }
    except Exception:
        known_urls = set()

    items = []
    counts = {"ok": 0, "duplicate": 0, "invalid": 0}
    for ent in entries:
        status, reason = _preview_opml_reason(ent["name"], ent["url"], purposes, known_urls)
        if status == "ok":
            known_urls.add(normalize_source_url(ent["url"]))  # 文件内重复也记为重复
        counts[status] += 1
        items.append({"name": ent["name"], "url": ent["url"],
                      "status": status, "reason": reason})
    return {
        "parse_error": None,
        "total": len(entries),
        "importable": counts["ok"],
        "duplicates": counts["duplicate"],
        "invalid": counts["invalid"],
        "items": items,
    }


def import_sources_opml(opml_content: str, category: str,
                        purposes: List[str] = None) -> Dict[str, int]:
    """从 OPML 内容批量导入 RSS 源（复用 add_source 的 URL 校验与去重）。

    Args:
        opml_content: OPML 文件文本（UTF-8）
        category: 归属关注点 ID（仅简报用途必填；仅检索用途可传 "custom"）
        purposes: 用途标签；None 时保持历史默认（RSS → 仅简报订阅）

    Returns:
        {"imported": 成功数, "duplicates": 重复跳过数, "invalid": 无效条目数}
        （解析整个文件失败时 invalid = -1）
    """
    result = {"imported": 0, "duplicates": 0, "invalid": 0}
    entries, error = parse_opml_feeds(opml_content)
    if error == "parse":
        result["invalid"] = -1  # -1 表示整个文件解析失败
        return result
    if error == "too_many":
        result["invalid"] = len(entries)
        return result

    from urllib.parse import urlparse as _urlparse

    for ent in entries:
        title, xml_url = ent["name"], ent["url"]
        norm = normalize_source_url(xml_url)
        if not purposes_supported("rss", purposes):
            result["invalid"] += 1
            continue
        if _urlparse(xml_url).scheme not in ("http", "https"):
            result["invalid"] += 1
            continue
        ok = add_source("rss", title, xml_url, category, purposes=purposes)
        if ok:
            result["imported"] += 1
        else:
            try:
                exists = any(
                    normalize_source_url(r.get("url", "")) == norm
                    for r in _read_store().get("sources", []) if r.get("url")
                )
            except Exception:
                exists = True
            if exists:
                result["duplicates"] += 1
            else:
                result["invalid"] += 1
    logger.info(f"OPML import: {result}")
    return result
