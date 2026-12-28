"""
数据源配置管理模块
=================
管理AI简报的数据源（RSS订阅源、自定义网页等）
"""

import os
import re
from typing import Dict, List, Optional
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


def _bucket_for(purposes: List[str]) -> str:
    """用途决定存储段位：含「检索」→ custom_sources（registry 只读这段），否则 subscription_sources。"""
    return "custom_sources" if PURPOSE_SEARCH in purposes else "subscription_sources"


def _search_template_ok(url: str, fetch_type: str, purposes: List[str]) -> bool:
    """勾选「检索」的模板源必须含 {query}，否则检索时永远空结果。"""
    if PURPOSE_SEARCH not in purposes:
        return True
    if fetch_type not in ("web_engine", JSON_API_FETCH_TYPE):
        return True
    return _QUERY_PLACEHOLDER in (url or "")


def _ensure_sources_file():
    """确保数据源配置文件存在"""
    Path(get_data_dir()).mkdir(parents=True, exist_ok=True)

    if not os.path.exists(SOURCES_FILE):
        initial_data = {
            "subscription_sources": [],
            "custom_sources": []
        }
        safe_write_json(SOURCES_FILE, initial_data)


def get_all_sources() -> Dict[str, List[Dict]]:
    """获取所有数据源"""
    _ensure_sources_file()
    data = safe_read_json(SOURCES_FILE)
    if not data:
        return {"subscription_sources": [], "custom_sources": []}
    return data


def get_sources_by_category(category: str) -> List[Dict]:
    """按类别获取数据源（仅返回含「简报」用途的源）。

    简报采集也读 custom_sources（含检索用途的源），因此必须按用途过滤：
    否则标了「仅检索」的源会被简报当网页内容抓取（且模板 URL 会抓出错误页）。
    """
    all_sources = get_all_sources()
    result = []
    for bucket in ("subscription_sources", "custom_sources"):
        for source in all_sources.get(bucket, []):
            if source.get("category") != category or not source.get("enabled", True):
                continue
            if PURPOSE_BRIEFING not in source_purposes(source, bucket):
                continue
            result.append(source)
    return result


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

    # 读失败时绝不能落到下方「新建空结构」分支——那会把已有的
    # subscription_sources / custom_sources 全部抹掉，只剩刚加的这一条。
    data = read_for_update(SOURCES_FILE)
    if data is None:
        logger.warning("读取 sources.json 失败，放弃添加数据源（防止已有源被覆盖）")
        return False
    if not data:
        data = {"subscription_sources": [], "custom_sources": []}

    # URL 归一化去重（忽略大小写/末尾斜杠/查询串），避免同一源被重复添加后重复抓取。
    # 模板 URL（含 {query}）例外：保留 query 串——`?q={query}` 正是模板语义本身，
    # 丢掉它会把 bing 模板与任何 bing 页面判重，也让两个不同模板撞车。
    from urllib.parse import urlunparse

    def _norm_url(u: str) -> str:
        raw = u or ""
        p = urlparse(raw)
        query = p.query if _QUERY_PLACEHOLDER in raw else ""
        return urlunparse((p.scheme.lower(), p.netloc.lower(), (p.path or "").rstrip("/"), "", query, ""))

    norm_new = _norm_url(url)
    for existing in data.get("subscription_sources", []) + data.get("custom_sources", []):
        if _norm_url(existing.get("url", "")) == norm_new:
            logger.warning(f"重复数据源，取消添加: {url}")
            return False

    new_source = {
        "id": f"src_{datetime.now().strftime('%Y%m%d%H%M%S%f')}",
        "name": name,
        "url": url,
        "type": source_type,
        "category": category,
        "enabled": True,
        "fetch_type": fetch_type,
        "purposes": list(purposes),
        "added_at": datetime.now().isoformat()
    }
    if fetch_type == "onion" or requires_proxy is not None:
        new_source["requires_proxy"] = True if requires_proxy is None else bool(requires_proxy)
    if auth:
        new_source["auth"] = auth
    if isinstance(extra_fields, dict):
        # 各类型源的附加字段（如 JSON 接口的字段路径）：只做透传
        new_source.update(extra_fields)

    data.setdefault(_bucket_for(purposes), []).append(new_source)

    return safe_write_json(SOURCES_FILE, data)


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

    data = read_for_update(SOURCES_FILE)
    if data is None:
        logger.warning("读取 sources.json 失败，放弃添加站内检索源（防止已有源被覆盖）")
        return False
    if not data:
        data = {"subscription_sources": [], "custom_sources": []}

    # 按域名去重：同一站点不重复添加（含历史遗留的 site_scoped 记录）
    for bucket in ("custom_sources", "subscription_sources"):
        for existing in data.get(bucket, []):
            if existing.get("fetch_type") != SITE_SCOPED_FETCH_TYPE:
                continue
            prev_host = normalize_site_domain(
                existing.get("site_domain") or existing.get("url", ""))
            if prev_host == host:
                logger.warning(f"重复的站内检索域名源，取消添加: {host}")
                return False

    new_source = {
        "id": f"src_{datetime.now().strftime('%Y%m%d%H%M%S%f')}",
        "name": clean_name,
        "url": f"https://{host}",
        "type": "web",
        "category": "custom",
        "enabled": True,
        "fetch_type": SITE_SCOPED_FETCH_TYPE,
        "site_domain": host,
        "purposes": [PURPOSE_SEARCH],
        "added_at": datetime.now().isoformat(),
    }
    data.setdefault("custom_sources", []).append(new_source)
    return safe_write_json(SOURCES_FILE, data)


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
    """
    删除数据源

    Args:
        source_id: 数据源ID

    Returns:
        bool: 是否删除成功
    """
    _ensure_sources_file()

    data = safe_read_json(SOURCES_FILE)
    if not data:
        return False

    found = False
    for source_type in ["subscription_sources", "custom_sources"]:
        original_len = len(data.get(source_type, []))
        data[source_type] = [s for s in data.get(source_type, []) if s["id"] != source_id]
        if len(data[source_type]) < original_len:
            found = True
            break

    if not found:
        return False

    return safe_write_json(SOURCES_FILE, data)


def update_source(source_id: str, updates: Dict) -> bool:
    """
    更新数据源（支持用途变更跨段迁移）

    Args:
        source_id: 数据源ID
        updates: 要更新的字段（可含 purposes：用途变更时在
                 subscription_sources / custom_sources 两段间迁移，id 不变）

    Returns:
        bool: 是否更新成功（非法 url / 非法用途 / 检索用途网页模板缺 {query} 时拒绝）
    """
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
    data = read_for_update(SOURCES_FILE)
    if data is None:
        logger.warning("读取 sources.json 失败，放弃更新数据源（防止已有源被覆盖）")
        return False
    if not data:
        return False

    found_bucket, target = None, None
    for bucket in ("subscription_sources", "custom_sources"):
        for source in data.get(bucket, []):
            if source.get("id") == source_id:
                found_bucket, target = bucket, source
                break
        if target is not None:
            break
    if target is None:
        return False

    merged = {**target, **updates}
    purposes = source_purposes(merged, found_bucket)
    if "purposes" in updates:
        cleaned = _clean_purposes(updates.get("purposes"))
        if not cleaned:
            logger.warning(f"数据源用途无效: {updates.get('purposes')}")
            return False
        purposes = cleaned

    # 更新后仍须满足「检索用途的网页模板必须有 {query}」
    if not _search_template_ok(merged.get("url", ""), merged.get("fetch_type", "web_engine"), purposes):
        logger.warning(f"网页搜索模板缺少 {_QUERY_PLACEHOLDER} 占位符: {merged.get('url')}")
        return False

    target.update(updates)
    if "purposes" in updates:
        target["purposes"] = list(purposes)

    new_bucket = _bucket_for(purposes)
    if new_bucket != found_bucket:
        data[found_bucket] = [s for s in data.get(found_bucket, []) if s.get("id") != source_id]
        data.setdefault(new_bucket, []).append(target)

    return safe_write_json(SOURCES_FILE, data)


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
    """获取所有已启用的数据源"""
    all_sources = get_all_sources()
    result = []
    for source_type in ["subscription_sources", "custom_sources"]:
        for source in all_sources.get(source_type, []):
            if source.get("enabled", True):
                result.append(source)
    return result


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
        dict: {"success": bool, "latency_ms": int, "message": str}
    """
    import time
    import requests
    from urllib.parse import urlparse

    # URL 格式校验
    parsed = urlparse(source_url)
    if parsed.scheme not in ("http", "https"):
        return {"success": False, "latency_ms": 0, "message": "URL 必须以 http:// 或 https:// 开头"}

    # 禁止内网地址
    hostname = parsed.hostname or ""
    blocked_prefixes = ("127.", "10.", "192.168.", "169.254.", "0.")
    if hostname in ("localhost", "0.0.0.0") or any(hostname.startswith(p) for p in blocked_prefixes):
        return {"success": False, "latency_ms": 0, "message": "禁止访问内网地址"}

    if fetch_type == SITE_SCOPED_FETCH_TYPE:
        # 域名源的真实可用性取决于站内检索后端（不是站点首页能否打开）
        try:
            from intelnexus.config.search_settings import get_site_search_config
            from intelnexus.core.search.sitesearch import probe_site_search, provider_label
            res = probe_site_search(get_site_search_config(), domain=hostname)
        except Exception as e:
            return {"success": False, "latency_ms": 0,
                    "message": f"站内检索自检失败: {type(e).__name__}"}
        latency = int(round(float(res.get("latency_ms") or 0)))
        if res.get("ok"):
            prov = provider_label(str(res.get("provider") or ""))
            return {"success": True, "latency_ms": latency,
                    "message": f"站内检索可用（{prov}，{latency}ms）"}
        if not res.get("configured"):
            return {"success": False, "latency_ms": 0,
                    "message": "未配置站内检索服务（在侧边栏「搜索服务设置」填写 Key）"}
        return {"success": False, "latency_ms": latency,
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
                    return {"success": True, "latency_ms": elapsed, "message": msg}
                if resp.status_code == 200:
                    # 内容确定不是 feed，换 UA 也无意义，直接返回
                    return {"success": False, "latency_ms": elapsed,
                            "message": "响应 200 但内容不是 RSS/Atom 格式"}
            elif fetch_type == JSON_API_FETCH_TYPE:
                if resp.status_code == 200:
                    from intelnexus.core.json_path import extract_json_items
                    try:
                        payload = resp.json()
                    except Exception:
                        return {"success": False, "latency_ms": elapsed,
                                "message": "响应 200 但内容不是有效 JSON"}
                    cfg = json_cfg if isinstance(json_cfg, dict) else {}
                    items = extract_json_items(payload, cfg.get("json_items", ""))
                    if items is None:
                        _ip = str(cfg.get("json_items") or "").strip()
                        return {"success": False, "latency_ms": elapsed,
                                "message": (f"JSON 结果数组路径未匹配到数组: {_ip}"
                                            if _ip else "响应 JSON 不是数组，请填写结果数组路径")}
                    msg = f"JSON 接口可用（{len(items)} 条，{elapsed}ms）"
                    if proxy_note:
                        msg += f"；{proxy_note}，本次直连"
                    return {"success": True, "latency_ms": elapsed, "message": msg}
            elif fetch_type == CSS_LIST_FETCH_TYPE:
                if resp.status_code == 200:
                    cfg = css_cfg if isinstance(css_cfg, dict) else {}
                    item_sel = str(cfg.get("css_item") or "").strip()
                    if not item_sel:
                        return {"success": False, "latency_ms": elapsed,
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
                        return {"success": False, "latency_ms": elapsed,
                                "message": f"CSS 选择器未命中任何条目: {item_sel}"}
                    msg = f"网页列表可用（{len(got)} 条，{elapsed}ms）"
                    if proxy_note:
                        msg += f"；{proxy_note}，本次直连"
                    return {"success": True, "latency_ms": elapsed, "message": msg}
            else:
                if resp.status_code == 200:
                    msg = f"网页可达 ({elapsed}ms)"
                    if proxy_note:
                        msg += f"；{proxy_note}，本次直连"
                    return {"success": True, "latency_ms": elapsed, "message": msg}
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
    return {"success": False, "latency_ms": 0, "message": last_msg}


def import_sources_opml(opml_content: str, category: str) -> Dict[str, int]:
    """从 OPML 内容批量导入 RSS 源（复用 add_source 的 URL 校验与去重）。

    Args:
        opml_content: OPML 文件文本（UTF-8）
        category: 归属关注点 ID

    Returns:
        {"imported": 成功数, "duplicates": 去重跳过数, "invalid": 无效条目数}
    """
    import xml.etree.ElementTree as ET

    result = {"imported": 0, "duplicates": 0, "invalid": 0}
    try:
        root = ET.fromstring(opml_content)
    except ET.ParseError as e:
        logger.warning(f"OPML 解析失败: {e}")
        result["invalid"] = -1  # -1 表示整个文件解析失败
        return result

    # 遍历所有 outline 节点，取带 xmlUrl 属性的（RSS 条目）
    for outline in root.iter("outline"):
        xml_url = (outline.get("xmlUrl") or "").strip()
        if not xml_url:
            continue
        title = (outline.get("title") or outline.get("text") or xml_url).strip()
        if add_source("rss", title[:100], xml_url, category):
            result["imported"] += 1
        else:
            # add_source 失败 = URL 非法或重复；无法精确区分时按重复计（更常见）
            result["duplicates"] += 1
    logger.info(f"OPML import: {result}")
    return result
