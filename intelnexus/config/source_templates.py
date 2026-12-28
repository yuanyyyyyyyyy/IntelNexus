"""用户自助数据源的内置示例模板（仅作「填表预填」，不直接落库）。

模板在 ``presets/source_templates.json``。UI 选一条示例后只是把字段预填进
「添加数据源」表单，用户仍要走试抓预览 → 保存的同一条通道。
"""
import json
from pathlib import Path
from typing import Dict, List

from intelnexus.config.paths import PROJECT_ROOT

_ALLOWED_FETCH_TYPES = ("rss", "web_engine", "json_api", "css_list", "site_scoped")
_EXTRA_FIELDS = (
    "json_items", "json_title", "json_url", "json_summary", "json_date",
    "css_item", "css_title", "css_link", "css_summary", "css_date",
)


def _normalize_template(data: Dict) -> Dict:
    """把模板的 source 段归一成合法字段集；不合法抛 ValueError。"""
    if not isinstance(data, dict):
        raise ValueError("模板格式无效")
    fetch_type = str(data.get("fetch_type") or "").strip()
    if fetch_type not in _ALLOWED_FETCH_TYPES:
        raise ValueError("模板抓取类型不受支持")
    name = str(data.get("name") or "").strip()
    if not name:
        raise ValueError("模板缺少显示名")
    payload: Dict = {"name": name[:60], "fetch_type": fetch_type}
    if fetch_type == "site_scoped":
        payload["site_domain"] = str(data.get("site_domain") or "").strip()
        if not payload["site_domain"]:
            raise ValueError("模板缺少域名")
    else:
        payload["url"] = str(data.get("url") or "").strip()
        if not payload["url"]:
            raise ValueError("模板缺少 URL")
    for key in _EXTRA_FIELDS:
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            payload[key] = value.strip()
    return payload


def list_templates() -> List[Dict]:
    """读取内置模板库（presets/source_templates.json），非法条目跳过。"""
    path = Path(PROJECT_ROOT) / "presets" / "source_templates.json"
    try:
        data = json.loads(path.read_text("utf-8"))
    except Exception:
        return []
    out: List[Dict] = []
    for item in data.get("templates", []):
        if not isinstance(item, dict):
            continue
        try:
            payload = _normalize_template(item.get("source") or {})
        except ValueError:
            continue
        out.append({
            "key": str(item.get("key") or ""),
            "label": str(item.get("label") or payload["name"]),
            "note": str(item.get("note") or ""),
            "payload": payload,
        })
    return out
