"""
Credibility Assessment Module
============================
M-SCORE: Multi-Source Credibility Oriented Ranking & Evaluation
CIDAR: Cross-source Inconsistency Detection with Adaptive Reasoning

Provides source credibility scoring, cross-source consistency analysis,
and conflict detection for multi-source intelligence analysis.
"""

import re
import numpy as np
from urllib.parse import urlparse

from intelnexus.analysis import load_sentence_model
from intelnexus.analysis.embed_cache import encode_texts
# R20：域名权威度分层解析与经验沉淀（种子表/用户覆盖/自学习/可选在线源）
from intelnexus.analysis.domain_authority import DomainAuthorityResolver, DomainStatsStore


class SourceScorer:
    """
    M-SCORE: Multi-Source Credibility Oriented Ranking & Evaluation

    Scores each search result on a 0-1 scale based on:
      - Domain authority (30%)
      - Content freshness (25%)
      - Content depth (20%)
      - Cross-source consistency (25%)
    """

    # R20（2026-11-19）：TLD_SCORES / TRUSTED_DOMAINS / PLATFORM_DOMAINS 三张
    # 硬编码表已外置为 intelnexus/analysis/data/domain_scores.json（种子层），
    # 由 domain_authority.DomainAuthorityResolver 分层解析：
    #   用户覆盖 > 种子 > 经验权威度(跨检索自学习) > 在线分(可选) > 基线 0.45
    # 调分值/加域名直接改 JSON（data/domain_scores.user.json 可运行时覆盖），
    # 无需改代码。语义兼容：种子表分值与原三张表逐条一致（见 JSON _meta）。
    #
    # R20b（2026-11-20）：AGGREGATOR_SOURCES / NEWS_SOURCES / REDIRECT_HOSTS /
    # trust_keywords（引擎回退四表）同样外置到种子 JSON 的 redirect_hosts 与
    # engine_fallback 节——域名/来源计分数据全部收敛到同一个种子文件，
    # 经 resolver.seed_section() 读取（mtime 缓存）。

    def __init__(self):
        self._model = load_sentence_model()
        # R20：域名权威度分层解析器 + 经验沉淀存储（跨检索自学习长尾域名）
        self._domain_resolver = DomainAuthorityResolver()
        self._domain_stats = DomainStatsStore()

    # ---- R20b：种子表读取（redirect_hosts / engine_fallback）----
    def _redirect_hosts(self):
        """跳转壳域名集合（种子 JSON redirect_hosts 节）。"""
        return frozenset(
            self._domain_resolver.seed_section("redirect_hosts", []))

    def _news_sources(self):
        """新闻来源名集合（种子 JSON engine_fallback.news_sources 节）。"""
        return set(self._domain_resolver.seed_section(
            "engine_fallback", {}).get("news_sources", []))

    def _engine_fallback_tables(self):
        """引擎回退三表：aggregators / news_sources / trust_keywords。"""
        return self._domain_resolver.seed_section("engine_fallback", {}) or {}

    def evaluate(self, results, scraped_content, emb_by_url=None):
        """
        Add credibility scores to each result dict in-place.

        Args:
            results: list of dicts with keys (title, link/source, source, description)
            scraped_content: dict of {url: scraped_text}
            emb_by_url: 可选，预计算的 {url: embedding}（来自 embed_cache），
                        传入可避免重复编码同一批文本

        Returns:
            The same results list with added keys:
              - credibility_score: float 0-1
              - credibility_details: dict with sub-scores and reason
        """
        # 批量编码所有文本一次（共享 embed_cache，避免 O(N²) 重复编码）
        url_list = list(scraped_content.keys())
        text_list = [scraped_content[u] for u in url_list]
        emb_cache = dict(emb_by_url) if emb_by_url else {}
        if self._model is not None and text_list and not emb_cache:
            try:
                embs = encode_texts(text_list)
                if embs is not None:
                    for u, e in zip(url_list, embs):
                        emb_cache[u] = e
            except Exception:
                emb_cache = {}

        # Precompute pairwise similarity matrix for O(1) lookups
        pairwise_sim = self._precompute_pairwise_similarity(emb_cache)

        scored_details = []
        for r in results:
            # 优先用解析后的真实地址：搜索引擎跳转壳（baidu/link?url=…）本身
            # 不是出版方，拿它打分等于把「携程页面」按 www.baidu.com 计分。
            url = r.get("resolved_url") or r.get("url") or r.get("link", "")
            source_name = r.get("source", "Unknown")
            detail = self._build_detail(url, source_name, scraped_content, emb_cache, pairwise_sim, r)
            r["credibility_score"] = detail["final_score"]
            r["credibility_details"] = detail
            # 出版方对外可见，供报告分层展示（渠道 ≠ 出版方）
            r["publisher"] = detail["publisher"]
            scored_details.append(detail)

        # R20：把本批评分沉淀进经验权威度存储（跨检索 EWMA 聚合长尾域名，
        # 观测充足后未收录域名不再永远 0.45）。内部 try/except + 原子写盘，
        # 失败只记日志，不影响评分主流程。
        self._domain_stats.observe(scored_details)

        return results

    def _precompute_pairwise_similarity(self, emb_cache):
        """Precompute O(N) average similarity for each URL using batch matrix ops."""
        urls = list(emb_cache.keys())
        n = len(urls)
        if n < 2:
            return {}

        import numpy as np
        embs = np.array([emb_cache[u] for u in urls])
        norms = np.linalg.norm(embs, axis=1, keepdims=True)
        normed = embs / (norms + 1e-10)
        sim_matrix = np.dot(normed, normed.T)
        np.fill_diagonal(sim_matrix, 0)

        avg_sims = sim_matrix.sum(axis=1) / max(n - 1, 1)
        return {u: float(avg_sims[i]) for i, u in enumerate(urls)}

    def _publisher_from_url(self, url) -> tuple:
        """从 URL 提取真实出版方域名。

        Returns:
            ``(publisher, resolved)``。URL 仍是搜索引擎跳转壳 / 无法解析时
            返回 ``("", False)`` —— 此时不得退回用引擎名冒充出版方，
            由展示层显式标注「出版方未解析」。
        """
        if not url or not isinstance(url, str):
            return "", False
        try:
            host = (urlparse(url).netloc or "").lower()
        except Exception:
            return "", False
        if not host or host in ("localhost", "127.0.0.1"):
            return "", False
        host = host.split("@")[-1].split(":")[0]
        if host.startswith("www."):
            host = host[4:]
        if host in self._redirect_hosts():
            return "", False
        return host, True

    def _build_detail(self, url, source_name, scraped, emb_cache, pairwise_sim, result=None):
        publisher, publisher_resolved = self._publisher_from_url(url)
        # R20：_domain_authority 返回 (score, tier)，tier 供报告解释分值来源
        domain_score, authority_source = self._domain_authority(url, source_name)
        freshness_score = self._freshness(source_name, result)
        depth_score = self._content_depth(url, scraped)
        consis_score = pairwise_sim.get(url, 0.5)

        # 总分：权威度 30% + 时效性 25% + 内容深度 20% + 一致性 25%
        final = (domain_score * 0.30 + freshness_score * 0.25
                 + depth_score * 0.20 + consis_score * 0.25)

        parts = []
        if domain_score >= 0.7:
            parts.append("高权威域名")
        elif domain_score < 0.4:
            parts.append("低权威域名")
        if freshness_score >= 0.7:
            parts.append("时效性好")
        if depth_score >= 0.7:
            parts.append("内容丰富")
        elif depth_score < 0.3:
            parts.append("内容单薄")
        if consis_score >= 0.7:
            parts.append("与其他来源高度一致")
        elif consis_score < 0.3:
            parts.append("与其他来源差异大")

        # 来源可靠性（Source Reliability）：来源固有属性，不受单条内容时效/深度影响
        # 与信息可信度（Information Confidence）拆分，避免 ExploitDB 等权威源
        # 因单条内容时效性差而被误判为“低可信”（审计实锤问题）
        source_reliability = round(domain_score, 3)

        return {
            "domain_score": round(domain_score, 3),
            "freshness_score": round(freshness_score, 3),
            "content_depth_score": round(depth_score, 3),
            "consistency_score": round(consis_score, 3),
            "final_score": round(final, 3),
            "source_reliability": source_reliability,
            "publisher": publisher,
            "publisher_resolved": publisher_resolved,
            "engine": source_name,
            # R20：权威度来源层级（user/seed_trusted/seed_platform/seed_tld/
            # learned/online/baseline/engine），供报告与 UI 解释「这个分哪来的」
            "authority_source": authority_source,
            "reason": ", ".join(parts) if parts else "无明显特征"
        }

    # ---- R20b：域名权威度分层解析器 ----
    def _domain_authority(self, url, source_name):
        """域名权威度（R20 起走分层解析器，返回 (score, tier)）。

        解析顺序与防倒挂边界见 domain_authority.DomainAuthorityResolver；
        引擎回退路径（跳转壳/未解析 URL 按来源类型计分）语义不变。
        """
        # Try to extract real domain from URL first (not just source/engine name)
        try:
            parsed = urlparse(url)
            domain = parsed.netloc.lower()
            if domain and domain not in ('', 'localhost', '127.0.0.1'):
                if domain.startswith('www.'):
                    domain = domain[4:]
                # 可识别的真实发布方域名：走分层解析（不能退回按搜索引擎名
                # 评分——那会把 juejin.cn 的文章按 "Yahoo" 计分）
                if domain not in self._redirect_hosts():
                    return self._domain_resolver.resolve(domain)
        except Exception:
            pass

        # Fallback: score by source type (case-insensitive partial match)
        # （R20b：三张表来自种子 JSON engine_fallback 节）
        tables = self._engine_fallback_tables()
        aggregators = tables.get("aggregators", [])
        news_sources = tables.get("news_sources", [])
        trust_keywords = tables.get("trust_keywords", {})
        source_lower = source_name.lower()
        # 聚合器精确名优先（修复：'Bing' 曾被 'Bing News' 的子串包含规则
        # 误判为新闻源 0.7，聚合器按设计应为 0.5）
        for agg in aggregators:
            if source_lower == agg.lower():
                return 0.5, "engine"
        for ns in news_sources:
            if ns.lower() in source_lower or source_lower in ns.lower():
                return 0.7, "engine"
        for agg in aggregators:
            if agg.lower() in source_lower or source_lower in agg.lower():
                return 0.5, "engine"

        # Keyword-based trust detection for known authoritative sources
        for keyword, score in trust_keywords.items():
            if keyword in source_lower:
                return float(score), "engine"

        return 0.4, "engine"

    # 时效性（Freshness）：内容发布时间与当前时间的差异
    def _freshness(self, source_name, result=None):
        """Compute freshness from published_at date, falling back to source type."""
        import re
        if result:
            published = result.get("published_at") or result.get("published") or result.get("date")
            if published:
                try:
                    from datetime import datetime
                    if isinstance(published, str):
                        # 尝试多种日期格式
                        for fmt in (
                            "%Y-%m-%dT%H:%M:%S",
                            "%Y-%m-%d %H:%M:%S",
                            "%Y-%m-%dT%H:%M:%SZ",
                            "%Y-%m-%dT%H:%M:%S%z",
                            "%Y-%m-%d",
                            "%Y/%m/%d",
                            "%d/%m/%Y",
                            "%m/%d/%Y",
                            "%Y年%m月%d日",
                            "%Y年%m月%d日 %H:%M:%S",
                            "%b %d, %Y",       # Aug 21, 2026
                            "%B %d, %Y",       # August 21, 2026
                            "%d %b %Y",        # 21 Aug 2026
                            "%d %B %Y",        # 21 August 2026
                            "%Y-%m-%dT%H:%M:%S.%f",
                            "%Y-%m-%dT%H:%M:%S.%fZ",
                        ):
                            try:
                                pub_dt = datetime.strptime(published[:19] if len(published) >= 19 else published, fmt)
                                delta = (datetime.now() - pub_dt).total_seconds()
                                if delta < 0:
                                    return 0.5  # 未来日期，可能是解析错误
                                if delta < 86400:
                                    return 1.0          # within 24h
                                if delta < 604800:
                                    return 0.85          # within 7 days
                                if delta < 2592000:
                                    return 0.7           # within 30 days
                                if delta < 7776000:
                                    return 0.5           # within 90 days
                                return 0.3               # older
                            except (ValueError, IndexError):
                                continue

                        # 尝试中文日期格式：2026年08月21日
                        cn_match = re.match(r'(\d{4})年(\d{1,2})月(\d{1,2})日', published)
                        if cn_match:
                            try:
                                year, month, day = int(cn_match.group(1)), int(cn_match.group(2)), int(cn_match.group(3))
                                pub_dt = datetime(year, month, day)
                                delta = (datetime.now() - pub_dt).total_seconds()
                                if delta < 0:
                                    return 0.5
                                if delta < 86400:
                                    return 1.0
                                if delta < 604800:
                                    return 0.85
                                if delta < 2592000:
                                    return 0.7
                                if delta < 7776000:
                                    return 0.5
                                return 0.3
                            except (ValueError, IndexError):
                                pass

                        # 尝试使用dateutil解析（如果可用）
                        try:
                            from dateutil import parser as dateutil_parser
                            pub_dt = dateutil_parser.parse(published)
                            delta = (datetime.now() - pub_dt).total_seconds()
                            if delta < 0:
                                return 0.5
                            if delta < 86400:
                                return 1.0
                            if delta < 604800:
                                return 0.85
                            if delta < 2592000:
                                return 0.7
                            if delta < 7776000:
                                return 0.5
                            return 0.3
                        except ImportError:
                            pass
                        except (ValueError, TypeError):
                            pass
                except Exception:
                    pass
        # R20b：新闻源集合来自种子 JSON（engine_fallback.news_sources）
        return 0.8 if source_name in self._news_sources() else 0.5

    # 内容深度（Content Depth）：内容长度，越长越深
    def _content_depth(self, url, scraped):
        text = scraped.get(url, "")
        length = len(text)
        if length >= 2000:
            return 1.0
        if length >= 1000:
            return 0.7
        if length >= 500:
            return 0.5
        if length >= 100:
            return 0.3
        return 0.1


class ConsistencyAnalyzer:
    """
    跨源一致性
    句向量两两余弦相似度矩阵，均值 <0.3 判离群源，无信号兜底 0.5
    Computes cross-source consistency matrix and identifies outlier sources.
    """

    def __init__(self):
        self._model = load_sentence_model()

    def analyze(self, results, scraped_content, emb_by_url=None):
        """
        Args:
            results: list of result dicts
            scraped_content: dict of {url: text}
            emb_by_url: 可选，预计算的 {url: embedding}（来自 embed_cache）

        Returns:
            dict with keys:
              - consistency_matrix: NxN list of lists
              - overall_consistency: float
              - outlier_indices: list of int
              - source_labels: list of str
        """
        texts = []
        labels = []
        for r in results:
            url = r.get("link") or r.get("url", "")
            t = scraped_content.get(url, "")
            texts.append(t if len(t) > 50 else "")
            labels.append(r.get("source", "Unknown"))

        valid_indices = [i for i, t in enumerate(texts) if t]
        valid_texts = [texts[i] for i in valid_indices]

        if len(valid_texts) < 2:
            return {
                "consistency_matrix": [[1.0]],
                "overall_consistency": 1.0,
                "outlier_indices": [],
                "source_labels": labels
            }

        if self._model is None:
            return {
                "consistency_matrix": [[1.0]],
                "overall_consistency": 1.0,
                "outlier_indices": [],
                "source_labels": labels
            }

        try:
            # 优先复用预编码 embedding（按 url 对齐），否则统一批量编码一次
            embs = None
            if emb_by_url:
                embs = np.array([emb_by_url[results[i].get("link") or results[i].get("url", "")]
                                 for i in valid_indices], dtype=np.float32)
                if embs.shape[0] != len(valid_texts):
                    embs = None
            if embs is None:
                embs = encode_texts(valid_texts)
            if embs is None:
                return {
                    "consistency_matrix": [[1.0]],
                    "overall_consistency": 1.0,
                    "outlier_indices": [],
                    "source_labels": labels
                }
            n = len(valid_texts)
            matrix = [[0.0] * n for _ in range(n)]
            for i in range(n):
                for j in range(n):
                    matrix[i][j] = float(np.dot(embs[i], embs[j]) / (
                        np.linalg.norm(embs[i]) * np.linalg.norm(embs[j]) + 1e-10))

            avg_sims = [
                sum(matrix[i][j] for j in range(n) if j != i) / max(n - 1, 1)
                for i in range(n)
            ]
            overall = float(np.mean(avg_sims)) if avg_sims else 1.0
            outliers = [valid_indices[i] for i in range(n) if avg_sims[i] < 0.3]

            return {
                "consistency_matrix": matrix,
                "overall_consistency": round(overall, 3),
                "outlier_indices": outliers,
                "source_labels": [labels[i] for i in valid_indices]
            }
        except Exception:
            return {
                "consistency_matrix": [[1.0]],
                "overall_consistency": 1.0,
                "outlier_indices": [],
                "source_labels": labels
            }


class ConflictDetector:
    """
    CIDAR: Detects numeric, temporal, and stance conflicts across sources.
    """

    # 版权/备案上下文标记：年份出现在这些片段附近时通常是页脚而非事件日期
    _COPYRIGHT_RE = re.compile(
        r'(©|&copy;|copyright|版权所有|备案|icp|all rights reserved)', re.IGNORECASE)

    # 年份区间（如 "2009-2026"）：两端年份都是页脚/历史区间，不是事件冲突
    _YEAR_RANGE_RE = re.compile(r'(?:19|20)\d{2}\s*[-–—]\s*(?:19|20)\d{2}')

    # 年份必须处于"真实日期表述"中才参与冲突比较（裸年份如 "since 2009" 不算）
    _DATE_LIKE_RES = (
        re.compile(r'(?:19|20)\d{2}\s*年'),
        re.compile(r'(?:19|20)\d{2}[-/.]\d{1,2}[-/.]\d{1,2}'),   # 2026-08-20
        re.compile(r'\d{1,2}\s*[-/.]\s*(?:19|20)\d{2}'),          # 20/08/2026
        re.compile(r'(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)'
                   r'[a-z]*\.?\s+\d{1,2},?\s*(?:19|20)\d{2}', re.IGNORECASE),  # August 21, 2026
        re.compile(r'\d{1,2}\s+(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)'
                   r'[a-z]*,?\s+(?:19|20)\d{2}', re.IGNORECASE),  # 21 August 2026
    )

    # 事件上下文词：裸年份若伴随这些词（"the event happened in 2020"）
    # 仍是有效的事件日期表述，纳入冲突比较
    _EVENT_CTX_RE = re.compile(
        r'(event|happened|occurred|released|launched|published|announced|founded'
        r'|发布|推出|上线|发生|发表于|截止|举办|成立于|创立)', re.IGNORECASE)

    def _is_event_year(self, text: str, pos: int) -> bool:
        """判断 text[pos:pos+4] 处的年份是否为事件日期（而非版权页脚/年份区间）。"""
        window = text[max(0, pos - 30):pos + 30]
        if self._COPYRIGHT_RE.search(window):
            return False
        if self._YEAR_RANGE_RE.search(window):
            return False
        return any(p.search(window) for p in self._DATE_LIKE_RES) \
            or bool(self._EVENT_CTX_RE.search(window))

    @staticmethod
    def _flat_ctx(text: str) -> str:
        """把上下文压成单行。

        裸切片 t[a:b] 可能带进源网页的换行/制表符（如 HTTP 头残留
        "Expires: ...\\nDate: ..."），拼进报告的 Markdown 列表项后会把条目
        截断：溢出的第二行紧跟其后的 "---" 分隔线会被解析成 setext 标题，
        表现为"报告层级错乱"。上下文一律压成单行再入库。
        """
        return re.sub(r'\s+', ' ', text).strip()

    def detect(self, results, scraped_content):
        """
        Args:
            results: list of result dicts
            scraped_content: dict of {url: text}

        Returns:
            list of conflict dicts with keys:
              - type: "numeric" | "temporal" | "stance"
              - description: str
              - severity: float 0-1
              - claim: str
              - sources: list of {"index": int, "name": str, "value": str}
        """
        texts = []
        for r in results:
            url = r.get("link") or r.get("url", "")
            texts.append(scraped_content.get(url, ""))

        if len(texts) < 2:
            return []

        conflicts = []
        conflicts.extend(self._detect_numeric(texts, results))
        conflicts.extend(self._detect_temporal(texts, results))
        conflicts.extend(self._detect_stance(texts, results))

        # 去重：不同来源对可能产出完全相同的冲突描述（多引擎收录同一批文章时
        # 尤其常见），按 (type, description) 保留最高严重度的一条
        seen = set()
        deduped = []
        for c in sorted(conflicts, key=lambda x: -x.get("severity", 0)):
            key = (c.get("type"), c.get("description"))
            if key in seen:
                continue
            seen.add(key)
            deduped.append(c)
        conflicts = deduped

        # 全局冲突上限：避免简报中冲突列表过长
        MAX_CONFLICTS = 30
        if len(conflicts) > MAX_CONFLICTS:
            # 按严重度排序，保留最严重的
            conflicts.sort(key=lambda c: c.get("severity", 0), reverse=True)
            conflicts = conflicts[:MAX_CONFLICTS]
        return conflicts

    def _detect_numeric(self, texts, results):
        conflicts = []
        entries = []
        # 扩展正则：支持更多中文数量词
        pattern = r'(\d+(?:\.\d+)?)\s*(billion|million|trillion|千亿|百亿|十亿|万亿|亿|千万|百万|十万|万|%)'

        for i, t in enumerate(texts):
            for m in re.finditer(pattern, t, re.IGNORECASE):
                try:
                    num = float(m.group(1))
                    unit = m.group(2).lower()
                    # 修复映射：亿=1e8，billion=1e9
                    if unit == 'billion':
                        norm = num * 1e9
                    elif unit == 'trillion':
                        norm = num * 1e12
                    elif unit == 'million':
                        norm = num * 1e6
                    elif unit == '千亿':
                        norm = num * 1e11
                    elif unit == '百亿':
                        norm = num * 1e10
                    elif unit == '十亿':
                        norm = num * 1e9
                    elif unit == '万亿':
                        norm = num * 1e12
                    elif unit == '亿':
                        norm = num * 1e8  # 修复：亿=1e8，不是1e9
                    elif unit == '千万':
                        norm = num * 1e7
                    elif unit == '百万':
                        norm = num * 1e6
                    elif unit == '十万':
                        norm = num * 1e5
                    elif unit == '万':
                        norm = num * 1e4
                    else:
                        norm = num
                    ctx_start = max(0, m.start() - 30)
                    ctx_end = min(len(t), m.end() + 30)
                    context = t[ctx_start:ctx_end]
                    entries.append((i, self._flat_ctx(context), norm, unit))
                except Exception:
                    continue

        # 预计算来源标题关键词集，用于语义关联过滤
        title_words = []
        for r in results:
            title = (r.get("title") or "").lower()
            words = set(w for w in re.split(r'\W+', title) if len(w) >= 2)
            title_words.append(words)

        # 限制每对来源最多3个冲突，全局最多50个
        pair_conflict_count = {}
        MAX_PER_PAIR = 3
        MAX_TOTAL = 50

        for a in range(len(entries)):
            if len(conflicts) >= MAX_TOTAL:
                break
            for b in range(a + 1, len(entries)):
                if len(conflicts) >= MAX_TOTAL:
                    break
                idx_a, ctx_a, n_a, u_a = entries[a]
                idx_b, ctx_b, n_b, u_b = entries[b]
                if idx_a == idx_b:
                    continue
                # 同源互比不构成跨源冲突（与 _detect_temporal 同一口径）
                if (results[idx_a].get("source", "Unknown")
                        == results[idx_b].get("source", "Unknown")):
                    continue

                # 语义关联过滤：仅对标题有关键词重叠的来源进行比对
                if idx_a < len(title_words) and idx_b < len(title_words):
                    words_a = title_words[idx_a]
                    words_b = title_words[idx_b]
                    if words_a and words_b:
                        overlap = len(words_a & words_b) / max(len(words_a | words_b), 1)
                        if overlap < 0.15:
                            continue

                max_n = max(n_a, n_b)
                if max_n == 0:
                    continue
                if max_n <= 10:
                    continue
                # 量级差异豁免：相差100倍以上不判定为冲突
                min_n = min(n_a, n_b)
                if min_n > 0 and max_n / min_n > 100:
                    continue
                ratio = abs(n_a - n_b) / max_n
                if ratio > 0.7:
                    pair_key = (min(idx_a, idx_b), max(idx_a, idx_b))
                    if pair_conflict_count.get(pair_key, 0) >= MAX_PER_PAIR:
                        continue
                    pair_conflict_count[pair_key] = pair_conflict_count.get(pair_key, 0) + 1
                    conflicts.append({
                        "type": "numeric",
                        "severity": round(min(ratio, 1.0), 2),
                        "claim": f"数值冲突: {n_a:.1f} vs {n_b:.1f}",
                        "description": f"来源间存在数值差异 ({u_a}级别)",
                        "sources": [
                            {"index": idx_a,
                             "name": results[idx_a].get("source", "Unknown"),
                             "value": ctx_a.strip()[:80]},
                            {"index": idx_b,
                             "name": results[idx_b].get("source", "Unknown"),
                             "value": ctx_b.strip()[:80]}
                        ]
                    })
        return conflicts

    def _detect_temporal(self, texts, results):
        conflicts = []
        entries = []
        pattern = r'((?:19|20)\d{2})'

        for i, t in enumerate(texts):
            for m in re.finditer(pattern, t):
                # 只把处于真实日期表述中的年份纳入比较，排除版权页脚、
                # 年份区间和孤立的裸年份（否则任意两个页面都会"相差 N 年"）
                if not self._is_event_year(t, m.start()):
                    continue
                year_val = int(m.group(1))
                pos = m.start()
                ctx_start = max(0, pos - 20)
                ctx_end = min(len(t), pos + 20)
                context = t[ctx_start:ctx_end]
                entries.append((i, year_val, self._flat_ctx(context)))

        # 预计算标题关键词
        title_words = []
        for r in results:
            title = (r.get("title") or "").lower()
            words = set(w for w in re.split(r'\W+', title) if len(w) >= 2)
            title_words.append(words)

        for a in range(len(entries)):
            for b in range(a + 1, len(entries)):
                idx_a, y_a, ctx_a = entries[a]
                idx_b, y_b, ctx_b = entries[b]
                if idx_a == idx_b:
                    continue
                # 跨源冲突只比较不同来源：同一来源的多条结果互比只会产生
                # "ExploitDB 与 ExploitDB" 这类噪声（还可能拿 HTTP 头残留
                # 的 Expires/Date 假日期凭空造出"相差 N 年"）
                if (results[idx_a].get("source", "Unknown")
                        == results[idx_b].get("source", "Unknown")):
                    continue
                if abs(y_a - y_b) >= 2:
                    # 标题关联过滤
                    if idx_a < len(title_words) and idx_b < len(title_words):
                        words_a = title_words[idx_a]
                        words_b = title_words[idx_b]
                        if words_a and words_b:
                            overlap = len(words_a & words_b) / max(len(words_a | words_b), 1)
                            if overlap < 0.15:
                                continue
                    gap = abs(y_a - y_b)
                    name_a = results[idx_a].get("source", "Unknown")
                    name_b = results[idx_b].get("source", "Unknown")
                    conflicts.append({
                        "type": "temporal",
                        # 严重度随年份差伸缩，不再固定 0.8
                        "severity": round(min(0.9, 0.5 + 0.04 * gap), 2),
                        "claim": f"时间冲突: {y_a} vs {y_b}",
                        "description": (
                            f"{name_a} 与 {name_b} 对同一事件的日期表述相差 {gap} 年"
                            f"（「{ctx_a.strip()[:24]}」 vs 「{ctx_b.strip()[:24]}」）"
                        ),
                        "sources": [
                            {"index": idx_a,
                             "name": name_a,
                             "value": ctx_a[:80]},
                            {"index": idx_b,
                             "name": name_b,
                             "value": ctx_b[:80]}
                        ]
                    })
        return conflicts

    def _detect_stance(self, texts, results):
        pos_words = {'同意', '支持', '利好', '成功', '突破', 'positive', 'success',
                     'breakthrough', 'approve', 'benefit', 'growth', 'promising',
                     'innovation', '领先', '进步', '优势'}
        neg_words = {'反对', '质疑', '失败', '风险', '问题', 'negative', 'fail',
                     'risk', 'concern', 'decline', 'loss', 'controversial',
                     'danger', '危机', '缺陷', '隐患', '挑战'}

        stances = []
        for i, t in enumerate(texts):
            t_lower = t.lower()
            pos_count = sum(1 for w in pos_words if w in t_lower)
            neg_count = sum(1 for w in neg_words if w in t_lower)
            if pos_count > neg_count:
                stances.append(('positive', pos_count - neg_count))
            elif neg_count > pos_count:
                stances.append(('negative', neg_count - pos_count))
            else:
                stances.append(('neutral', 0))

        # 预计算标题关键词
        title_words = []
        for r in results:
            title = (r.get("title") or "").lower()
            words = set(w for w in re.split(r'\W+', title) if len(w) >= 2)
            title_words.append(words)

        conflicts = []
        for a in range(len(stances)):
            for b in range(a + 1, len(stances)):
                s_a, _ = stances[a]
                s_b, _ = stances[b]
                if s_a == 'positive' and s_b == 'negative':
                    severity = 0.6
                elif s_a == 'negative' and s_b == 'positive':
                    severity = 0.6
                else:
                    continue
                # 标题关联过滤
                if a < len(title_words) and b < len(title_words):
                    words_a = title_words[a]
                    words_b = title_words[b]
                    if words_a and words_b:
                        overlap = len(words_a & words_b) / max(len(words_a | words_b), 1)
                        if overlap < 0.15:
                            continue
                conflicts.append({
                    "type": "stance",
                    "severity": severity,
                    "claim": "立场冲突",
                    "description": (
                        f"{results[a].get('source', 'Unknown')} 与 "
                        f"{results[b].get('source', 'Unknown')} 立场分歧 ({s_a} vs {s_b})"
                    ),
                    "sources": [
                        {"index": a,
                         "name": results[a].get("source", "Unknown")},
                        {"index": b,
                         "name": results[b].get("source", "Unknown")}
                    ]
                })
        return conflicts
