"""用户自助数据源的分享码与内置模板库。

分享码是一段可复制的文本：``INX1:`` + base64url(JSON)，JSON 含
``schema_version`` / 显示名 / 抓取类型 / 非敏感字段。凭证类字段
（``json_token`` / ``auth`` / ``last_test`` / ``id`` 等）**一律不编码**，
避免复制分享码时把 Key 带出去。

模板库在 ``presets/source_templates.json``，每条模板与分享码解码后的结构
一致，直接复用 ``add_shared_source`` 入库（仅检索用途）。
"""
import base64
import json
from pathlib import Path
from typing import Dict, List, Tuple

from intelnexus.config.paths import PROJECT_ROOT

SHARE_PREFIX = "INX1:"
SHARE_SCHEMA_VERSION = 1
_ALLOWED_FETCH_TYPES = ("rss", "web_engine", "json_api", "css_list", "site_scoped")
_EXTRA_FIELDS = (
    "json_items", "json_title", "json_url", "json_summary", "json_date",
    "css_item", "css_title", "css_link", "css_summary", "css_date",
)


def _normalize_payload(data: Dict, check_version: bool = True) -> Dict:
    """把原始 dict 归一成合法 payload；不合法抛人话 ValueError。"""
    if not isinstance(data, dict):
        raise ValueError("分享码内容无法解析")
    if check_version:
        try:
            version = int(data.get("schema_version") or 0)
        except (TypeError, ValueError):
            version = 0
        if version != SHARE_SCHEMA_VERSION:
            raise ValueError("分享码版本不受支持")
    fetch_type = str(data.get("fetch_type") or "").strip()
    if fetch_type not in _ALLOWED_FETCH_TYPES:
        raise ValueError("分享码类型不受支持")
    name = str(data.get("name") or "").strip()
    if not name:
        raise ValueError("分享码缺少显示名")
    payload: Dict = {"name": name[:60], "fetch_type": fetch_type}
    if fetch_type == "site_scoped":
        payload["site_domain"] = str(data.get("site_domain") or "").strip()
    else:
        payload["url"] = str(data.get("url") or "").strip()
    for key in _EXTRA_FIELDS:
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            payload[key] = value.strip()
    return payload


def encode_source_share(source: Dict) -> str:
    """把一条源配置编码为分享码（白名单字段，剥离所有凭证）。"""
    if not isinstance(source, dict):
        raise ValueError("源配置无效")
    fetch_type = str(source.get("fetch_type") or "web_engine").strip()
    data = {
        "schema_version": SHARE_SCHEMA_VERSION,
        "name": str(source.get("name") or "").strip()[:60],
        "fetch_type": fetch_type,
    }
    if fetch_type == "site_scoped":
        data["site_domain"] = str(source.get("site_domain") or "").strip()
    else:
        data["url"] = str(source.get("url") or "").strip()
    for key in _EXTRA_FIELDS:
        value = source.get(key)
        if isinstance(value, str) and value.strip():
            data[key] = value.strip()
    # 用同一校验保证「只导出能导入的源」
    payload = _normalize_payload({**data, "schema_version": SHARE_SCHEMA_VERSION})
    payload = {"schema_version": SHARE_SCHEMA_VERSION, **payload}
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"),
                     sort_keys=True).encode("utf-8")
    return SHARE_PREFIX + base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_source_share(code: str) -> Dict:
    """解码并校验分享码；失败抛带原因的 ValueError。"""
    text = str(code or "").strip()
    if not text.startswith(SHARE_PREFIX):
        raise ValueError(f"分享码格式不正确（应以 {SHARE_PREFIX} 开头）")
    body = text[len(SHARE_PREFIX):].strip()
    if not body:
        raise ValueError("分享码内容为空")
    pad = "=" * (-len(body) % 4)
    try:
        raw = base64.urlsafe_b64decode((body + pad).encode("ascii"))
        data = json.loads(raw.decode("utf-8"))
    except Exception:
        raise ValueError("分享码内容无法解析")
    return _normalize_payload(data)


def add_shared_source(payload: Dict) -> bool:
    """把已归一/解码的 payload 落到 sources.json（仅检索用途，复用既有校验）。"""
    from intelnexus.config import sources as src
    ft = payload.get("fetch_type")
    name = str(payload.get("name") or "")
    if ft == "site_scoped":
        return src.add_domain_source(name, payload.get("site_domain", ""))
    if ft == "json_api":
        return src.add_json_source(
            name, payload.get("url", ""),
            items=payload.get("json_items", ""),
            title=payload.get("json_title", "title"),
            url_field=payload.get("json_url", "url"),
            summary=payload.get("json_summary", ""),
            date=payload.get("json_date", ""))
    if ft == "css_list":
        return src.add_css_source(
            name, payload.get("url", ""), item=payload.get("css_item", ""),
            title=payload.get("css_title", ""), link=payload.get("css_link", ""),
            summary=payload.get("css_summary", ""), date=payload.get("css_date", ""))
    if ft in ("rss", "web_engine"):
        return src.add_source(
            "rss" if ft == "rss" else "web", name, payload.get("url", ""),
            "custom", fetch_type=ft, purposes=[src.PURPOSE_SEARCH])
    return False


def import_share_code(code: str) -> Tuple[bool, str]:
    """导入分享码。返回 ``(是否成功, 显示名或失败原因)``。"""
    try:
        payload = decode_source_share(code)
    except ValueError as e:
        return False, str(e)
    if add_shared_source(payload):
        return True, payload.get("name", "")
    return False, "导入失败：URL / 域名或字段不全，或该源已存在"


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
            payload = _normalize_payload(item.get("source") or {}, check_version=False)
        except ValueError:
            continue
        out.append({
            "key": str(item.get("key") or ""),
            "label": str(item.get("label") or payload["name"]),
            "note": str(item.get("note") or ""),
            "payload": payload,
        })
    return out
