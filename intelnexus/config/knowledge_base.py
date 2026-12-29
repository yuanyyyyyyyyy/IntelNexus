"""
知识库存储模块
==============
统一存储用户收藏的简报条目、搜索结果和笔记。

持久化纪律（2026-12-27 审计）：知识库是手写笔记的唯一副本——
- 读-改-写路径走 ``read_for_update``：读取失败返回 None 即放弃本次写回。
  旧实现把读取失败当空库，一个残缺文件或一次瞬时读锁竞争之后，下一次收藏
  就会把整库抹成只剩新条目，而且函数返回「成功」。
- 写盘走 ``safe_write_json``（临时文件 + 原子重命名）：写到一半失败不会留下
  被截断的文件。
- ``_write_lock`` 把进程内的读-改-写串行化：``read_for_update`` 只负责
  「失败可判定」，读与写之间并不持锁，多个会话线程同时收藏会互相覆盖
  （丢失更新）。跨进程仍只有「不损坏」保证，与项目其它配置表一致。
- 写入结果向上传递：落盘失败时 ``add_item`` 返回 None、其余写函数返回 False，
  由 UI 据此提示，而不是弹出「已收藏」。

数据模型：标签不是独立的表，而是「条目上实际使用的标签」的并集（见
``_collect_tags``）；去重键是 ``(条目类型, 规整后的 URL)``（见 ``_canonical_url``）。
"""
import os
import threading
from datetime import datetime
from typing import Dict, List, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from intelnexus.core.logger import get_logger
from intelnexus.core.settings.file_lock import read_for_update, safe_read_json, safe_write_json

logger = get_logger(__name__)

from intelnexus.config.paths import get_data_dir

DATA_DIR = get_data_dir()
KB_FILE = os.path.join(DATA_DIR, "knowledge_base.json")

# 去重时忽略的跟踪 / 转发参数。前半与 briefing.analyzer._clean_url 的清理口径
# 一致，另补几个常见投放参数；业务参数（id / page / q …）保留，不同页面仍算不同条目。
_URL_NOISE_PARAMS = frozenset({
    "utm_source", "utm_medium", "utm_campaign", "utm_content", "utm_term", "utm_id",
    "src", "tcid", "ncid", "feature", "ref", "share", "fbclid", "gclid",
})

# 读-改-写的进程内互斥（见模块说明）
_write_lock = threading.RLock()


def _normalize(data) -> Optional[dict]:
    """把读到的内容规整为 ``{"items": [...], "tags": [...]}``。

    返回 None 表示结构损坏（不是对象 / items 或 tags 不是列表 / 含非对象条目），
    调用方按「读取失败」处理——宁可拒绝写入，也不把坏数据写回磁盘。
    """
    if not isinstance(data, dict):
        return None
    items = data.get("items", [])
    tags = data.get("tags", [])
    if not isinstance(items, list) or not isinstance(tags, list):
        return None
    if any(not isinstance(i, dict) for i in items):
        return None
    return {"items": items, "tags": tags}


def _load_kb(strict: bool = False) -> Optional[dict]:
    """加载知识库。

    Args:
        strict: False 为只读路径，读取失败按空库返回（界面显示为空、检索返回空）；
            True 为读-改-写路径，读取失败返回 ``None``，调用方必须放弃写回。

    Returns:
        规整后的知识库 dict；仅 ``strict=True`` 且读取失败时返回 ``None``。
    """
    data = read_for_update(KB_FILE) if strict else safe_read_json(KB_FILE)
    kb = _normalize(data)
    if kb is not None:
        return kb
    reason = f"知识库文件结构异常: {KB_FILE}"
    if strict:
        logger.warning(f"{reason}，放弃本次写入")
        return None
    logger.debug(f"{reason}，按空库展示")
    return {"items": [], "tags": []}


def _save_kb(data: dict) -> bool:
    """原子写盘；失败返回 False（失败原因由 safe_write_json 记录）。"""
    try:
        return safe_write_json(KB_FILE, data)
    except Exception as e:
        logger.warning(f"保存知识库失败: {e}")
        return False


def _new_item_id(kb: dict) -> str:
    """生成不与库内现有条目冲突的 ID（ID 同时充当 widget key，重复会让页面崩）。"""
    existing = {item.get("id") for item in kb["items"]}
    while True:
        item_id = f"kb_{datetime.now().strftime('%Y%m%d%H%M%S%f')}"
        if item_id not in existing:
            return item_id


# ---------------------------------------------------------------------------
# 标签：始终是「条目上实际使用的标签」的并集
# ---------------------------------------------------------------------------


def _normalize_tags(tags) -> List[str]:
    """去首尾空白、去空、去重，保持首次出现的顺序。"""
    out = []
    for tag in tags or []:
        if not isinstance(tag, str):
            continue
        tag = tag.strip()
        if tag and tag not in out:
            out.append(tag)
    return out


def _collect_tags(items: List[dict]) -> List[str]:
    """条目标签的并集，按首次出现的先后（条目表新的在前，故倒序扫描）。"""
    tags = []
    for item in reversed(items):
        for tag in _normalize_tags(item.get("tags")):
            if tag not in tags:
                tags.append(tag)
    return tags


def _save_syncing_tags(kb: dict) -> bool:
    """落盘前把标签表同步为条目标签的并集。

    旧实现把标签表和条目当两份数据各自维护：改条目标签不同步、删条目留孤儿标签，
    筛选器里会出现永远筛不出东西的标签。现在磁盘上的 tags 只是条目标签的快照，
    读取一律以条目为准（``get_tags``）。
    """
    kb["tags"] = _collect_tags(kb["items"])
    return _save_kb(kb)


# ---------------------------------------------------------------------------
# URL 去重键
# ---------------------------------------------------------------------------


def _canonical_url(url: str) -> str:
    """URL 的去重键：同一页面的不同写法规整到同一个串。

    规则：首尾空白、http/https 等价、主机小写、去默认端口与页内锚点、剔除跟踪
    参数、参数按字典序排列、路径尾斜杠、空路径（``/``）视为空。路径大小写与业务
    参数保持原样（``/A`` 与 ``/a``、``?id=1`` 与 ``?id=2`` 仍是不同页面）。
    没有主机名的地址（``mailto:`` 等）或解析失败时按原串比较。
    """
    raw = (url or "").strip()
    try:
        parts = urlsplit(raw)
        host = parts.hostname or ""
        if not host:
            return raw
        scheme = parts.scheme.lower()
        port = parts.port
    except ValueError:
        # 非法端口 / 非法 IPv6 字面量等：解析不了就不规整
        return raw

    https, http = scheme == "https", scheme == "http"
    scheme = "https" if http else scheme
    if port is None or (https and port == 443) or (http and port == 80):
        netloc = host
    else:
        netloc = f"{host}:{port}"
    path = parts.path.rstrip("/")
    kept = sorted((k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
                  if k.lower() not in _URL_NOISE_PARAMS)
    return urlunsplit((scheme, netloc, path, urlencode(kept), ""))


def _find_duplicate(kb: dict, item_type: str, url: str) -> Optional[str]:
    """同一类型下已收藏过该页面则返回既有条目 ID（按规整后的 URL 比较）。"""
    key = _canonical_url(url)
    if not key:
        return None
    for item in kb["items"]:
        if item.get("type") == item_type and _canonical_url(item.get("url")) == key:
            return item.get("id")
    return None


def add_item(
    item_type: str,
    title: str,
    url: str = "",
    content: str = "",
    source: str = "",
    category: str = "",
    tags: List[str] = None,
    metadata: Dict = None
) -> Optional[str]:
    """
    添加知识库条目

    Args:
        item_type: "briefing_entry" | "search_result" | "note"
        title: 标题
        url: 来源URL
        content: 内容
        source: 来源名称
        category: 分类
        tags: 标签列表
        metadata: 额外元数据

    Returns:
        str: 条目ID（同一类型下该 URL 已收藏时返回既有条目的ID，不写盘）；
        None: 读取失败（放弃写回）或写盘失败
    """
    with _write_lock:
        kb = _load_kb(strict=True)
        if kb is None:
            return None

        # 检查URL是否已存在（去重）
        if url:
            duplicate = _find_duplicate(kb, item_type, url)
            if duplicate is not None:
                return duplicate

        now = datetime.now()
        new_item = {
            "id": _new_item_id(kb),
            "type": item_type,
            "title": title,
            "url": url,
            "content": content,
            "source": source,
            "category": category,
            "tags": _normalize_tags(tags),
            "created_at": now.isoformat(),
            "updated_at": now.isoformat(),
            "metadata": metadata or {}
        }

        kb["items"].insert(0, new_item)
        return new_item["id"] if _save_syncing_tags(kb) else None


def filter_items(
    items: List[Dict],
    item_type: Optional[str] = None,
    tag: Optional[str] = None,
    url: Optional[str] = None,
    query: Optional[str] = None
) -> List[Dict]:
    """按类型 / 标签 / URL / 关键词过滤条目（纯函数）：保持原顺序、不修改入参。

    列表页一次读全量后用本函数做内存筛选，避免为了筛一次再读一遍盘。
    ``query`` 大小写不敏感，对标题 / 内容 / 来源做子串匹配（P2-1，2026-12-29）。
    """
    out = list(items)
    if item_type:
        out = [i for i in out if i.get("type") == item_type]
    if tag:
        out = [i for i in out if tag in i.get("tags", [])]
    if url:
        out = [i for i in out if i.get("url") == url]
    if query:
        needle = query.strip().lower()
        if needle:
            out = [
                i for i in out
                if needle in str(i.get("title") or "").lower()
                or needle in str(i.get("content") or "").lower()
                or needle in str(i.get("source") or "").lower()
            ]
    return out


def sort_items(items: List[Dict], order: str = "newest") -> List[Dict]:
    """按创建时间排序（纯函数）：``newest`` 新的在前（默认），``oldest`` 旧的在前。

    以 ``created_at``（ISO 格式，字典序即时间序）为键，缺失按空串处理；
    其余未知取值保持原顺序返回。
    """
    if order == "newest":
        return sorted(items, key=lambda i: str(i.get("created_at") or ""), reverse=True)
    if order == "oldest":
        return sorted(items, key=lambda i: str(i.get("created_at") or ""))
    return list(items)


def get_items(
    item_type: Optional[str] = None,
    tag: Optional[str] = None,
    url: Optional[str] = None,
    limit: Optional[int] = 50
) -> List[Dict]:
    """
    获取知识库条目

    Args:
        item_type: 筛选类型
        tag: 筛选标签
        url: 筛选URL
        limit: 返回数量限制；``None`` 表示不限制（需要全量时显式传入——
            默认的 50 会把第 51 条起悄悄藏掉）

    Returns:
        List[Dict]: 条目列表（新的在前）
    """
    items = filter_items(_load_kb()["items"], item_type=item_type, tag=tag, url=url)
    return items if limit is None else items[:limit]


def update_item(item_id: str, updates: Dict) -> bool:
    """更新条目；条目不存在、读取失败或写盘失败均返回 False。"""
    with _write_lock:
        kb = _load_kb(strict=True)
        if kb is None:
            return False
        for item in kb["items"]:
            if item.get("id") == item_id:
                if "tags" in updates:
                    updates = {**updates, "tags": _normalize_tags(updates.get("tags"))}
                item.update(updates)
                item["updated_at"] = datetime.now().isoformat()
                return _save_syncing_tags(kb)
        return False


def remove_item(item_id: str) -> bool:
    """删除条目；条目不存在、读取失败或写盘失败均返回 False。"""
    with _write_lock:
        kb = _load_kb(strict=True)
        if kb is None:
            return False
        for i, item in enumerate(kb["items"]):
            if item.get("id") == item_id:
                kb["items"].pop(i)
                return _save_syncing_tags(kb)
        return False


def get_tags() -> List[str]:
    """获取所有标签：条目上实际使用的标签的并集，按首次出现先后。"""
    return _collect_tags(_load_kb()["items"])


def remove_tag(tag: str) -> bool:
    """从所有条目上移除一个标签；没有任何条目使用它、读取失败或写盘失败返回 False。"""
    tag = (tag or "").strip() if isinstance(tag, str) else ""
    with _write_lock:
        kb = _load_kb(strict=True)
        if kb is None:
            return False
        touched = False
        for item in kb["items"]:
            tags = _normalize_tags(item.get("tags"))
            if tag in tags:
                item["tags"] = [t for t in tags if t != tag]
                touched = True
        return _save_syncing_tags(kb) if touched else False


def get_stats() -> Dict:
    """获取知识库统计"""
    items = _load_kb()["items"]

    stats = {
        "total": len(items),
        "by_type": {
            "briefing_entry": 0,
            "search_result": 0,
            "note": 0
        },
        "by_category": {},
        "total_tags": len(_collect_tags(items))
    }

    for item in items:
        item_type = item.get("type", "unknown")
        stats["by_type"][item_type] = stats["by_type"].get(item_type, 0) + 1

        category = item.get("category", "uncategorized")
        stats["by_category"][category] = stats["by_category"].get(category, 0) + 1

    return stats
