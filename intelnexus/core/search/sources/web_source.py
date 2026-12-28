"""
网页搜索引擎适配器
================
薄包 shared/search/web.py 的 get_web_results。
保留内部 FAST/SLOW 引擎分级与「结果不足再触发慢引擎」策略，registry 不感知。
"""
from typing import Dict, List

from intelnexus.core.logger import get_logger
from intelnexus.core.search.web import get_web_results, LAST_WEB_ERRORS, _LAST_WEB_ERRORS_LOCK
from intelnexus.core.search.source import BaseSearchSource, CATEGORY_WEB
from intelnexus.core.search.spec import LocalizedText, SourceSpec

logger = get_logger(__name__)


class WebSearchSource(BaseSearchSource):
    """网页搜索源（Bing/DuckDuckGo/Yahoo/Yandex/Baidu 统一入口）。"""

    def __init__(self, name: str = "Web", max_workers: int = 5,
                 enabled: bool = True, requires_proxy: bool = False):
        super().__init__(name=name, category=CATEGORY_WEB,
                         enabled=enabled, requires_proxy=requires_proxy)
        self.max_workers = max_workers

    def search(self, query, max_results: int = 25) -> List[Dict]:
        try:
            raw = get_web_results(query, self.max_workers, max_results)
        except Exception as e:
            logger.warning(f"WebSearchSource 检索失败: {e}")
            self.last_error = f"{type(e).__name__}: {e}"[:200]
            return []
        if raw:
            # 成功路径：清空失败信号（正常检索返回空与检索失败必须可区分）
            self.last_error = None
        else:
            # 空结果：锁内原子读取聚合（与 web.py 的 clear/append 互斥），
            # 有引擎失败记录才写 last_error，否则维持成功语义。
            with _LAST_WEB_ERRORS_LOCK:
                summary = "; ".join(LAST_WEB_ERRORS)
            self.last_error = summary[:200] if summary else None
        return self.normalize_results(raw)


SOURCE = SourceSpec(
    name="Web",
    label=LocalizedText("网页(Web)", "Web"),
    category=CATEGORY_WEB,
    order=10,
    weight=1.0,
    factory=lambda ctx: WebSearchSource(max_workers=ctx.web_threads),
)
