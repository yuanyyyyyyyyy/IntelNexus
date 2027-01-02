"""
AI 简报生成流水线（公共执行器）
============================
将「采集 → 生成 → 保存历史 → 推送」收拢为单一入口，供三处 UI 按钮复用。

设计目标（对应改进计划 P1-P10）：
- 消除三处重复逻辑（P1）
- 全链路进度反馈（P2）：on_progress(stage, message, percent)
- 采集并行化复用 collector.collect_all_categories（P3）
- 模型由 UI 传入（P4）
- 默认采集全部 6 个类目（P5）
- 错误隔离：单板块失败不影响整体，收集 warnings（P6）
- 推送可关闭（P7）
- 可选类目（P8 简化版）
- 返回结果统计供 UI 展示（P9）
"""

import time
from typing import Callable, List, Optional

from intelnexus.briefing.config import BRIEFING_CONFIG
from intelnexus.briefing.collector import AIBriefingCollector
from intelnexus.briefing.analyzer import AIBriefingAnalyzer
from intelnexus.briefing.notifier import AIBriefingNotifier
from intelnexus.core.logger import get_logger

logger = get_logger(__name__)

# 进度回调签名：(stage: str, message: str, percent: Optional[float]) -> None
ProgressCallback = Callable[[str, str, Optional[float]], None]


def _noop_progress(stage: str, message: str, percent: Optional[float] = None):
    logger.info(f"[pipeline:{stage}] {message}")


def run_briefing_pipeline(
    model: str,
    categories: Optional[List[str]] = None,
    push_enabled: bool = True,
    org_name: Optional[str] = None,
    email_config: Optional[dict] = None,
    on_progress: ProgressCallback = _noop_progress,
    llm_instance=None,
    collector: Optional[AIBriefingCollector] = None,
) -> dict:
    """
    生成一份简报并（可选）推送。

    Args:
        model: LLM 模型名（如 "qwen2.5:7b"），由 UI 选择后传入；
            与 llm_instance 二选一——定时调度器传入已解析好的实例时置 None
        categories: 本次采集的分类 ID 列表；None 表示全部 WATCH_CATEGORIES
        push_enabled: 是否推送订阅者
        org_name: 组织名称（覆盖配置）
        email_config: 邮件推送配置（用于 email 渠道）
        on_progress: 进度回调 (stage, message, percent)
        llm_instance: 调用方已构建的 LLM 实例（定时链路注入），优先于 model
        collector: 复用调用方的采集器实例（可选）

    Returns:
        dict: {
            "md": 简报 markdown,
            "html": 邮件 HTML 版本（可能为 None）,
            "warnings": [警告文本列表],
            "collected_counts": {cat_id: 条数},
            "pushed": 成功推送人数,
            "elapsed": 耗时(秒, 浮点),
            "categories": [实际采集的分类],
            "kb_hits": [检索命中并注入 prompt 的知识库条目摘要],
        }
    """
    start = time.time()
    # 邮件配置：调用方传入优先，否则回退到统一持久化来源（文件+环境变量合并）
    if email_config is None:
        from intelnexus.config.email_settings import get_active_email_config
        email_config = get_active_email_config() or {}

    # ---- 1. 采集（并行）----
    on_progress("collect_start", "开始采集情报数据...", 0.0)
    collector = collector or AIBriefingCollector()
    all_collected = collector.collect_all_categories()

    if categories:
        all_collected = {k: v for k, v in all_collected.items() if k in categories}

    collected_counts = {k: len(v) for k, v in all_collected.items()}
    total_items = sum(collected_counts.values())
    on_progress(
        "collect_done",
        f"采集完成：{len(all_collected)} 个类目，共 {total_items} 条情报",
        0.4,
    )

    # ---- 2. 生成 ----
    on_progress("generate_start", "开始生成简报...", 0.4)
    llm = None
    if llm_instance is not None:
        # 定时链路：模型解析与状态上报由调度器负责，这里只接收实例
        llm = llm_instance
    elif model:
        try:
            from intelnexus.core.llm.core import get_llm
            llm = get_llm(model)
        except Exception as e:
            logger.warning(f"Failed to load LLM '{model}': {e}; 将以降级模式生成。")
            on_progress("llm_error", f"LLM 加载失败，将以降级模式生成: {type(e).__name__}: {str(e)[:100]}", 0.4)
    else:
        on_progress("llm_skipped", "未指定 LLM 模型，将以降级模式生成", 0.4)

    analyzer = AIBriefingAnalyzer(llm=llm)
    md, warnings = analyzer.generate_briefing(
        all_collected,
        organization_name=org_name,
        with_warnings=True,
        on_progress=on_progress,
    )

    # ---- 2.1 伪列表规范化（2026-12-18）：LLM 输出的 `•` 条目行不是合法
    # markdown 列表，渲染时会被合并成一个密集段落；落盘/导 HTML 前统一
    # 转成 `- ` 标准列表项（后续 trace/annotate/HTML 全部基于规范化文本）----
    try:
        from intelnexus.briefing.md_normalize import normalize_bullets
        md = normalize_bullets(md)
    except Exception as e:
        logger.warning(f"normalize_bullets failed (degraded): {type(e).__name__}: {e}")

    # ---- 2.5 生成 HTML 版本（用于邮件推送）----
    briefing_html = None
    try:
        from intelnexus.briefing.templates import render_email_html, markdown_to_html_sections
        from intelnexus.briefing.analyzer import format_briefing_date
        org_cfg = dict(BRIEFING_CONFIG["organization"])
        generated_date = format_briefing_date()
        sections = markdown_to_html_sections(md)
        briefing_html = render_email_html(
            generated_date=generated_date,
            organization=org_cfg,
            **sections
        )
    except Exception as e:
        logger.warning(f"Could not generate HTML for email: {e}")

    # ---- 2.5 证据链追踪与角标标注（与搜索报告同口径，失败降级不阻塞）----
    # 标注版 md（md_annotated）只进 UI/历史；返回值中的 "md" 保持原始文本
    # ——邮件 html 与推送（scheduler/briefing_runner 消费 "md"）里的 <sup>
    # 会以字面出现，推送链路也不允许被追踪环节的异常波及。
    evidence_data = None
    md_annotated = md
    try:
        scraped = _extract_scraped(all_collected)
        if scraped:
            from intelnexus.analysis.evidence_tracer import EvidenceTracer
            from intelnexus.analysis.evidence_annotator import annotate_report
            evidence_data = EvidenceTracer().trace(md, scraped)
            if evidence_data and evidence_data.get("claims"):
                md_annotated = annotate_report(md, evidence_data)
    except Exception as e:
        logger.warning(
            f"Briefing evidence trace failed (degraded): {type(e).__name__}: {e}")

    # ---- 3. 保存历史 + 条目数据（反向飞轮：供取证快速入口）----
    on_progress("save", "保存简报历史...", 0.95)
    from intelnexus.config.briefing_history import get_briefing_history
    history = get_briefing_history()
    filename = history.save_briefing(
        markdown_content=md_annotated,
        html_content=briefing_html,
        organization_name=org_name or BRIEFING_CONFIG["organization"].get("name", ""),
        categories=list(all_collected.keys()),
    )

    # 保存证据链数据（claim→evidence 映射，供预览角标锚点联动）；失败不影响主流程
    if evidence_data and evidence_data.get("claims"):
        try:
            history.save_briefing_evidence(filename, evidence_data)
        except Exception as e:
            logger.warning(f"Save briefing evidence failed: {e}")

    # 保存条目数据（含可信度评分），供简报预览中「一键取证」
    on_progress("save_entries", "保存条目数据...", 0.96)
    entries_data = _build_briefing_entries(all_collected)
    history.save_briefing_data(filename, entries_data)

    # 简报落盘成功：失效运行指标缓存，保证状态栏/首页今日计数立即可见
    # （延迟导入 + 失败静默，不影响简报主流程与返回值）
    try:
        from intelnexus.ui.status_metrics import invalidate_status_metrics
        invalidate_status_metrics()
    except Exception:
        pass

    # ---- 4. 推送 ----
    # 手动生成时推送给所有订阅者（不限制 schedule.enabled）；
    # schedule.enabled 仅影响定时自动推送，不影响手动触发。
    pushed = 0
    if push_enabled:
        on_progress("push", "推送订阅者...", 0.97)
        from intelnexus.config.subscriptions import get_all_subscribers
        subscribers = get_all_subscribers()
        if subscribers:
            notifier = AIBriefingNotifier(email_config=email_config)
            for sub in subscribers:
                try:
                    results = notifier.notify(sub, md, briefing_html)
                    # 落盘推送结果（分析面板的推送成功率数据源；失败不影响主流程）；
                    # 同时失效运行指标缓存，保证推送计数立即可见
                    try:
                        from intelnexus.config.push_log import record_push_result
                        record_push_result(filename, sub.get("id", ""), results)
                        from intelnexus.ui.status_metrics import invalidate_status_metrics
                        invalidate_status_metrics()
                    except Exception:
                        pass
                    if any(results.values()):
                        pushed += 1
                    else:
                        # 记录推送失败原因
                        active_channels = [k for k, v in sub.get("channels", {}).items()
                                           if isinstance(v, dict) and v.get("enabled")]
                        if not active_channels:
                            logger.warning(f"订阅者 {sub.get('name')} 无启用的推送渠道")
                        else:
                            logger.warning(f"订阅者 {sub.get('name')} 渠道 {active_channels} 推送失败")
                except Exception as e:
                    logger.error(f"Push failed for {sub.get('name', '?')}: {e}")
            on_progress(
                "push_done",
                f"已推送 {pushed}/{len(subscribers)} 个订阅者",
                1.0,
            )
        else:
            on_progress("push_no_subs", "暂无订阅者，请先添加订阅者", 1.0)
    else:
        on_progress("push_skipped", "已跳过推送", 1.0)

    elapsed = round(time.time() - start, 1)
    # 本期简报参考了哪些历史收藏：轻量摘要供 UI 透明化展示（不含正文/元数据）
    try:
        from intelnexus.knowledge.retrieval import summarize_hits
        kb_hits = summarize_hits(analyzer.kb_hits)
    except Exception as e:
        logger.warning(f"Could not summarize knowledge base hits: {e}")
        kb_hits = []
    return {
        "md": md,
        "md_annotated": md_annotated,
        "filename": filename,
        "html": briefing_html,
        "warnings": warnings,
        "collected_counts": collected_counts,
        "pushed": pushed,
        "elapsed": elapsed,
        "categories": list(all_collected.keys()),
        "kb_hits": kb_hits,
    }


def _extract_scraped(collected_data: dict) -> dict:
    """从采集数据提取 {url: 正文} 映射（证据追踪与可信度评估共用口径）。"""
    scraped = {}
    for it_list in collected_data.values():
        for it in it_list:
            url = it.get("url") or it.get("link", "")
            text = it.get("content") or it.get("description", "")
            if url and text:
                scraped[url] = text
    return scraped


def _build_briefing_entries(collected_data: dict) -> list:
    """将采集数据展平为条目列表，附加可信度评分与冲突信息。

    反向飞轮基础：每条条目携带 credibility_score 和高冲突标记，
    供简报 UI 展示「一键取证」入口。

    Returns:
        list[dict]: 每条含 {title, url, source, category, credibility_score,
                    has_conflict, conflict_severity, ...}
    """
    entries = []
    for cat_id, items in collected_data.items():
        for it in items:
            entries.append({
                "title": it.get("title", ""),
                "url": it.get("url", ""),
                "source": it.get("source", "Unknown"),
                "category": cat_id,
                "description": it.get("description", "")[:300],
            })

    if not entries:
        return entries

    # 运行可信度评估
    try:
        scraped = _extract_scraped(collected_data)

        from intelnexus.analysis.credibility import (
            SourceScorer, ConflictDetector, encode_scraped_embeddings,
        )
        scorer = SourceScorer()
        scored = scorer.evaluate(
            [dict(e, **{k: e.get(k, "") for k in ("link", "url")}) for e in entries],
            scraped,
        )
        detector = ConflictDetector()
        conflicts = detector.detect(
            scored, scraped,
            emb_by_url=encode_scraped_embeddings(scraped))

        # 建立 URL→冲突严重度 的快速索引
        conflict_map = {}
        for c in conflicts:
            for s in c.get("sources", []):
                idx = s.get("index", -1)
                if 0 <= idx < len(scored):
                    url = scored[idx].get("url") or scored[idx].get("link", "")
                    if url:
                        current = conflict_map.get(url, 0.0)
                        conflict_map[url] = max(current, c.get("severity", 0.0))

        # 附加评分到条目
        for i, e in enumerate(entries):
            if i < len(scored):
                e["credibility_score"] = scored[i].get("credibility_score", 0.5)
            else:
                e["credibility_score"] = 0.5
            url = e.get("url", "")
            e["has_conflict"] = url in conflict_map
            e["conflict_severity"] = conflict_map.get(url, 0.0)

    except Exception as ex:
        logger.warning(f"简报条目可信度评估失败，跳过附加字段: {ex}")
        for e in entries:
            e["credibility_score"] = 0.5
            e["has_conflict"] = False
            e["conflict_severity"] = 0.0

    return entries
