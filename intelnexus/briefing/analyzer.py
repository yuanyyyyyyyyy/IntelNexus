"""
AI简报分析生成器
===============
使用LLM分析搜索结果并生成《AI 与网络安全每日情报简报》内容（Markdown）。
"""

import os
import re
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Dict, List, Optional
from datetime import datetime, timedelta

from intelnexus.briefing.config import (
    WATCH_CATEGORIES, BRIEFING_CONFIG, get_all_categories,
    # 关注点分组定义在 config，与推送板块归属共用同一份真理，禁止在此重复定义
    AI_DYNAMIC_CATS, CYBER_DYNAMIC_CATS, CVE_CATS,
    POLICY_CATS, ATTACK_CATS, PROTECTION_CATS,
)


def _category_name(category_id: str) -> str:
    """关注点展示名：读运行时可配置的关注点表（含用户覆盖与自建），回退代码默认。"""
    try:
        cfg = get_all_categories().get(category_id)
        if isinstance(cfg, dict) and cfg.get("name"):
            return cfg["name"]
    except Exception:
        pass
    return WATCH_CATEGORIES.get(category_id, {}).get("name", category_id)
from intelnexus.briefing.prompts import get_prompt
from intelnexus.briefing.templates import (
    render_markdown_briefing,
    format_news_item
)
from intelnexus.core.logger import get_logger

logger = get_logger(__name__)

# NVD / CISA KEV 结构化数据缓存（进程级，避免每次简报重复拉取）
_cve_api_cache: Dict[str, dict] = {"nvd": {"data": [], "ts": 0.0}, "kev": {"data": [], "ts": 0.0}}
_CVE_CACHE_TTL = 3600  # 1 小时

# 中文星期（datetime.weekday(): 0=周一）
WEEKDAY_CN = ["一", "二", "三", "四", "五", "六", "日"]

# TOP3 主题相关性关键词（AI 与网络安全）
_AI_SECURITY_KEYWORDS = frozenset([
    'ai', 'artificial intelligence', 'machine learning', 'llm', 'gpt', 'deepseek',
    'chatgpt', 'openai', 'anthropic', 'gemini', 'copilot', 'claude',
    'cyber', 'security', 'breach', 'vulnerability', 'cve', 'ransomware', 'malware',
    'hack', 'attack', 'exploit', 'zero-day', '0day', 'phishing', 'data leak',
    'backdoor', 'apt', 'botnet', 'ddos', 'encryption', 'firewall',
    '人工智能', '安全', '漏洞', '泄露', '勒索', '攻击', '入侵', '后门',
    '补丁', '防火墙', '加密', '钓鱼', '挖矿', '木马', '病毒',
    '数据泄露', '网络安全', '信息安全', '隐私', '合规', '监管',
    '模型', '训练', '推理', '算力', '芯片', 'gpu', 'nvidia',
    'patch', 'credential', 'oauth', 'token', 'auth', 'permission',
])


def _topic_relevance(title: str, description: str = "") -> float:
    """计算条目与 AI/安全主题的相关性 (0-1)"""
    text = f"{title} {description}".lower()
    matches = sum(1 for kw in _AI_SECURITY_KEYWORDS if kw in text)
    return min(matches / 5, 1.0)


def format_briefing_date(date_format: str = None) -> str:
    """生成格式化日期字符串，支持从配置读取date_format"""
    from .config import BRIEFING_CONFIG
    now = datetime.now()
    if date_format is None:
        date_format = BRIEFING_CONFIG["format"]["date_format"]
    weekday_cn = f"（星期{WEEKDAY_CN[now.weekday()]}）"
    return now.strftime(date_format) + weekday_cn

# 生成顺序与展示名称（供进度文案与警告使用）
GENERATION_SECTIONS = [
    ("top3", "_generate_top3"),
    ("delta", "_generate_delta"),
    ("category_intel", "_generate_category_intel"),
    ("cyber_threat", "_generate_cyber_threat"),
    ("insights", "_generate_insights"),
]
SECTION_LABELS = {
    "top3": "TOP3 重点情报",
    "delta": "增量变化",
    "category_intel": "分类情报详情",
    "cyber_threat": "网络安全威胁区",
    "insights": "热点趋势分析",
}


class AIBriefingAnalyzer:
    """AI简报分析生成器"""

    def __init__(self, llm=None):
        """
        初始化分析器

        Args:
            llm: LLM模型实例（可选，如果不提供则尝试自动加载）
        """
        self._llm = llm
        self._warnings: List[str] = []
        self._kb_context: str = ""
        self._kb_hits: List[Dict] = []

    @property
    def kb_hits(self) -> List[Dict]:
        """最近一次生成时检索命中的知识库条目（副本）。

        生成后可读，供 UI 把「参考了哪些历史收藏」透明化；检索失败或未生成时为 []。
        """
        return list(self._kb_hits)

    def _get_llm(self):
        """获取LLM实例；未显式注入时返回 None（走可感知的降级路径）。

        模型解析不属于本类：定时链路由 scheduler._resolve_llm 显式解析并
        注入（状态上报注册表供横幅展示）；手动链路由 UI/CLI 显式传模型。
        这里不再做任何自动探测——那会引入隐藏的网络探测与静默的质量
        切换，且让无 LLM 的降级行为不可预期。
        """
        if self._llm is None:
            logger.info("AIBriefingAnalyzer running without LLM (degraded template mode)")
        return self._llm

    def _format_date(self) -> str:
        """生成中文星期日期（实例方法，委托模块函数）"""
        return format_briefing_date()

    @staticmethod
    def _clean_url(url: str) -> str:
        """清洗 URL：去除 Yahoo 跟踪参数等垃圾参数"""
        if not url:
            return url
        from urllib.parse import urlparse, parse_qs, urlencode, urlunparse
        parsed = urlparse(url)
        if not parsed.query:
            return url
        params = parse_qs(parsed.query, keep_blank_values=True)
        # 移除常见跟踪/转发参数
        garbage_keys = {"src", "utm_source", "utm_medium", "utm_campaign",
                        "utm_content", "utm_term", "tcid", "ncid",
                        "feature", "ref", "share"}
        cleaned = {k: v for k, v in params.items()
                   if k.lower() not in garbage_keys}
        if len(cleaned) == len(params):
            return url  # 无变化，直接返回
        new_query = urlencode(cleaned, doseq=True)
        return urlunparse(parsed._replace(query=new_query))

    @staticmethod
    def _parse_published_at(pub_str: str) -> Optional[datetime]:
        """尽力解析条目发布时间；失败返回 None。

        旧实现只走 datetime.fromisoformat——RFC822（Mon, 17 Jun 2026 …）、
        「Aug 13, 2026」等搜索引擎常见格式全部解析失败后被无条件放行，
        数月前的旧闻得以「本日动态」身份混入简报。
        """
        if not pub_str:
            return None
        d = pub_str.strip()
        # ISO（容忍 Z / +00:00 后缀）
        try:
            return datetime.fromisoformat(d.replace("Z", "").replace("+00:00", ""))
        except (ValueError, TypeError):
            pass
        # Mon, 17 Jun 2026 02:21:00 GMT
        m = re.match(r'(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun),?\s+(\d{1,2})\s+(\w{3})\s+(\d{4})', d)
        if m:
            try:
                return datetime.strptime(f"{m.group(1)} {m.group(2)} {m.group(3)}", "%d %b %Y")
            except ValueError:
                pass
        # Aug 13,2026 / Aug 13, 2026
        m = re.match(r'(\w{3})\s+(\d{1,2}),?\s*(\d{4})', d)
        if m:
            try:
                return datetime.strptime(f"{m.group(1)} {m.group(2)} {m.group(3)}", "%b %d %Y")
            except ValueError:
                pass
        # 2026年8月13日
        m = re.match(r'(\d{4})年(\d{1,2})月(\d{1,2})日', d)
        if m:
            try:
                return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            except ValueError:
                pass
        # 前缀式 YYYY-MM-DD（后跟杂讯）
        m = re.match(r'(\d{4}-\d{1,2}-\d{1,2})', d)
        if m:
            try:
                return datetime.fromisoformat(m.group(1))
            except ValueError:
                pass
        return None

    def _collect(self, cats: List[str], collected_data: Dict[str, List[Dict]],
                 max_days: int = None) -> List[Dict]:
        """合并若干类目的采集结果，丢弃超过 max_days 天的旧内容。

        时间窗策略：发布时间可解析且早于窗口 → 丢弃；无日期或无法解析
        （收藏草稿、自定义抓取等合法场景）→ 保留。
        """
        from .config import BRIEFING_CONFIG
        if max_days is None:
            max_days = BRIEFING_CONFIG["search"]["time_window_days"]
        results = []
        cutoff = datetime.now() - timedelta(days=max_days)
        for cat in cats:
            for item in collected_data.get(cat, []):
                pub_dt = self._parse_published_at(item.get("published_at", ""))
                if pub_dt is not None and pub_dt < cutoff:
                    continue
                results.append(item)
        return results

    def _add_warning(self, section: str, message: str) -> None:
        """记录一个板块级警告（用于结果统计面板）"""
        self._warnings.append(f"「{section}」{message}")

    def generate_briefing(
        self,
        collected_data: Dict[str, List[Dict]],
        organization_name: str = None,
        with_warnings: bool = False,
        on_progress=None
    ):
        """
        生成完整的简报

        Args:
            collected_data: 采集的数据，格式为 {category_id: [results]}
            organization_name: 组织名称（覆盖配置中的 name）
            with_warnings: 为 True 时返回 (markdown, warnings)，否则仅返回 markdown
            on_progress: 进度回调 (stage, message, percent)，由流水线驱动 UI

        Returns:
            str 或 (str, List[str])
        """
        on_progress = on_progress or (lambda *a, **k: None)
        self._warnings = []
        self._kb_hits = []

        org = dict(BRIEFING_CONFIG["organization"])
        if organization_name is not None:
            org["name"] = organization_name

        generated_date = self._format_date()
        llm = self._get_llm()

        # 可信度概览（复用搜索的 SourceScorer / ConflictDetector，降级无 LLM 也能展示）
        on_progress("credibility_overview", "正在评估来源可信度...", 0.35)
        credibility_overview = self._build_credibility_overview(collected_data)

        # 本期实体关系图谱（复用搜索的 IntelligenceGraph，降级无数据则跳过）
        on_progress("knowledge_graph", "正在构建实体关系图谱...", 0.38)
        kg_path = self._build_knowledge_graph(collected_data)

        # 关联历史收藏：检索知识库中与本期内容相关的条目，注入各板块 prompt
        on_progress("kb_recall", "正在关联历史收藏...", 0.39)
        self._kb_context = self._build_kb_recall_context(collected_data)

        # 逐板块生成：top3 先行，其余板块并行
        contents: Dict[str, str] = {}
        total = len(GENERATION_SECTIONS)

        # ---- Step 1: top3（串行）----
        label = SECTION_LABELS["top3"]
        on_progress("generate_progress", f"正在生成：{label}（1/{total}）", 0.4)
        contents["top3"] = self._generate_top3(collected_data, llm)

        # ---- Step 2: 其余板块并行（ThreadPoolExecutor）----
        remaining = [(k, m) for k, m in GENERATION_SECTIONS if k != "top3"]
        remaining_total = len(remaining)
        completed_count = 0
        _lock = threading.Lock()

        def _run_section(key: str, method_name: str) -> tuple:
            """执行单个板块生成，返回 (key, content)"""
            content = getattr(self, method_name)(collected_data, llm)
            return key, content

        with ThreadPoolExecutor(max_workers=min(4, remaining_total or 1)) as executor:
            future_to_key = {
                executor.submit(_run_section, k, m): k
                for k, m in remaining
            }
            for future in as_completed(future_to_key):
                key = future_to_key[future]
                try:
                    key, content = future.result()
                    contents[key] = content
                except Exception as e:
                    logger.error(f"板块 {key} 并行生成异常: {e}")
                    contents[key] = self._get_fallback_content(key)
                    self._add_warning(SECTION_LABELS.get(key, key), f"并行生成异常：{e}")
                with _lock:
                    completed_count += 1
                    pct = 0.4 + 0.55 * ((1 + completed_count) / total)
                    on_progress(
                        "generate_progress",
                        f"正在生成：{SECTION_LABELS.get(key, key)}（{1 + completed_count}/{total}）",
                        pct,
                    )

        # 程序化生成板块
        on_progress("overview", "正在生成简报概览...", 0.90)
        overview_content = self._build_overview(collected_data)

        # 实体关系变化（独立板块）
        kg_changes_content = ""
        if kg_path:
            # 使用相对路径，避免暴露本地绝对路径（邮件推送/外部分享时泄露隐私）
            kg_display = os.path.relpath(kg_path) if os.path.isabs(kg_path) else kg_path
            kg_name = os.path.basename(kg_path)
            kg_changes_content = f"本期知识图谱已更新，新增实体与关系请查看：\n\n• [图谱] 本期实体关系图谱：{kg_display}"
        elif credibility_overview:
            kg_changes_content = credibility_overview

        # 风险提醒（程序化）
        on_progress("risk_alert", "正在生成风险提醒...", 0.93)
        risk_alert_content = self._build_risk_alert(collected_data, contents.get("top3", ""))

        # 推荐关注（程序化）
        recommend_content = self._build_topic_recommendation(collected_data)

        # 生成今日核心摘要（依赖其他板块结果）
        on_progress("summary", "正在生成今日核心摘要...", 0.95)
        summary_content = self._generate_summary(contents, collected_data)

        # 可信度概览合并到简报概览板块（不再嵌入 TOP3）
        if credibility_overview:
            overview_content += "\n\n" + credibility_overview

        # 渲染完整简报
        briefing = render_markdown_briefing(
            generated_date=generated_date,
            organization=org,
            overview_content=overview_content,
            summary_content=summary_content,
            top3_content=contents["top3"],
            delta_content=contents.get("delta", ""),
            category_intel_content=contents.get("category_intel", ""),
            cyber_threat_content=contents.get("cyber_threat", ""),
            insights_content=contents.get("insights", ""),
            kg_changes_content=kg_changes_content,
            risk_alert_content=risk_alert_content,
            recommend_content=recommend_content,
        )

        if with_warnings:
            return briefing, self._warnings
        return briefing

    def _build_kb_recall_context(self, collected_data: Dict[str, List[Dict]]) -> str:
        """检索知识库中与本期采集内容相关的历史收藏，生成注入 prompt 的上下文。

        以本期每条条目标题各为一个查询、联合检索后合并（见
        ``retrieval.retrieve_relevant_many``）。知识库为空、编码模型不可用或检索
        异常时返回空串，简报生成行为与原来一致。
        """
        try:
            from intelnexus.knowledge.retrieval import retrieve_relevant_many, build_kb_context

            titles = []
            for items in collected_data.values():
                for it in items:
                    t = (it.get("title") or "").strip()
                    if t:
                        titles.append(t)
            if not titles:
                self._kb_hits = []
                return ""

            # 同一条新闻会出现在多个类目里：去重后再逐条查询
            titles = list(dict.fromkeys(t.strip() for t in titles if t.strip()))
            self._kb_hits = retrieve_relevant_many(titles, top_k=8)
            if self._kb_hits:
                logger.info("简报关联历史收藏：命中 %d 条知识库条目", len(self._kb_hits))
            return build_kb_context(self._kb_hits)
        except Exception as e:
            self._kb_hits = []
            logger.warning(f"知识库历史收藏关联失败，降级跳过: {e}")
            return ""

    def _build_credibility_overview(self, collected_data: Dict[str, List[Dict]]) -> str:
        """基于采集结果生成「可信度概览」栏（复用 SourceScorer / ConflictDetector）。

        无抓取全文时，以 content/description 字段作为 scraped 近似输入。
        返回 Markdown 字符串；若无可评估数据返回空串。
        """
        # 汇总全部结果，构造 url->text 近似 scraped
        all_items = []
        for items in collected_data.values():
            all_items.extend(items)
        if not all_items:
            return ""

        scraped = {}
        for it in all_items:
            url = it.get("url") or it.get("link", "")
            text = it.get("content") or it.get("description", "")
            if url and text:
                scraped[url] = text

        try:
            from intelnexus.analysis.credibility import (
                SourceScorer, ConflictDetector, encode_scraped_embeddings,
            )
            scorer = SourceScorer()
            scored = scorer.evaluate(
                [dict(r, **{"url": r.get("url") or r.get("link", "")}) for r in all_items],
                scraped
            )
            detector = ConflictDetector()
            conflicts = detector.detect(
                scored, scraped,
                emb_by_url=encode_scraped_embeddings(scraped))
        except Exception as e:
            logger.warning(f"可信度概览评估失败，降级跳过: {e}")
            return ""

        # 按来源聚合分数（同一来源取最高分）
        # 拆分两个维度：来源可靠性（源固有属性）+ 信息可信度（条目级综合评分）
        source_reliability = {}  # 来源固有可靠性
        source_confidence = {}   # 条目级信息可信度
        for r in scored:
            source = r.get("source", "Unknown")
            details = r.get("credibility_details", {})
            rel = details.get("source_reliability", details.get("domain_score", 0.5))
            conf = r.get("credibility_score", 0.5)
            if source not in source_reliability or rel > source_reliability[source]:
                source_reliability[source] = rel
            if source not in source_confidence or conf > source_confidence[source]:
                source_confidence[source] = conf

        rel_scores = list(source_reliability.values())
        conf_scores = list(source_confidence.values())
        rel_avg = round(sum(rel_scores) / len(rel_scores), 2) if rel_scores else 0.5
        conf_avg = round(sum(conf_scores) / len(conf_scores), 2) if conf_scores else 0.5
        high_rel = sum(1 for s in rel_scores if s >= 0.7)
        low_rel = sum(1 for s in rel_scores if s < 0.4)
        conflict_count = len(conflicts)

        rel_level = "高" if rel_avg >= 0.7 else ("中" if rel_avg >= 0.4 else "低")
        conf_level = "高" if conf_avg >= 0.7 else ("中" if conf_avg >= 0.4 else "低")
        lines = [
            "## 来源可信度概览",
            "",
            f"- **来源可靠性**：{rel_avg:.2f}（{rel_level}）— 基于域名权威性，反映来源固有可信度",
            f"- **信息可信度**：{conf_avg:.2f}（{conf_level}）— 综合时效性、内容深度与跨源一致性",
            f"- **高可靠来源**：{high_rel} 个 · **低可靠来源**：{low_rel} 个（共 {len(source_reliability)} 个独立来源）",
            f"- **跨源冲突提示**：{conflict_count} 处"
            if conflict_count else "- **跨源冲突提示**：未检测到明显冲突",
        ]
        if conflicts:
            # 去重后最多展示 2 条：ConflictDetector 对同类数值差异会产出
            # 多条一字不差的模板描述（实锤：同一句「million级别」重复 3 次、
            # 严重度全是 0.99），原样罗列只是噪声。
            seen_descs = set()
            unique_conflicts = []
            for c in conflicts:
                desc = (c.get("description") or "").strip()
                if desc and desc not in seen_descs:
                    seen_descs.add(desc)
                    unique_conflicts.append(c)
            if unique_conflicts:
                lines.append("")
                lines.append("**冲突要点：**")
                for c in unique_conflicts[:2]:
                    lines.append(f"- {c.get('description', '')}（严重度 {c.get('severity', 0):.1f}）")
        lines.append("")
        lines.append("> 来源可靠性 = 域名固有权威性（不受单条内容时效影响）；信息可信度 = 可靠性 × 时效性 × 内容深度 × 跨源一致性。")
        return "\n".join(lines)

    def _generate_top3(self, collected_data: Dict[str, List[Dict]], llm) -> str:
        """生成近日要闻TOP3"""
        all_results = self._collect(list(collected_data.keys()), collected_data)

        if not all_results:
            self._add_warning("近日要闻 TOP3", "未采集到任何情报数据，该板块为空")
            return "本日暂无重要新闻。"

        if llm is None:
            self._add_warning("近日要闻 TOP3", "未加载 LLM，使用原始条目降级展示")
            return self._generate_top3_fallback(all_results)

        try:
            # 生成可信度摘要，注入提示词
            credibility_summary = self._build_credibility_summary(all_results)
            search_summary = self._format_results_for_prompt(
                all_results[:BRIEFING_CONFIG["search"].get("max_results_for_top3", 20)]
            )
            prompt = get_prompt(
                "top3",
                search_results=search_summary,
                credibility_summary=credibility_summary,
                kb_context=self._kb_context
            )

            from langchain_core.prompts import ChatPromptTemplate
            from langchain_core.output_parsers import StrOutputParser

            system_prompt = "你是一位高级AI与网络安全情报分析师。请根据搜索结果提取最重要的3条新闻。"
            prompt_template = ChatPromptTemplate(
                [("system", system_prompt), ("user", "{prompt}")]
            )
            chain = prompt_template | llm | StrOutputParser()

            result = chain.invoke({"prompt": prompt})
            if result.strip():
                return result

            # LLM返回空结果，使用降级方案
            self._add_warning("近日要闻 TOP3", "LLM返回空结果，使用降级方案")
            return self._generate_top3_fallback(all_results)

        except Exception as e:
            logger.error(f"Error generating TOP3: {e}")
            self._add_warning("近日要闻 TOP3", f"生成异常，使用降级方案：{e}")
            return self._generate_top3_fallback(all_results)

    def _build_credibility_summary(self, results: List[Dict]) -> str:
        """构建可信度摘要，供TOP3提示词使用（拆分来源可靠性 + 信息可信度）"""
        # 来源可靠性（固有属性）和信息可信度（综合评分）分开统计
        source_reliability = {}  # {source_name: max_reliability}
        source_confidence = {}   # {source_name: max_confidence}
    
        for r in results:
            source = r.get("source", "Unknown")
            details = r.get("credibility_details", {})
            rel = details.get("source_reliability", details.get("domain_score", 0.5))
            conf = r.get("credibility_score", 0.5)
            if source not in source_reliability or rel > source_reliability[source]:
                source_reliability[source] = rel
            if source not in source_confidence or conf > source_confidence[source]:
                source_confidence[source] = conf
    
        # 按来源可靠性分档
        high_rel = []
        medium_rel = []
        low_rel = []
        for src, rel in source_reliability.items():
            conf = source_confidence.get(src, 0.5)
            entry = f"{src}(可靠性{rel:.0%}/信息{conf:.0%})"
            if rel >= 0.7:
                high_rel.append(entry)
            elif rel >= 0.4:
                medium_rel.append(entry)
            else:
                low_rel.append(entry)
    
        lines = ["来源可信度概览（可靠性 = 来源固有权威性，信息 = 条目综合可信度）："]
        if high_rel:
            lines.append(f"- 高可靠来源（≥ 70%）：{', '.join(list(set(high_rel))[:5])}")
        if medium_rel:
            lines.append(f"- 中可靠来源（40-70%）：{', '.join(list(set(medium_rel))[:5])}")
        if low_rel:
            lines.append(f"- 低可靠来源（<40%）：{', '.join(list(set(low_rel))[:5])}")
    
        return "\n".join(lines)

    def _generate_top3_fallback(self, all_results: List[Dict]) -> str:
        """TOP3降级方案：按可信度、时效性、主题相关性加权排序，取Top3"""
        # 过滤掉暗网链接和极低可信来源
        filtered = [
            r for r in all_results
            if not r.get("url", "").endswith(".onion")
            and r.get("credibility_score", 0) >= 0.2
        ]
        if not filtered:
            filtered = all_results

        now = datetime.now()

        def _freshness_decay(item: Dict) -> float:
            """时效性衰减因子：7 天内无衰减，之后每天衰减 5%，30 天后衰减至 0.3"""
            pub_dt = self._parse_published_at(item.get("published_at", ""))
            if pub_dt is None:
                return 0.7  # 无日期条目给予中等衰减
            age_days = max(0, (now - pub_dt).days)
            if age_days <= 7:
                return 1.0
            return max(0.3, 1.0 - (age_days - 7) * 0.05)

        # 按可信度(40%) + 主题相关性(30%) + 时效性(30%) 加权排序
        def _sort_key(x):
            cred = x.get("credibility_score", 0.5)
            rel = _topic_relevance(x.get("title", ""), x.get("description", ""))
            fresh = _freshness_decay(x)
            return cred * 0.40 + rel * 0.30 + fresh * 0.30

        sorted_results = sorted(filtered, key=_sort_key, reverse=True)

        # 主题多样性约束：TOP3 中不允许同一主题（标题前 20 字符相同）占据超过 2 席
        max_top = BRIEFING_CONFIG["format"].get("max_top3_items", 3)
        top_items = []
        topic_count = {}  # topic_key → 已选数量
        for item in sorted_results:
            if len(top_items) >= max_top:
                break
            topic_key = item.get("title", "")[:20].lower()
            count = topic_count.get(topic_key, 0)
            if count >= 2:
                continue  # 同一主题已占 2 席，跳过
            top_items.append(item)
            topic_count[topic_key] = count + 1
        if not top_items:
            return "本日暂无符合标准的重要新闻。"

        result = []
        for i, item in enumerate(top_items, 1):
            title = item.get("title", "未知标题")
            desc = item.get("description", item.get("content", ""))[:200]
            source = item.get("source", "未知来源")
            date = item.get("published_at", datetime.now().strftime("%Y-%m-%d"))
            score = item.get("credibility_score", 0)

            result.append(
                f"{i}. **{title}**\n"
                f"   {desc}...\n"
                f"   （来源：{source} / {date} | 可信度：{score:.2f}）"
            )
        return "\n".join(result)

    def _generate_ai_dynamic(self, collected_data: Dict[str, List[Dict]], llm) -> str:
        """生成 AI 领域动态（模型与技术 / 应用与落地 / 产业与市场）"""
        results = self._collect(AI_DYNAMIC_CATS, collected_data)
        return self._run_prompt("ai_dynamic", results, llm,
                                 "你是一位AI领域情报分析师，请生成'AI 领域动态'部分。",
                                 label="AI 领域动态")

    def _generate_cyber_dynamic(self, collected_data: Dict[str, List[Dict]], llm) -> str:
        """生成 网络安全动态（漏洞与威胁 / 攻击事件 / 政策与合规）"""
        results = self._collect(CYBER_DYNAMIC_CATS, collected_data)
        # 当专属类目为空时，从 ai_data_leak 补充安全相关内容（避免网安动态始终为零）
        if not results:
            results = self._collect(["ai_data_leak"], collected_data)
            if results:
                logger.info("网络安全动态：cyber_vuln/cyber_attack 为空，从 ai_data_leak 补充 %d 条", len(results))
        return self._run_prompt("cyber_dynamic", results, llm,
                                 "你是一位网络安全情报分析师，请生成'网络安全动态'部分。",
                                 label="网络安全动态")

    def _generate_category_intel(self, collected_data: Dict[str, List[Dict]], llm) -> str:
        """生成分类情报详情：合并 AI动态 + 网安动态 + 政策 + 攻击分析 + 防护建议。

        使用统一 prompt 让 LLM 一次性生成 5 个子板块，每个子板块头部加统计行。
        降级模式下回退到分板块调用旧方法拼接。
        """
        # 合并全部类目数据
        all_cats = list(collected_data.keys())
        all_results = self._collect(all_cats, collected_data)

        if not all_results:
            self._add_warning("分类情报详情", "未采集到任何情报数据")
            return self._get_fallback_content("category_intel", [])
        if llm is None:
            self._add_warning("分类情报详情", "LLM 不可用，使用分板块降级内容")
            return self._build_category_intel_fallback(collected_data)

        try:
            max_results = BRIEFING_CONFIG["search"].get("max_results_for_sections", 15)
            used_results = all_results[:max_results * 2]  # 分类情报用更多数据
            search_summary = self._format_results_for_prompt(used_results)
            prompt = get_prompt("category_intel", search_results=search_summary,
                                kb_context=self._kb_context)

            from langchain_core.prompts import ChatPromptTemplate
            from langchain_core.output_parsers import StrOutputParser

            system_prompt = "你是一位高级AI与网络安全情报分析师。请按分类整理情报并添加统计信息。"
            prompt_template = ChatPromptTemplate(
                [("system", system_prompt), ("user", "{prompt}")]
            )
            chain = prompt_template | llm | StrOutputParser()
            result = chain.invoke({"prompt": prompt})

            if result and result.strip() and len(result) > 200:
                return result

            self._add_warning("分类情报详情", "LLM输出过短，使用分板块降级内容")
            return self._build_category_intel_fallback(collected_data)
        except Exception as e:
            logger.error(f"Error generating category_intel: {e}")
            self._add_warning("分类情报详情", f"生成异常：{e}")
            return self._build_category_intel_fallback(collected_data)

    def _build_category_intel_fallback(self, collected_data: Dict[str, List[Dict]]) -> str:
        """分类情报降级：分板块调用旧方法拼接"""
        blocks = []
        # AI技术动态
        ai_results = self._collect(AI_DYNAMIC_CATS, collected_data)
        ai_content = self._get_fallback_content("ai_dynamic", ai_results)
        blocks.append(f"### AI技术动态\n发现 {len(ai_results)} 条\n\n{ai_content}")
        # 网络安全动态
        cyber_results = self._collect(CYBER_DYNAMIC_CATS, collected_data)
        # 当专属类目为空时，从 ai_data_leak 补充
        if not cyber_results:
            cyber_results = self._collect(["ai_data_leak"], collected_data)
        cyber_content = self._get_fallback_content("cyber_dynamic", cyber_results)
        blocks.append(f"### 网络安全动态\n发现 {len(cyber_results)} 条\n\n{cyber_content}")
        # 政策法规动态
        policy_results = self._collect(POLICY_CATS, collected_data)
        policy_content = self._get_fallback_content("policy", policy_results)
        blocks.append(f"### 政策法规动态\n发现 {len(policy_results)} 条\n\n{policy_content}")
        # 攻击事件分析
        attack_results = self._collect(ATTACK_CATS, collected_data)
        attack_content = self._get_fallback_content("attack_analysis", attack_results)
        blocks.append(f"### 攻击事件分析\n{attack_content}")
        # 防护建议
        protection_results = self._collect(PROTECTION_CATS, collected_data)
        protection_content = self._get_fallback_content("protection", protection_results)
        blocks.append(f"### 防护建议\n{protection_content}")
        return "\n\n".join(blocks)

    def _generate_cyber_threat(self, collected_data: Dict[str, List[Dict]], llm) -> str:
        """生成网络安全威胁区：提取高危 CVE + 暗网威胁 + 在野利用情报，卡片式展示。"""
        results = self._collect(CVE_CATS, collected_data)
        threat_items = []

        # 1. 提取高危 CVE（CVSS >= 7.0 或 KEV 在野利用）
        for item in results:
            metadata = item.get("metadata", {})
            cvss = metadata.get("cvss_score", "")
            try:
                cvss_float = float(cvss) if cvss else 0
            except (ValueError, TypeError):
                cvss_float = 0
            in_kev = metadata.get("in_kev", False)
            if cvss_float >= 7.0 or in_kev:
                threat_items.append({
                    "type": "漏洞",
                    "title": metadata.get("cve_id", item.get("title", "未知漏洞")),
                    "source": "NVD/CISA KEV" if in_kev else "NVD",
                    "credibility": f"{min(cvss_float / 10 * 100, 95):.0f}%",
                    "impact": f"CVSS {cvss_float}{' | 在野利用' if in_kev else ''}",
                    "suggestion": "立即升级至安全版本" if not in_kev else "按 CISA 要求紧急处置",
                })

        # 2. 提取暗网来源条目（仅匹配 .onion 域名或明确的暗网源，避免误标 Dark Reading 等正规媒体）
        _darkweb_hints = {"dark web", "darkweb", "tor network", "onion", "ransomware leak", "breach forum"}
        for item in results:
            url = item.get("url", "")
            src_lower = item.get("source", "").lower()
            desc_lower = (item.get("description", "") or "").lower()
            is_onion = ".onion" in url
            is_dark_forum = any(h in src_lower or h in desc_lower for h in _darkweb_hints)
            if is_onion or is_dark_forum:
                title = self._clean_search_title(item.get("title", ""))
                if title:
                    threat_items.append({
                        "type": "暗网威胁",
                        "title": title,
                        "source": "暗网论坛" if is_dark_forum else "暗网来源",
                        "credibility": "63%",
                        "impact": self._clean_search_title(item.get("description", "")[:100]),
                        "suggestion": "加强监控相关资产",
                    })

        # 3. 提取带高危标签的条目
        for item in results:
            tags = item.get("metadata", {}).get("tags", [])
            if any(t in tags for t in ["高危", "在野利用", "数据泄露", "重大事件"]):
                title = self._clean_search_title(item.get("title", ""))
                if title and not any(ti["title"] == title for ti in threat_items):
                    threat_items.append({
                        "type": "安全事件",
                        "title": title,
                        "source": item.get("source", "未知来源"),
                        "credibility": f"{item.get('credibility_score', 0.5) * 100:.0f}%",
                        "impact": item.get("description", "")[:100],
                        "suggestion": "参考下方防护建议",
                    })

        if not threat_items:
            self._add_warning("网络安全威胁区", "未检测到高危威胁")
            return "本日暂未检测到高危安全威胁。建议持续关注漏洞披露与暗网动态。"

        # 构建卡片式输出
        lines = [f"发现威胁：{len(threat_items)}", f"高风险：{sum(1 for t in threat_items if '在野利用' in t.get('impact', '') or '漏洞' == t['type'])}", ""]
        for i, item in enumerate(threat_items[:8], 1):
            lines.append(f"---")
            lines.append(f"")
            lines.append(f"**{i}. [{item['type']}] {item['title']}**")
            lines.append(f"")
            lines.append(f"来源：{item['source']} | 可信度：{item['credibility']}")
            lines.append(f"影响：{item['impact']}")
            lines.append(f"建议：{item['suggestion']}")
            lines.append(f"")

        return "\n".join(lines)

    def _generate_cve_table(self, collected_data: Dict[str, List[Dict]], llm,
                            skip_cve_ids: set = None) -> str:
        """生成近日新增安全漏洞预警（CVE 表格），直接使用结构化数据。
        skip_cve_ids: TOP3 中已覆盖的 CVE 编号，跳过不重复展示。"""
        if skip_cve_ids is None:
            skip_cve_ids = set()
        results = self._collect(CVE_CATS, collected_data)
        header = "| CVE编号 | 影响产品 | 漏洞类型 | CVSS | 利用状态 | 建议措施 |\n| --- | --- | --- | --- | --- | --- |"

        # ---- 从缓存或 API 拉取 NVD / CISA KEV 结构化数据 ----
        import time
        now_ts = time.time()

        def _fetch_nvd():
            try:
                from intelnexus.core.search.sources.nvd_source import NVDSearchSource
                nvd = NVDSearchSource()
                return nvd.search_recent_critical(days=7, max_results=10)
            except Exception as e:
                logger.warning(f"NVD API 拉取失败: {e}")
                return []

        def _fetch_kev():
            try:
                from intelnexus.core.search.sources.cisa_kev_source import CISAKEVSource
                kev = CISAKEVSource()
                return kev.search("vulnerability", max_results=10)
            except Exception as e:
                logger.warning(f"CISA KEV API 拉取失败: {e}")
                return []

        # 检查缓存有效性
        with threading.Lock():
            if now_ts - _cve_api_cache["nvd"]["ts"] > _CVE_CACHE_TTL:
                _cve_api_cache["nvd"]["data"] = _fetch_nvd()
                _cve_api_cache["nvd"]["ts"] = now_ts
            if now_ts - _cve_api_cache["kev"]["ts"] > _CVE_CACHE_TTL:
                _cve_api_cache["kev"]["data"] = _fetch_kev()
                _cve_api_cache["kev"]["ts"] = now_ts
            nvd_results = _cve_api_cache["nvd"]["data"]
            kev_results = _cve_api_cache["kev"]["data"]

        # 提取 NVD 结构化数据
        nvd_data = []
        for r in nvd_results:
            metadata = r.get("metadata", {})
            if metadata.get("cve_id"):
                nvd_data.append({
                    "cve_id": metadata.get("cve_id", ""),
                    "cvss_score": metadata.get("cvss_score", ""),
                    "affected_products": metadata.get("affected_products", []),
                    "vuln_types": metadata.get("vuln_types", []),
                    "description": r.get("description", "")[:200],
                    "url": r.get("url", ""),
                })

        # 提取 CISA KEV 结构化数据
        kev_data = []
        for r in kev_results:
            metadata = r.get("metadata", {})
            if metadata.get("cve_id"):
                kev_data.append({
                    "cve_id": metadata.get("cve_id", ""),
                    "vendor": metadata.get("vendor", ""),
                    "product": metadata.get("product", ""),
                    "due_date": metadata.get("due_date", ""),
                    "required_action": metadata.get("required_action", ""),
                    "description": r.get("description", "")[:200],
                    "url": r.get("url", ""),
                })

        # 合并数据，优先使用 KEV 数据（在野利用更紧急）
        all_cves = {}
        for item in nvd_data:
            cve_id = item["cve_id"]
            all_cves[cve_id] = item

        for item in kev_data:
            cve_id = item["cve_id"]
            if cve_id in all_cves:
                # 合并 KEV 信息
                all_cves[cve_id]["in_kev"] = True
                all_cves[cve_id]["due_date"] = item.get("due_date", "")
                all_cves[cve_id]["required_action"] = item.get("required_action", "")
                all_cves[cve_id]["vendor"] = item.get("vendor", "")
                all_cves[cve_id]["product"] = item.get("product", "")
            else:
                all_cves[cve_id] = item
                all_cves[cve_id]["in_kev"] = True

        if not all_cves:
            # 从搜索结果中补充 CVE 信息
            for item in results:
                metadata = item.get("metadata", {})
                cve_id = metadata.get("cve_id", "")
                if cve_id and cve_id not in all_cves:
                    all_cves[cve_id] = {
                        "cve_id": cve_id,
                        "cvss_score": metadata.get("cvss_score", ""),
                        "affected_products": metadata.get("affected_products", []),
                        "vuln_types": metadata.get("vuln_types", []),
                        "description": item.get("description", "")[:200],
                        "url": item.get("url", ""),
                    }
            # 从标题中正则提取 CVE 编号
            if not all_cves:
                for item in results:
                    title = item.get("title", "") + " " + item.get("description", "")
                    for m in re.finditer(r'CVE-\d{4}-\d{4,}', title):
                        cve_id = m.group(0)
                        if cve_id not in all_cves:
                            all_cves[cve_id] = {
                                "cve_id": cve_id,
                                "cvss_score": "",
                                "affected_products": [],
                                "vuln_types": [],
                                "description": item.get("description", "")[:200],
                                "url": item.get("url", ""),
                            }
                    if len(all_cves) >= 10:
                        break

        if not all_cves:
            self._add_warning("近日新增安全漏洞预警", "未采集到漏洞相关情报，表格为空")
            return f"{header}\n| （暂无） | - | - | - | - | - |"

        # 排序：在野利用优先，然后按 CVSS 降序
        def _cve_sort_key(item):
            cve_id, data = item
            in_kev = data.get("in_kev", False)
            try:
                cvss = float(data.get("cvss_score", 0) or 0)
            except (ValueError, TypeError):
                cvss = 0
            return (0 if in_kev else 1, -cvss)

        sorted_cves = sorted(all_cves.items(), key=_cve_sort_key)

        # 生成表格行（跳过 TOP3 中已覆盖的 CVE）
        rows = []
        for cve_id, data in sorted_cves:
            if cve_id in skip_cve_ids:
                continue
            if len(rows) >= 10:
                break
            # 影响产品
            products = data.get("affected_products", [])
            if not products and data.get("product"):
                products = [data["product"]]
            product_str = ", ".join(products[:3]) if products else "待确认"

            # 漏洞类型
            vuln_types = data.get("vuln_types", [])
            vuln_type_str = ", ".join(vuln_types[:2]) if vuln_types else "待确认"

            # CVSS 评分
            cvss = data.get("cvss_score", "")
            if not cvss:
                cvss = "待评估"

            # 利用状态
            in_kev = data.get("in_kev", False)
            exploit_status = "🔴 在野利用" if in_kev else "暂无在野利用"

            # 建议措施（根据漏洞类型和利用状态差异化）
            if in_kev:
                action = data.get("required_action", "")
                if action:
                    suggestion = action if len(action) <= 50 else action[:47] + "…"
                else:
                    suggestion = "立即升级至安全版本"
            else:
                # 根据漏洞类型给出差异化建议
                desc_lower = (data.get("description", "") + vuln_type_str).lower()
                if any(kw in desc_lower for kw in ['rce', 'remote code', '代码执行']):
                    suggestion = "立即升级，前置WAF/IPS规则"
                elif any(kw in desc_lower for kw in ['xss', 'cross-site', '跨站']):
                    suggestion = "部署WAF，输入验证过滤"
                elif any(kw in desc_lower for kw in ['sql', '注入', 'injection']):
                    suggestion = "参数化查询，部署WAF"
                elif any(kw in desc_lower for kw in ['info', 'information', '信息泄露']):
                    suggestion = "限制访问控制，升级版本"
                else:
                    suggestion = "升级至安全版本"

            rows.append(f"| {cve_id} | {product_str} | {vuln_type_str} | {cvss} | {exploit_status} | {suggestion} |")

        if not rows:
            return f"{header}\n| （暂无） | - | - | - | - | - |"

        return header + "\n" + "\n".join(rows)

    def _generate_policy(self, collected_data: Dict[str, List[Dict]], llm) -> str:
        """生成政策法规动态（国内政策 / 国际法规 / 行业标准）"""
        results = self._collect(POLICY_CATS, collected_data)

        # 降级模式（无LLM）：按语言分离国内外内容
        if llm is None or not results:
            if not results:
                self._add_warning("政策法规动态", "未采集到相关情报数据")
                return self._get_fallback_content("policy", results)

            zh_pattern = re.compile(r'[\u4e00-\u9fff]')
            domestic = []
            international = []
            for r in results:
                title = r.get("title", "") + " " + r.get("description", "")
                if zh_pattern.search(title):
                    domestic.append(r)
                else:
                    international.append(r)

            lines = ["### 国内政策"]
            if domestic:
                for item in domestic[:3]:
                    title = self._clean_search_title(item.get("title", ""))
                    if not title:
                        continue
                    source = self._clean_source_name(item.get("source", ""), item.get("url", ""))
                    date = self._clean_date(item.get("published_at", ""))
                    lines.append(f"• [政策] {title}（来源：{source} / {date}）")
            else:
                lines.append("本日暂无相关动态。")

            lines.append("")
            lines.append("### 国际法规")
            if international:
                for item in international[:3]:
                    title = self._clean_search_title(item.get("title", ""))
                    if not title:
                        continue
                    source = self._clean_source_name(item.get("source", ""), item.get("url", ""))
                    date = self._clean_date(item.get("published_at", ""))
                    lines.append(f"• [法规] {title}（来源：{source} / {date}）")
            else:
                lines.append("本日暂无相关动态。")

            lines.append("")
            lines.append("### 行业标准")
            lines.append("本日暂无相关动态。")
            return "\n".join(lines)

        return self._run_prompt("policy", results, llm,
                                 "你是一位政策法规分析师，请生成'政策法规动态'部分。",
                                 label="政策法规动态")

    def _generate_attack_analysis(self, collected_data: Dict[str, List[Dict]], llm) -> str:
        """生成攻击事件深度分析"""
        results = self._collect(ATTACK_CATS, collected_data)
        return self._run_prompt("attack_analysis", results, llm,
                                 "你是一位网络安全事件分析师，请生成'攻击事件深度分析'部分。",
                                 label="攻击事件深度分析")

    def _generate_protection(self, collected_data: Dict[str, List[Dict]], llm) -> str:
        """生成防护建议与厂商方案"""
        results = self._collect(PROTECTION_CATS, collected_data)
        return self._run_prompt("protection", results, llm,
                                 "你是一位网络安全防护专家，请生成'防护建议与厂商方案'部分。",
                                 label="防护建议与厂商方案")

    def _find_unsourced_figures(self, result: str, source_text: str) -> list:
        """找出输出中来源文本不支持、且未标注【推断】的金额/百分比数据。

        反编造抽查：模型常把脑补的黑市估值/股价涨跌写成事实（实锤案例：
        「每条记录50-200美元→潜在价值1.875亿至7.5亿美元」「股价下跌逾12%」）。
        返回疑似编造的数据列表；空列表表示抽查通过。

        规则：
        - 提取百分比、货币金额（$xx / xx美元 / xx万元|亿）、大数值
        - 数字在来源文本中出现 → 放行
        - 所在行含【推断】标注 → 放行
        - 其余视为无来源数据
        """
        if not result or not source_text:
            return []

        # 归一化来源：去空白，便于「1.875亿」「375万」这类跨格式匹配
        src = re.sub(r"\s+", "", source_text)

        suspects = []
        for line in result.split("\n"):
            stripped = line.strip()
            if not stripped or "【推断】" in stripped:
                continue
            figures = re.findall(
                r"\d+(?:\.\d+)?(?:%|％|[美欧人民币]元|万元|亿元|亿美元)"
                r"|\$\s?\d+(?:\.\d+)?(?:\s?(?:million|billion))?",
                stripped,
            )
            for fig in figures:
                num_part = re.sub(r"[\s$%％]|million|billion", "", fig)
                num_core = re.sub(r"^(?:[美欧人民币])?|(?:万元|亿元|亿美元|元)$", "", num_part)
                if num_core and num_core not in src:
                    suspects.append(fig)
        return suspects

    def _validate_llm_output(self, result: str, prompt_name: str, source_text: str = "") -> bool:
        """校验LLM输出是否有效，避免模板占位符或垃圾内容"""
        if not result or not result.strip():
            return False

        result = result.strip()

        # 检测模板占位符（提示词中的示例格式，带方括号的占位文字）
        template_patterns = [
            "事件概述（2-3句话说明发生了什么）",
            "影响分析或技术细节（1-2句话阐述意义或影响范围）",
            "新闻标题",
            "[具体区域/规模]",
            "[具体行业]",
            "[具体损失类型和规模]",
            "[具体可执行的操作]",
            "[具体改进方案]",
            "[具体加固建议]",
            "[用搜索结果中的真实事件名称替换]",
            "[真实日期]",
            "[真实事件节点]",
            "[具体描述攻击入口]",
            "[具体描述执行的恶意操作]",
            "[具体描述如何维持权限]",
            "[具体描述内网扩散方式]",
            "[具体描述最终造成的影响]",
            "[用2-3句话概括事件背景]",
            "用2-3句话概括事件背景",
        ]
        for pattern in template_patterns:
            if pattern in result:
                logger.warning(f"LLM输出包含模板占位符，判定无效: {pattern}")
                return False

        # 检测英文标签泄漏（搜索结果格式被LLM复制）
        english_label_patterns = [
            r"(?m)^\s*URL:\s*http",
            r"(?m)^\s*Source:\s*\w",
            r"(?m)^\s*Date:\s*\d",
            r"(?m)^\s*Description:\s*\w",
            r"(?m)^No title",
            r"(?m)^No URL",
        ]
        for pattern in english_label_patterns:
            if re.search(pattern, result):
                logger.warning(f"LLM输出包含英文标签泄漏，判定无效: {pattern}")
                return False

        # 检测Markdown代码块
        if re.search(r"```[\s\S]*?```", result):
            logger.warning("LLM输出包含Markdown代码块，判定无效")
            return False

        # 检测JSON/代码结构（大括号包裹的类JSON内容）
        if re.search(r"^\s*\{[\s\S]{20,}\}\s*$", result, re.MULTILINE):
            logger.warning("LLM输出包含JSON结构，判定无效")
            return False

        # 检测连续纯英文段落（超过3行，排除CVE编号等必要英文）
        # protection 板块豁免：该板块天然引用大量英文厂商产品名/英文源，
        # 此规则误杀率过高——且失败后已有优雅降级兜底，不再倒原始转储。
        if prompt_name != "protection":
            english_streak = 0
            for line in result.split("\n"):
                stripped = line.strip()
                if not stripped or re.search(r"CVE-\d{4}-\d+", stripped):
                    english_streak = 0
                    continue
                # 判断是否为纯英文（排除中文字符、数字、标点）
                if re.match(r"^[a-zA-Z0-9\s\.\,\;\:\-\(\)\[\]\\\/\@\#\$\%\^\&\*\+\=\_\~\`\|\{\}\<\>\?\!]+$", stripped):
                    english_streak += 1
                    if english_streak >= 3:
                        logger.warning("LLM输出包含连续纯英文段落，判定无效")
                        return False
                else:
                    english_streak = 0

        # 检测占位符CVE
        if re.search(r"CVE-\d{4}-XXXX", result):
            logger.warning("LLM输出包含占位符CVE，判定无效")
            return False

        # 反编造抽查：深度分析中的金额/百分比必须来自来源文本，
        # 或所在行显式标注【推断】。防止模型把脑补的估值当事实分发。
        if prompt_name == "attack_analysis" and source_text:
            fabricated = self._find_unsourced_figures(result, source_text)
            if fabricated:
                logger.warning(
                    f"攻击事件深度分析包含来源中不存在的数据，判定疑似编造: {fabricated[:3]}"
                )
                return False

        # 检测重复内容（防止LLM输出循环）
        lines = [l.strip() for l in result.split("\n") if l.strip() and len(l.strip()) > 20]
        if len(lines) > 10:
            from collections import Counter
            line_counter = Counter(lines)
            most_common_count = line_counter.most_common(1)[0][1]
            if most_common_count > 3:
                logger.warning(f"LLM输出包含重复行出现{most_common_count}次，截断处理")
                # 截断到首次重复位置
                seen = set()
                truncated = []
                for line in lines:
                    if line in seen:
                        break
                    seen.add(line)
                    truncated.append(line)
                result = "\n".join(truncated)

        # 根据板块类型做特定校验
        if prompt_name == "top3":
            # TOP3 应至少包含3个加粗标题
            bold_matches = re.findall(r"\*\*(.+?)\*\*", result)
            if len(bold_matches) < 3:
                logger.warning(f"TOP3输出加粗标题不足3个: {len(bold_matches)}")
                return False

        elif prompt_name == "cve_table":
            # CVE表格应至少包含1行CVE数据
            cve_matches = re.findall(r"CVE-\d{4}-\d+", result)
            if len(cve_matches) < 1:
                logger.warning(f"CVE表格输出无有效CVE数据")
                return False

        elif prompt_name in ["ai_dynamic", "cyber_dynamic"]:
            # AI/网络安全动态应包含子标题
            if "###" not in result:
                logger.warning(f"{prompt_name}输出无子标题结构")
                return False

        # 检查输出是否过短
        if len(result) < 80:
            logger.warning(f"LLM输出过短({len(result)}字符)，判定无效")
            return False

        return True

    def _clean_llm_output(self, result: str) -> str:
        """后处理清洗LLM输出，移除英文标签、代码块等残留痕迹"""
        lines = result.split("\n")
        cleaned = []
        skip_code_block = False

        for line in lines:
            stripped = line.strip()

            # 跳过Markdown代码块
            if stripped.startswith("```"):
                skip_code_block = not skip_code_block
                continue
            if skip_code_block:
                continue

            # 移除英文标签行
            if re.match(r"^(URL|Source|Date|Description|Link):\s*", stripped, re.IGNORECASE):
                continue
            if re.match(r"^(链接|来源|日期|摘要)：", stripped):
                # 保留中文标签行（正常内容）
                pass

            # 移除模板占位符行
            if re.search(r"\[.*(?:具体|真实|替换|描述).*\]", stripped):
                continue

            # 移除纯数字行（可能是序号错误）
            if stripped and re.match(r"^\d+$", stripped):
                continue

            cleaned.append(line)

        # 移除连续空行（保留最多1个）
        final = []
        prev_empty = False
        for line in cleaned:
            if not line.strip():
                if not prev_empty:
                    final.append(line)
                prev_empty = True
            else:
                final.append(line)
                prev_empty = False

        return "\n".join(final).strip()

    def _get_fallback_content(self, prompt_name: str, results: List[Dict] = None) -> str:
        """统一降级输出：根据板块类型返回结构化降级内容（无需 LLM）"""
        if results is None:
            results = []
        fallback_map = {
            "top3": "本日暂无重大要闻。",
            "cve_table": (
                "| CVE编号 | 影响产品 | 漏洞类型 | CVSS | 利用状态 | 建议措施 |\n"
                "| --- | --- | --- | --- | --- | --- |\n"
                "| （暂无） | - | - | - | - | - |"
            ),
            "ai_dynamic": self._fallback_subsections(
                ["模型与技术", "应用与落地", "产业与市场"], results, None),
            "cyber_dynamic": self._fallback_subsections(
                ["漏洞与威胁", "攻击事件"], results, None),
            "policy": self._fallback_subsections(
                ["国内政策", "国际法规", "行业标准"], results, None),
            "attack_analysis": "本日暂无重大安全事件需要深度分析。",
            # protection 不倒原始条目：抓取器原文是英文粘连转储，直接展示
            # 等于把垃圾发给订阅者。宁可明确告知「本日无可整理内容」。
            "protection": (
                "### 通用防护建议\n本日暂无可整理的防护建议；建议参考上方"
                "漏洞预警表格中的处置措施。\n\n### 厂商解决方案\n本日暂无相关厂商方案。"
            ),
            "insight": (
                "1. **关注AI与网络安全动态**\n"
                "   本日采集到若干公开信息，建议持续跟踪AI技术进展与网络安全威胁。\n\n"
                "   **建议：** 保持对AI新技术的关注，及时评估潜在安全影响。\n\n"
                "2. **加强安全防护**\n"
                "   AI相关安全事件与漏洞披露频繁，需加强安全防护。\n\n"
                "   **建议：** 定期检查系统安全性，及时更新防护措施。\n\n"
                "3. **跟踪合规要求**\n"
                "   各国AI与网络安全法规陆续出台，企业需关注合规。\n\n"
                "   **建议：** 跟踪相关政策动态，确保业务合规。"
            ),
            "links": "暂无重要链接。",
            "category_intel": (
                "### AI技术动态\n发现 0 条\n本日暂无相关动态。\n\n"
                "### 网络安全动态\n发现 0 条\n本日暂无相关动态。\n\n"
                "### 政策法规动态\n发现 0 条\n本日暂无相关动态。\n\n"
                "### 攻击事件分析\n本日暂无重大安全事件需要深度分析。\n\n"
                "### 防护建议\n本日暂无可整理的防护建议。"
            ),
            "cyber_threat": "本日暂未检测到高危安全威胁。建议持续关注漏洞披露与暗网动态。",
        }
        return fallback_map.get(prompt_name, "本日暂无相关动态。")

    def _run_prompt(self, prompt_name: str, results: List[Dict], llm, system_desc: str, label: str = None) -> str:
        """通用：调用提示词生成板块内容"""
        label = label or prompt_name

        # ---- 前置校验：数据为空或 LLM 不可用时直接降级 ----
        if not results:
            self._add_warning(label, "无可用数据，使用降级内容")
            return self._get_fallback_content(prompt_name, results)
        if llm is None:
            self._add_warning(label, "LLM 不可用，使用降级内容")
            return self._get_fallback_content(prompt_name, results)

        try:
            # 使用配置中的max_results_for_sections参数
            max_results = BRIEFING_CONFIG["search"].get("max_results_for_sections", 15)
            used_results = results[:max_results]
            search_summary = self._format_results_for_prompt(used_results)
            prompt = get_prompt(prompt_name, search_results=search_summary,
                                kb_context=self._kb_context)

            from langchain_core.prompts import ChatPromptTemplate
            from langchain_core.output_parsers import StrOutputParser

            prompt_template = ChatPromptTemplate(
                [("system", system_desc), ("user", "{prompt}")]
            )
            chain = prompt_template | llm | StrOutputParser()

            result = chain.invoke({"prompt": prompt})

            # 校验LLM输出（attack_analysis 附带来源文本做反编造抽查）
            source_text = search_summary if prompt_name == "attack_analysis" else ""
            if not self._validate_llm_output(result, prompt_name, source_text=source_text):
                # 输出过短时自动重试一次：追加明确字数要求再调 LLM
                if len(result) < 80:
                    logger.info(f"{label}: LLM输出过短({len(result)}字符)，追加字数要求重试")
                    retry_prompt = prompt + (
                        "\n\n【重要补充要求】你的上一次输出过短（不足80字），不符合情报简报的质量标准。"
                        "请重新生成，确保：\n"
                        "1. 每个有内容的子类别至少包含 2 条完整条目\n"
                        "2. 每条事件描述不少于 40 字，包含具体细节\n"
                        "3. 整体输出不少于 200 字\n"
                        "请基于搜索结果中的事实重新生成完整内容。"
                    )
                    result = chain.invoke({"prompt": retry_prompt})
                    if not self._validate_llm_output(result, prompt_name, source_text=source_text):
                        logger.warning(f"{label}: 重试后LLM输出仍校验失败，回退到降级模式")
                        self._add_warning(label, "LLM输出校验失败，使用降级内容")
                        return self._get_fallback_content(prompt_name, results)
                else:
                    logger.warning(f"{label}: LLM输出校验失败，回退到降级模式")
                    self._add_warning(label, "LLM输出校验失败，使用降级内容")
                    return self._get_fallback_content(prompt_name, results)

            # 后处理清洗
            result = self._clean_llm_output(result)
            return result
        except Exception as e:
            logger.error(f"Error generating {prompt_name}: {e}")
            self._add_warning(label, f"生成异常：{type(e).__name__}: {str(e)[:200]}")
            return self._get_fallback_content(prompt_name, results)

    @staticmethod
    def _clean_search_title(title: str) -> str:
        """清洗搜索结果标题：移除URL、日期片段、搜索引擎残留文本、RSS CDATA 标签"""
        if not title:
            return "未知标题"
        t = title.strip()
        # 移除 RSS CDATA 标签（<![CDATA[...]]> 及其残留片段）
        t = re.sub(r'<!\[CDATA\[(.*?)\]>', r'\1', t, flags=re.DOTALL)
        t = re.sub(r'\]\]>', '', t)
        t = re.sub(r'<!\[CDATA\[', '', t)
        # 移除 XML/HTML 标签残留
        t = re.sub(r'<[^>]+>', '', t)
        # 移除 .onion URL
        if ".onion" in t:
            return ""
        # 移除完整URL（含路径）
        t = re.sub(r'https?://\S+', '', t)
        t = re.sub(r'\S+\.com\S*', '', t)
        t = re.sub(r'\S+\.org\S*', '', t)
        t = re.sub(r'\S+\.gov\S*', '', t)
        t = re.sub(r'\S+\.edu\S*', '', t)
        # 移除日期时间片段
        t = re.sub(r'\b\d{1,2}\s+(hours?|days?|minutes?|months?)\s+ago\b', '', t, flags=re.IGNORECASE)
        t = re.sub(r'\b(Mon|Tue|Wed|Thu|Fri|Sat|Sun),?\s+\d{1,2}\s+\w+\s+\d{4}\s+\d{2}:\d{2}:\d{2}\s+\w+\b', '', t)
        t = re.sub(r'\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+\d{1,2},?\s*\d{4}\b', '', t)
        t = re.sub(r'\b\d{4}年\d{1,2}月\d{1,2}日\b', '', t)
        # 移除搜索引擎UI文案残留
        t = re.sub(r'Add\s+\w+\s+as\s+a\s+preferred\s+source.*', '', t, flags=re.IGNORECASE)
        t = re.sub(r'Show\s+HN:\s*', '', t)
        # 移除多余的 > 符号和路径分隔符
        t = re.sub(r'›', ' ', t)
        t = re.sub(r'\s+', ' ', t).strip()
        # 移除首尾标点
        t = t.strip(' .·|:-')
        return t if t else ""

    @staticmethod
    def _clean_source_name(source: str, url: str = "") -> str:
        """清洗来源名称：从URL提取域名或规范化来源名"""
        # 如果来源是搜索引擎，尝试从URL提取实际来源。
        # 用包含匹配而非精确匹配：实际数据里是「Bing News」「DuckDuckGo」
        # 等变体，旧实现只认「Bing」导致搜索引擎名直接漏到署名位。
        search_engine_hints = ('bing', 'google', 'yahoo', 'duckduckgo', 'baidu', 'yandex')
        if url and any(h in (source or "").lower() for h in search_engine_hints):
            try:
                from urllib.parse import urlparse
                parsed = urlparse(url)
                domain = parsed.netloc.lower()
                if domain.startswith('www.'):
                    domain = domain[4:]
                # 取主域名
                parts = domain.split('.')
                if len(parts) >= 2:
                    return parts[-2].capitalize()
            except Exception:
                pass
        # 清洗来源名称中的URL残留
        if source:
            cleaned = re.sub(r'https?://\S+', '', source).strip()
            cleaned = re.sub(r'\s+', ' ', cleaned).strip(' .·|:-')
            if cleaned:
                return cleaned
        return source or "未知来源"

    @staticmethod
    def _clean_date(date_str: str) -> str:
        """清洗日期：标准化为 YYYY-MM-DD 格式"""
        if not date_str:
            return datetime.now().strftime("%Y-%m-%d")
        # 移除时间部分
        d = date_str.strip()
        # 处理 ISO 格式
        if 'T' in d:
            d = d.split('T')[0]
        # 处理 "Mon, 17 Jun 2026 02:21:00 GMT" 格式
        m = re.match(r'(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun),?\s+(\d{1,2})\s+(\w{3})\s+(\d{4})', d)
        if m:
            from datetime import datetime as dt
            try:
                parsed = dt.strptime(f"{m.group(1)} {m.group(2)} {m.group(3)}", "%d %b %Y")
                return parsed.strftime("%Y-%m-%d")
            except ValueError:
                pass
        # 处理 "Aug 13,2026" 或 "Aug 13, 2026" 格式
        m = re.match(r'(\w{3})\s+(\d{1,2}),?\s*(\d{4})', d)
        if m:
            from datetime import datetime as dt
            try:
                parsed = dt.strptime(f"{m.group(1)} {m.group(2)} {m.group(3)}", "%b %d %Y")
                return parsed.strftime("%Y-%m-%d")
            except ValueError:
                pass
        # 已经是 YYYY-MM-DD 格式
        if re.match(r'\d{4}-\d{2}-\d{2}', d):
            return d[:10]
        # 无法解析，返回原值截断
        return d[:10] if len(d) >= 10 else d

    def _fallback_subsections(self, subsections: List[str], results: List[Dict], llm) -> str:
        """无 LLM 时的降级：输出子板块结构并填入清洗后的条目"""
        if not results:
            return "\n".join(f"### {s}\n本日暂无相关动态。" for s in subsections)

        # 过滤 .onion 链接
        filtered = [r for r in results if not (r.get("url", "") or r.get("link", "")).endswith(".onion")]
        if not filtered:
            filtered = results

        chunks = [filtered[i::len(subsections)] for i in range(len(subsections))]
        blocks = []
        for sub, items in zip(subsections, chunks):
            lines = [f"### {sub}"]
            for item in items[:4]:
                metadata = item.get("metadata", {})
                # 清洗标题
                title = self._clean_search_title(item.get("title", ""))
                if not title:
                    continue  # 跳过.onion或无效条目
                # 清洗来源和日期
                raw_url = item.get("url", "") or item.get("link", "")
                source = self._clean_source_name(item.get("source", "未知来源"), raw_url)
                date = self._clean_date(item.get("published_at", ""))
                description = item.get("description", "")[:150]
                # 清洗描述中的URL和搜索引擎残留
                if description:
                    description = re.sub(r'https?://\S+', '', description)
                    description = re.sub(r'\s+', ' ', description).strip()

                # 增强降级展示：提取结构化字段
                extra_info = []
                if metadata.get("cve_id"):
                    extra_info.append(f"**CVE**: {metadata['cve_id']}")
                if metadata.get("cvss_score"):
                    extra_info.append(f"**CVSS**: {metadata['cvss_score']}")
                if metadata.get("threat_type"):
                    extra_info.append(f"**类型**: {metadata['threat_type']}")
                if metadata.get("tags"):
                    tags = metadata["tags"][:3]
                    extra_info.append(f"**标签**: {', '.join(tags)}")

                # 构建条目
                entry = f"• **{title}**"
                if description:
                    entry += f"\n  {description}"
                if extra_info:
                    entry += "\n  " + " | ".join(extra_info)
                entry += f"\n  （来源：{source} / {date}）"
                lines.append(entry)
            # 如果该子板块无有效条目
            if len(lines) == 1:
                lines.append("本日暂无相关动态。")
            blocks.append("\n".join(lines))
        return "\n\n".join(blocks)

    def _generate_summary(self, contents: Dict[str, str], collected_data: Dict[str, List[Dict]]) -> str:
        """生成今日核心摘要：星级分布 + 今日重点 3 条"""
        # 统计星级分布（基于 credibility_score + topic_relevance）
        all_items = []
        for items in collected_data.values():
            all_items.extend(items)

        high_attention = 0  # ★★★★★
        important = 0       # ★★★★
        normal = 0          # ★★★
        for item in all_items:
            cred = item.get("credibility_score", 0.5)
            rel = _topic_relevance(item.get("title", ""), item.get("description", ""))
            score = cred * 0.6 + rel * 0.4
            if score >= 0.7:
                high_attention += 1
            elif score >= 0.4:
                important += 1
            else:
                normal += 1

        total = len(all_items)
        lines = [
            f"今日共发现：**{total} 条**新增情报",
            "",
            f"★★★★★ 高关注：**{high_attention} 条**",
            f"★★★★ 重要：**{important} 条**",
            f"★★★ 普通：**{normal} 条**",
            "",
            "今日重点：",
        ]

        # 从 TOP3 提取重点事件
        top3 = contents.get("top3", "")
        if top3:
            titles = re.findall(r'\*\*(.+?)\*\*', top3)
            focus_count = 0
            for t in titles:
                if t and len(t) > 5 and not t.startswith("事件类型") and not t.startswith("重要程度") \
                        and not t.startswith("为什么关注") and not t.startswith("影响范围"):
                    focus_count += 1
                    lines.append(f"{focus_count}. {t}")
                    if focus_count >= 3:
                        break

        # 从威胁区提取高危 CVE
        cyber_threat = contents.get("cyber_threat", "")
        if cyber_threat:
            kev_cves = re.findall(r'(CVE-\d{4}-\d+).*?在野利用', cyber_threat)
            for c in kev_cves[:2]:
                lines.append(f"- ⚠ {c}：已发现在野利用，需立即处置")

        # 从趋势研判提取核心观点
        insights = contents.get("insights", "")
        if insights:
            insight_titles = re.findall(r'\*\*(.+?)\*\*', insights)
            for t in insight_titles[:2]:
                if t and len(t) > 5:
                    lines.append(f"- ▸ {t}")

        if len(lines) <= 7:
            lines.append("本日暂无特别需要关注的要点。")

        return "\n".join(lines)

    def _generate_insights(self, collected_data: Dict[str, List[Dict]], llm) -> str:
        """生成趋势研判与防护建议"""
        highlights = []
        for category, results in collected_data.items():
            cat_name = _category_name(category)
            if results:
                highlights.append(f"{cat_name}: {len(results)}条信息")

        if not highlights:
            self._add_warning("趋势研判与防护建议", "数据不足，未能生成趋势研判")
            return "本日暂无足够数据生成趋势分析。"

        today_highlights = "\n".join(highlights)

        if llm is None:
            self._add_warning("趋势研判与防护建议", "LLM 不可用，使用默认趋势研判")
            return self._get_fallback_content("insight")

        try:
            prompt = get_prompt("insight", today_highlights=today_highlights,
                                kb_context=self._kb_context)

            from langchain_core.prompts import ChatPromptTemplate
            from langchain_core.output_parsers import StrOutputParser

            system_prompt = "你是一位AI与网络安全风险分析师。请根据今日动态生成3条趋势研判与防护建议。"
            prompt_template = ChatPromptTemplate(
                [("system", system_prompt), ("user", "{prompt}")]
            )
            chain = prompt_template | llm | StrOutputParser()

            result = chain.invoke({"prompt": prompt})
            if not result or not result.strip():
                self._add_warning("趋势研判与防护建议", "LLM 返回空结果，使用降级内容")
                return self._get_fallback_content("insight")
            return result
        except Exception as e:
            logger.error(f"Error generating insights: {e}")
            self._add_warning("趋势研判与防护建议", f"生成异常：{type(e).__name__}: {str(e)[:200]}")
            return self._get_fallback_content("insight")

    def _generate_links(self, collected_data: Dict[str, List[Dict]], llm=None) -> str:
        """生成重要链接部分"""
        links = []
        seen_urls = set()

        for results in collected_data.values():
            for item in results[:3]:
                url = self._clean_url(item.get("url", ""))
                # 过滤 .onion 和重定向URL
                if not url or ".onion" in url:
                    continue
                if "r.search.yahoo.com" in url:
                    # 尝试从Yahoo重定向URL中提取实际目标URL
                    ru_match = re.search(r'RU=([^/]+)', url)
                    if ru_match:
                        from urllib.parse import unquote
                        actual_url = unquote(ru_match.group(1))
                        if actual_url.startswith("http"):
                            url = actual_url
                if url in seen_urls:
                    continue
                # 清洗标题
                title = self._clean_search_title(item.get("title", ""))
                if not title:
                    # 从URL提取域名作为标题
                    try:
                        from urllib.parse import urlparse
                        parsed = urlparse(url)
                        title = parsed.netloc.replace("www.", "")
                    except Exception:
                        title = url[:50]
                if len(title) > 60:
                    title = title[:57] + "..."
                seen_urls.add(url)
                links.append(f"• {title}: {url}")

        if not links:
            return "暂无重要链接。"

        return "\n".join(links[:10])

    def _generate_delta(self, collected_data: Dict[str, List[Dict]], llm=None) -> str:
        """生成增量感知：对比上一期简报，输出新增/消失条目。"""
        try:
            from intelnexus.topics.diff import compute_delta
            delta_content = compute_delta(collected_data)
            # 移除板块标题（由模板负责渲染）
            if delta_content.startswith("## 本期增量速览"):
                lines = delta_content.split("\n")
                start_idx = 0
                for i, line in enumerate(lines):
                    if line.startswith("##"):
                        start_idx = i + 1
                        while start_idx < len(lines) and not lines[start_idx].strip():
                            start_idx += 1
                        break
                delta_content = "\n".join(lines[start_idx:]) if start_idx < len(lines) else ""
            # 过滤百度跳转链接（baidu.com/link?url=... 无法识别实际内容，无信息价值）
            delta_content = re.sub(
                r'\s*-\s*\[.*?\]\(https?://(?:www\.)?baidu\.com/link\?url=[^\)]+\)\s*\n?',
                '\n', delta_content
            )
            delta_content = re.sub(
                r'\s*https?://(?:www\.)?baidu\.com/link\?url=\S+\s*\n?',
                '\n', delta_content
            )
            return delta_content
        except Exception as e:
            logger.warning(f"增量感知生成失败，降级跳过: {e}")
            return ""

    def _build_knowledge_graph(self, collected_data: Dict[str, List[Dict]]) -> str:
        """生成本期实体关系图谱 HTML（复用搜索的 IntelligenceGraph）。

        以各条目的 content/description 作为近似全文输入；无可用数据或无
        spaCy/pyvis 环境时降级返回空串。
        """
        try:
            from intelnexus.analysis.intelligence_graph import (
                EntityExtractor, IntelligenceGraph
            )
            from datetime import datetime, timedelta

            scraped = {}
            for items in collected_data.values():
                for it in items:
                    url = it.get("url") or it.get("link", "")
                    text = it.get("content") or it.get("description", "")
                    if url and text and len(text) >= 50:
                        scraped[url] = text
            if not scraped:
                return ""

            extractor = EntityExtractor()
            kg_raw = extractor.extract(scraped)
            if not kg_raw.get("entities"):
                return ""

            kg = IntelligenceGraph()
            kg.build(kg_raw["entities"], kg_raw["relations"])
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            out_path = os.path.join("data", "briefings", f"kg_{timestamp}.html")
            os.makedirs(os.path.dirname(out_path), exist_ok=True)
            saved = kg.export_html(out_path)
            return saved or ""
        except Exception as e:
            logger.warning(f"知识图谱生成失败，降级跳过: {e}")
            return ""

    def _build_overview(self, collected_data: Dict[str, List[Dict]]) -> str:
        """程序化生成简报概览仪表盘：覆盖范围/数据来源/新增情报数/重大事件数/风险等级"""
        # 覆盖范围：从 categories 提取
        cat_names = []
        for cat_id in collected_data:
            name = _category_name(cat_id)
            if name not in cat_names:
                cat_names.append(name)
        coverage = "、".join(cat_names) if cat_names else "全部类目"

        # 数据来源：从 source 字段提取
        sources = set()
        total_items = 0
        high_risk_count = 0
        for cat_id, items in collected_data.items():
            for item in items:
                total_items += 1
                source = item.get("source", "")
                url = item.get("url", "")
                if ".onion" in url or "dark" in source.lower():
                    sources.add("Dark Web")
                elif "news" in source.lower() or "news" in url.lower():
                    sources.add("News")
                else:
                    sources.add("Web")
                # 统计重大事件（CVSS >= 9.0 或紧急程度 🔴）
                metadata = item.get("metadata", {})
                try:
                    cvss = float(metadata.get("cvss_score", 0) or 0)
                except (ValueError, TypeError):
                    cvss = 0
                if cvss >= 9.0 or metadata.get("in_kev", False):
                    high_risk_count += 1

        source_str = "、".join(sorted(sources)) if sources else "Web"

        # 风险等级判定（Markdown 输出用纯文本符号，避免 SVG 泄露）
        if high_risk_count >= 3:
            risk_level = "🔴 高"
        elif high_risk_count >= 1:
            risk_level = "🟡 中等"
        else:
            risk_level = "🟢 低"

        lines = [
            f"**覆盖范围：** {coverage}",
            f"**数据来源：** {source_str}",
            f"**本期新增情报：** {total_items} 条",
            f"**重大事件：** {high_risk_count} 条",
            f"**风险等级：** {risk_level}",
        ]
        return "\n".join(lines)

    def _build_risk_alert(self, collected_data: Dict[str, List[Dict]], top3_content: str = "") -> str:
        """程序化生成风险提醒：从 TOP3 + CVE 高危项 + 网安动态中提取紧急事件"""
        alerts = []

        # 1. 从 TOP3 中提取紧急事件
        if top3_content:
            urgent_blocks = re.findall(r'(?:\U0001f534).*?(?=\\n\\n|\\Z)', top3_content, re.DOTALL)
            if urgent_blocks:
                titles = re.findall(r'\*\*(.+?)\*\*', top3_content)
                for title in titles[:3]:
                    if title and len(title) > 5:
                        alerts.append({
                            "level": "⚠️ 高风险",
                            "event": title,
                            "risk": "该事件已被标记为紧急，需立即关注",
                            "action": "评估影响范围，启动应急响应流程",
                        })

        # 2. 从 CVE 中提取 CVSS >= 9.0 或在野利用的漏洞
        all_items = self._collect(CVE_CATS, collected_data)
        for item in all_items:
            metadata = item.get("metadata", {})
            cve_id = metadata.get("cve_id", "")
            cvss = metadata.get("cvss_score", "")
            in_kev = metadata.get("in_kev", False)
            try:
                cvss_float = float(cvss) if cvss else 0
            except (ValueError, TypeError):
                cvss_float = 0
            if cvss_float >= 9.0 or in_kev:
                alerts.append({
                    "level": "⚠️ 高风险",
                    "event": f"{cve_id}（CVSS {cvss_float}{' | 在野利用' if in_kev else ''}）",
                    "risk": "高危漏洞，可能导致远程代码执行或大规模影响",
                    "action": "立即升级至安全版本，前置 WAF/IPS 规则",
                })

        # 3. 从网安动态中提取 [高危]/[在野利用]/[数据泄露] 标签条目
        cyber_items = self._collect(CYBER_DYNAMIC_CATS, collected_data)
        for item in cyber_items:
            tags = item.get("metadata", {}).get("tags", [])
            if any(t in tags for t in ["高危", "在野利用", "数据泄露"]):
                title = self._clean_search_title(item.get("title", ""))
                if title:
                    alerts.append({
                        "level": "⚠️ 重要",
                        "event": title,
                        "risk": "涉及高危安全事件，需持续关注",
                        "action": "检查相关资产暴露面，加强监控",
                    })

        # 4. 基于采集量的风险提示：某类目条目超过 50 条表明该议题热度异常升高
        for cat_id, items in collected_data.items():
            if len(items) >= 50:
                cat_name = _category_name(cat_id)
                alerts.append({
                    "level": "⚠️ 关注",
                    "event": f"「{cat_name}」本期采集到 {len(items)} 条情报，热度显著升高",
                    "risk": "该议题热度远超平均水平，可能反映重大事件或政策变动",
                    "action": "建议重点关注该领域后续动态，评估潜在影响",
                })

        if not alerts:
            return "本日暂无需要特别关注的风险提醒。建议保持常规安全防护措施。"

        # 去重（按 event 字段）
        seen_events = set()
        unique_alerts = []
        for alert in alerts:
            if alert["event"] not in seen_events:
                seen_events.add(alert["event"])
                unique_alerts.append(alert)

        lines = []
        for alert in unique_alerts[:5]:
            lines.append(f"**{alert['level']}**")
            lines.append(f"事件：{alert['event']}")
            lines.append(f"风险：{alert['risk']}")
            lines.append(f"建议：{alert['action']}")
            lines.append("")

        return "\n".join(lines)

    def _build_topic_recommendation(self, collected_data: Dict[str, List[Dict]]) -> str:
        """程序化生成推荐关注 Topic：基于用户行为 + 本期采集数据推荐新关注点

        统计口径与 _build_overview() 统一：直接使用 collected_data 中各 category 的条目数，
        而非关键词匹配（后者会显著低估实际条目数，导致与概览数字冲突）。
        """
        try:
            # 读取用户行为数据
            import json
            user_behavior_path = os.path.join("data", "user_behavior.json")
            user_keywords = set()
            if os.path.exists(user_behavior_path):
                with open(user_behavior_path, "r", encoding="utf-8") as f:
                    behavior = json.load(f)
                searches = behavior.get("searches", [])
                for s in searches[-20:]:  # 最近 20 条搜索
                    query = s.get("query", "") if isinstance(s, dict) else str(s)
                    user_keywords.update(query.split())

            # 直接使用各 category 的条目数（与概览仪表盘统计口径一致）
            topic_freq = {}
            for cat_id, items in collected_data.items():
                if items:
                    topic_freq[cat_id] = len(items)

            if not topic_freq and not user_keywords:
                return "暂无推荐。系统将根据您的搜索行为自动推荐关注点。"

            # 找出本期热度最高的 Topic（按实际采集条目数排序）
            sorted_topics = sorted(topic_freq.items(), key=lambda x: x[1], reverse=True)
            lines = []
            for cat_id, count in sorted_topics[:3]:
                cat_name = _category_name(cat_id)
                lines.append(f"**建议关注：** {cat_name}")
                lines.append(f"原因：本期采集到 {count} 条相关情报")
                lines.append("")

            if not lines:
                return "暂无新增推荐关注。您已覆盖主要关注点。"

            return "根据近期搜索行为与本期采集数据：\n\n" + "\n".join(lines)
        except Exception as e:
            logger.warning(f"推荐关注 Topic 生成失败: {e}")
            return "暂无推荐。系统将根据您的搜索行为自动推荐关注点。"

    # 低质量域名黑名单：AI工具导航站、问答社区等不应出现在情报简报中
    _LOW_QUALITY_DOMAINS = {
        'ai-bot.cn', 'aigc.cn', 'aigcdaily.cn', 'tool.lu',
        'zhihu.com', 'www.zhihu.com',
        'baidu.com', 'www.baidu.com',
        'toutiao.com', 'www.toutiao.com',
    }

    def _format_results_for_prompt(self, results: List[Dict]) -> str:
        """将搜索结果格式化为提示词可用的格式（过滤低质量来源）"""
        formatted = []
        skipped = 0
        for i, r in enumerate(results, 1):
            url = r.get("url", "")
            # 过滤低质量域名（工具导航站、问答社区等）
            domain = re.sub(r'^https?://(www\.)?', '', url).split('/')[0].lower()
            if domain in self._LOW_QUALITY_DOMAINS:
                skipped += 1
                continue
            title = r.get("title", "无标题")
            source = r.get("source", "未知来源")
            date = r.get("published_at", "未知日期")
            desc = r.get("description", r.get("content", ""))[:200]

            formatted.append(f"{i}. {title}")
            if url:
                formatted.append(f"   链接：{url}")
            formatted.append(f"   来源：{source}")
            formatted.append(f"   日期：{date}")
            formatted.append(f"   摘要：{desc}")
            formatted.append("")

        return "\n".join(formatted)
