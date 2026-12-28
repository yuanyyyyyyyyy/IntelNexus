"""
Hacker News 搜索源适配器
========================
通过 Algolia HN Search API 检索 Hacker News 帖子。
- 公开 API，无需认证
- 按关键词搜索 story 类型帖子
"""
from typing import Dict, List

from bs4 import BeautifulSoup

from intelnexus.core.logger import get_logger
from intelnexus.core.search.source import BaseSearchSource, CATEGORY_COMMUNITY
from intelnexus.core.search.spec import LocalizedText, SourceSpec
from intelnexus.core.search import get_session

logger = get_logger(__name__)

# Show HN / Ask HN 帖文并入 description 的截断长度：帖文随条目收藏进知识库后
# 成为本地内容，原站下线/改名也读得到（旧实现只留 by/points/日期 一行元信息）。
_STORY_TEXT_LIMIT = 500


def _clean_story_text(raw) -> str:
    """把 Algolia hit 的 story_text（HTML 片段）清洗为单段纯文本；无帖文返回空串。"""
    if not isinstance(raw, str) or not raw.strip():
        return ""
    try:
        text = BeautifulSoup(raw, "html.parser").get_text(" ", strip=True)
    except Exception:
        return ""
    text = " ".join(text.split())
    if len(text) > _STORY_TEXT_LIMIT:
        text = text[:_STORY_TEXT_LIMIT].rstrip() + "…"
    return text


class HackerNewsSource(BaseSearchSource):
    """Hacker News (via Algolia) 适配器。"""

    BASE_URL = "https://hn.algolia.com/api/v1/search"

    def __init__(self, name: str = "HackerNews", category: str = CATEGORY_COMMUNITY,
             enabled: bool = True, requires_proxy: bool = True):
        super().__init__(name=name, category=category, enabled=enabled,
                         requires_proxy=requires_proxy)

    def search(self, query, max_results: int = 20) -> List[Dict]:
        try:
            proxies = self.get_proxies()
            params = {
                "query": query,
                "tags": "story",
                "hitsPerPage": min(max_results, 50),
            }
            session = get_session(proxies)
            resp = session.get(
                self.BASE_URL, params=params, timeout=10
            )
            resp.raise_for_status()
            data = resp.json()
            return self._parse_results(data.get("hits", []))
        except Exception as e:
            logger.warning(f"HackerNewsSource 检索失败: {e}")
            self.last_error = f"{type(e).__name__}: {e}"[:200]
            return []

    def _parse_results(self, hits: list) -> List[Dict]:
        results = []
        for item in hits:
            title = item.get("title", "")
            url = item.get("url") or ""
            hn_id = item.get("objectID", "")
            points = item.get("points", 0)
            comments = item.get("num_comments", 0)
            created_at = item.get("created_at", "")

            if not title:
                continue

            link = url if url else f"https://news.ycombinator.com/item?id={hn_id}"

            desc_parts = []
            if item.get("author"):
                desc_parts.append(f"by {item['author']}")
            if points:
                desc_parts.append(f"{points} points")
            if comments:
                desc_parts.append(f"{comments} comments")
            if created_at:
                try:
                    from datetime import datetime
                    dt = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
                    desc_parts.append(dt.strftime("%Y-%m-%d"))
                except Exception:
                    desc_parts.append(created_at[:10])

            description = " | ".join(desc_parts) if desc_parts else ""
            # Show HN / Ask HN 的帖文正文排在元信息之前（摘要位），
            # 普通链接帖没有 story_text，行为与旧版一致。
            story_text = _clean_story_text(item.get("story_text"))
            if story_text:
                description = f"{story_text} | {description}" if description else story_text

            results.append({
                "title": title,
                "url": link,
                "description": description,
                "source": "HackerNews",
                "category": self.category,
                "published_at": created_at,
                "metadata": {
                    "points": points,
                    "comments": comments,
                    "author": item.get("author", ""),
                }
            })
        return results


SOURCE = SourceSpec(
    name="HackerNews",
    label=LocalizedText("Hacker News", "Hacker News"),
    category=CATEGORY_COMMUNITY,
    order=130,
    weight=1.2,
    toggle_key="ENABLE_HN",
    default_enabled=True,
    en_only=True,
    role="Community",
    factory=lambda ctx: HackerNewsSource(),
)
