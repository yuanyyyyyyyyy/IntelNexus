"""用户自助数据源：试抓预览与 CSS 选择器自动探测（薄网络层）。

UI 的「试抓 3 条预览」和「自动探测候选选择器」都走这里：

- ``preview_source``：构造临时 ``UserSource`` 调 ``preview()``，复用
  rss / web_engine / json_api / css_list 四种适配器，不做黑名单/相关性过滤；
- ``detect_css_candidates``：抓页面 HTML 后交给
  ``intelnexus.core.html_list.detect_list_candidates`` 猜重复列表结构。

所有异常都转成人话 ``message``，不向 UI 抛堆栈。
"""
from typing import Dict, Optional
from urllib.parse import quote, urlparse

from intelnexus.core.html_list import detect_list_candidates
from intelnexus.core.logger import get_logger

logger = get_logger(__name__)

_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)


def preview_source(cfg: Dict, query: str = "", max_items: int = 3) -> Dict:
    """对一条候选源配置做试抓预览。

    Args:
        cfg: 与 ``sources.json`` 同构的源配置（至少含 fetch_type / url 及字段映射）。
        query: 试抓关键词（URL 模板里的 ``{query}`` 用它替换）。
        max_items: 最多返回条数，默认 3。

    Returns:
        ``{"success": bool, "message": str,
        "items": [{"title", "url", "description"}]}``
    """
    if not isinstance(cfg, dict):
        return {"success": False, "message": "配置无效", "items": []}
    try:
        from intelnexus.core.search.sources.user_source import UserSource
        src = UserSource({**cfg, "enabled": True})
        return src.preview(query=query, max_items=max_items)
    except Exception as e:
        logger.warning(f"试抓预览失败: {type(e).__name__}: {e}")
        return {"success": False, "message": f"试抓失败: {type(e).__name__}", "items": []}


def _get_proxies() -> Optional[Dict]:
    try:
        from intelnexus.core.search import get_http_proxies
        return get_http_proxies()
    except Exception:
        return None


def detect_css_candidates(url: str, query: str = "", limit: int = 3,
                          timeout: int = 10) -> Dict:
    """抓取页面并探测候选列表选择器（供 CSS 源向导「自动探测」）。

    Returns:
        ``{"success": bool, "message": str, "candidates": [...]}``，
        候选结构见 ``core.html_list.detect_list_candidates``。
    """
    clean = str(url or "").strip()
    parsed = urlparse(clean)
    if parsed.scheme not in ("http", "https"):
        return {"success": False, "message": "URL 必须以 http:// 或 https:// 开头",
                "candidates": []}
    host = (parsed.hostname or "").lower()
    blocked = ("127.", "10.", "192.168.", "169.254.", "0.")
    if host in ("localhost", "0.0.0.0") or host.startswith(blocked):
        return {"success": False, "message": "禁止访问内网地址", "candidates": []}

    target = clean
    if "{query}" in target:
        target = target.replace("{query}", quote(str(query or "test")))
    try:
        from intelnexus.core.net import http_get
        resp = http_get(target, timeout=timeout,
                        headers={"User-Agent": _BROWSER_UA, "Accept": "text/html,*/*"},
                        policy="explicit", proxies=_get_proxies())
    except Exception as e:
        return {"success": False, "message": f"抓取失败: {type(e).__name__}", "candidates": []}
    if getattr(resp, "status_code", 0) != 200:
        return {"success": False,
                "message": f"响应状态码 {getattr(resp, 'status_code', '?')}，页面无法访问",
                "candidates": []}
    try:
        cands = detect_list_candidates(getattr(resp, "text", "") or "", target, limit=limit)
    except Exception as e:
        return {"success": False, "message": f"页面解析失败: {type(e).__name__}", "candidates": []}
    if not cands:
        return {"success": False,
                "message": "未探测到列表结构（页面可能需要登录或 JS 渲染，可手填选择器或改用 RSSHub）",
                "candidates": []}
    return {"success": True, "message": f"探测到 {len(cands)} 个候选选择器",
            "candidates": cands}
