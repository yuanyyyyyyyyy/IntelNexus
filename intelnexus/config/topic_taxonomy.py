"""资料主题分组码本（威胁/事件类查询）—— 数据在 ``topic_taxonomy.json``。

词表是数据不是代码：增删一类、改定义或例子、调整二级细类，都只改 JSON
并升 ``version``（快照里会记录 ``taxonomy_version``，版本不同不跨轮比较），
不改 .py。本模块只负责加载、校验与取值。

结构：
- 一级桶 ``buckets``：``content`` 角色参与统计与「最多」结论；
  ``other``（相关但未归类）/ ``noise``（确属无关）为兜底角色，计入分母
  但不参与「最多」结论，且用于触发扩类（other 占比高说明词表该扩了）。
- 二级细类 ``children``：仅展示与扩类候选，不参与统计与跨轮对比。
"""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_TAXONOMY_PATH = Path(__file__).with_name("topic_taxonomy.json")

VALID_ROLES = ("content", "other", "noise")


def _require_text(obj: Dict[str, Any], field: str, where: str) -> str:
    value = str(obj.get(field) or "").strip()
    if not value:
        raise ValueError(f"码本条目缺少 {where}.{field}")
    return value


def validate_taxonomy(data: Any) -> Dict[str, Any]:
    """校验码本结构；不合法抛 ValueError（宁可启动失败，不带病出数）。"""
    if not isinstance(data, dict):
        raise ValueError("码本必须是 JSON 对象")
    _require_text(data, "id", "taxonomy")
    _require_text(data, "version", "taxonomy")
    buckets = data.get("buckets")
    if not isinstance(buckets, list) or not buckets:
        raise ValueError("码本缺少 buckets 列表")

    seen: set = set()
    child_seen: set = set()
    roles: Dict[str, int] = {"content": 0, "other": 0, "noise": 0}
    for i, b in enumerate(buckets):
        if not isinstance(b, dict):
            raise ValueError(f"buckets[{i}] 必须是对象")
        key = _require_text(b, "key", f"buckets[{i}]")
        if key in seen:
            raise ValueError(f"码本桶 key 重复：{key}")
        seen.add(key)
        _require_text(b, "label", f"buckets[{i}]")
        _require_text(b, "definition", f"buckets[{i}]")
        role = str(b.get("role") or "content")
        if role not in VALID_ROLES:
            raise ValueError(f"buckets[{i}].role 非法：{role}")
        roles[role] += 1
        for field in ("examples", "counter_examples", "children"):
            if field in b and not isinstance(b[field], list):
                raise ValueError(f"buckets[{i}].{field} 必须是数组")
        for j, child in enumerate(b.get("children") or []):
            if not isinstance(child, dict):
                raise ValueError(f"buckets[{i}].children[{j}] 必须是对象")
            ck = _require_text(child, "key", f"buckets[{i}].children[{j}]")
            _require_text(child, "label", f"buckets[{i}].children[{j}]")
            if ck in child_seen:
                raise ValueError(f"二级细类 key 重复：{ck}")
            child_seen.add(ck)

    if roles["content"] < 1:
        raise ValueError("码本至少需要一个 content 角色的一级桶")
    if roles["other"] != 1:
        raise ValueError("码本必须且只能有一个 role=other 的兜底桶")
    if roles["noise"] != 1:
        raise ValueError("码本必须且只能有一个 role=noise 的兜底桶")
    return data


def load_taxonomy(path: Optional[Path] = None) -> Dict[str, Any]:
    """从磁盘读取并校验一份码本（不缓存；供测试与显式重载）。"""
    p = Path(path) if path is not None else _TAXONOMY_PATH
    data = json.loads(p.read_text("utf-8"))
    return validate_taxonomy(data)


@lru_cache(maxsize=1)
def get_taxonomy() -> Dict[str, Any]:
    """进程内缓存的当前码本。"""
    return load_taxonomy()


def clear_cache() -> None:
    """清缓存（测试替换码本后用）。"""
    get_taxonomy.cache_clear()


# ---------------------------------------------------------------------------
# 取值辅助（都接受显式 tax，缺省取当前码本，便于注入替换）
# ---------------------------------------------------------------------------

def _tax(tax: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    return tax if isinstance(tax, dict) else get_taxonomy()


def version_label(tax: Optional[Dict[str, Any]] = None) -> str:
    """码本版本标识：``<id>@<version>``（写进快照做跨轮比较门禁）。"""
    t = _tax(tax)
    return f"{str(t.get('id') or '').strip()}@{str(t.get('version') or '').strip()}"


def bucket_list(tax: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    return list(_tax(tax).get("buckets") or [])


def bucket_keys(tax: Optional[Dict[str, Any]] = None) -> Tuple[str, ...]:
    return tuple(str(b.get("key")) for b in bucket_list(tax))


def content_keys(tax: Optional[Dict[str, Any]] = None) -> Tuple[str, ...]:
    return tuple(str(b.get("key")) for b in bucket_list(tax)
                 if str(b.get("role") or "content") == "content")


def non_top_keys(tax: Optional[Dict[str, Any]] = None) -> Tuple[str, ...]:
    """兜底桶（other / noise）：计入分母，但不参与「最多」结论。"""
    return tuple(str(b.get("key")) for b in bucket_list(tax)
                 if str(b.get("role") or "content") in ("other", "noise"))


def role_key(tax: Dict[str, Any], role: str) -> str:
    for b in bucket_list(tax):
        if str(b.get("role") or "content") == role:
            return str(b.get("key"))
    return ""


def bucket_map(tax: Optional[Dict[str, Any]] = None) -> Dict[str, Dict[str, Any]]:
    return {str(b.get("key")): b for b in bucket_list(tax)}


def label_of(tax: Optional[Dict[str, Any]], key: str) -> str:
    bucket = bucket_map(tax).get(str(key))
    return str(bucket.get("label")) if bucket else str(key)


def children_of(tax: Optional[Dict[str, Any]], key: str) -> List[Dict[str, str]]:
    bucket = bucket_map(tax).get(str(key)) or {}
    return [c for c in (bucket.get("children") or []) if isinstance(c, dict)]


def resolve_subtopic(tax: Optional[Dict[str, Any]], bucket_key: str,
                     raw: Any) -> str:
    """把 LLM 给的二级细类归一：命中子类 key / 子类标签 → 子类 key，否则保留自由短语。"""
    text = str(raw or "").strip()
    if not text:
        return ""
    low = text.lower()
    for child in children_of(tax, bucket_key):
        ck = str(child.get("key") or "")
        cl = str(child.get("label") or "")
        if low == ck.lower() or text == cl:
            return ck
    return text[:24]


def subtopic_display(tax: Optional[Dict[str, Any]], bucket_key: str,
                     subtopic: Any) -> str:
    """二级细类展示名：子类 key → 子类标签，否则原样返回自由短语。"""
    text = str(subtopic or "").strip()
    if not text:
        return ""
    for child in children_of(tax, bucket_key):
        if str(child.get("key") or "") == text:
            return str(child.get("label") or text)
    return text


def other_share_warn(tax: Optional[Dict[str, Any]] = None) -> float:
    """「其他（相关但未归类）」占比告警阈值（码本可选字段，缺省 0.15）。"""
    t = _tax(tax)
    try:
        value = float(t.get("other_share_warn"))
    except (TypeError, ValueError):
        return 0.15
    return value if 0 < value < 1 else 0.15


def alias_map(tax: Optional[Dict[str, Any]] = None) -> Dict[str, str]:
    """桶标签 / 二级细类标签（小写）→ 一级桶 key，供 LLM 偶尔输出中文时归一。"""
    out: Dict[str, str] = {}
    for b in bucket_list(tax):
        key = str(b.get("key"))
        out[key.lower()] = key
        label = str(b.get("label") or "").strip()
        if label:
            out[label.lower()] = key
            # 「其他（相关但未归类）」这类带括号的标签，再收一个括号前短名
            short = label.split("（")[0].strip()
            if short and short != label:
                out[short.lower()] = key
        for child in b.get("children") or []:
            if not isinstance(child, dict):
                continue
            cl = str(child.get("label") or "").strip().lower()
            if cl and cl not in out:
                out[cl] = key
    return out
