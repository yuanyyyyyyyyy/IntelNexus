"""
用户自定义搜索源
================
由 data/sources.json（custom_sources 段，由 intel-briefing/src/config/sources.py 管理）
驱动的统一搜索源。支持五种抓取方式：
  - rss        : RSS/Atom feed（支持 {query} 模板）
  - web_engine : 通用网页搜索 URL 模板（含 {query}）
  - json_api   : 开放 JSON 接口（URL 模板 + 结果数组路径 + 字段路径）
  - css_list   : 网页列表页（CSS 选择器抽取条目，URL 可含 {query} 也可为静态页）
  - onion      : .onion 站点搜索（走 Tor 代理，支持 basic/cookie 认证）

设计：UserSource 不负责持久化读写，registry 从 sources.py 读配置后构造实例，
便于测试与解耦。代理收口沿用 get_http_proxies_for(requires_proxy)。
"""
import base64
import random
import re
from typing import Dict, List, Optional
from urllib.parse import quote, urljoin

from bs4 import BeautifulSoup

from intelnexus.core.html_list import extract_css_items
from intelnexus.core.json_path import extract_json_items, resolve_json_path
from intelnexus.core.logger import get_logger
from intelnexus.core.net import make_session  # 批次F3：统一 HTTP 出口层
from intelnexus.core.search import USER_AGENTS, get_http_proxies_for, get_tor_proxy_port, \
    get_session, get_shared_tor_session, \
    is_blocked_domain, relevance_passes
from intelnexus.core.search.source import BaseSearchSource, CATEGORY_CUSTOM

logger = get_logger(__name__)

RSS_TIMEOUT = 10
JSON_API_TIMEOUT = 12
#: 单次响应体上限：用户配置的接口可能返回超大 JSON，先截停再解析
JSON_API_MAX_BYTES = 2 * 1024 * 1024


class UserSource(BaseSearchSource):
    """用户自定义源：从 sources.json 的 custom_sources 条目构造。"""

    def __init__(self, config: Dict, enabled: bool = True):
        """
        Args:
            config: sources.json 中 custom_sources 的一条，字段：
                id, name, url, type(rss/web), category, enabled,
                fetch_type(rss/web_engine/onion), requires_proxy, auth
            enabled: 默认取 config.enabled，可被 registry 覆盖。
        """
        fetch_type = config.get("fetch_type", "rss")
        category = config.get("category", CATEGORY_CUSTOM)
        # 类别映射：用户源可归属于 web/news/darkweb/custom
        if category not in ("web", "news", "darkweb", "custom"):
            category = CATEGORY_CUSTOM
        requires_proxy = bool(config.get("requires_proxy", fetch_type == "onion"))
        super().__init__(name=config.get("name", "UserSource"),
                         category=category,
                         enabled=config.get("enabled", enabled),
                         requires_proxy=requires_proxy)
        self.config = config
        self.source_id = config.get("id", "")
        self.url = config.get("url", "")
        self.fetch_type = fetch_type
        self.auth = config.get("auth")

    # ------------------------------------------------------------------
    def search(self, query, max_results: int = 20) -> List[Dict]:
        if not self.url:
            return []
        try:
            if self.fetch_type == "rss":
                raw = self._fetch_rss(query, max_results)
            elif self.fetch_type == "web_engine":
                raw = self._fetch_web_engine(query, max_results)
            elif self.fetch_type == "json_api":
                raw = self._fetch_json_api(query, max_results)
            elif self.fetch_type == "css_list":
                raw = self._fetch_css_list(query, max_results)
            elif self.fetch_type == "onion":
                raw = self._fetch_onion(query, max_results)
            else:
                logger.warning(f"UserSource 未知 fetch_type={self.fetch_type}")
                return []
        except Exception as e:
            logger.warning(f"UserSource[{self.name}] 检索失败: {e}")
            self.last_error = f"{type(e).__name__}: {e}"[:200]
            return []

        results = []
        for item in raw:
            item.setdefault("source", self.name)
            # 用户源统一做黑名单 + 相关性收口（与源内行为一致）
            url = item.get("url") or item.get("link", "")
            if is_blocked_domain(url):
                continue
            if not relevance_passes(item, query):
                continue
            norm = self.normalize_result(item)
            if norm.get("url"):
                results.append(norm)
        return results[:max_results]

    # ------------------------------------------------------------------
    # RSS 抓取（复用 news.py 解析思路）
    # ------------------------------------------------------------------
    def _fetch_rss(self, query, max_results: int) -> List[Dict]:
        url = self.url
        if "{query}" in url:
            url = url.format(query=quote(query))
        proxies = self.get_proxies()
        headers = {"User-Agent": random.choice(USER_AGENTS)}
        resp = get_session(proxies).get(url, headers=headers, timeout=RSS_TIMEOUT)
        if resp.status_code != 200:
            return []
        try:
            soup = BeautifulSoup(resp.content, "xml")
        except Exception:
            soup = BeautifulSoup(resp.content, "html.parser")

        items = soup.find_all("item")[:max_results] or \
            soup.find_all("entry")[:max_results]

        results = []
        for it in items:
            title = it.find("title")
            link = it.find("link")
            desc = it.find("description") or it.find("summary") or it.find("content")
            link_text = ""
            if link:
                link_text = link.get_text(strip=True) if hasattr(link, "get_text") \
                    else str(link)
            if not (title and link_text):
                continue
            title_text = title.get_text(strip=True) if hasattr(title, "get_text") \
                else str(title)
            results.append({
                "title": title_text,
                "url": link_text,
                "description": desc.get_text(strip=True)[:300] if desc and hasattr(desc, "get_text") else "",
            })
        return results

    # ------------------------------------------------------------------
    # 通用网页引擎（用户提供的搜索 URL 模板）
    # ------------------------------------------------------------------
    def _fetch_web_engine(self, query, max_results: int) -> List[Dict]:
        url = self.url
        if "{query}" not in url:
            return []
        url = url.format(query=quote(query))
        proxies = self.get_proxies()
        headers = {"User-Agent": random.choice(USER_AGENTS)}
        resp = get_session(proxies).get(url, headers=headers, timeout=12)
        if resp.status_code != 200:
            return []
        soup = BeautifulSoup(resp.text, "html.parser")
        results = []
        for a in soup.find_all("a", href=True):
            href = str(a.get("href", ""))
            title = a.get_text(strip=True)
            if href.startswith("http") and len(title) > 2:
                results.append({"title": title[:150], "url": href})
            if len(results) >= max_results:
                break
        return results

    # ------------------------------------------------------------------
    # 开放 JSON 接口（URL 模板 + 结果数组路径 + 字段路径）
    # ------------------------------------------------------------------
    def _fetch_json_api(self, query, max_results: int) -> List[Dict]:
        template = str(self.url or "")
        if "{query}" not in template:
            # 防御：旧数据/手工编辑漏了占位符时不要把字面量 {query} 发出去
            self.last_error = "json_api: URL 模板缺少 {query}"
            return []
        url = template.replace("{query}", quote(str(query), safe=""))
        headers = {
            "User-Agent": random.choice(USER_AGENTS),
            "Accept": "application/json",
        }
        # 可选访问令牌：仅当用户填写时附带，且绝不写入日志/错误文本
        token = str(self.config.get("json_token") or "").strip()
        if token:
            headers["Authorization"] = f"Bearer {token}"

        resp = get_session(self.get_proxies()).get(
            url, headers=headers, timeout=JSON_API_TIMEOUT)
        if resp.status_code != 200:
            self.last_error = f"json_api: HTTP {resp.status_code}"
            return []
        body = getattr(resp, "content", b"") or b""
        if len(body) > JSON_API_MAX_BYTES:
            self.last_error = "json_api: 响应体过大"
            return []
        try:
            payload = resp.json()
        except Exception:
            self.last_error = "json_api: 响应不是有效 JSON"
            return []

        items = extract_json_items(payload, self.config.get("json_items", ""))
        if items is None:
            self.last_error = "json_api: 结果数组路径未匹配到数组"
            return []

        title_path = str(self.config.get("json_title") or "title")
        url_path = str(self.config.get("json_url") or "url")
        summary_path = str(self.config.get("json_summary") or "")
        date_path = str(self.config.get("json_date") or "")

        results = []
        for item in items[: max(1, max_results) * 2]:
            if not isinstance(item, dict):
                continue
            link = resolve_json_path(item, url_path)
            if link is None:
                continue
            link = str(link).strip()
            if not link:
                continue
            # 接口常返回相对路径，按请求 URL 补全
            link = urljoin(url, link)

            title = resolve_json_path(item, title_path)
            title = str(title).strip() if title is not None else ""
            summary = resolve_json_path(item, summary_path) if summary_path else None
            date = resolve_json_path(item, date_path) if date_path else None
            results.append({
                "title": (title or link)[:200],
                "url": link,
                "description": str(summary).strip()[:300] if summary is not None else "",
                "published_at": str(date).strip() if date is not None else "",
            })
            if len(results) >= max_results:
                break
        return results

    # ------------------------------------------------------------------
    # 网页列表（CSS 选择器抽取条目）
    # ------------------------------------------------------------------
    def _build_css_extract_kwargs(self) -> Dict:
        return {
            "item": str(self.config.get("css_item") or "").strip(),
            "title": str(self.config.get("css_title") or "").strip(),
            "link": str(self.config.get("css_link") or "").strip(),
            "summary": str(self.config.get("css_summary") or "").strip(),
            "date": str(self.config.get("css_date") or "").strip(),
        }

    def _fetch_css_list(self, query, max_results: int) -> List[Dict]:
        template = str(self.url or "")
        kw = self._build_css_extract_kwargs()
        if not kw["item"]:
            self.last_error = "css_list: 未填写列表项选择器"
            return []
        if "{query}" in template:
            url = template.replace("{query}", quote(str(query), safe=""))
        else:
            # 静态列表页：每次检索抓同一页，由外层黑名单 + 相关性过滤收口
            url = template
        headers = {"User-Agent": random.choice(USER_AGENTS)}
        resp = get_session(self.get_proxies()).get(url, headers=headers, timeout=JSON_API_TIMEOUT)
        if resp.status_code != 200:
            self.last_error = f"css_list: HTTP {resp.status_code}"
            return []
        items = extract_css_items(
            getattr(resp, "text", "") or "", url, max_items=max(1, max_results) * 2, **kw)
        for it in items:
            it.setdefault("source", self.name)
        return items

    # ------------------------------------------------------------------
    # 试抓预览（向导用）：不过滤，直接返回前几条原始抓取结果
    # ------------------------------------------------------------------
    def preview(self, query: str = "", max_items: int = 3) -> Dict:
        """试抓预览：不经过黑名单 / 相关性过滤，供「添加数据源」向导确认配置有效。

        Returns:
            ``{"success": bool, "message": str,
            "items": [{"title", "url", "description"}]}``
        """
        if not self.url:
            return {"success": False, "message": "缺少 URL", "items": []}
        q = str(query or "").strip() or "test"
        limit = max(1, int(max_items or 3))
        self.last_error = None
        if self.fetch_type in ("site_scoped", "onion"):
            return {"success": False, "message": f"{self.fetch_type} 源不支持试抓", "items": []}
        try:
            if self.fetch_type == "rss":
                raw = self._fetch_rss(q, limit)
            elif self.fetch_type == "web_engine":
                if "{query}" not in self.url:
                    return {"success": False,
                            "message": "URL 模板缺少 {query} 占位符", "items": []}
                raw = self._fetch_web_engine(q, limit)
            elif self.fetch_type == "json_api":
                raw = self._fetch_json_api(q, limit)
            elif self.fetch_type == "css_list":
                raw = self._fetch_css_list(q, limit)
            else:
                return {"success": False, "message": f"未知抓取类型: {self.fetch_type}", "items": []}
        except Exception as e:
            return {"success": False, "message": f"抓取失败: {type(e).__name__}: {e}"[:200],
                    "items": []}

        if not raw and self.last_error:
            return {"success": False, "message": self.last_error[:200], "items": []}
        items = []
        for r in raw:
            link = str(r.get("url") or r.get("link") or "").strip()
            if not link:
                continue
            items.append({
                "title": str(r.get("title") or link)[:150],
                "url": link,
                "description": str(r.get("description") or "")[:120],
            })
            if len(items) >= limit:
                break
        if not items:
            return {"success": False,
                    "message": "抓到 0 条结果：请检查 URL、字段路径或列表项选择器", "items": []}
        return {"success": True, "message": f"抓取成功（{len(items)} 条）", "items": items}

    # ------------------------------------------------------------------
    # .onion 站点（走 Tor 代理 + 可选 basic/cookie 认证）
    # ------------------------------------------------------------------
    def _fetch_onion(self, query, max_results: int) -> List[Dict]:
        base_url = self.url
        if not base_url:
            return []

        auth = self.auth
        if auth and isinstance(auth.get("password"), str):
            try:
                auth = dict(auth)
                auth["password"] = base64.b64decode(
                    auth["password"].encode("utf-8")).decode("utf-8")
            except Exception:
                pass

        # 代理收口：优先用统一 get_proxies()（沿用 get_http_proxies_for），
        # 未配置全局代理时回退到本地 Tor SOCKS5（onion 必须走 Tor）。
        proxy = self.get_proxies()
        if not proxy:
            port = get_tor_proxy_port()
            proxy = {
                "http": f"socks5h://127.0.0.1:{port}",
                "https": f"socks5h://127.0.0.1:{port}",
            }
        # 批次F3（2026-10-22）：统一出口层 explicit policy——显式代理权威
        # （trust_env=False，env 代理不得压掉会话代理，同 R17b 机理）；
        # 重试配置与原实现同款。
        session = make_session("explicit", proxies=proxy, retries=3)
        session.headers.update({"User-Agent": random.choice(USER_AGENTS)})
        if auth:
            if auth.get("type") == "basic":
                session.auth = (auth.get("username"), auth.get("password"))
            elif auth.get("type") == "cookie":
                for k, v in auth.get("cookies", {}).items():
                    session.cookies.set(k, v)

        search_url = f"{base_url}?search={quote(query)}"
        try:
            resp = session.get(search_url, timeout=30)
        except Exception as e:
            logger.warning(f"UserSource onion 访问失败: {e}")
            # 内部吞异常会让外层 search() 的 except 收不到信号：
            # 直接写 last_error，保证空结果时失败可见（返回语义不变）
            self.last_error = f"onion: {type(e).__name__}: {e}"[:200]
            return []

        results = []
        if resp and resp.status_code == 200:
            soup = BeautifulSoup(resp.text, "html.parser")
            for a in soup.find_all("a", href=True):
                href = str(a.get("href", ""))
                title = a.get_text(strip=True)
                if href and len(title) > 2:
                    if ".onion" in href.lower() or \
                            base_url.split("//")[1].split(".")[0] in href:
                        # R2：链接归一（与 darkweb.py 同规则），不再手工硬拼坏链
                        if href.startswith("http"):
                            full = href
                        elif href.startswith("//"):
                            full = f"http:{href}"
                        elif ".onion" in href.lower():
                            full = f"http://{href}"
                        else:
                            full = urljoin(base_url, href)
                        results.append({"title": title[:100], "url": full})
                if len(results) >= max_results:
                    break
        return results
