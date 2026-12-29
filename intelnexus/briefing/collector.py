"""
AI简报数据采集器
===============
根据关注点配置，从多个来源采集数据
"""

from typing import Dict, List, Optional
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
import random

from bs4 import BeautifulSoup

from intelnexus.briefing.config import get_all_categories, WATCH_CATEGORIES
from intelnexus.config.sources import (
    PURPOSE_BRIEFING, get_sources_by_category, source_fetch_type, supported_purposes,
)
from intelnexus.config.briefing_drafts import consume_drafts
from intelnexus.core.logger import get_logger
from intelnexus.topics.store import topic_to_category_map
from intelnexus.config.search_settings import get_news_api_key as NEWS_API_KEY
from config import ENABLE_DARKWEB, TOR_PROXY_PORT

#: RSS 订阅源单次采集最多取多少条文章（旧实现每源只产 1 条「源本身」）
RSS_ITEMS_PER_SOURCE = 5
RSS_TIMEOUT = 10


def _node_text(node) -> str:
    """取 XML 节点纯文本（节点可能缺失 / 无 get_text）。"""
    if node is None:
        return ""
    if hasattr(node, "get_text"):
        return node.get_text(" ", strip=True)
    return str(node).strip()


def _rss_link(node) -> str:
    """取 <item><link> 或 Atom <entry><link href="..."/> 的链接。"""
    if node is None:
        return ""
    if hasattr(node, "get_text"):
        text = node.get_text(strip=True)
        if text:
            return text
    href = node.get("href") if hasattr(node, "get") else None
    return str(href).strip() if href else ""


def _resolve_categories() -> dict:
    """优先使用 Topic Registry（用户可固化常驻关注点），回退 WATCH_CATEGORIES。"""
    try:
        topics_map = topic_to_category_map()
        if topics_map:
            return topics_map
    except Exception as e:
        logger.warning(f"Topic Registry 读取失败，回退预设关注点: {e}")
    return get_all_categories()

logger = get_logger(__name__)


class AIBriefingCollector:
    """AI简报数据采集器"""

    def __init__(self):
        """初始化采集器"""

    def collect_for_category(self, category: str, max_results: int = 20) -> List[Dict]:
        """
        为单个关注点采集数据
        
        Args:
            category: 关注点ID
            max_results: 每个来源的最大结果数
        
        Returns:
            List[Dict]: 搜索结果列表
        """
        categories = _resolve_categories()
        if category not in categories:
            logger.warning(f"Unknown category: {category}")
            return []
        
        cat_config = categories[category]
        all_results = []

        # 先确定本关注点要直采的简报源：其 id 从关键词搜索里排除，
        # 避免双用途源（检索+简报）被 registry 与本路径各抓一遍（query数+1 次）
        briefing_sources = get_sources_by_category(category)
        direct_ids = {s.get("id") for s in briefing_sources if s.get("id")}

        # 1. 使用关键词搜索（web + news + 暗网 + 检索用途用户源）
        search_results = self._search_by_keywords(
            cat_config.get("search_queries", []),
            max_results,
            exclude_source_ids=direct_ids,
        )
        all_results.extend(search_results)

        # 2. 直采简报源：只有能力矩阵允许「简报」用途的抓取方式才收（当前仅 RSS，
        #    按 <item> 解析成文章条目）；历史脏数据（网页模板/洋葱勾了简报）记日志跳过，
        #    绝不再把模板 URL 原样抓页或丢掉洋葱认证配置
        if briefing_sources:
            rss_sources = []
            for source in briefing_sources:
                ft = source_fetch_type(source)
                if PURPOSE_BRIEFING in supported_purposes(ft) and ft == "rss":
                    rss_sources.append(source)
                else:
                    logger.warning(
                        f"跳过不支持简报用途的数据源: {source.get('name')} (fetch_type={ft})")
            if rss_sources:
                all_results.extend(self._collect_rss_sources(rss_sources))

        # 3. 合并收藏草稿（高优：置顶该关注点）
        drafts = consume_drafts([category]).get(category, [])
        for d in drafts:
            all_results.insert(0, {
                "title": d.get("title", ""),
                "url": d.get("url", ""),
                "content": d.get("content", ""),
                "description": d.get("description", ""),
                "source": d.get("source", "Collected Draft"),
                "from_draft": True,
            })
        
        # 4. 去重
        all_results = self._deduplicate_results(all_results)
        
        return all_results[:max_results * 3]
    
    def collect_all_categories(self) -> Dict[str, List[Dict]]:
        """
        为所有关注点采集数据（并行执行，限制并发数避免 NewsAPI 限频）
        
        Returns:
            Dict[str, List[Dict]]: {category_id: [results]}
        """
        categories = _resolve_categories()
        results = {}
        category_ids = list(categories.keys())

        max_workers = min(5, len(category_ids))  # 限制并发数，I/O 密集型可适当提高

        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {
                executor.submit(self.collect_for_category, cat_id): cat_id
                for cat_id in category_ids
            }
            for future in as_completed(futures):
                cat_id = futures[future]
                try:
                    results[cat_id] = future.result()
                    logger.info(f"Collected {len(results[cat_id])} results for {categories[cat_id]['name']}")
                except Exception as e:
                    logger.error(f"Error collecting {cat_id}: {e}")
                    results[cat_id] = []

        # 跨类目全局去重（修复：_deduplicate_results 仅在类目内生效，
        # 同一新闻命中多个关注点时会重复出现——实测 360 条中 72 条为跨类目重复）
        seen_urls = set()
        dup_count = 0
        for cat_id, items in results.items():
            unique_items = []
            for item in items:
                u = (item.get("url") or "").rstrip("/")
                if not u:
                    unique_items.append(item)
                    continue
                if u in seen_urls:
                    dup_count += 1
                    continue
                seen_urls.add(u)
                unique_items.append(item)
            results[cat_id] = unique_items
        if dup_count:
            logger.info(f"Cross-category dedup removed {dup_count} duplicate entries")

        return results
    
    def _search_by_keywords(self, queries: List[str], max_results: int = 10,
                            exclude_source_ids=None) -> List[Dict]:
        """
        使用关键词进行搜索（通过 Registry 统一调度）。

        通过 SearchSourceRegistry.collect() 调度所有搜索源，
        获得跨源去重、权重排序和健康降级。

        Args:
            queries: 查询列表
            max_results: 每个查询的最大结果数

        Returns:
            List[Dict]: 搜索结果
        """
        if not queries:
            return []
        from intelnexus.core.search.registry import get_registry

        try:
            registry = get_registry(
                news_api_key=NEWS_API_KEY(),
                darkweb_advanced=False,
                tor_port=TOR_PROXY_PORT
            )
        except Exception as e:
            logger.warning(f"Registry 初始化失败: {e}")
            return []

        # 类目内查询并行执行（I/O 密集型，并发远快于串行）
        def _run_single_query(query: str) -> List[Dict]:
            try:
                raw_results = registry.collect(
                    mode="all",
                    query=query,
                    max_results=max_results,
                    threads=5,
                    global_timeout=40,  # 从60s降至40s，RSS源通常<5s响应
                    exclude_source_ids=exclude_source_ids,
                )
                return [{
                    "title": r.get("title", ""),
                    "url": r.get("url", ""),
                    "content": r.get("description", ""),
                    "description": r.get("description", ""),
                    "source": r.get("source", "Unknown"),
                    "category": r.get("category", ""),
                    "published_at": r.get("published_at", ""),
                    "metadata": r.get("metadata", {}),
                } for r in raw_results]
            except Exception as e:
                logger.warning(f"Registry 搜索失败 query='{query}': {e}")
                return []

        results = []
        query_workers = min(len(queries), 5)
        with ThreadPoolExecutor(max_workers=query_workers) as q_executor:
            q_futures = {
                q_executor.submit(_run_single_query, q): q
                for q in queries
            }
            for q_future in as_completed(q_futures):
                try:
                    results.extend(q_future.result())
                except Exception as e:
                    q = q_futures[q_future]
                    logger.warning(f"查询完成异常 query='{q}': {e}")

        return results
    
    def _collect_rss_sources(self, sources: List[Dict],
                             per_source_limit: int = RSS_ITEMS_PER_SOURCE) -> List[Dict]:
        """把 RSS 订阅源解析成文章条目（每条 <item>/<entry> 一条结果）。

        旧实现把 feed URL 交给 scrape_multiple 当普通网页抓：BeautifulSoup 用
        html.parser 把 XML 当 HTML 取文本，只得到频道头信息（源名 + 频道描述 +
        更新时间 + generator），每个源产出一条「源本身」的条目——收藏进知识库后
        点「查看」打开的就是原始 feed。这里改为按 RSS 语义解析，与搜索侧
        UserSource._fetch_rss 同口径。
        """
        from intelnexus.core.search import get_http_proxies_for

        results: List[Dict] = []
        for source in sources:
            if source.get("requires_proxy") and not get_http_proxies_for(True):
                logger.info(f"跳过需代理 RSS 源 {source.get('name')}（未配置代理）")
                continue
            try:
                results.extend(self._fetch_rss_items(source, per_source_limit))
            except Exception as e:
                logger.warning(f"RSS 源 {source.get('name')} 解析失败: {e}")
        return results

    def _fetch_rss_items(self, source: Dict, limit: int) -> List[Dict]:
        """抓取并解析单个 RSS/Atom feed，返回文章条目列表。"""
        from intelnexus.core.search import USER_AGENTS, get_http_proxies_for, get_session

        url = source.get("url", "")
        if not url:
            return []
        proxies = get_http_proxies_for(bool(source.get("requires_proxy")))
        headers = {"User-Agent": random.choice(USER_AGENTS)}
        resp = get_session(proxies).get(url, headers=headers, timeout=RSS_TIMEOUT)
        if resp.status_code != 200:
            logger.warning(f"RSS 源 {source.get('name')} 返回 {resp.status_code}")
            return []
        try:
            soup = BeautifulSoup(resp.content, "xml")
        except Exception:
            soup = BeautifulSoup(resp.content, "html.parser")

        nodes = soup.find_all("item")[:limit] or soup.find_all("entry")[:limit]
        items: List[Dict] = []
        for node in nodes:
            title = _node_text(node.find("title"))
            link = _rss_link(node.find("link"))
            if not (title and link):
                continue
            desc = node.find("description") or node.find("summary") or node.find("content")
            desc_text = _node_text(desc)
            pub = node.find("pubDate") or node.find("published") or node.find("dc:date")
            items.append({
                "title": title,
                "url": link,
                "content": desc_text,
                "description": desc_text[:200],
                "source": source.get("name", "Custom Source"),
                "published_at": _node_text(pub),
            })
        return items

    def _deduplicate_results(self, results: List[Dict]) -> List[Dict]:
        """
        去重：基于URL去重
        
        Args:
            results: 搜索结果列表
        
        Returns:
            List[Dict]: 去重后的结果
        """
        seen_urls = set()
        unique_results = []
        
        for r in results:
            url = r.get("url", "")
            if url and url not in seen_urls:
                seen_urls.add(url)
                unique_results.append(r)
            elif not url and r.get("title"):
                # 如果没有URL，基于标题去重
                title = r.get("title", "")
                if title not in seen_urls:
                    seen_urls.add(title)
                    unique_results.append(r)
        
        return unique_results
