"""
知识库检索服务
==============
把知识库条目按语义相关性检索出来，供搜索管线（RAG 注入）
与简报分析（关联历史收藏）共用，让知识库从被动存储变为记忆中枢。

复用 analysis.embed_cache 的 sentence-transformers 编码，
模型不可用时返回空结果，不影响调用方主流程。

简报侧按「本期条目标题」逐条查询（``retrieve_relevant_many``），而不是把所有
标题拼成一个 query：拼接后取到的是互不相关主题的质心向量，它与任何单条主题
的相似度都被稀释——实测一期简报里质心与各标题的余弦最高只有 0.44，低于 0.45
的召回阈值，等于几乎召不回。
"""

import re
import threading
from typing import Dict, Iterable, List, Optional

import numpy as np

from intelnexus.analysis.embed_cache import encode_texts
from intelnexus.config import knowledge_base
from intelnexus.core.llm.prompt_guard import neutralize_delimiters
from intelnexus.core.logger import get_logger

_logger = get_logger(__name__)

_lock = threading.Lock()
# 知识库指纹 -> 条目文本嵌入矩阵 的进程内缓存
_index_cache: Dict[str, "np.ndarray"] = {}

# 条目参与编码的文本长度上限（标题 + 摘要），控制编码开销
_MAX_TEXT_CHARS = 600
# 多查询联合检索一次最多编码的查询条数（简报按标题逐条查询，控制批量编码开销；
# 实测 para-multi-minilm 在 CPU 上 40 条标题约 0.27s，60 条仍在一秒内）
MAX_QUERIES = 60

# 条目类型在 prompt 上下文里的中文标签（标注来源性质：网页摘要 vs 用户笔记）
_TYPE_LABELS = {"briefing_entry": "简报条目", "search_result": "搜索结果", "note": "笔记"}
_WS_RE = re.compile(r"\s+")


def _item_text(item: dict) -> str:
    title = (item.get("title") or "").strip()
    content = (item.get("content") or "").strip()
    if len(content) > _MAX_TEXT_CHARS:
        content = content[:_MAX_TEXT_CHARS]
    return f"{title}\n{content}".strip()


def _kb_fingerprint(items: List[dict]) -> str:
    """条目 id + updated_at 指纹，知识库无变化时跳过重新编码。"""
    return "|".join(f"{i.get('id')}:{i.get('updated_at', '')}" for i in items)


def _get_index_embeddings(items: List[dict]):
    """编码全部条目文本，命中指纹缓存则直接返回。"""
    if not items:
        return None
    fingerprint = _kb_fingerprint(items)
    with _lock:
        cached = _index_cache.get(fingerprint)
    if cached is not None:
        return cached

    embs = encode_texts([_item_text(i) for i in items])
    if embs is None:
        return None
    with _lock:
        if len(_index_cache) > 8:
            _index_cache.clear()
        _index_cache[fingerprint] = embs
    return embs


def _unit_rows(mat) -> "np.ndarray":
    """按行 L2 归一化；零向量保持为零（相似度为 0，被阈值自然滤掉）。"""
    mat = np.asarray(mat, dtype=np.float32)
    norms = np.linalg.norm(mat, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    return mat / norms


def retrieve_relevant(
    query: str,
    top_k: int = 5,
    min_similarity: float = 0.45,
) -> List[Dict]:
    """
    检索与 query 语义相关的知识库条目（单查询）。

    Args:
        query: 查询文本（如用户的搜索问题）
        top_k: 最多返回条数
        min_similarity: 余弦相似度下限

    Returns:
        按相似度降序的条目列表（附加 kb_similarity 字段）；
        知识库为空或编码模型不可用时返回 []
    """
    if not query or not query.strip():
        return []
    return retrieve_relevant_many([query], top_k=top_k, min_similarity=min_similarity)


def retrieve_relevant_many(
    queries: Iterable[Optional[str]],
    top_k: int = 5,
    min_similarity: float = 0.45,
) -> List[Dict]:
    """
    多查询联合检索：每个条目取它对各查询的最高相似度，合并后按相似度排序。

    适用于「一次要和多个主题比对」的场景（简报关联历史收藏：本期每条新闻
    标题是一个查询）。查询只去重、统一编码一次；知识库索引只编码一次。

    Args:
        queries: 查询文本列表（空白项忽略；超过 ``MAX_QUERIES`` 的部分丢弃）
        top_k: 最多返回条数
        min_similarity: 余弦相似度下限

    Returns:
        按相似度降序的条目列表，附加 ``kb_similarity``；多于一个查询时还附加
        ``kb_matched_query``（命中的那条查询）。知识库为空或模型不可用时返回 []
    """
    queries = [q.strip() for q in (queries or []) if isinstance(q, str) and q.strip()]
    queries = list(dict.fromkeys(queries))[:MAX_QUERIES]
    if not queries:
        return []

    items = knowledge_base.get_items(limit=None)
    if not items:
        return []

    index_embs = _get_index_embeddings(items)
    query_embs = encode_texts(queries)
    if index_embs is None or query_embs is None:
        _logger.debug("知识库语义检索降级：编码模型不可用")
        return []

    # 余弦相似度矩阵：(条目数, 查询数)
    sims = _unit_rows(index_embs) @ _unit_rows(query_embs).T
    best_query = sims.argmax(axis=1)
    best = sims[np.arange(len(items)), best_query]

    scored = [
        (float(best[i]), i)
        for i in range(len(items))
        if best[i] >= min_similarity
    ]
    scored.sort(key=lambda x: x[0], reverse=True)

    results = []
    for sim, i in scored[:top_k]:
        entry = dict(items[i])
        entry["kb_similarity"] = round(sim, 4)
        if len(queries) > 1:
            entry["kb_matched_query"] = queries[int(best_query[i])]
        results.append(entry)
    _logger.debug("知识库检索 %d 条查询命中 %d 条", len(queries), len(results))
    return results


def summarize_hits(items: Optional[List[Dict]]) -> List[Dict]:
    """把检索命中裁成轻量摘要：供 UI 展示「参考了哪些历史收藏」与历史快照。

    只保留 id / 标题 / 链接 / 类型 / 来源 / 相似度（及命中的本期标题），
    不带正文、标签和元数据——快照体积与知识库内容解耦。
    """
    out = []
    for it in items or []:
        hit = {
            "id": it.get("id", ""),
            "title": it.get("title", ""),
            "url": it.get("url", ""),
            "type": it.get("type", ""),
            "source": it.get("source", ""),
            "kb_similarity": it.get("kb_similarity", 0.0),
        }
        if it.get("kb_matched_query"):
            hit["kb_matched_query"] = it["kb_matched_query"]
        out.append(hit)
    return out


def _one_line(text) -> str:
    """字段压成单行并中性化界定符：外部标题/摘要里的换行不能在上下文里伪造出
    新的条块结构，界定符字符序列不能提前闭合 prompt 里的参考资料块。"""
    return neutralize_delimiters(_WS_RE.sub(" ", str(text or ""))).strip()


def build_kb_context(items: List[Dict], max_chars: int = 2000) -> str:
    """
    把检索到的条目格式化为供 LLM prompt 注入的文本块。

    每个条目一个块（首行 ``- 标题（日期，类型）``，其后缩进的来源 / 摘要 /
    标签 / 关联本期）；超限时按整块丢弃，不把最后一条切在摘要中间。

    Args:
        items: retrieve_relevant(_many) 的返回值（或任意条目列表）
        max_chars: 上下文总长度上限
    """
    if not items:
        return ""

    blocks = []
    for item in items:
        title = _one_line(item.get("title")) or "(无标题)"
        # 类型标签让模型分得清「网页摘要」与「用户自己的笔记」
        parts = [p for p in ((item.get("created_at") or "")[:10],
                             _TYPE_LABELS.get(item.get("type"), "")) if p]
        head = f"- {title}" + (f"（{'，'.join(parts)}）" if parts else "")
        source = _one_line(item.get("source")) or _one_line(item.get("url"))
        content = _one_line(item.get("content"))
        if len(content) > 200:
            content = content[:200] + "…"
        tags = "、".join(_one_line(t) for t in item.get("tags") or [])
        # 命中的本期标题：把「这条收藏对应本期哪条新闻」直接告诉模型
        matched = _one_line(item.get("kb_matched_query"))[:80]

        lines = [head]
        if source:
            lines.append(f"  来源: {source}")
        if content:
            lines.append(f"  摘要: {content}")
        if tags:
            lines.append(f"  标签: {tags}")
        if matched:
            lines.append(f"  关联本期: {matched}")
        blocks.append("\n".join(lines))

    kept, used = [], 0
    for block in blocks:
        if kept and used + len(block) + 1 > max_chars:
            break
        kept.append(block)
        used += len(block) + 1
    context = "\n".join(kept)
    if len(context) > max_chars:    # 首块就超限：硬截
        context = context[:max_chars] + "…"
    return context
