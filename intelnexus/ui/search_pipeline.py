"""
搜索管线入口（后台执行 + fragment 轮询）
=============================================
本模块是搜索管线的入口层，负责：
- 启动后台计算任务（TaskRunner + search_worker）
- 通过 @st.fragment(auto_rerun=1s) 轮询进度
- 任务完成后将结果写入 session_state 并渲染 UI

计算逻辑已提取至 search_worker.py（纯函数，线程安全）。
原管线中的 st.status / st.empty / st.markdown 等 UI 操作
统一在 fragment 完成态中渲染。
"""

import html
import re
import time
import streamlit as st
from datetime import datetime, timedelta

from intelnexus.core.logger import get_logger
from intelnexus.core.task_runner import get_task_runner
from intelnexus.ui.icons import icon
from intelnexus.ui.i18n import get_text

logger = get_logger(__name__)

# 后台任务 ID
_SEARCH_TASK_ID = "search"


def _start_search_task(query: str, search_mode: str, model: str, threads: int):
    """启动后台搜索任务。

    在主线程中读取必要的 session_state 参数，然后启动后台线程执行搜索管线。
    """
    runner = get_task_runner()
    if runner.is_running(_SEARCH_TASK_ID):
        # R10d：重复提交给出可见反馈，避免演示时「点了没反应」的困惑
        st.toast(get_text("search_already_running"), icon="⏳")
        return  # 已在运行，不重复提交

    # 智能路由：sidebar 返回的 "smart" 在此解析
    from intelnexus.core.search.modes import SMART_MODE_KEY, resolve_mode
    effective_mode = search_mode
    if effective_mode == SMART_MODE_KEY:
        effective_mode = resolve_mode(query)

    advanced_mode = st.session_state.get("advanced_mode", False)
    tor_port = st.session_state.get("tor_port_sel", 9050)
    darkweb_boost = bool(st.session_state.get("darkweb_boost", False))
    # R4b：检索提交前按实际监听校正 Tor 端口。侧栏 widget 的值可能残留坏端口
    # （widget 实例化后 session_state 不可写，UI 侧只能提示不能改值），这里仅在
    # 提交检索的参数里换成存活端口，保证 TorDex/自定义 onion 源不因坏端口静默失败。
    from intelnexus.core.ui.helpers import check_tor_status, find_tor_port
    if not check_tor_status(int(tor_port)):
        _detected = find_tor_port()
        if _detected:
            logger.info(f"Tor 端口 {tor_port} 无监听，本次检索改用检测到的端口 {_detected}")
            tor_port = _detected
    ui_sites = st.session_state.get("custom_onion_sites", [])

    from intelnexus.ui.search_worker import run_search_computation

    ok = runner.start(_SEARCH_TASK_ID, run_search_computation, kwargs={
        "query": query,
        "search_mode": effective_mode,
        "model": model,
        "threads": threads,
        "advanced_mode": advanced_mode,
        "tor_port": tor_port,
        "ui_sites": ui_sites,
        "darkweb_boost": darkweb_boost,
    })

    if ok:
        # 记录查询信息供 fragment 渲染使用
        st.session_state.search_query = query
        st.session_state.search_mode = effective_mode
        st.session_state.query_cache = query
        st.session_state.model_cache = model
        # 清除上一轮结果（避免显示旧数据）
        for k in ["refined", "results", "filtered", "scraped", "streamed_summary",
                   "credibility_data", "conflicts", "conflict_stats", "kg_entities", "kg_relations",
                   "kg_html_path", "kg_context", "evidence_data", "action_items",
                   "source_stats", "source_counts", "source_info",
                   "query_variants", "search_query", "kb_hits"]:
            st.session_state.pop(k, None)
        st.session_state.search_completed = False
        # 同简报：启动后立即 rerun，让导航锁和侧边栏提示立即生效
        st.rerun()


def run_search_pipeline(query: str, search_mode: str, model: str, threads: int, status_slot):
    """搜索管线入口。

    启动后台搜索任务。进度和结果由 _search_progress_fragment 轮询渲染。
    status_slot 用于显示启动前的即时提示（如模型不可用）。
    """
    # 模型为空检查
    if not model:
        logger.warning("搜索中止：未配置可用模型")
        status_slot.error(get_text("no_model_error"))
        st.session_state.search_completed = False
        return

    # 空查询检查
    if not query or not query.strip():
        status_slot.warning(get_text("search_placeholder"))
        return

    # 启动后台任务
    _start_search_task(query.strip(), search_mode, model, threads)


@st.fragment(run_every=timedelta(seconds=1))
def _search_progress_fragment(status_slot_key: str = ""):
    """搜索进度轮询 fragment。

    任务运行中：每秒 auto_rerun 显示进度阶段。
    任务完成：将结果写入 session_state，渲染完整搜索结果。
    任务失败：显示错误信息。
    """
    runner = get_task_runner()
    state = runner.get_snapshot(_SEARCH_TASK_ID)
    status = state["status"]

    if status == "running":
        # 进度显示
        progress_pct = state.get("progress", 0.0)
        message = state.get("message", "搜索中...")
        phase = state.get("phase", "")

        # 阶段 SVG 图标映射 (icon_name, color)
        _SEARCH_PHASE_ICONS = {
            "preflight":     ("target",    "blue"),
            "refining":      ("diamond",   "blue"),
            "searching":     ("globe",     "blue"),
            "ranking":       ("bar_chart", "blue"),
            "scraping":      ("doc_scan",  "blue"),
            "kb_retrieval":  ("kb",        "blue"),
            "analyzing":     ("analysis",  "blue"),
            "generating":    ("pen",       "blue"),
            "evidence":      ("link",      "blue"),
            "finalizing":    ("flag",      "blue"),
            "done":          ("check",     "sage"),
        }
        _ic, _cc = _SEARCH_PHASE_ICONS.get(phase, ("loader", "gray"))
        phase_svg = icon(_ic, size="sm", color=_cc)

        st.progress(min(1.0, max(0.0, progress_pct)))
        # 已用时：任务跑得久时让用户能区分「慢」和「卡死」
        _elapsed_html = ""
        try:
            _started = float(state.get("started_at") or 0)
            if _started > 0:
                _secs = max(0, int(time.time() - _started))
                _elapsed_html = (
                    f'<span style="margin-left:10px;'
                    f'color:var(--wb-text-secondary);">'
                    f'{get_text("search_elapsed")} {_secs // 60:02d}:{_secs % 60:02d}</span>'
                )
        except Exception:
            _elapsed_html = ""
        st.markdown(
            f'<div class="result-card">'
            f'<div class="section-header">{get_text("searching")}</div>'
            f'<div class="progress-phase-row">'
            f'{phase_svg} <strong>{message}</strong>'
            f'{_elapsed_html}'
            f' <span style="margin-left:auto;color:var(--wb-text-secondary);">{int(progress_pct*100)}%</span>'
            f'</div></div>',
            unsafe_allow_html=True,
        )
        # 取消按钮：协作式取消——worker 在下一步骤边界退出（阻塞中的
        # 网络/LLM 调用无法中断，通常数秒内生效）。已请求过则禁用防连点。
        _cancel_requested = runner.is_cancel_requested(_SEARCH_TASK_ID)
        if st.button(get_text("cancel_task"),
                     key="cancel_search_btn",
                     use_container_width=True,
                     disabled=_cancel_requested):
            runner.cancel(_SEARCH_TASK_ID)
        return

    if status == "cancelled":
        st.warning(get_text("task_cancelled"))
        st.session_state.search_completed = False
        runner.reset(_SEARCH_TASK_ID)
        st.rerun()
        return

    if status == "completed":
        result = state.get("result", {})
        if result:
            _apply_search_results(result)
            _render_search_results_ui(result)
        # 重置任务状态并触发整页 rerun：
        # fragment auto_rerun 只 rerun 自身，父页面的 is_running() 不会自动刷新，
        # 导致导航锁持续显示、结果卡片被覆盖。st.rerun() 让父页面重新评估状态。
        runner.reset(_SEARCH_TASK_ID)
        st.rerun()
        return

    if status == "failed":
        error_msg = state.get("error", "未知错误")
        st.error(f"{get_text('search_failed')}: {error_msg}")
        st.session_state.search_completed = False
        runner.reset(_SEARCH_TASK_ID)
        st.rerun()
        return

    # idle：不显示任何内容（fragment 不应在空闲时 auto_rerun）


def _apply_search_results(result: dict):
    """将后台任务的计算结果写入 session_state。

    在主线程中执行（fragment 内），保证 session_state 写入安全。
    """
    if result.get("success"):
        # 写入搜索结果到 session_state
        # 含 query：持久渲染的查询优化卡需要「原始查询」文案
        # （完成态 fragment 渲染的内容会随随后的整页 rerun 丢弃，故查询卡由
        # 主页面 render_full_results 持久渲染，见 ui.py）
        for key in ["query", "refined", "results", "filtered", "scraped", "streamed_summary",
                     "credibility_data", "conflicts", "conflict_stats", "kg_entities", "kg_relations",
                     "kg_html_path", "kg_context", "evidence_data", "action_items",
                     "source_stats", "report_timestamp", "credibility_radar_chart",
                     "tldr_card", "structured_summary", "query_variants", "search_query",
                     "risk_level", "risk_reason", "kb_hits"]:
            if key in result and result[key] is not None:
                st.session_state[key] = result[key]

        # 特殊处理：source_counts / source_info 用于统计展示
        if "source_counts" in result:
            st.session_state["source_counts"] = result["source_counts"]
        if "source_info" in result:
            st.session_state["source_info"] = result["source_info"]

        st.session_state.search_completed = True
        st.session_state.export_format_choice = "md"
    else:
        st.session_state.search_completed = False


def _render_search_results_ui(result: dict):
    """渲染搜索结果的完整 UI（在 fragment 完成态中执行）。

    包含：查询信息卡、源统计、透明度条、弱相关折叠、报告、TL;DR 卡等。
    逻辑与原 search_pipeline.py 的渲染部分一致。
    """
    if not result.get("success"):
        if result.get("error"):
            st.error(result["error"])
        return

    # 查询优化卡 / 结果统计卡 / 数据源完整性条：与历史回放共用同一实现
    # （抽取到 results_view.render_query_stats_cards，保证两处呈现完全一致）
    from intelnexus.ui.results_view import ResultsView, render_query_stats_cards
    render_query_stats_cards(ResultsView(result))

    # 零结果处理（R15：主列表 0 条但存在弱相关结果时不再提前 return——
    # 弱相关折叠区照常渲染，提示改为说明弱相关去向）
    weak_results = result.get("weak_results", [])
    if result.get("zero_results"):
        if result.get("all_failed"):
            st.error(get_text("search_all_failed"))
            return
        if weak_results:
            st.info(get_text("no_results_weak").format(n=len(weak_results)))
        else:
            st.warning(get_text("no_results"))

    # 弱相关折叠展示
    if weak_results:
        with st.expander(get_text("weak_related_expander").format(n=len(weak_results))):
            for wr in weak_results:
                _wscore = wr.get("relevance_score", 0.0)
                st.markdown(
                    f"- [{_wscore:.2f}] {html.escape(str(wr.get('title', ''))[:70])} "
                    f"({html.escape(str(wr.get('source', '')))})")


def render_search_report(view=None):
    """在主页面持久渲染搜索报告、TL;DR 速览卡与完成提示。

    从 session_state 读取数据，确保 fragment rerun 后内容不消失。
    必须在 render_results_panels() 之前调用，保证报告在可视化面板上方。

    Args:
        view: 结果数据源（``ResultsView``）。为 None 时读取 ``st.session_state``
            （实时搜索结果路径）；传入快照视图时用于历史详情回放。
    """
    if view is not None:
        if not view.enabled:
            return
        _get = view.get
    else:
        if not st.session_state.get("search_completed", False):
            return
        _get = st.session_state.get

    report = _get("streamed_summary", "")
    if not report:
        return

    # 报告标题
    st.markdown(f"""
    <div class="report-section">
        <div class="report-title">{get_text("report_title")}</div>
    </div>
    """, unsafe_allow_html=True)

    # 报告全文
    # R12（2026-10-20）：开启 unsafe_allow_html——证据角标 <sup>[n]</sup> 渲染为
    # 上标、可视化注入的 <img> 图表可显示；否则全部以字面「代码串」出现。
    # 角标联动（2026-11-15）：显示层把 <sup>[n]</sup> 转为页内锚点（编号与
    # 证据链面板同源），仅改渲染文本；存储文本与导出仍是静态角标。
    evidence_data = _get("evidence_data")
    if evidence_data:
        from intelnexus.ui.evidence_links import transform_badges
        report = transform_badges(report, evidence_data)
    st.markdown(report, unsafe_allow_html=True)

    # TL;DR 速览卡
    tldr = _get("tldr_card", "")
    if tldr:
        _escaped = html.escape(tldr)
        _escaped = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", _escaped)
        _escaped = re.sub(r"(?m)^- ", "• ", _escaped)
        st.markdown(
            f'<div class="tldr-card" style="background:var(--bg-card);border-radius:8px;'
            f'padding:16px;margin-bottom:16px;border-left:4px solid var(--border-light);">'
            f'{_escaped.replace(chr(10), "<br>")}</div>',
            unsafe_allow_html=True,
        )

    # 完成提示
    st.success(get_text("complete"))
