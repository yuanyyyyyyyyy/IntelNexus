"""
简报预览和历史查看
==================
在 Streamlit 主面板中展示简报内容和历史记录

Design: Intelligence Workbench (cold-gray industrial)
- Function tag bars (4px colored left border) for each panel
- No emoji, no welcome page, no step cards
- Single-column vertical flow
"""

import html
import json
import re

import os
import threading
import streamlit as st
from datetime import datetime
from intelnexus.config.briefing_history import get_briefing_history
from intelnexus.core.logger import get_logger
from intelnexus.ui.i18n import get_text
from intelnexus.ui.icons import icon
from intelnexus.ui import main_tabs

logger = get_logger(__name__)

# 订阅者邮箱校验：新增与编辑表单共用，避免两处规则不一致
_EMAIL_PATTERN = r'^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$'

# 「操作成功 → 重绘」之间传递提示的 session_state key（见 _flash_then_rerun）
_FLASH_KEY = "bf_flash_message"


def _watch_category_options() -> dict:
    """动态读取关注点选项 {cid: 显示名}（含用户自定义）。

    单点真理：替代此前在 数据源/订阅 两面板各自硬编码的分类字典，
    新增关注点后两处下拉自动生效。
    """
    try:
        from intelnexus.config.watch_categories import get_all_categories
        return {cid: cfg.get("name", cid) for cid, cfg in get_all_categories().items()}
    except ImportError:
        return {}


def _render_scheduler_status_banner() -> None:
    """订阅管理面板顶部显示定时推送真实状态。

    状态判定（按优先级）：
    - 调度器未运行（--no-scheduler 或 CLI 模式）→ info 提示
    - 运行中但无任务，且有订阅者全部停用定时 → warning 点名「已停用」及启用指引
    - 运行中但无任务，且没有任何订阅者 → warning 引导添加订阅者
    - 运行中且有任务 → success + 下次推送时间；SMTP 未配置时附加警告
    """
    try:
        from intelnexus.briefing.scheduler_registry import get_scheduler
        sched = get_scheduler()
    except ImportError:
        sched = None

    if sched is None:
        st.info(get_text("sched_off"))
        return

    jobs = []
    try:
        jobs = [j for j in sched.scheduler.get_jobs() if j.next_run_time is not None]
    except Exception:
        pass

    if not jobs:
        # 无任务分两种：根本没订阅者 vs 有订阅者但定时推送被停用。
        # 后者必须点名原因与恢复入口，否则用户看着卡片以为任务在跑（审计 2026-12-28）。
        try:
            from intelnexus.config.subscriptions import get_all_subscribers
            subs = get_all_subscribers() or []
        except Exception:
            subs = []
        enabled_count = sum(
            1 for s in subs if (s.get("schedule") or {}).get("enabled"))
        if subs and enabled_count == 0:
            st.warning(get_text("sched_all_disabled").format(count=len(subs)))
        else:
            st.warning(get_text("sched_no_jobs"))
        return

    next_runs = sorted(j.next_run_time for j in jobs)
    nxt = next_runs[0].strftime("%m-%d %H:%M")
    st.success(get_text("sched_on").format(n=nxt, count=len(jobs)))

    # 任务在跑但 LLM 不可用：定时简报将以降级模板文案推送，必须显式提醒
    try:
        from intelnexus.briefing.scheduler_registry import get_model_status
        model_status = get_model_status()
        if model_status.get("degraded"):
            reason = model_status.get("reason") or ""
            hint = get_text("sched_llm_degraded")
            if reason:
                hint += f"（{reason}）"
            st.warning(hint)
        elif model_status.get("model"):
            st.caption(get_text("sched_llm_ok").format(model=model_status["model"]))
    except Exception:
        pass

    # 任务在跑但 SMTP 缺失：推送注定失败，必须显式提醒
    try:
        from intelnexus.config.email_settings import get_email_settings
        cfg = get_email_settings() or {}
        if not (cfg.get("smtp_server") and cfg.get("username")):
            st.warning(get_text("sched_smtp_missing"))
    except Exception:
        pass


def _flash_then_rerun(message: str) -> None:
    """记下一条成功提示后重绘。

    直接 ``st.success(...)`` 再 ``st.rerun()``，提示会随上一轮的元素一起被清掉，
    用户什么都看不到。提示放进 session_state，由重绘后的 _render_flash 显示一次。
    """
    st.session_state[_FLASH_KEY] = message
    st.rerun()


def _render_flash() -> None:
    """显示上一次「成功后重绘」留下的提示（只显示一次）。"""
    message = st.session_state.pop(_FLASH_KEY, None)
    if message:
        st.success(message)


def _delete_with_confirm(key: str, label: str = None, help: str = None,
                         use_container_width: bool = False) -> bool:
    """两段式删除确认（无 fragment 的轻量实现）。

    第一次点击只进入确认态；确认态下出现 [确认删除]/[取消]。
    返回 True 表示用户已确认，调用方执行真实删除并 rerun。
    """
    flag = f"confirm_del_{key}"
    btn_label = label if label is not None else get_text("delete")
    if not st.session_state.get(flag):
        if st.button(btn_label, key=f"delbtn_{key}", help=help,
                     use_container_width=use_container_width):
            st.session_state[flag] = True
            st.rerun()
        return False
    # 确认按钮用横向容器按内容宽度排列：两等分 columns 嵌进行内窄操作列时，
    # 「确认删除」「取消」会被压成每字一行的竖条
    with st.container(horizontal=True, gap="small"):
        confirmed = st.button(get_text("confirm_delete"), key=f"delyes_{key}",
                              type="primary", use_container_width=use_container_width)
        cancelled = st.button(get_text("cancel"), key=f"delno_{key}",
                              use_container_width=use_container_width)
    if cancelled:
        st.session_state[flag] = False
        st.rerun()
    return confirmed


def _save_entry_to_kb(entry: dict, raw_title: str, briefing_id: str = ""):
    """把一条简报条目收藏进知识库，返回条目 ID；读失败 / 写盘失败返回 None。

    必须存**原始**标题与来源：页面上用于 unsafe_allow_html 的 title / source 是
    html.escape 过的展示态，曾原样入库，导致知识库里出现 ``Don&#x27;t`` 这类被
    转义的标题——知识库页再转义一次显示成 ``&amp;#x27;``，还会污染检索文本、
    LLM 上下文和转 Topic 后的搜索词。
    """
    from intelnexus.config.knowledge_base import add_item
    return add_item(
        item_type="briefing_entry",
        title=raw_title or get_text("untitled"),
        url=entry.get("url", "") or "",
        content=entry.get("description", ""),
        source=entry.get("source", "Unknown") or "Unknown",
        category=entry.get("category", "unknown"),
        tags=[],
        metadata={
            "briefing_id": briefing_id,
            "credibility_score": entry.get("credibility_score", 0.5),
        },
    )


def render_briefing_preview():
    """
    渲染简报预览区域

    守卫条件：st.session_state.current_briefing 存在且非空
    显示内容：简报 Markdown + 关闭按钮 + 下载按钮
    """
    if not st.session_state.get("current_briefing"):
        return

    header_cols = st.columns([5, 1])
    with header_cols[0]:
        st.markdown(f'<div class="bf-output__header">{get_text("briefing_preview")}</div>', unsafe_allow_html=True)
    with header_cols[1]:
        # 关闭预览，回到初始状态（不再需要刷新整个页面）
        if st.button(get_text("close"), key="briefing_preview_close", use_container_width=True):
            st.session_state.current_briefing = None
            st.session_state.current_briefing_filename = None
            st.session_state.current_briefing_html = None
            st.rerun()

    # 用 st.container 替代手动 <div>：Streamlit widget（columns/metric/download_button）
    # 会被正确渲染在 container 内部，而非作为 div 的兄弟元素。
    # CSS 通过 [data-key="bf-output"] 定位容器样式。
    with st.container(key="bf-output"):
        # 证据角标显示层联动（2026-11-15）：与搜索报告同一套编号权威
        # （build_ref_index）与转换函数。仅当该简报带证据链数据时转换 +
        # 开 HTML 渲染；旧简报/无证据数据保持原样渲染（存储文本不动）。
        bf_md = st.session_state.current_briefing
        bf_ev = None
        bf_filename = st.session_state.get("current_briefing_filename")
        if bf_filename:
            bf_ev = get_briefing_history().load_briefing_evidence(bf_filename)
        if bf_ev and bf_ev.get("claims"):
            # 延迟 import：evidence_links 引用 results 的转义/URL 安全助手
            from intelnexus.ui.evidence_links import transform_badges
            bf_md = transform_badges(bf_md, bf_ev)
        # 显示层排版修复（2026-12-18）：LLM 简报大量短行以单换行分隔，
        # 标准 markdown 渲染会合并成密集段落；加硬换行让每行独立成行。
        # 不动持久化文本（仅影响预览渲染）。
        try:
            from intelnexus.briefing.md_normalize import hard_line_breaks
            bf_md = hard_line_breaks(bf_md)
        except Exception:
            pass
        st.markdown(bf_md, unsafe_allow_html=bool(bf_ev and bf_ev.get("claims")))

        # 证据链面板（与搜索结果页同构）：锚点 id 与角标成对，点报告角标
        # 可跳到对应条目（浏览器原生 fragment 导航 + :target 高亮）
        if bf_ev and bf_ev.get("claims"):
            from intelnexus.ui.evidence_links import build_claim_entry_html, claim_ref_map
            st.markdown(f"## {get_text('results_evidence_title')}", unsafe_allow_html=True)
            st.metric(get_text("label_evidence_coverage"), f"{bf_ev['coverage']:.0%}")
            ref_by_claim = claim_ref_map(bf_ev)
            with st.expander(get_text("evidence_details_expander")):
                for i, claim in enumerate(bf_ev["claims"]):
                    st.markdown(build_claim_entry_html(claim, i, ref_by_claim.get(i)),
                                unsafe_allow_html=True)

        col1, col2 = st.columns(2)
        with col1:
            from intelnexus.export.report import sup_to_plain
            # R12 口径：md 查看器多不渲染 HTML，角标转纯文本 [n]
            st.download_button(
                label=get_text("download_md"),
                data=sup_to_plain(st.session_state.current_briefing),
                file_name=f"briefing_{datetime.now().strftime('%Y%m%d')}.md",
                mime="text/markdown",
                key="briefing_download_md_main"
            )
        with col2:
            if st.session_state.get("current_briefing_html"):
                st.download_button(
                    label=get_text("download_html"),
                    data=st.session_state.current_briefing_html,
                    file_name=f"briefing_{datetime.now().strftime('%Y%m%d')}.html",
                    mime="text/html",
                    key="briefing_download_html_main"
                )


_OPERATOR_HOST_FALLBACK_ATTR = "_bf_host_identity"


def _get_current_operator_id() -> str:
    """当前操作者身份（反馈/行为数据的归属主体）。

    优先使用条目区「反馈身份」选择器绑定的订阅者 id；
    未选择时回退到 主机名（单机单人场景的稳定标识）。
    修复点：原实现全部记为 anonymous，导致分析面板"活跃用户"
    恒为 1、按订阅者个性化过滤收不到有效数据。
    """
    sub_id = st.session_state.get("bf_feedback_identity")
    if sub_id:
        return sub_id
    host = getattr(st.session_state, _OPERATOR_HOST_FALLBACK_ATTR, None)
    if not host:
        try:
            import socket
            host = f"host_{socket.gethostname()}"
        except Exception:
            host = "anonymous"
        setattr(st.session_state, _OPERATOR_HOST_FALLBACK_ATTR, host)
    return host


def render_briefing_entries():
    """
    渲染简报条目列表（反向飞轮：条目→一键取证）

    在简报预览下方展示原始情报条目，每条标注可信度评分和冲突状态，
    并提供「取证」按钮一键跳转到搜索工作台进行深度调查。
    """
    filename = st.session_state.get("current_briefing_filename", "")
    if not filename:
        return

    history = get_briefing_history()
    entries = history.load_briefing_data(filename)
    if not entries:
        return

    # URL 去重兜底（修复：历史简报数据含跨类目重复，360 条实测仅 288 个唯一 URL；
    # 采集端已加全局去重，这里保证旧文件渲染时同样干净）
    seen_urls = set()
    unique_entries = []
    for e in entries:
        u = (e.get("url") or "").rstrip("/")
        if not u:
            unique_entries.append(e)
            continue
        if u in seen_urls:
            continue
        seen_urls.add(u)
        unique_entries.append(e)
    entries = unique_entries

    # 用 st.container 替代手动 <div>：Streamlit widget（selectbox/button 等）
    # 会被正确渲染在 container 内部，而非作为 div 的兄弟元素。
    with st.container(key="bf-entries"):
        st.markdown(
            f'<div class="bf-output__header">{get_text("briefing_entries_title")} ({len(entries)})</div>',
            unsafe_allow_html=True,
        )

    # 类目筛选（默认「全部」；360+ 条一次性全渲会拖垮页面——每条约产生 8 个部件）
    _cat_counts = {}
    for e in entries:
        c = e.get("category", "unknown")
        _cat_counts[c] = _cat_counts.get(c, 0) + 1
    _cat_display = {cid: f"{cid} ({n})" for cid, n in _cat_counts.items()}
    try:
        from intelnexus.config.watch_categories import get_all_categories
        _names = {cid: cfg.get("name", cid) for cid, cfg in get_all_categories().items()}
        _cat_display = {cid: f"{_names.get(cid, cid)} ({n})" for cid, n in _cat_counts.items()}
    except ImportError:
        pass

    sel_cat = st.selectbox(
        get_text("briefing_filter_category"),
        ["__all__"] + list(_cat_counts.keys()),
        format_func=lambda c: get_text("briefing_filter_all") if c == "__all__"
        else _cat_display.get(c, c),
        key=f"bf_entries_cat_{filename}",
    )
    if sel_cat != "__all__":
        entries = [e for e in entries if e.get("category") == sel_cat]

    # 按严重度排序：有冲突的优先，按冲突严重度降序
    sorted_entries = sorted(
        entries,
        key=lambda e: (e.get("has_conflict", False), e.get("has_conflict", False) and e.get("conflict_severity", 0.0)),
        reverse=True,
    )

    # 分页：默认每页 30 条，避免一次生成数千个 Streamlit 部件
    PAGE_SIZE = 30
    total_after_filter = len(sorted_entries)
    total_pages = max(1, (total_after_filter + PAGE_SIZE - 1) // PAGE_SIZE)
    # 筛选/排序变化时重置到第 1 页
    _page_key = f"bf_page_{filename}"
    _prev_cat = st.session_state.get(f"_bf_prev_cat_{filename}")
    if _prev_cat != sel_cat:
        st.session_state[_page_key] = 1
        st.session_state[f"_bf_prev_cat_{filename}"] = sel_cat
    current_page = st.session_state.get(_page_key, 1)
    current_page = max(1, min(current_page, total_pages))
    start_idx = (current_page - 1) * PAGE_SIZE
    page_entries = sorted_entries[start_idx:start_idx + PAGE_SIZE]

    # 分页信息行
    st.caption(get_text("briefing_showing").format(
        page=current_page, total_pages=total_pages, total=total_after_filter))

    # 分页控件
    if total_pages > 1:
        _pg_cols = st.columns([1, 1, 2, 1, 1])
        with _pg_cols[0]:
            if st.button(get_text("briefing_page_first"), key=f"bf_pg_first_{filename}",
                         disabled=current_page <= 1, use_container_width=True):
                st.session_state[_page_key] = 1
                st.rerun()
        with _pg_cols[1]:
            if st.button(get_text("briefing_page_prev"), key=f"bf_pg_prev_{filename}",
                         disabled=current_page <= 1, use_container_width=True):
                st.session_state[_page_key] = current_page - 1
                st.rerun()
        with _pg_cols[2]:
            _jump = st.number_input(
                get_text("briefing_page_jump"),
                min_value=1, max_value=total_pages, value=current_page,
                key=f"bf_pg_jump_{filename}",
                label_visibility="collapsed",
            )
            if _jump != current_page:
                st.session_state[_page_key] = _jump
                st.rerun()
            st.caption(get_text("briefing_page_of").format(total_pages=total_pages),
                       unsafe_allow_html=True)
        with _pg_cols[3]:
            if st.button(get_text("briefing_page_next"), key=f"bf_pg_next_{filename}",
                         disabled=current_page >= total_pages, use_container_width=True):
                st.session_state[_page_key] = current_page + 1
                st.rerun()
        with _pg_cols[4]:
            if st.button(get_text("briefing_page_last"), key=f"bf_pg_last_{filename}",
                         disabled=current_page >= total_pages, use_container_width=True):
                st.session_state[_page_key] = total_pages
                st.rerun()

    # 反馈身份选择器：把反馈/点击归到具体订阅者（分析统计与个性化推送依赖真实身份数据）
    try:
        from intelnexus.config.subscriptions import get_all_subscribers, get_primary_email
        _subs_for_identity = get_all_subscribers()
    except ImportError:
        _subs_for_identity = []

        def get_primary_email(_sub):
            return (_sub or {}).get("email", "")
    _identity_options = [""] + [s.get("id", "") for s in _subs_for_identity]

    def _fmt_identity(sid: str) -> str:
        if not sid:
            try:
                import socket
                return f"{get_text('feedback_identity_local')} ({socket.gethostname()})"
            except Exception:
                return get_text('feedback_identity_local')
        for s in _subs_for_identity:
            if s.get("id") == sid:
                return f"{s.get('name', sid)} <{get_primary_email(s)}>"
        return sid

    st.selectbox(
        get_text("feedback_identity"),
        _identity_options,
        format_func=_fmt_identity,
        key="bf_feedback_identity",
    )

    for i, entry in enumerate(page_entries):
        raw_title = str(entry.get("title", "") or "")
        # 外部源标题/来源属不可信输入，进入 unsafe_allow_html 前必须转义（防存储型 XSS）
        title = html.escape(raw_title) or get_text("untitled")
        url = entry.get("url", "")
        source = html.escape(str(entry.get("source", "Unknown") or "Unknown"))
        score = entry.get("credibility_score", 0.5)
        has_conflict = entry.get("has_conflict", False)
        conflict_sev = entry.get("conflict_severity", 0.0)

        # 严重度标记
        if has_conflict and conflict_sev >= 0.7:
            sev_badge = '<span class="bf-sev-badge bf-sev-badge--high">HIGH</span>'
        elif has_conflict:
            sev_badge = '<span class="bf-sev-badge bf-sev-badge--med">MED</span>'
        else:
            sev_badge = ""

        # 可信度颜色
        if score >= 0.7:
            cred_color = "var(--wb-green)"
        elif score >= 0.4:
            cred_color = "var(--wb-orange)"
        else:
            cred_color = "var(--wb-red)"

        st.markdown(
            f'<div class="bf-entry-row">'
            f'<div class="bf-entry-info">'
            f'<span class="bf-entry-title">{title[:80]}</span>'
            f'<span class="bf-entry-source">{source}</span>'
            f'<span class="bf-entry-cred" style="color:{cred_color}">可信度 {score:.2f}</span>'
            f'{sev_badge}'
            f'</div>'
            f'</div>',
            unsafe_allow_html=True,
        )

        # ---- 操作行：单行 flex 布局（修复：旧版嵌套三列把 4 个按钮挤进
        #      约 1/21 页宽的小方块里，且 URL 独占一列造成大片空白）----
        entry_url = url or ""
        category = entry.get("category", "unknown")
        btn_prefix = "! " if (has_conflict and conflict_sev >= 0.7) else ""
        kb_saved = False
        if entry_url:
            try:
                from intelnexus.config.knowledge_base import get_items
                kb_saved = bool(get_items(url=entry_url, item_type="briefing_entry"))
            except Exception:
                kb_saved = False

        act_cols = st.columns([1, 1, 2.2, 2.5, 3.3])
        _kb_save_failed = False
        with act_cols[0]:
            if st.button(get_text("feedback_up"),
                         key=f"up_{category}_{filename}_{i}",
                         help=get_text("feedback_hint"),
                         use_container_width=True):
                from intelnexus.config.feedback import save_briefing_feedback, track_feedback
                _operator = _get_current_operator_id()
                save_briefing_feedback(category, entry_url, "up", subscriber_id=_operator)
                track_feedback(entry_url, "up", "briefing", subscriber_id=_operator)
                st.toast(get_text("feedback_marked"))
                st.rerun()
        with act_cols[1]:
            if st.button(get_text("feedback_down"),
                         key=f"down_{category}_{filename}_{i}",
                         help=get_text("feedback_hint"),
                         use_container_width=True):
                from intelnexus.config.feedback import save_briefing_feedback, track_feedback
                _operator = _get_current_operator_id()
                save_briefing_feedback(category, entry_url, "down", subscriber_id=_operator)
                track_feedback(entry_url, "down", "briefing", subscriber_id=_operator)
                st.toast(get_text("feedback_marked"))
                st.rerun()
        with act_cols[2]:
            if not entry_url:
                st.caption(" ")
            elif kb_saved:
                st.caption(get_text("kb_saved"))
            else:
                if st.button(get_text("kb_save"),
                             key=f"kb_{category}_{filename}_{i}",
                             help=get_text("kb_save"),
                             use_container_width=True):
                    item_id = _save_entry_to_kb(entry, raw_title, briefing_id=filename)
                    if item_id is None:
                        # 读失败（放弃写回）或写盘失败：明确告知，不弹「已收藏」
                        # 提示放到按钮行下方整行渲染：原先在 2.2/10 宽的按钮列里会被折成竖条
                        _kb_save_failed = True
                    else:
                        st.toast(get_text("kb_saved_toast"))
                        st.rerun()
        with act_cols[3]:
            if st.button(f"{btn_prefix}{get_text('investigate_like_this')}",
                         key=f"forensic_{filename}_{i}",
                         type="primary",
                         use_container_width=True,
                         help=get_text("investigate_help")):
                query = raw_title if raw_title else (url or "unknown")
                st.session_state.pending_forensic_query = query
                st.session_state.pending_forensic_mode = "all"
                # 编程式跳转到搜索页（一次性旗标，ui.py 渲染前消费并同步 radio 选中态）
                main_tabs.request_tab(st.session_state, main_tabs.TAB_SEARCH)
                st.rerun()
        with act_cols[4]:
            if url:
                st.markdown(
                    f'<span class="bf-entry-url">{html.escape(url[:90])}</span>',
                    unsafe_allow_html=True,
                )
        if _kb_save_failed:
            st.error(get_text("kb_save_failed"))


def _parse_created_at(created_at: str):
    """安全解析 created_at 字符串，返回 (date_str, time_str)；失败返回 ('—', '')"""
    if not created_at:
        return "—", ""
    try:
        dt = datetime.fromisoformat(created_at)
        return dt.strftime("%Y-%m-%d"), dt.strftime("%H:%M")
    except (ValueError, TypeError):
        return created_at[:10] if len(created_at) >= 10 else "—", created_at[11:16] if len(created_at) >= 16 else ""


def render_briefing_history():
    """
    渲染简报历史列表（含搜索过滤 / 批量选择 / 导出 / 软删除恢复）

    守卫条件：st.session_state.show_briefing_history 为 True
    """
    if not st.session_state.get("show_briefing_history"):
        return

    history_mgr = get_briefing_history()
    # 读全量（含软删除）以便恢复面板使用
    all_entries = history_mgr.get_briefings(limit=100, include_deleted=True)
    visible = [e for e in all_entries if not e.get("deleted")]
    deleted = [e for e in all_entries if e.get("deleted")]

    # 用 st.container 替代手动 <div>：Streamlit widget（text_input/date_input/button 等）
    # 会被正确渲染在 container 内部，而非作为 div 的兄弟元素。
    with st.container(key="bf-history"):
        st.markdown(f'<div class="bf-output__header">{get_text("briefing_history")}</div>', unsafe_allow_html=True)

        if not visible and not deleted:
            st.markdown(f"<p class='bf-hint'>{get_text('briefing_history_empty')}</p>", unsafe_allow_html=True)
            return

        # ---- 搜索 & 日期过滤栏 ----
        _cat_map = _watch_category_options()
        f_search, f_from, f_to = st.columns([3, 1, 1])
        with f_search:
            search_q = st.text_input(
                get_text("history_search"),
                key="bf_hist_search",
                placeholder=get_text("history_search"),
                label_visibility="collapsed",
            )
        with f_from:
            date_from = st.date_input(
                get_text("history_date_from"),
                value=None,
                key="bf_hist_date_from",
                label_visibility="collapsed",
            )
        with f_to:
            date_to = st.date_input(
                get_text("history_date_to"),
                value=None,
                key="bf_hist_date_to",
                label_visibility="collapsed",
            )

        # 过滤逻辑
        def _match(entry):
            q = search_q.strip().lower()
            if q:
                org = (entry.get("organization") or "").lower()
                fn = (entry.get("filename") or "").lower()
                cats = " ".join(entry.get("categories", [])).lower()
                if q not in org and q not in fn and q not in cats:
                    return False
            ca = entry.get("created_at", "")
            if ca:
                try:
                    dt = datetime.fromisoformat(ca).date()
                except (ValueError, TypeError):
                    dt = None
                if dt:
                    if date_from and dt < date_from:
                        return False
                    if date_to and dt > date_to:
                        return False
            return True

        filtered = [e for e in visible if _match(e)]

        if not filtered and not deleted:
            st.markdown(f"<p class='bf-hint'>{get_text('history_no_match')}</p>", unsafe_allow_html=True)
            return

        # ---- 批量选择 + 导出 ----
        select_all_key = "bf_hist_select_all"
        st.session_state.setdefault(select_all_key, False)

        export_col, purge_col, _ = st.columns([1, 1, 4])
        _export_empty = False
        with export_col:
            if st.button(get_text("history_export"), key="bf_hist_export_btn", disabled=not filtered):
                selected = [e["filename"] for e in filtered if st.session_state.get(f"bf_sel_{e['filename']}")]
                if not selected:
                    _export_empty = True
                else:
                    zip_data = history_mgr.export_briefings(selected)
                    if zip_data:
                        st.download_button(
                            label=f"{get_text('history_export')} ({len(selected)})",
                            data=zip_data,
                            file_name=f"briefings_{datetime.now().strftime('%Y%m%d_%H%M%S')}.zip",
                            mime="application/zip",
                            key="bf_hist_zip_download",
                        )
                        st.toast(get_text("history_export_done").format(n=len(selected)))
        with purge_col:
            if deleted and st.button(get_text("briefing_purged").format(n=len(deleted)), key="bf_hist_purge_btn"):
                n = history_mgr.purge_deleted(days=0)
                if n:
                    st.toast(get_text("briefing_purged").format(n=n))
                    st.rerun()
        # 「未勾选条目」提示放在按钮行下方整行：原先在 1/6 宽的按钮列里会折成竖条
        if _export_empty:
            st.warning(get_text("history_export_empty"))

        # ---- 分页（与搜索历史共用 pagers；差量树治理同源）----
        from intelnexus.ui.pagers import paginate_entries, render_pager
        st.session_state.setdefault("bf_list_page", 1)
        page_entries, total_pages, page = paginate_entries(
            filtered, st.session_state["bf_list_page"])
        st.session_state["bf_list_page"] = page

        def _go_bf_page(new_page):
            st.session_state["bf_list_page"] = new_page
            st.rerun()

        render_pager(page, total_pages, len(filtered),
                     key_prefix="bf", on_page_change=_go_bf_page)

        # ---- 正常列表 ----
        for entry in page_entries:
            date_str, time_str = _parse_created_at(entry.get("created_at", ""))
            org = entry.get("organization", "") or "—"
            categories = entry.get("categories") or []
            cats_text = "、".join(_cat_map.get(c, c) for c in categories[:3]) if categories else "—"
            if len(categories) > 3:
                cats_text += f" 等{len(categories)}个"
            subs = entry.get("subscribers_count", 0)
            fn = entry.get("filename", "")

            st.markdown('<div class="bf-history-item">', unsafe_allow_html=True)
            sel_col, info_col, act_col = st.columns([0.5, 4, 2])
            with sel_col:
                st.checkbox("\u00A0", key=f"bf_sel_{fn}", label_visibility="collapsed")
            with info_col:
                time_label = f"{date_str} {time_str}".strip()
                st.markdown(
                    f'<div class="bf-history-item__time">{time_label}</div>',
                    unsafe_allow_html=True,
                )
                st.markdown(
                    f'<div class="bf-history-item__meta">'
                    f'<span class="bf-history-item__org">{html.escape(org)}</span>'
                    f'<span class="bf-history-item__sep">·</span>'
                    f'<span>{cats_text}</span>'
                    f'<span class="bf-history-item__sep">·</span>'
                    f'<span>{subs}</span>'
                    f'</div>',
                    unsafe_allow_html=True,
                )
            with act_col:
                v_col, d_col = st.columns(2)
                with v_col:
                    if st.button(get_text("view"), key=f"view_{fn}", use_container_width=True):
                        load_briefing_for_preview(fn, entry.get("html_filename"))
                with d_col:
                    if _delete_with_confirm(
                        f"bf_{fn}",
                        label=get_text("delete"),
                        use_container_width=True,
                    ):
                        history_mgr.delete_briefing(fn)
                        st.success(get_text("briefing_deleted"))
                        st.rerun()
            st.markdown('</div>', unsafe_allow_html=True)

        # ---- 已删除条目恢复区 ----
        if deleted:
            with st.expander(f"{get_text('restore')} ({len(deleted)})", expanded=False):
                for entry in deleted:
                    date_str, time_str = _parse_created_at(entry.get("deleted_at") or entry.get("created_at", ""))
                    org = entry.get("organization", "") or "—"
                    fn = entry.get("filename", "")
                    st.markdown(
                        f'<div class="bf-history-item" style="opacity:0.5">'
                        f'<div class="bf-history-item__time">{date_str} {time_str} — {html.escape(org)}</div>'
                        f'</div>',
                        unsafe_allow_html=True,
                    )
                    if st.button(get_text("restore"), key=f"restore_{fn}", use_container_width=True):
                        history_mgr.restore_briefing(fn)
                        st.success(get_text("briefing_restored"))
                        st.rerun()


def load_briefing_for_preview(filename: str, html_filename: str = None):
    """加载简报到预览区域"""
    content = get_briefing_history().load_briefing(filename)
    if content:
        st.session_state.current_briefing = content
        st.session_state.current_briefing_filename = filename
        if html_filename:
            html_content = get_briefing_history().load_briefing(html_filename)
            st.session_state.current_briefing_html = html_content
        st.session_state.show_briefing_history = False
        # 不能在 widget 实例化后直接修改其 key（bf_history_toggle），
        # 改用 _pending_toggle_override 中间变量，在下次 rerun 时
        # widget 实例化前消费，驱动 toggle 回到 OFF 状态。
        st.session_state._pending_toggle_override = False
        st.rerun()


def delete_briefing(filename: str):
    """软删除简报"""
    get_briefing_history().delete_briefing(filename)
    st.success(get_text("briefing_deleted"))
    st.rerun()


# ============================================================
#  Briefing Config Panels (Workbench style with tag bars):
# ============================================================


def _invalidate_source_caches() -> None:
    """数据源增删改/启停/用途切换后失效注册表缓存。

    registry 单例按构造参数缓存、不随 sources.json 变化；UI 层另有
    cache_resource 包装。不失效则新源在重启进程前不会进入检索与健康面板。
    """
    try:
        from intelnexus.core.search.registry import reset_registry_cache
        reset_registry_cache()
    except Exception:
        pass
    try:
        from intelnexus.ui._caches import cached_registry
        cached_registry.clear()
    except Exception:
        pass
    try:
        from intelnexus.ui.status_metrics import invalidate_status_metrics
        invalidate_status_metrics()
    except Exception:
        pass


def _preview_user_source(cfg: dict, query: str = "") -> dict:
    """试抓预览包装（薄封装，便于测试打桩）。"""
    try:
        from intelnexus.config.source_preview import preview_source
        return preview_source(cfg, query=query, max_items=3)
    except Exception as e:
        return {"success": False, "message": f"试抓失败: {type(e).__name__}", "items": []}


def _detect_css_selectors(url: str, query: str = "") -> dict:
    """CSS 列表选择器自动探测包装（薄封装，便于测试打桩）。"""
    try:
        from intelnexus.config.source_preview import detect_css_candidates
        return detect_css_candidates(url, query=query)
    except Exception as e:
        return {"success": False, "message": f"探测失败: {type(e).__name__}", "candidates": []}


def _purpose_badge(purposes) -> str:
    """用途徽章文案：检索+简报 / 仅检索 / 仅简报。"""
    has_search = "search" in purposes
    has_brief = "briefing" in purposes
    if has_search and has_brief:
        return get_text("purpose_badge_both")
    if has_search:
        return get_text("purpose_badge_search")
    return get_text("purpose_badge_briefing")


def _builtin_cat_label(category: str) -> str:
    """内置通道的源类别显示名（缺失回退原始类别或占位）。"""
    key = f"src_cat_{category}"
    label = get_text(key)
    if label and label != key:
        return label
    return category or "—"


def _provider_ready(kind: str) -> bool:
    """依赖的外部检索后端是否已可用（当前仅站内检索后端）。"""
    if kind != "site_search":
        return True
    try:
        from intelnexus.config.search_settings import get_site_search_config
        from intelnexus.core.search.sitesearch import available_providers
        return bool(available_providers(get_site_search_config()))
    except Exception:
        return False


def _last_test_text(source_model: dict) -> str:
    """批量测试结果面板的「上次测试」文案（手动测试落盘的 last_test 字段）。"""
    last = source_model.get("last_test")
    if not isinstance(last, dict) or not last.get("ts"):
        return get_text("source_never_tested")
    ts = str(last.get("ts", ""))[:16].replace("T", " ")
    status = get_text("source_ok") if last.get("success") else get_text("source_fail")
    if last.get("success"):
        return get_text("source_last_test").format(
            ts=ts, status=status, latency=int(last.get("latency_ms") or 0))
    text = get_text("source_last_test_fail").format(ts=ts, status=status)
    reason = str(last.get("message") or "").strip()
    if reason:
        text += f" · {reason[:60]}"
    return text


def _last_test_brief(source_model: dict) -> tuple:
    """列表行第二行的「上次测试」短形 → ``(结论, 月日时间)``，结论词按成败着色。

    与 ``_last_test_text`` 的区别：那个给批量测试结果面板用，带完整标签和年份；
    列表行的主列只有 ~400px，这里省掉标签与年份。时间单独返回，由调用方排在
    网址后面（列宽不够时先截时间，域名留得住）。
    """
    last = source_model.get("last_test")
    if not isinstance(last, dict) or not last.get("ts"):
        return html.escape(get_text("source_never_tested")), ""
    ts = html.escape(str(last.get("ts", ""))[5:16].replace("T", " "))
    if last.get("success"):
        return (f'<span class="bf-src-st-healthy">'
                f'{html.escape(get_text("source_ok"))}</span>'
                f' · {int(last.get("latency_ms") or 0)}ms'), ts
    reason = str(last.get("message") or "").strip()
    out = f'<span class="bf-src-st-down">{html.escape(get_text("source_fail"))}</span>'
    if reason:
        out += " · " + html.escape(reason[:60])
    return out, ts


# ============================================================================
# 数据源管理：声明辅助 / 弹窗体 / 列表分页（2026-12-28 交互重构）
# ============================================================================

#: 添加数据源类型：稳定的技术与存储值（界面显示由 format_func 按语言翻译）
_SOURCE_TYPE_IDS = ("rss", "web_engine", "json_api", "css_list", "site_scoped", "onion")
_SOURCE_TYPE_LABEL_KEYS = {
    "rss": "source_type_rss",
    "web_engine": "source_type_web",
    "json_api": "source_type_json_api",
    "css_list": "source_type_css_list",
    "site_scoped": "source_type_site_scoped",
    "onion": "source_type_onion",
}

#: 列表每页条数（数据源很多时限制单次渲染的控件数量）
_SRC_PAGE_SIZE = 20

#: 数据源弹窗宽度（px）：表单单列布局，760 足够舒适；Streamlit 在窄视口
#: 会自动收缩到视口宽度，避免 large 预设（1280）把输入框拉成一条长条
_SOURCE_DIALOG_WIDTH = 760

#: 单条添加表单涉及的 session_state 键（保存成功后清空，避免误重复提交）
_ADD_FORM_KEYS = (
    "bf_source_name_input", "bf_source_url_input", "bf_source_preview_query",
    "bf_source_json_items", "bf_source_json_title", "bf_source_json_url_field",
    "bf_source_json_summary", "bf_source_json_date", "bf_source_json_token",
    "bf_source_css_item", "bf_source_css_title", "bf_source_css_link",
    "bf_source_css_summary", "bf_source_css_date", "bf_source_css_candidate",
    "bf_source_css_use_candidate", "bf_source_template_pick",
    "bf_source_purpose_search", "bf_source_purpose_briefing",
    "bf_source_category_selector", "bf_source_proxy", "bf_source_auth_type",
    "bf_source_auth_user", "bf_source_auth_pass", "bf_source_auth_cookie",
    "bf_source_type_selector",
)


def _source_type_label(type_id: str) -> str:
    return get_text(_SOURCE_TYPE_LABEL_KEYS.get(type_id, "source_type_web"))


def _adapter_of(rec):
    """记录 → 适配器声明（预置/自建统一入口）；未知类型返回 None。"""
    try:
        from intelnexus.core.search.adapters import adapter_spec
        return adapter_spec(str(rec.get("type") or rec.get("fetch_type") or ""))
    except Exception:
        return None


def _registry_source_names():
    """注册表内的源名集合；注册表不可用时返回 None（调用方按「不写健康表」处理）。

    registry 是按构造参数缓存的进程级单例，任何源增删改后由
    ``_invalidate_source_caches()`` 失效，渲染期反复调用只有首次构造的开销。
    """
    try:
        from intelnexus.core.search.registry import get_registry
        from intelnexus.config.search_settings import get_news_api_key
        return {s.name for s in get_registry(news_api_key=get_news_api_key()).all_sources()}
    except Exception as e:
        logger.warning(f"数据源管理：构造注册表失败，本次不写健康表: {e}")
        return None


def _record_probe_if_exercised(rec, result, registry_names) -> bool:
    """把一次「测试」结论写入健康表——仅当它真的走了检索路径。

    两道闸门缺一不可：
    - 源名在注册表内：健康表是检索管线的熔断依据，不在管线里的源（简报源、
      已停用的预置源）写进去只会制造僵尸条目；
    - 结论带 ``exercised_search=True``：预置源的「测试」只是前置条件 / HTTP
      可达性检查（web / news 甚至零网络直接成功），把它当成功写进健康表会把
      down 源刷回 healthy 并清零失败链。预置源的真实连通性只认
      「源健康检查 → 联网检测」。

    返回是否实际写入；写盘异常只记日志，不影响测试结论展示。
    """
    name = str((rec or {}).get("name") or "")
    if not registry_names or name not in registry_names:
        return False
    res = result or {}
    if not res.get("exercised_search"):
        return False
    try:
        from intelnexus.core.search.health import record_probe_result
        success = bool(res.get("success"))
        record_probe_result(
            name, success, float(res.get("latency_ms") or 0),
            error=None if success else res.get("message"))
        return True
    except Exception as e:
        logger.warning(f"写入探测结论失败 [{name}]: {e}")
        return False


def _source_is_abnormal(rec, health_map: dict, registry_names=None) -> bool:
    """源是否处于需关注状态——按归属只认一个真源。

    - 在检索注册表内的源：**只看健康表**（down / degraded / stale）。它的上次
      测试只是配置校验（预置源探针不写健康表，见 ``_record_probe_if_exercised``），
      一条旧的 ``last_test=False`` 不该推翻健康表的结论，否则这里的「异常」数
      会与健康面板对不上。
    - 不在注册表内的源（简报订阅源、已停用的预置源）：不经过检索管线、没有
      健康统计，**只看上次测试**。
    ``registry_names`` 为 None（注册表不可用）时按用途推断：勾了「参与检索」
    的按注册表内处理。
    """
    name = str(rec.get("name") or "")
    if registry_names is not None:
        in_pipeline = name in registry_names
    else:
        try:
            from intelnexus.config.sources import PURPOSE_SEARCH, source_purposes
            in_pipeline = PURPOSE_SEARCH in source_purposes(rec)
        except Exception:
            in_pipeline = False
    if in_pipeline:
        he = (health_map or {}).get(name)
        if he is None:
            return False
        try:
            from intelnexus.ui.health_view import PROBLEM_STATUSES, status_of
            return status_of(he) in PROBLEM_STATUSES
        except Exception:
            return False
    lt = rec.get("last_test")
    return isinstance(lt, dict) and lt.get("success") is False


def _clear_add_form_state() -> None:
    for k in list(_ADD_FORM_KEYS) + [
        "bf_src_preview", "bf_src_css_detect",
    ]:
        st.session_state.pop(k, None)
    st.session_state["bf_source_type_selector"] = _SOURCE_TYPE_IDS[0]
    st.session_state["bf_source_purpose_search"] = True
    st.session_state["bf_source_purpose_briefing"] = False


def _finish_source_added() -> None:
    """添加成功：标记下轮开头清空表单并重绘；未勾「保存后继续添加」时关闭弹窗。"""
    keep_open = bool(st.session_state.get("bf_source_add_continue"))
    # 不能在控件实例化之后改它们的 session_state 键，延迟到下一次渲染开头清空
    st.session_state["bf_add_form_reset_pending"] = True
    if keep_open:
        # 弹窗保持打开：提示放在弹窗内（弹窗内重绘不一定经过页面级 flash 渲染点）
        st.session_state["bf_add_success_msg"] = get_text("source_added")
        st.rerun()
    st.session_state["bf_show_add_dialog"] = False
    _flash_then_rerun(get_text("source_added"))


def _open_add_dialog_cb(mode: str) -> None:
    """打开「添加数据源」弹窗并选中指定页签（单条 / OPML）。"""
    # 两个弹窗互斥：清掉可能残留的编辑标记，保证一次脚本运行只开一个 dialog
    st.session_state.pop("bf_editing_source_id", None)
    st.session_state["bf_show_add_dialog"] = True
    st.session_state["bf_add_dialog_mode"] = mode


def _open_edit_dialog_cb(sid: str) -> None:
    """打开「编辑数据源」弹窗（清掉添加弹窗标记，避免同时开两个 dialog）。"""
    st.session_state["bf_show_add_dialog"] = False
    st.session_state["bf_editing_source_id"] = sid


def _set_presets_visible_cb(show: bool) -> None:
    st.session_state["bf_src_show_presets"] = bool(show)

def _page_step_cb(delta: int) -> None:
    try:
        cur = int(st.session_state.get("bf_src_page") or 1)
    except (TypeError, ValueError):
        cur = 1
    st.session_state["bf_src_page"] = max(1, cur + int(delta))


def _close_edit_dialog() -> None:
    st.session_state.pop("bf_editing_source_id", None)


def _render_add_source_body():
    from intelnexus.config.sources import (
        add_source, source_fetch_type, supported_purposes,
        PURPOSE_SEARCH, PURPOSE_BRIEFING,
    )

    if st.session_state.pop("bf_add_form_reset_pending", False):
        _clear_add_form_state()
    _add_msg = st.session_state.pop("bf_add_success_msg", None)
    if _add_msg:
        st.success(_add_msg)
    # 从示例填充（可选）：只预填下面的表单字段，不直接入库——仍须走试抓预览 → 保存
    try:
        from intelnexus.config.source_templates import list_templates as _list_tpls
        _tpls = _list_tpls()
    except Exception:
        _tpls = []
    if _tpls:
        def _apply_template_pick():
            try:
                _idx = int(st.session_state.get("bf_source_template_pick") or 0)
            except (TypeError, ValueError):
                _idx = 0
            if _idx <= 0 or _idx > len(_tpls):
                return
            _pl = _tpls[_idx - 1]["payload"]
            _ft = _pl.get("fetch_type", "web_engine")
            st.session_state["bf_source_name_input"] = _pl.get("name", "")
            st.session_state["bf_source_type_selector"] = (
                _ft if _ft in _SOURCE_TYPE_IDS else "web_engine")
            st.session_state["bf_source_url_input"] = (
                _pl.get("site_domain", "") if _ft == "site_scoped"
                else _pl.get("url", ""))
            st.session_state["bf_source_json_items"] = _pl.get("json_items", "")
            st.session_state["bf_source_json_title"] = _pl.get("json_title", "title")
            st.session_state["bf_source_json_url_field"] = _pl.get("json_url", "url")
            st.session_state["bf_source_json_summary"] = _pl.get("json_summary", "")
            st.session_state["bf_source_json_date"] = _pl.get("json_date", "")
            for _fk in ("css_item", "css_title", "css_link", "css_summary", "css_date"):
                st.session_state[f"bf_source_{_fk}"] = _pl.get(_fk, "")
            # 预填内容变了，上一份试抓 / CSS 探测结果作废
            st.session_state.pop("bf_src_preview", None)
            st.session_state.pop("bf_src_css_detect", None)

        st.selectbox(
            get_text("source_template_pick"),
            options=list(range(len(_tpls) + 1)),
            format_func=lambda i: (get_text("source_template_placeholder")
                                   if i == 0 else _tpls[i - 1]["label"]),
            key="bf_source_template_pick",
            on_change=_apply_template_pick,
        )
        _tp_i = st.session_state.get("bf_source_template_pick") or 0
        if (isinstance(_tp_i, int) and 0 < _tp_i <= len(_tpls)
                and _tpls[_tp_i - 1].get("note")):
            st.caption(_tpls[_tp_i - 1]["note"])
    source_name = st.text_input(get_text("source_name"), key="bf_source_name_input")
    if st.session_state.get("bf_source_type_selector") not in _SOURCE_TYPE_IDS:
        st.session_state["bf_source_type_selector"] = _SOURCE_TYPE_IDS[0]
    source_type = st.selectbox(
        get_text("source_type"),
        list(_SOURCE_TYPE_IDS),
        format_func=_source_type_label,
        key="bf_source_type_selector",
    )
    _is_onion = source_type == "onion"
    _is_site_scoped = source_type == "site_scoped"
    _is_json_api = source_type == "json_api"
    _is_css_list = source_type == "css_list"
    _is_rss = source_type == "rss"
    _ft_preview = "rss" if _is_rss else ("onion" if _is_onion else "web_engine")
    if _is_site_scoped or _is_json_api or _is_css_list:
        # 站内检索 / JSON 接口 / 网页列表源固定只用于情报搜索：不展示用途勾选（避免选了简报却无处归属）
        _p_search, _p_brief = True, False
        st.caption(
            get_text("source_json_purpose_note") if _is_json_api
            else (get_text("source_css_purpose_note") if _is_css_list
                  else get_text("source_site_scoped_purpose_note")))
        if _is_site_scoped:
            try:
                from intelnexus.config.search_settings import get_site_search_config
                from intelnexus.core.search.sitesearch import available_providers
                if not available_providers(get_site_search_config()):
                    st.caption(get_text("builtin_row_needs_site_search"))
            except Exception:
                pass
    elif PURPOSE_BRIEFING not in supported_purposes(_ft_preview):
        # 网页模板 / 洋葱源能力上只支持检索：固定仅检索，不给出会抓错页的简报勾选
        _p_search, _p_brief = True, False
        st.caption(get_text("source_search_only_purpose_note"))
    else:
        # 默认只勾「参与情报搜索」：数据源管理的主场景是加检索源（网页模板/洋葱/RSS 检索），
        # 默认勾简报会逼着每条检索源都选一个关注点并被简报再抓一遍
        _pcol1, _pcol2 = st.columns(2)
        with _pcol1:
            _p_search = st.checkbox(get_text("purpose_search"), value=True,
                                    key="bf_source_purpose_search")
        with _pcol2:
            _p_brief = st.checkbox(get_text("purpose_briefing"), value=False,
                                   key="bf_source_purpose_briefing")
    _url_ph = {
        "rss": get_text("source_url_ph_rss"),
        "web_engine": get_text("source_url_ph_web"),
        "json_api": get_text("source_json_url_ph"),
        "css_list": get_text("source_css_url_ph"),
        "site_scoped": get_text("source_domain_ph"),
        "onion": get_text("source_url_ph_onion"),
    }.get(source_type, "")
    _url_label = get_text("source_url")
    if _is_site_scoped:
        _url_label = get_text("source_domain")
    elif _is_json_api:
        _url_label = get_text("source_json_url_template")
    elif _is_css_list:
        _url_label = get_text("source_css_url_label")
    source_url = st.text_input(
        _url_label, key="bf_source_url_input", placeholder=_url_ph)

    # 试抓关键词：URL 模板里的 {query} 用它替换（站内域名源 / onion 不试抓）
    _preview_query = get_text("source_preview_query_default")
    if not (_is_site_scoped or _is_onion):
        _preview_query = st.text_input(
            get_text("source_preview_query"), value=_preview_query,
            key="bf_source_preview_query") or get_text("source_preview_query_default")

    # JSON 接口字段映射：结果数组路径 + 每条结果的字段路径（点号嵌套）
    _json_items = _json_title = _json_url_field = ""
    _json_summary = _json_date = _json_token = ""
    if _is_json_api:
        st.caption(get_text("source_json_path_hint"))
        _json_items = st.text_input(
            get_text("source_json_items"), key="bf_source_json_items",
            placeholder=get_text("source_json_items_ph"))
        _jc1, _jc2 = st.columns(2)
        with _jc1:
            _json_title = st.text_input(
                get_text("source_json_title"), value="title",
                key="bf_source_json_title")
            _json_summary = st.text_input(
                get_text("source_json_summary"), key="bf_source_json_summary",
                placeholder="summary")
        with _jc2:
            _json_url_field = st.text_input(
                get_text("source_json_url_field"), value="url",
                key="bf_source_json_url_field")
            _json_date = st.text_input(
                get_text("source_json_date"), key="bf_source_json_date",
                placeholder="published_at")
        _json_token = st.text_input(
            get_text("source_json_token"), type="password",
            key="bf_source_json_token",
            placeholder=get_text("source_json_token_ph"))

    # 网页列表 CSS 选择器：先自动探测（可选），再手填/使用候选
    _css_item = _css_title = _css_link = _css_summary = _css_date = ""
    _css_use_cand = False
    if _is_css_list:
        st.caption(get_text("source_css_hint"))
        if st.button(get_text("source_css_detect_btn"), key="bf_detect_css_btn"):
            if not source_url.strip():
                st.warning(get_text("fill_fields"))
            else:
                st.session_state["bf_src_css_detect"] = _detect_css_selectors(
                    source_url.strip(), _preview_query)
        _css_det = st.session_state.get("bf_src_css_detect")
        if isinstance(_css_det, dict) and not _css_det.get("success"):
            st.error(str(_css_det.get("message") or ""))
        _css_cands = (list(_css_det.get("candidates") or [])
                      if isinstance(_css_det, dict) and _css_det.get("success") else [])
        if _css_cands:
            st.success(str(_css_det.get("message") or ""))
            _css_ci = st.selectbox(
                get_text("source_css_candidate"),
                options=list(range(len(_css_cands))),
                format_func=lambda i: get_text("source_css_candidate_label").format(
                    selector=_css_cands[i].get("selector", ""),
                    count=_css_cands[i].get("count", 0)),
                key="bf_source_css_candidate")
            _css_use_cand = st.checkbox(
                get_text("source_css_use_candidate"), value=True,
                key="bf_source_css_use_candidate")
            if _css_use_cand:
                _cand = _css_cands[_css_ci]
                _css_item = str(_cand.get("selector") or "")
                _css_title = str(_cand.get("title_selector") or "")
                _css_link = str(_cand.get("link_selector") or "")
        if not _css_use_cand:
            _css_item = st.text_input(
                get_text("source_css_item"), key="bf_source_css_item",
                placeholder=get_text("source_css_item_ph"))
            _css_c1, _css_c2 = st.columns(2)
            with _css_c1:
                _css_title = st.text_input(
                    get_text("source_css_title"), key="bf_source_css_title")
                _css_summary = st.text_input(
                    get_text("source_css_summary"), key="bf_source_css_summary")
            with _css_c2:
                _css_link = st.text_input(
                    get_text("source_css_link"), key="bf_source_css_link",
                    placeholder=get_text("source_css_link_ph"))
                _css_date = st.text_input(
                    get_text("source_css_date"), key="bf_source_css_date")

    # 动态读取关注点配置（含用户自定义）——修复：新关注点无法归属数据源
    categories = _watch_category_options()
    if _p_brief:
        # 关注点只在勾了简报时出现，且必选（不预选）：它决定源进哪份关注点简报；
        # collector 只遍历真实关注点 id，空归属会被静默丢弃、永远不会被采集
        source_category = st.selectbox(
            get_text("source_category"),
            list(categories.keys()),
            index=None,
            placeholder=get_text("source_category_placeholder"),
            format_func=lambda x: categories[x],
            key="bf_source_category_selector"
        ) if categories else None
    else:
        # 仅检索的源不归属关注点（搜索侧按源类别 custom 参与，不看关注点）
        source_category = "custom"

    _requires_proxy, _auth = None, None
    if _is_onion:
        with st.expander(get_text("source_advanced")):
            _requires_proxy = st.checkbox(
                get_text("source_requires_proxy"), value=True, key="bf_source_proxy")
            _auth_none, _auth_basic, _auth_cookie = (
                get_text("source_auth_none"),
                get_text("source_auth_basic"),
                get_text("source_auth_cookie"),
            )
            _auth_sel = st.selectbox(
                get_text("source_auth_type"),
                [_auth_none, _auth_basic, _auth_cookie],
                key="bf_source_auth_type",
            )
            if _auth_sel == _auth_basic:
                _au = st.text_input(get_text("source_auth_user"),
                                    key="bf_source_auth_user").strip()
                _ap = st.text_input(get_text("source_auth_pass"), type="password",
                                    key="bf_source_auth_pass")
                if _au and _ap:
                    import base64 as _b64
                    # 与 UserSource._fetch_onion 的读取约定一致：密码存 base64
                    _auth = {
                        "type": "basic", "username": _au,
                        "password": _b64.b64encode(_ap.encode("utf-8")).decode("utf-8"),
                    }
            elif _auth_sel == _auth_cookie:
                _ac = st.text_input(get_text("source_auth_cookie"),
                                    placeholder=get_text("source_auth_cookie_ph"),
                                    key="bf_source_auth_cookie")
                _cookies = {}
                for _part in _ac.split(";"):
                    if "=" in _part:
                        _ck, _cv = _part.split("=", 1)
                        if _ck.strip():
                            _cookies[_ck.strip()] = _cv.strip()
                if _cookies:
                    _auth = {"type": "cookie", "cookies": _cookies}

    # 试抓预览：可试抓类型先预览 3 条，成功且表单未改才允许保存（防填错白忙）
    _preview_enabled = not (_is_site_scoped or _is_onion)
    _pv_fp = repr((
        source_type, source_url.strip(), _preview_query,
        _json_items.strip(), _json_title.strip(), _json_url_field.strip(),
        _json_summary.strip(), _json_date.strip(), _json_token.strip(),
        _css_item.strip(), _css_title.strip(), _css_link.strip(),
        _css_summary.strip(), _css_date.strip(),
    ))
    if _preview_enabled:
        if st.button(get_text("source_preview_btn"), key="bf_preview_source_btn"):
            _pv_cfg = {
                "name": source_name.strip() or "preview",
                "url": source_url.strip(),
                "fetch_type": ("rss" if _is_rss else
                               ("json_api" if _is_json_api else
                                ("css_list" if _is_css_list else "web_engine"))),
                "json_items": _json_items.strip(),
                "json_title": _json_title.strip(),
                "json_url": _json_url_field.strip(),
                "json_summary": _json_summary.strip(),
                "json_date": _json_date.strip(),
                "css_item": _css_item.strip(),
                "css_title": _css_title.strip(),
                "css_link": _css_link.strip(),
                "css_summary": _css_summary.strip(),
                "css_date": _css_date.strip(),
            }
            if _is_json_api and _json_token.strip():
                _pv_cfg["json_token"] = _json_token.strip()
            _pv_res = _preview_user_source(_pv_cfg, _preview_query)
            st.session_state["bf_src_preview"] = {**_pv_res, "fp": _pv_fp}
        _saved_pv = st.session_state.get("bf_src_preview")
        if isinstance(_saved_pv, dict) and _saved_pv.get("fp") == _pv_fp:
            if _saved_pv.get("success"):
                _pv_items = _saved_pv.get("items") or []
                st.success(get_text("source_preview_ok").format(count=len(_pv_items)))
                for _idx, _it in enumerate(_pv_items, 1):
                    st.markdown(
                        f"{_idx}. **{html.escape(str(_it.get('title', '')))}**  \n"
                        f"   {html.escape(str(_it.get('url', '')))}")
            else:
                st.error(str(_saved_pv.get("message") or get_text("source_preview_failed")))

    def _preview_passed() -> bool:
        _pv = st.session_state.get("bf_src_preview")
        return (isinstance(_pv, dict) and _pv.get("fp") == _pv_fp
                and bool(_pv.get("success")))

    st.checkbox(get_text("source_add_continue"), value=False,
                key="bf_source_add_continue",
                help=get_text("source_add_continue_help"))
    if st.button(get_text("add_source"), key="bf_add_source_btn"):
        source_name, source_url = source_name.strip(), source_url.strip()
        _purposes = []
        if _p_search:
            _purposes.append(PURPOSE_SEARCH)
        if _p_brief:
            _purposes.append(PURPOSE_BRIEFING)
        if not source_name or not source_url:
            st.warning(get_text("fill_fields"))
        elif not _purposes:
            st.warning(get_text("purpose_required"))
        elif _p_brief and not source_category:
            st.error(get_text("source_category_required"))
        elif _is_site_scoped:
            # 站内检索域名源：用户只填「显示名 + 域名」，后端与 Key 走全局搜索服务设置
            from intelnexus.config.sources import normalize_site_domain, add_domain_source
            _host = normalize_site_domain(source_url)
            if not _host:
                st.error(get_text("source_domain_invalid"))
            else:
                try:
                    from intelnexus.core.security.url_guard import validate_external_url
                    _url_ok, _url_reason = validate_external_url(f"https://{_host}")
                except Exception:
                    _url_ok, _url_reason = True, ""
                if not _url_ok:
                    st.error(get_text(f"sec_url_{_url_reason}"))
                elif add_domain_source(source_name, _host):
                    _invalidate_source_caches()
                    _finish_source_added()
                else:
                    st.error(get_text("source_domain_add_failed"))
        elif _is_json_api:
            # JSON 接口源：URL 模板（含 {query}）+ 字段路径，凭证走可选令牌
            from intelnexus.config.sources import add_json_source
            if "{query}" not in source_url:
                st.error(get_text("source_json_query_required"))
            elif not _json_url_field.strip():
                st.error(get_text("source_json_invalid"))
            else:
                try:
                    from intelnexus.core.security.url_guard import validate_external_url
                    _url_ok, _url_reason = validate_external_url(source_url)
                except Exception:
                    _url_ok, _url_reason = True, ""
                if not _url_ok:
                    st.error(get_text(f"sec_url_{_url_reason}"))
                elif not _preview_passed():
                    st.error(get_text("source_preview_required"))
                elif add_json_source(
                        source_name, source_url, items=_json_items,
                        title=_json_title, url_field=_json_url_field,
                        summary=_json_summary, date=_json_date,
                        token=_json_token):
                    _invalidate_source_caches()
                    _finish_source_added()
                else:
                    st.error(get_text("source_json_add_failed"))
        elif _is_css_list:
            # 网页列表源：页面地址 + 列表项选择器（其余字段选择器可选）
            from intelnexus.config.sources import add_css_source
            if not _css_item.strip():
                st.error(get_text("source_css_invalid"))
            else:
                try:
                    from intelnexus.core.security.url_guard import validate_external_url
                    _url_ok, _url_reason = validate_external_url(source_url)
                except Exception:
                    _url_ok, _url_reason = True, ""
                if not _url_ok:
                    st.error(get_text(f"sec_url_{_url_reason}"))
                elif not _preview_passed():
                    st.error(get_text("source_preview_required"))
                elif add_css_source(
                        source_name, source_url, item=_css_item,
                        title=_css_title, link=_css_link,
                        summary=_css_summary, date=_css_date):
                    _invalidate_source_caches()
                    _finish_source_added()
                else:
                    st.error(get_text("source_css_add_failed"))
        else:
            _ft = _ft_preview
            _stype = "rss" if _ft == "rss" else "web"
            if (_ft == "web_engine" and PURPOSE_SEARCH in _purposes
                    and "{query}" not in source_url):
                # 勾选检索的网页模板必须带 {query}，否则检索时永远空结果
                st.error(get_text("source_query_required"))
            else:
                # 入库前 URL 安全校验；校验器不可用时放行原流程（库层 add_source 内仍有兜底校验）
                try:
                    from intelnexus.core.security.url_guard import validate_external_url
                    _url_ok, _url_reason = validate_external_url(source_url)
                except Exception:
                    _url_ok, _url_reason = True, ""
                if not _url_ok:
                    st.error(get_text(f"sec_url_{_url_reason}"))
                elif _preview_enabled and not _preview_passed():
                    st.error(get_text("source_preview_required"))
                elif add_source(_stype, source_name, source_url,
                                source_category or "custom", fetch_type=_ft,
                                purposes=_purposes, requires_proxy=_requires_proxy,
                                auth=_auth):
                    _invalidate_source_caches()
                    _finish_source_added()
                else:
                    st.error(get_text("source_add_failed"))

def _opml_reason_text(reason: str) -> str:
    """把 OPML 预检原因转成当前语言文案；未知原因原样返回。"""
    _known = {
        "duplicate": "opml_reason_duplicate",
        "purpose_unsupported": "opml_reason_purpose_unsupported",
        "invalid_scheme": "opml_reason_invalid_scheme",
        "internal": "opml_reason_internal",
        "rejected": "opml_reason_rejected",
    }
    if reason in _known:
        return get_text(_known[reason])
    key = f"sec_url_{reason}"
    txt = get_text(key)
    return txt if txt != key else reason


def _render_opml_import_body():
    """批量导入 OPML：上传 → 解析预览（可导入/重复/无效明细）→ 选用途 → 确认导入。"""
    from intelnexus.config.sources import (
        OPML_MAX_BYTES, OPML_MAX_ENTRIES, decode_opml_bytes,
        import_sources_opml, preview_opml_import,
    )

    st.caption(get_text("opml_limit_hint").format(
        mb=OPML_MAX_BYTES // (1024 * 1024), max=OPML_MAX_ENTRIES))
    opml_file = st.file_uploader(
        get_text("opml_upload"), type=["opml", "xml"], key="bf_opml_uploader")
    if opml_file is None:
        return
    raw = opml_file.getvalue()
    if len(raw) > OPML_MAX_BYTES:
        st.error(get_text("opml_too_large").format(mb=OPML_MAX_BYTES // (1024 * 1024)))
        return

    content = decode_opml_bytes(raw)
    _cats_now = _watch_category_options()
    _purpose_id = st.radio(
        get_text("opml_purpose"),
        ["search", "briefing"],
        format_func=lambda x: get_text(
            "opml_purpose_search" if x == "search" else "opml_purpose_briefing"),
        horizontal=True,
        key="bf_opml_purpose",
    )
    _purposes = ["search"] if _purpose_id == "search" else ["briefing"]
    if _purpose_id == "search":
        st.caption(get_text("opml_purpose_hint_search"))
        opml_cat = "custom"
    else:
        st.caption(get_text("opml_purpose_hint_briefing"))
        if not _cats_now:
            st.info(get_text("no_watch_categories"))
            return
        opml_cat = st.selectbox(
            get_text("source_category"),
            list(_cats_now.keys()),
            format_func=lambda x: _cats_now[x],
            key="bf_opml_category",
        )

    pv = preview_opml_import(content, purposes=_purposes)
    if pv.get("parse_error") == "parse":
        st.error(get_text("opml_parse_failed"))
        return
    if pv.get("parse_error") == "too_many":
        st.error(get_text("opml_too_many").format(max=OPML_MAX_ENTRIES))
        return
    if pv.get("total", 0) == 0:
        st.warning(get_text("opml_no_feeds"))
        return

    st.caption(get_text("opml_preview_summary").format(
        total=pv["total"], ok=pv["importable"],
        dup=pv["duplicates"], invalid=pv["invalid"]))
    _items = pv.get("items") or []
    _status_lbl = {
        "ok": get_text("opml_status_ok"),
        "duplicate": get_text("opml_status_duplicate"),
        "invalid": get_text("opml_status_invalid"),
    }
    with st.expander(get_text("opml_preview_section"), expanded=pv["importable"] > 0):
        for _it in _items[:5]:
            st.caption(f"{_status_lbl.get(_it['status'], '')} · {_it['name']} — {_it['url']}")
        _bad = [i for i in _items if i["status"] == "invalid"][:5]
        for _it in _bad:
            st.caption(get_text("opml_invalid_reason").format(
                name=_it["name"], reason=_opml_reason_text(_it.get("reason") or "")))
        if len(_items) > 5:
            st.caption(get_text("opml_preview_more").format(rest=len(_items) - 5))

    if pv["importable"] <= 0:
        st.info(get_text("opml_nothing_to_import"))
        return

    if st.button(get_text("opml_import_confirm").format(n=pv["importable"]),
                 key="bf_opml_import_btn", type="primary"):
        if _purpose_id == "briefing" and not opml_cat:
            st.error(get_text("source_category_required"))
            return
        r = import_sources_opml(content, opml_cat, purposes=_purposes)
        if r.get("invalid") == -1:
            st.error(get_text("opml_parse_failed"))
            return
        _invalidate_source_caches()
        st.session_state["bf_show_add_dialog"] = False
        _flash_then_rerun(get_text("opml_import_result").format(
            ok=r["imported"], dup=r["duplicates"], invalid=r["invalid"]))


def _render_source_edit_body(source, categories, _lang):
    """编辑数据源表单（在弹窗中渲染；保存/取消后关闭弹窗）。"""
    from intelnexus.config.sources import (
        PURPOSE_SEARCH, PURPOSE_BRIEFING, source_fetch_type, source_purposes,
        supported_purposes, update_source,
    )
    _sid = source.get("id", "")
    _is_preset = source.get("origin") == "preset"
    _ps = source_purposes(source)
    try:
        _current_ft = source_fetch_type(source)
    except Exception:
        _current_ft = str(source.get("fetch_type") or "web_engine")
    if _current_ft not in _SOURCE_TYPE_IDS:
        _current_ft = "web_engine"

    # 弹窗头部信息条：来源 · 上次测试（类型改由下面的「数据源类型」字段显式展示）。
    st.caption(" · ".join([
        get_text("source_origin_preset" if _is_preset else "source_origin_user"),
        _last_test_text(source),
    ]))

    # 数据源类型：预置源由内置适配器决定（只读）；自建源可与添加弹窗一样切换，
    # 选中的类型直接驱动下方分支的字段与保存结果（原先编辑弹窗没有这个字段，
    # 添加时选错类型只能删掉重建）。
    _type_key = f"bf_edit_type_{_sid}"
    if _is_preset:
        st.text_input(get_text("source_type"),
                      value=_source_type_label(_current_ft),
                      disabled=True, key=_type_key,
                      help=get_text("source_type_preset_locked"))
        _ft_meta = _current_ft
    else:
        if st.session_state.get(_type_key) not in _SOURCE_TYPE_IDS:
            st.session_state[_type_key] = _current_ft
        _ft_meta = st.selectbox(
            get_text("source_type"), list(_SOURCE_TYPE_IDS),
            format_func=_source_type_label, key=_type_key,
            help=get_text("source_type_edit_help"))

    if _is_preset:
        _ad = _adapter_of(source)
        _cfg_old = (source.get("config")
                    if isinstance(source.get("config"), dict) else {})
        _cfg_fields = (tuple(getattr(_ad, "config_fields", ()) or ())
                       if _ad else ())
        edit_name = st.text_input(
            get_text("name_label"), value=source.get("name", ""),
            key=f"bf_edit_name_{_sid}")
        # 适配器声明的可编辑配置字段：文本/URL/密钥 → 输入框；
        # 列表/映射（feeds、categories）→ JSON 文本域
        _cfg_inputs = {}
        _cfg_clear = {}
        for _cf in _cfg_fields:
            _cur = _cfg_old.get(_cf.key, _cf.default)
            _fk = f"bf_edit_cfg_{_sid}_{_cf.key}"
            _fl = _cf.label.resolve(_lang)
            if _cf.kind == "secret":
                _cfg_inputs[_cf.key] = st.text_input(
                    _fl, value="", type="password", key=_fk,
                    placeholder=get_text("source_json_token_keep"))
                if str(_cfg_old.get(_cf.key) or "").strip():
                    _cfg_clear[_cf.key] = st.checkbox(
                        get_text("preset_config_clear_secret"),
                        value=False,
                        key=f"bf_edit_cfg_clear_{_sid}_{_cf.key}")
            elif _cf.kind in ("json", "list"):
                _cfg_inputs[_cf.key] = st.text_area(
                    _fl,
                    value=json.dumps(_cur, ensure_ascii=False, indent=2),
                    key=_fk, height=160)
            else:
                _cfg_inputs[_cf.key] = st.text_input(
                    _fl, value="" if _cur is None else str(_cur),
                    key=_fk)
            if _cf.help.zh:
                st.caption(_cf.help.resolve(_lang))
        # 依赖站内检索服务的源（小红书等）：凭证入口只在这里
        # （由 ProviderSpec 渲染，界面不认识具体厂商；凭证多源共用一份）
        if getattr(_ad, "requires_provider", "") == "site_search":
            from intelnexus.ui.site_search_settings import (
                render_site_search_config)
            render_site_search_config(f"bf_ss_{_sid}")
        st.caption(get_text("preset_edit_note"))
        _pecol1, _pecol2 = st.columns(2)
        _psave_err = None
        with _pecol1:
            if st.button(get_text("save"), key=f"bf_save_{_sid}"):
                _nm = edit_name.strip()
                if not _nm:
                    _psave_err = ("warning", get_text("fill_fields"))
                else:
                    _new_cfg = dict(_cfg_old)
                    _cfg_err = None
                    for _cf in _cfg_fields:
                        _raw = _cfg_inputs.get(_cf.key)
                        if _cf.kind == "secret":
                            # 密钥留空保持现有；勾选「清除」显式清空
                            if _cfg_clear.get(_cf.key):
                                _new_cfg[_cf.key] = ""
                            elif str(_raw or "").strip():
                                _new_cfg[_cf.key] = str(_raw).strip()
                            continue
                        if _cf.kind in ("json", "list"):
                            try:
                                _new_cfg[_cf.key] = json.loads(_raw)
                            except Exception:
                                _cfg_err = get_text(
                                    "preset_config_json_invalid"
                                ).format(field=_cf.label.resolve(_lang))
                                break
                        else:
                            _new_cfg[_cf.key] = str(_raw or "").strip()
                    if _cfg_err:
                        _psave_err = ("error", _cfg_err)
                    elif update_source(
                            _sid, {"name": _nm, "config": _new_cfg}):
                        _invalidate_source_caches()
                        _close_edit_dialog()
                        st.rerun()
                    else:
                        _psave_err = (
                            "error", get_text("source_update_failed"))
        with _pecol2:
            if st.button(get_text("cancel"), key=f"bf_cancel_{_sid}"):
                _close_edit_dialog()
                st.rerun()
        if _psave_err:
            getattr(st, _psave_err[0])(_psave_err[1])
        return
    edit_name = st.text_input(get_text("name_label"), value=source['name'], key=f"bf_edit_name_{source['id']}")
    _edit_scoped = source.get("fetch_type") == "site_scoped"
    _edit_json = source.get("fetch_type") == "json_api"
    _edit_css = source.get("fetch_type") == "css_list"
    _je_items = _je_title = _je_url_field = ""
    _je_summary = _je_date = _je_token = ""
    _ce_item = _ce_title = _ce_link = _ce_summary = _ce_date = ""
    if _edit_scoped:
        edit_url = st.text_input(
            get_text("source_domain"),
            value=source.get("site_domain") or source['url'],
            key=f"bf_edit_url_{source['id']}")
        edit_search, edit_brief = True, False
        st.caption(get_text("source_site_scoped_purpose_note"))
        # 站内检索源取数依赖的凭证入口：就在本源编辑框里
        from intelnexus.ui.site_search_settings import (
            render_site_search_config)
        render_site_search_config(f"bf_ss_{source['id']}")
    elif _edit_json:
        edit_url = st.text_input(
            get_text("source_json_url_template"),
            value=source['url'],
            key=f"bf_edit_url_{source['id']}")
        st.caption(get_text("source_json_path_hint"))
        _je_items = st.text_input(
            get_text("source_json_items"),
            value=source.get("json_items", ""),
            key=f"bf_edit_json_items_{source['id']}",
            placeholder=get_text("source_json_items_ph"))
        _je_c1, _je_c2 = st.columns(2)
        with _je_c1:
            _je_title = st.text_input(
                get_text("source_json_title"),
                value=source.get("json_title", "title"),
                key=f"bf_edit_json_title_{source['id']}")
            _je_summary = st.text_input(
                get_text("source_json_summary"),
                value=source.get("json_summary", ""),
                key=f"bf_edit_json_summary_{source['id']}",
                placeholder="summary")
        with _je_c2:
            _je_url_field = st.text_input(
                get_text("source_json_url_field"),
                value=source.get("json_url", "url"),
                key=f"bf_edit_json_url_{source['id']}")
            _je_date = st.text_input(
                get_text("source_json_date"),
                value=source.get("json_date", ""),
                key=f"bf_edit_json_date_{source['id']}",
                placeholder="published_at")
        _je_token = st.text_input(
            get_text("source_json_token"), value="",
            type="password",
            key=f"bf_edit_json_token_{source['id']}",
            placeholder=get_text("source_json_token_keep"))
        edit_search, edit_brief = True, False
        st.caption(get_text("source_json_purpose_note"))
    elif _edit_css:
        edit_url = st.text_input(
            get_text("source_css_url_label"),
            value=source['url'],
            key=f"bf_edit_url_{source['id']}")
        st.caption(get_text("source_css_hint"))
        _ce_item = st.text_input(
            get_text("source_css_item"),
            value=source.get("css_item", ""),
            key=f"bf_edit_css_item_{source['id']}",
            placeholder=get_text("source_css_item_ph"))
        _ce_c1, _ce_c2 = st.columns(2)
        with _ce_c1:
            _ce_title = st.text_input(
                get_text("source_css_title"),
                value=source.get("css_title", ""),
                key=f"bf_edit_css_title_{source['id']}")
            _ce_summary = st.text_input(
                get_text("source_css_summary"),
                value=source.get("css_summary", ""),
                key=f"bf_edit_css_summary_{source['id']}")
        with _ce_c2:
            _ce_link = st.text_input(
                get_text("source_css_link"),
                value=source.get("css_link", ""),
                key=f"bf_edit_css_link_{source['id']}")
            _ce_date = st.text_input(
                get_text("source_css_date"),
                value=source.get("css_date", ""),
                key=f"bf_edit_css_date_{source['id']}")
        edit_search, edit_brief = True, False
        st.caption(get_text("source_css_purpose_note"))
    else:
        _edit_url_ph = {
            "rss": get_text("source_url_ph_rss"),
            "web_engine": get_text("source_url_ph_web"),
            "onion": get_text("source_url_ph_onion"),
        }.get(_ft_meta, "")
        edit_url = st.text_input(
            get_text("source_url"), value=source['url'],
            key=f"bf_edit_url_{source['id']}", placeholder=_edit_url_ph)
        if PURPOSE_BRIEFING in supported_purposes(_ft_meta):
            _ec1, _ec2 = st.columns(2)
            with _ec1:
                edit_search = st.checkbox(
                    get_text("purpose_search"),
                    value=PURPOSE_SEARCH in _ps,
                    key=f"bf_edit_search_{source['id']}")
            with _ec2:
                edit_brief = st.checkbox(
                    get_text("purpose_briefing"),
                    value=PURPOSE_BRIEFING in _ps,
                    key=f"bf_edit_brief_{source['id']}")
        else:
            # 能力上仅支持检索：固定仅检索，历史脏数据保存后自然收敛
            edit_search, edit_brief = True, False
            st.caption(get_text("source_search_only_purpose_note"))
    # 关注点随「用于简报订阅」显隐：纯检索源不显示、保存时不改归属
    # （此前无论用途都显示且保存时无条件写入，给纯检索源改个名字
    # 会被静默改成第一个关注点）；勾了简报则必选（预填原归属）
    _cat_ids = list(categories.keys())
    edit_cat = source.get("category", "")
    if edit_brief and _cat_ids:
        edit_cat = st.selectbox(
            get_text("source_category"),
            _cat_ids,
            index=(_cat_ids.index(source.get("category"))
                   if source.get("category") in _cat_ids else None),
            placeholder=get_text("source_category_placeholder"),
            format_func=lambda x: categories[x],
            key=f"bf_edit_cat_{source['id']}"
        )
    # 试抓预览（与添加弹窗同源）：改完 URL 先试抓 3 条确认可用，再保存。
    # 仅 RSS / 网页模板可试抓（站内域名源、洋葱源、JSON/CSS 各自分支不走这里）。
    if _ft_meta in ("rss", "web_engine") and not (_edit_scoped or _edit_json or _edit_css):
        _pv_fp = repr((_ft_meta, edit_url.strip()))
        _pv_skey = f"bf_edit_pv_{_sid}"
        if st.button(get_text("source_preview_btn"), key=f"bf_edit_preview_{_sid}"):
            _pv_res = _preview_user_source({
                "name": edit_name.strip() or source.get("name", "") or "preview",
                "url": edit_url.strip(),
                "fetch_type": _ft_meta,
            }, get_text("source_preview_query_default"))
            st.session_state[_pv_skey] = {**_pv_res, "fp": _pv_fp}
        _saved_pv = st.session_state.get(_pv_skey)
        if isinstance(_saved_pv, dict) and _saved_pv.get("fp") == _pv_fp:
            if _saved_pv.get("success"):
                _pv_items = _saved_pv.get("items") or []
                st.success(get_text("source_preview_ok").format(count=len(_pv_items)))
                for _idx, _it in enumerate(_pv_items, 1):
                    st.markdown(
                        f"{_idx}. **{html.escape(str(_it.get('title', '')))}**  \n"
                        f"   {html.escape(str(_it.get('url', '')))}")
            else:
                st.error(str(_saved_pv.get("message") or get_text("source_preview_failed")))
    ecol1, ecol2 = st.columns(2)
    _save_err = None
    # 保存时按当前选中的「数据源类型」落盘（type/fetch_type/source_type 三处保持一致，
    # 与添加弹窗写入的结构相同）；旧类型是洋葱时顺带还原代理标记
    _type_upd = {
        "fetch_type": _ft_meta,
        "type": _ft_meta,
        "source_type": "rss" if _ft_meta == "rss" else "web",
    }
    if _ft_meta == "onion" and not source.get("requires_proxy"):
        _type_upd["requires_proxy"] = True
    elif (_current_ft == "onion" and _ft_meta != "onion"
          and source.get("requires_proxy")):
        _type_upd["requires_proxy"] = False
    with ecol1:
        if st.button(get_text("save"), key=f"bf_save_{source['id']}"):
            # 先归一化再判空：只输入空格的名称/URL 不是有效输入
            name, url = edit_name.strip(), edit_url.strip()
            _new_purposes = []
            if edit_search:
                _new_purposes.append(PURPOSE_SEARCH)
            if edit_brief:
                _new_purposes.append(PURPOSE_BRIEFING)
            if not name or not url:
                _save_err = ("warning", get_text("fill_fields"))
            elif not _new_purposes:
                _save_err = ("warning", get_text("purpose_required"))
            elif edit_brief and not edit_cat:
                _save_err = ("error", get_text("source_category_required"))
            elif (_ft_meta == "web_engine"
                  and PURPOSE_SEARCH in _new_purposes
                  and "{query}" not in url):
                _save_err = ("error", get_text("source_query_required"))
            elif _edit_json and "{query}" not in url:
                _save_err = ("error", get_text("source_json_query_required"))
            elif _edit_json and not _je_url_field.strip():
                _save_err = ("error", get_text("source_json_invalid"))
            elif _edit_css and not _ce_item.strip():
                _save_err = ("error", get_text("source_css_invalid"))
            elif _edit_scoped:
                # 站内检索域名源：域名归一 + 用途固定为检索
                from intelnexus.config.sources import normalize_site_domain
                _dom = normalize_site_domain(url)
                if not _dom:
                    _save_err = ("error", get_text("source_domain_invalid"))
                elif update_source(source['id'], {
                        "name": name, "url": f"https://{_dom}",
                        "site_domain": _dom, "category": "custom",
                        "purposes": [PURPOSE_SEARCH], **_type_upd}):
                    _invalidate_source_caches()
                    _close_edit_dialog()
                    st.rerun()
                else:
                    _save_err = ("error", get_text("source_domain_add_failed"))
            elif _edit_json:
                # JSON 接口源：字段映射随编辑更新；令牌留空保持现有
                _jupd = {
                    "name": name, "url": url,
                    "category": "custom",
                    "purposes": [PURPOSE_SEARCH],
                    "json_items": _je_items.strip(),
                    "json_title": _je_title.strip() or "title",
                    "json_url": _je_url_field.strip() or "url",
                    "json_summary": _je_summary.strip(),
                    "json_date": _je_date.strip(),
                    **_type_upd,
                }
                if _je_token.strip():
                    _jupd["json_token"] = _je_token.strip()
                if update_source(source['id'], _jupd):
                    _invalidate_source_caches()
                    _close_edit_dialog()
                    st.rerun()
                else:
                    _save_err = ("error", get_text("source_json_add_failed"))
            elif _edit_css:
                # 网页列表源：选择器随编辑更新，用途固定为检索
                _cupd = {
                    "name": name, "url": url,
                    "category": "custom",
                    "purposes": [PURPOSE_SEARCH],
                    "css_item": _ce_item.strip(),
                    "css_title": _ce_title.strip(),
                    "css_link": _ce_link.strip(),
                    "css_summary": _ce_summary.strip(),
                    "css_date": _ce_date.strip(),
                    **_type_upd,
                }
                if update_source(source['id'], _cupd):
                    _invalidate_source_caches()
                    _close_edit_dialog()
                    st.rerun()
                else:
                    _save_err = ("error", get_text("source_css_add_failed"))
            # url 变更经库层安全校验；被拒时给出可见提示且不关闭编辑表单
            elif update_source(source['id'], {
                    "name": name, "url": url,
                    "category": edit_cat if edit_brief else "custom",
                    "purposes": list(_new_purposes), **_type_upd}):
                _invalidate_source_caches()
                _close_edit_dialog()
                st.rerun()
            else:
                _save_err = ("error", get_text("sec_url_rejected"))
    with ecol2:
        if st.button(get_text("cancel"), key=f"bf_cancel_{source['id']}"):
            _close_edit_dialog()
            st.rerun()
    # 校验提示占满表单宽度：原先在 1/2 宽的按钮列里会折成竖条
    if _save_err:
        getattr(st, _save_err[0])(_save_err[1])


def _dialog_add_source():
    """添加数据源弹窗体：单条添加 / 批量导入 OPML 两个页签。"""
    if st.session_state.get("bf_add_dialog_mode") not in ("single", "opml"):
        st.session_state["bf_add_dialog_mode"] = "single"
    if st.session_state.get("bf_source_type_selector") not in _SOURCE_TYPE_IDS:
        st.session_state["bf_source_type_selector"] = _SOURCE_TYPE_IDS[0]
    _mode = st.radio(
        get_text("source_add_mode"),
        ["single", "opml"],
        format_func=lambda m: get_text(
            "source_add_mode_single" if m == "single" else "source_add_mode_opml"),
        horizontal=True,
        key="bf_add_dialog_mode",
        label_visibility="collapsed",
    )
    if _mode == "single":
        _render_add_source_body()
    else:
        _render_opml_import_body()


def _close_add_dialog():
    """关闭「添加数据源」弹窗（含点击右上角 X / ESC 关闭）。"""
    st.session_state["bf_show_add_dialog"] = False


def _show_add_dialog():
    # on_dismiss：用户点 X / ESC 关窗时清掉标记。不接这个回调的话标记会一直
    # 留在 session_state，下一次任意 rerun（比如点「编辑」）会先弹添加窗，
    # 同一脚本运行里再弹编辑窗 → Streamlit 报 Only one dialog is allowed。
    st.dialog(get_text("add_data_source"), width=_SOURCE_DIALOG_WIDTH,
              on_dismiss=_close_add_dialog)(_dialog_add_source)()


def _show_edit_dialog(source, categories, lang):
    def _body():
        _render_source_edit_body(source, categories, lang)
    st.dialog(get_text("edit_source_dialog_title"), width=_SOURCE_DIALOG_WIDTH,
              on_dismiss=_close_edit_dialog)(_body)()


def render_data_sources_panel():
    """数据源管理面板：列表常驻 + 筛选/分页 + 添加/导入/编辑弹窗。

    页头三段式（2027-01-02 审计后小切口，此前四段纵向堆叠、12 个同级控件）：
    ① 标题行——卡片左、「导入 OPML / 添加数据源」右（主按钮比次按钮宽，原先
       1.55 : 1.65 倒挂）；② 摘要行——统计左、「仅测试异常 / 批量测试」右（原先
       批量测试独占一段，复选框漂在行中间）；③ 工具条。原先常驻正文的两行说明
       文案移到「系统内置通道」分区头。底部「恢复默认数据源」不再常驻，只在真有
    已删除的内置源时出现（见 ``_restore_link``）。
    """
    # 列宽按按钮实际需求预留：「导入 OPML」在 1440 宽下被截成「导入 OP…」（次按钮默认
    # 左右内边距 24px），这里让出宽度并在 CSS 里把它收成与主按钮同高同内边距
    _title_cols = st.columns([3.9, 1.6, 1.65], gap="small", vertical_alignment="center")
    with _title_cols[0]:
        with st.container(key="bf_src_title"):
            st.markdown('''
            <div class="bf-panel bf-panel--source">
                <div class="bf-label">
                    <span class="bf-label__tag">Sources</span>
                    <span class="bf-label__title">''' + html.escape(get_text("data_source_management")) + '''</span>
                </div>
            </div>
            ''', unsafe_allow_html=True)
    with _title_cols[1]:
        with st.container(key="bf_src_opml"):
            st.button(get_text("import_opml_short"), key="bf_open_opml_dialog",
                      use_container_width=True,
                  on_click=_open_add_dialog_cb, args=("opml",))
    with _title_cols[2]:
        st.button(get_text("add_data_source"), key="bf_open_add_dialog",
                  type="primary", use_container_width=True,
                  on_click=_open_add_dialog_cb, args=("single",))

    try:
        from intelnexus.config.sources import (
            list_source_records, add_source, remove_source, toggle_source,
            update_source, test_source_record, record_test_result, restore_presets,
            source_purposes, supported_purposes, source_fetch_type,
            PURPOSE_SEARCH, PURPOSE_BRIEFING,
        )
        SOURCES_AVAILABLE = True
    except ImportError:
        SOURCES_AVAILABLE = False

    if not SOURCES_AVAILABLE:
        st.markdown(f"<p class='bf-hint bf-hint--warn'>{get_text('module_unavailable')}</p>", unsafe_allow_html=True)
        return

    # 批量启停等外部改动存储后，行内 toggle 的控件状态已过期（会把值翻回去），
    # 在控件实例化之前清掉对应 key，让下一轮以存储真实值为准
    for _tid in st.session_state.pop("bf_pending_toggle_clear", None) or []:
        st.session_state.pop(f"bf_toggle_{_tid}", None)

    records = list_source_records()
    _user_records = [r for r in records if r.get("origin") != "preset"]
    _preset_records = [r for r in records if r.get("origin") == "preset"]
    _lang = st.session_state.get("lang", "zh")
    categories = _watch_category_options()

    # 搜索源健康点（一次读盘）：仅参与检索的源有健康统计，简报源无
    try:
        from intelnexus.core.search.health import get_health_map
        from intelnexus.ui.health_view import (
            dot_class as _hv_dot_class, sample_count as _hv_sample_count,
            format_rate as _hv_format_rate, status_of as _hv_status_of,
        )
        _hn = [str(r.get("name", "")) for r in records
               if PURPOSE_SEARCH in source_purposes(r)]
        _health_map = get_health_map(_hn) if _hn else {}
    except Exception:
        _health_map, _hv_dot_class, _hv_sample_count = {}, None, None
        _hv_format_rate = _hv_status_of = None
    # 注册表内的源名：测试结论写健康表的闸门之一（见 _record_probe_if_exercised）
    _registry_names = _registry_source_names()

    # ---- 摘要行：统计（左）+ 批量测试 / 仅测试异常（右，原先独占一段）----
    _abnormal_n = sum(1 for r in records
                      if _source_is_abnormal(r, _health_map, _registry_names))
    _sum_cols = st.columns([3.4, 2.4, 1.2], gap="small", vertical_alignment="center")
    with _sum_cols[0]:
        if records:
            st.caption(get_text("source_summary").format(
                total=len(records), user=len(_user_records),
                preset=len(_preset_records), abnormal=_abnormal_n))
        else:
            st.caption(get_text("no_sources"))
    with _sum_cols[1]:
        _only_abnormal = st.checkbox(
            get_text("source_test_only_abnormal"), value=False,
            key="bf_src_test_only_abnormal")
    with _sum_cols[2]:
        _batch_clicked = st.button(get_text("batch_test"), key="bf_src_batch_test",
                                   use_container_width=True)

    if not records:
        st.markdown(
            f"<p class='bf-hint'>{get_text('no_sources')} —— {get_text('welcome_step_sources_desc')}</p>",
            unsafe_allow_html=True)
        if st.session_state.get("bf_show_add_dialog"):
            _show_add_dialog()
        return

    # ---- 工具条：搜索 + 来源 / 用途 / 状态筛选 + 排序 ----
    # 「系统随版本内置…」两行说明不再常驻这里，收进下方「系统内置通道」分区头
    # 列宽按最宽文案预留（4 字下拉/按钮不被截断）：搜索框让一点，四个下拉等宽
    _tcols = st.columns([1.85, 1.25, 1.25, 1.25, 1.25], gap="small")
    _src_search = _tcols[0].text_input(
        get_text("search_placeholder"),
        key="bf_src_search",
        placeholder=get_text("search_placeholder"),
        label_visibility="collapsed",
    )
    _src_query = _src_search.strip().lower()
    _origin_filter = _tcols[1].selectbox(
        get_text("source_filter_origin"),
        ["all", "user", "preset"],
        format_func=lambda x: get_text({
            "all": "source_origin_all",
            "user": "source_origin_filter_user",
            "preset": "source_origin_filter_preset",
        }.get(x, "source_origin_all")),
        key="bf_src_origin_filter",
        label_visibility="collapsed",
    )
    _purpose_all, _purpose_inc, _purpose_exc = (
        get_text("purpose_all"),
        get_text("purpose_filter_search"),
        get_text("purpose_filter_briefing"),
    )
    _purpose_filter = _tcols[2].selectbox(
        get_text("source_filter_purpose"),
        [_purpose_all, _purpose_inc, _purpose_exc],
        key="bf_src_purpose_filter",
        label_visibility="collapsed",
    )
    _status_filter = _tcols[3].selectbox(
        get_text("source_filter_status"),
        ["all", "enabled", "disabled", "abnormal"],
        format_func=lambda x: get_text({
            "all": "source_status_all",
            "enabled": "source_status_enabled",
            "disabled": "source_status_disabled",
            "abnormal": "source_status_abnormal",
        }.get(x, "source_status_all")),
        key="bf_src_status_filter",
        label_visibility="collapsed",
    )
    _sort_key = _tcols[4].selectbox(
        get_text("source_sort"),
        ["default", "name", "last_test", "health"],
        format_func=lambda x: get_text({
            "default": "source_sort_default",
            "name": "source_sort_name",
            "last_test": "source_sort_last_test",
            "health": "source_sort_health",
        }.get(x, "source_sort_default")),
        key="bf_src_sort",
        label_visibility="collapsed",
    )

    # 预置区默认折叠（有自建源时），且折叠时不渲染任何预置行
    _override = st.session_state.get("bf_src_show_presets")
    if _override is None:
        _show_presets = (len(_user_records) == 0)
    else:
        _show_presets = bool(_override)
    _hide_presets_by_purpose = (_purpose_filter == _purpose_exc)
    if _origin_filter == "preset":
        _show_presets = True
    if _hide_presets_by_purpose or _origin_filter == "user":
        _show_presets = False

    def _matches(rec) -> bool:
        if not _src_query:
            return True
        hay = [str(rec.get("name", "")), str(rec.get("url", "")),
               _builtin_cat_label(str(rec.get("category") or ""))]
        if rec.get("origin") == "preset":
            _ad = _adapter_of(rec)
            if _ad is not None:
                hay.append(_ad.label.resolve(_lang))
                hay.append(str(_ad.type))
        return any(_src_query in h.lower() for h in hay)

    def _status_ok(rec) -> bool:
        if _status_filter == "enabled":
            return bool(rec.get("enabled", True))
        if _status_filter == "disabled":
            return not bool(rec.get("enabled", True))
        if _status_filter == "abnormal":
            return _source_is_abnormal(rec, _health_map, _registry_names)
        return True

    def _sort_pairs(pairs):
        if _sort_key == "name":
            return sorted(pairs, key=lambda p: str(p[0].get("name", "")).lower())
        if _sort_key == "last_test":
            def _ts(p):
                lt = p[0].get("last_test")
                return str(lt.get("ts") or "") if isinstance(lt, dict) else ""
            return sorted(pairs, key=_ts, reverse=True)
        if _sort_key == "health":
            return sorted(pairs, key=lambda p: (
                0 if _source_is_abnormal(p[0], _health_map, _registry_names) else 1,
                str(p[0].get("name", "")).lower()))
        return pairs

    _filtered_user = []
    if _origin_filter != "preset":
        for _r in _user_records:
            if not _matches(_r) or not _status_ok(_r):
                continue
            _ps = source_purposes(_r)
            if _purpose_filter == _purpose_inc and PURPOSE_SEARCH not in _ps:
                continue
            if _purpose_filter == _purpose_exc and PURPOSE_BRIEFING not in _ps:
                continue
            _filtered_user.append((_r, _ps))
    _filtered_user = _sort_pairs(_filtered_user)

    # 预置源只参与检索：筛「简报订阅」时不展示；折叠时行不渲染，但批量测试目标仍包含它们
    if _origin_filter == "user" or _hide_presets_by_purpose:
        _preset_filtered_all = []
    else:
        _preset_filtered_all = [
            _r for _r in _preset_records
            if _matches(_r) and _status_ok(_r)]
    _preset_filtered_all = _sort_pairs([(_r, [PURPOSE_SEARCH]) for _r in _preset_filtered_all])
    _preset_filtered_all = [p[0] for p in _preset_filtered_all]

    # ---- 批量选择与批量操作（仅当前筛选出的自建/预置行）----
    _sel_ids = [r.get("id", "") for r in records
                if st.session_state.get(f"bf_sel_{r.get('id', '')}")]
    if _sel_ids:
        st.caption(get_text("source_bulk_selected").format(n=len(_sel_ids)))
        _bc = st.columns([1, 1, 1, 3])
        if _bc[0].button(get_text("source_bulk_enable"), key="bf_bulk_enable"):
            _changed = 0
            for _sid in _sel_ids:
                if toggle_source(_sid, True):
                    _changed += 1
            _invalidate_source_caches()
            st.session_state["bf_pending_toggle_clear"] = list(_sel_ids)
            st.session_state.pop("bf_bulk_del_confirm", None)
            _flash_then_rerun(get_text("source_bulk_updated").format(n=_changed))
        if _bc[1].button(get_text("source_bulk_disable"), key="bf_bulk_disable"):
            _changed = 0
            for _sid in _sel_ids:
                if toggle_source(_sid, False):
                    _changed += 1
            _invalidate_source_caches()
            st.session_state["bf_pending_toggle_clear"] = list(_sel_ids)
            st.session_state.pop("bf_bulk_del_confirm", None)
            _flash_then_rerun(get_text("source_bulk_updated").format(n=_changed))
        if not st.session_state.get("bf_bulk_del_confirm"):
            if _bc[2].button(get_text("source_bulk_delete"), key="bf_bulk_delete"):
                st.session_state["bf_bulk_del_confirm"] = True
                st.rerun()
        else:
            st.warning(get_text("source_bulk_confirm").format(n=len(_sel_ids)))
            _dc = st.columns([1, 1, 3])
            if _dc[0].button(get_text("confirm_delete"), key="bf_bulk_del_yes",
                             type="primary"):
                _removed = 0
                for _sid in _sel_ids:
                    if remove_source(_sid):
                        _removed += 1
                _invalidate_source_caches()
                st.session_state.pop("bf_bulk_del_confirm", None)
                _flash_then_rerun(get_text("source_bulk_deleted").format(n=_removed))
            if _dc[1].button(get_text("cancel"), key="bf_bulk_del_no"):
                st.session_state.pop("bf_bulk_del_confirm", None)
                st.rerun()

    # ---- 筛选变更 → 页号回 1；分页切片 ----
    _filter_sig = (_src_query, _origin_filter, _purpose_filter,
                   _status_filter, _sort_key, bool(_show_presets))
    if st.session_state.get("bf_src_filter_sig") != _filter_sig:
        st.session_state["bf_src_filter_sig"] = _filter_sig
        st.session_state["bf_src_page"] = 1
    try:
        _page = int(st.session_state.get("bf_src_page") or 1)
    except (TypeError, ValueError):
        _page = 1

    _display_rows = [
        ("user", _r, _ps, False) for _r, _ps in _filtered_user
    ] + [
        ("preset", _r, [PURPOSE_SEARCH], True) for _r in _preset_filtered_all
    ] if _show_presets else [
        ("user", _r, _ps, False) for _r, _ps in _filtered_user
    ]
    _total_rows = len(_display_rows)
    _pages = max(1, (_total_rows + _SRC_PAGE_SIZE - 1) // _SRC_PAGE_SIZE)
    _page = min(max(1, _page), _pages)
    st.session_state["bf_src_page"] = _page
    _start_i = (_page - 1) * _SRC_PAGE_SIZE
    _page_rows = _display_rows[_start_i:_start_i + _SRC_PAGE_SIZE]

    # 批量测试：按钮与「仅测试异常」在摘要行；测的是当前筛选出的全部行
    # （折叠的预置也测，与旧行为一致）。进度条在本位渲染
    if _batch_clicked:
        st.session_state.bf_src_batch_running = True
    if st.session_state.get("bf_src_batch_running"):
        _rows = []
        _batch_targets = [r for r, _ in _filtered_user] + list(_preset_filtered_all)
        if _only_abnormal:
            _batch_targets = [r for r in _batch_targets
                              if _source_is_abnormal(r, _health_map, _registry_names)]
        from concurrent.futures import ThreadPoolExecutor, as_completed
        _total_t = len(_batch_targets)
        _results_by_id = {}
        try:
            with st.spinner(get_text("testing")):
                _prog = st.progress(0.0, text=get_text("source_batch_testing").format(
                    done=0, total=_total_t)) if _total_t else None
                if _total_t:
                    with ThreadPoolExecutor(max_workers=min(4, _total_t)) as _pool:
                        _futs = {_pool.submit(test_source_record, rec, 8): rec
                                 for rec in _batch_targets}
                        _done = 0
                        for _fut in as_completed(_futs):
                            _rec = _futs[_fut]
                            try:
                                _results_by_id[_rec.get("id", "")] = _fut.result()
                            except Exception as _e:
                                _results_by_id[_rec.get("id", "")] = {
                                    "success": False, "latency_ms": 0,
                                    "message": str(_e)}
                            _done += 1
                            if _prog is not None:
                                _prog.progress(_done / _total_t,
                                               text=get_text("source_batch_testing").format(
                                                   done=_done, total=_total_t))
                for _bs in _batch_targets:
                    _br = _results_by_id.get(_bs.get("id", ""), {})
                    _rows.append({
                        "name": _bs.get("name", ""),
                        "success": bool(_br.get("success")),
                        "latency_ms": _br.get("latency_ms", "—"),
                    })
                    # 只有走了检索路径的结论才写健康表（预置源探针不写，见闸门说明）
                    _record_probe_if_exercised(_bs, _br, _registry_names)
                    try:
                        record_test_result(
                            _bs.get("id", ""), bool(_br.get("success")),
                            float(_br.get("latency_ms") or 0),
                            str(_br.get("message") or ""),
                        )
                    except Exception:
                        pass
        finally:
            try:
                st.session_state["bf_src_batch_results"] = _rows
            except Exception:
                pass
            try:
                st.session_state.bf_src_batch_running = False
            except Exception:
                pass
            try:
                from intelnexus.ui.status_metrics import invalidate_status_metrics
                invalidate_status_metrics()
            except Exception:
                pass
        st.rerun()

    # 批量测试结果固定渲染点（重绘上一轮探测结果，直到下次批量测试覆盖）
    if st.session_state.get("bf_src_batch_results"):
        for _row in st.session_state["bf_src_batch_results"]:
            _bcls = "active" if _row.get("success") else "error"
            _bstatus = get_text("source_ok") if _row.get("success") else get_text("source_fail")
            st.markdown(
                f'<span class="status-dot {_bcls}"></span> '
                f'{html.escape(str(_row.get("name", "")))} — {_bstatus} ({_row.get("latency_ms", "—")}ms)',
                unsafe_allow_html=True,
            )

    if _preset_records and not _user_records:
        st.markdown(
            f"<p class='bf-hint'>{get_text('no_custom_sources')}</p>",
            unsafe_allow_html=True,
        )
    if _hide_presets_by_purpose and _preset_records:
        st.caption(get_text("builtin_excluded_from_briefing_filter"))

    def _display_name(rec) -> str:
        nm = str(rec.get("name") or "")
        if rec.get("origin") == "preset":
            _ad = _adapter_of(rec)
            if _ad is not None and nm == _ad.preset_name:
                return html.escape(_ad.label.resolve(_lang))
        return html.escape(nm)

    # 已删除的内置源数量：>0 才渲染恢复入口，不再常驻一个「恢复默认数据源」大按钮
    _missing_presets = 0
    try:
        from intelnexus.config.sources import _preset_adapters, _preset_id
        _missing_presets = len({_preset_id(a) for a in _preset_adapters()}
                               - {str(r.get("id") or "") for r in records})
    except Exception:
        _missing_presets = 0
    _restore_rendered = False

    def _restore_link() -> None:
        """「恢复 N 个已删除的内置源」文字链；同一 key 一次运行只渲染一次。

        优先落在「系统内置通道」分区头；分区头没渲染到时（预置区折叠、本页没有
        预置行）跟着底部的内置区开关走。被删的内置源按默认配置找回，已改过的不覆盖。
        """
        nonlocal _restore_rendered
        if _missing_presets <= 0 or _restore_rendered:
            return
        if st.button(get_text("restore_deleted_presets_btn").format(n=_missing_presets),
                     key="bf_src_restore_presets",
                     help=get_text("restore_deleted_presets_help")):
            _restored = restore_presets()
            _invalidate_source_caches()
            if _restored:
                _flash_then_rerun(
                    get_text("restore_default_sources_done").format(count=_restored))
            else:
                _flash_then_rerun(get_text("restore_default_sources_none"))
        _restore_rendered = True

    def _row_line2(rec, is_preset: bool) -> str:
        """两行式行的第二行（单行省略，悬停展开）。

        主列只有 ~400px，重要的放前面、次要的放后面，截断只截末尾：实测把网址放在
        上次测试前面时，12 行自建源的测试结论在常驻列宽下被整个截掉。

        - 注册表内的源走检索管线，给**健康表**状态：已停用 · 前置条件警告 · 状态 ·
          成功率 · 最近成功 / 连续失败次数 · 类别。预置源的「测试」只是配置校验
          （探针不写健康表），15 行「未测试」没有任何信息量；已停用且不在管线里的
          预置源没有健康统计，只给「已停用 · 类别」。
        - 自建源：类型 · 关注点 · 上次测试结论 · 网址 · 时间。行首的测试按钮产出的
          就是这条结论，点完立刻能在本行看到。
        """
        parts = []
        if is_preset:
            if not rec.get("enabled", True):
                parts.append(html.escape(get_text("source_status_disabled")))
            _ad = _adapter_of(rec)
            if (_ad is not None and getattr(_ad, "requires_provider", "")
                    and not _provider_ready(_ad.requires_provider)):
                parts.append("⚠ " + html.escape(get_text("builtin_row_needs_site_search")))
            _name = str(rec.get("name") or "")
            if _registry_names is not None:
                in_pipeline = _name in _registry_names
            else:   # 注册表不可用：按用途推断（与 _source_is_abnormal 同口径）
                in_pipeline = PURPOSE_SEARCH in (source_purposes(rec) or [])
            _he = _health_map.get(_name)
            observed = _he is not None and (
                _hv_sample_count(_he) > 0 or getattr(_he, "last_attempt", None))
            if in_pipeline and observed and _hv_status_of is not None:
                _st = _hv_status_of(_he)
                parts.append(f'<span class="bf-src-st-{_st}">'
                             f'{html.escape(get_text("source_" + _st))}</span>')
                if _hv_sample_count(_he) > 0:
                    parts.append(html.escape(get_text("src_meta_rate").format(
                        rate=_hv_format_rate(_he))))
                _ls = getattr(_he, "last_success", None)
                if _ls:
                    parts.append(html.escape(get_text("src_meta_last_ok").format(
                        ts=str(_ls)[5:16].replace("T", " "))))
                else:
                    parts.append(html.escape(get_text("src_meta_never_ok").format(
                        n=getattr(_he, "consecutive_failures", 0) or 0)))
            elif in_pipeline:
                parts.append(html.escape(get_text("src_meta_no_obs")))
            if _ad is not None:
                parts.append(html.escape(
                    _builtin_cat_label(str(rec.get("category") or ""))))
        else:
            _ft_now = rec.get("fetch_type") or rec.get("type") or "web_engine"
            _type_label = {
                "rss": get_text("src_type_short_rss"),
                "onion": get_text("src_type_short_onion"),
                "json_api": get_text("src_type_short_json_api"),
                "css_list": get_text("src_type_short_css_list"),
                "site_scoped": get_text("src_type_short_site_scoped"),
            }.get(_ft_now, get_text("src_type_short_web"))
            _cat_label = categories.get(
                rec.get("category", ""), rec.get("category", "—"))
            parts.append(html.escape(f"[{_type_label}] {_cat_label}"))
            _headline, _ts = _last_test_brief(rec)
            parts.append(_headline)
            # 网址去掉协议头（省 8 个字符，域名留得住）；时间排在最后，列宽不够先截它
            _u = re.sub(r"^https?://", "", str(rec.get("url") or ""))
            if _u:
                parts.append(html.escape(_u[:72] + ("…" if len(_u) > 72 else "")))
            if _ts:
                parts.append(_ts)
        return " · ".join(parts)

    # 两节共用同一套行渲染：自建源在前（我的数据源），预置源在后（系统内置通道）。
    # 列表容器 key 供 CSS 把行间距归零（行间只隔 1px 发丝线）
    with st.container(key="bf_src_list"):
        _last_section = None
        for _sec_key, source, _ps, _is_preset in _page_rows:
            _sid = source.get("id", "")
            if _sec_key != _last_section:
                _last_section = _sec_key
                if _sec_key == "user":
                    st.markdown(
                        f"<div class='bf-sec-head'>{html.escape(get_text('my_sources_section_title'))}"
                        f"（{len(_filtered_user)}）</div>", unsafe_allow_html=True)
                else:
                    # 「系统随版本内置…」说明从页头正文挪到这里，只留一句
                    _sh = st.columns([5.2, 1.8], gap="small", vertical_alignment="center")
                    with _sh[0]:
                        st.markdown(
                            f"<div class='bf-sec-head'>{html.escape(get_text('builtin_section_title'))}"
                            f"（{len(_preset_filtered_all)}）<span class='bf-sec-note'>"
                            f"· {html.escape(get_text('builtin_sources_section_note'))}</span></div>",
                            unsafe_allow_html=True)
                    with _sh[1]:
                        _restore_link()
            _dot = ""
            if PURPOSE_SEARCH in _ps and _hv_dot_class is not None:
                _he = _health_map.get(source.get("name", ""))
                if _he is not None and (
                        _hv_sample_count(_he) > 0
                        or getattr(_he, "last_attempt", None)):
                    _dot = f'<span class="status-dot {_hv_dot_class(_he)}"></span> '
            _origin_tag = (get_text("source_origin_preset") if _is_preset
                           else get_text("source_origin_user"))
            _badge = (get_text("purpose_badge_builtin_search") if _is_preset
                      else _purpose_badge(_ps))
            _test_result = None
            # 两行式（2026-01-02 审计后小切口）：第 1 行 名称+标签 ｜ 测试/编辑/删除 ｜ 开关，
            # 第 2 行 单行元信息。行间只隔 1px 发丝线——原先每行末尾一条 49px 的
            # st.divider，实测行距 129px 里 80px 是纯空白；按钮原先落在第三行约
            # 55% 宽处、开关却在第一行最右，视线要折返。操作列实测只需 ~220px
            # （三颗按钮 213px + 开关间隙），主列多让一档宽度给第二行
            with st.container(key=f"bf_row_{_sid}"):
                _h_sel, _h_main, _h_side = st.columns(
                    [0.3, 3.6, 2.4], gap="small", vertical_alignment="center")
                with _h_sel:
                    st.checkbox(get_text("source_select_label"),
                                key=f"bf_sel_{_sid}", label_visibility="collapsed")
                with _h_main:
                    st.markdown(
                        f'{_dot}**{_display_name(source)}**'
                        f'<span class="bf-src-tags">{html.escape(_origin_tag)} · '
                        f'{html.escape(_badge)}</span>',
                        unsafe_allow_html=True,
                    )
                    st.markdown(
                        f"<div class='bf-src-line2'>{_row_line2(source, _is_preset)}</div>",
                        unsafe_allow_html=True)
                with _h_side:
                    # 操作按钮紧排并靠右，与开关同排（gap 用像素值："small" 实际是
                    # 1rem=16px，视觉上三颗按钮散开；6px 对齐设计稿的紧排密度）
                    with st.container(horizontal=True, gap=6, vertical_alignment="center",
                                      horizontal_alignment="right"):
                        if st.button(get_text("test_source_btn"), key=f"bf_test_{_sid}",
                                     help=get_text("test_source_help")):
                            _test_result = test_source_record(source, timeout=8)
                            try:
                                record_test_result(
                                    _sid, bool(_test_result.get("success")),
                                    float(_test_result.get("latency_ms") or 0),
                                    str(_test_result.get("message") or ""),
                                )
                            except Exception:
                                pass
                            # 只有走了检索路径的结论才写健康表（预置源探针不写，见闸门说明）
                            if _record_probe_if_exercised(source, _test_result, _registry_names):
                                try:
                                    from intelnexus.ui.status_metrics import invalidate_status_metrics
                                    invalidate_status_metrics()
                                except Exception:
                                    pass
                        if st.button(get_text("edit"), key=f"bf_edit_{_sid}",
                                     help=get_text("edit_source_help"),
                                     on_click=_open_edit_dialog_cb, args=(_sid,)):
                            st.rerun()
                        # 二次确认不放窄列里（「确认删除」会被挤成省略号），
                        # 只登记待确认 id，确认条在列表下方整行宽度渲染
                        if st.button(get_text("delete"), key=f"delbtn_src_{_sid}"):
                            st.session_state[f"confirm_del_src_{_sid}"] = True
                            st.rerun()
                        enabled = st.toggle(
                            get_text("enabled_label"), value=source.get("enabled", True),
                            key=f"bf_toggle_{_sid}", label_visibility="collapsed")
                        if enabled != source.get("enabled", True):
                            toggle_source(_sid, enabled)
                            _invalidate_source_caches()
                            st.rerun()

            if _test_result is not None:
                _tmsg = str(_test_result.get("message") or "")
                if _test_result.get("success"):
                    st.success(_tmsg)
                else:
                    st.error(_tmsg)

    # 行内删除的二次确认条：整行宽度渲染，文案与按钮都不挤压
    _del_pending = [k for k in list(st.session_state.keys())
                    if isinstance(k, str) and k.startswith("confirm_del_src_")
                    and st.session_state.get(k)]
    for _ck in _del_pending:
        _del_id = _ck[len("confirm_del_src_"):]
        _del_rec = next((r for r in records if r.get("id") == _del_id), None)
        if _del_rec is None:
            st.session_state.pop(_ck, None)
            continue
        _dc = st.columns([3.4, 1.0, 1.0], gap="small", vertical_alignment="center")
        with _dc[0]:
            st.warning(get_text("source_delete_confirm_msg").format(
                name=str(_del_rec.get("name") or _del_id)))
        if _dc[1].button(get_text("confirm_delete"),
                         key=f"delyes_src_{_del_id}", type="primary",
                         use_container_width=True):
            st.session_state.pop(_ck, None)
            if remove_source(_del_id):
                _invalidate_source_caches()
            st.rerun()
        if _dc[2].button(get_text("cancel"), key=f"delno_src_{_del_id}",
                         use_container_width=True):
            st.session_state.pop(_ck, None)
            st.rerun()

    if not _page_rows:
        st.info(get_text("source_no_match"))

    # 预置区折叠门控：折叠时不渲染行，仅保留一个展开按钮。
    # 分区头没渲染到时（预置区折叠 / 本页无预置行），恢复入口跟着这行的内置区开关
    if _preset_records and not _hide_presets_by_purpose and _origin_filter != "user":
        _fc = st.columns([2.4, 2.0, 2.6], gap="small", vertical_alignment="center")
        if _show_presets and _override is not None:
            with _fc[0]:
                st.button(get_text("source_presets_expanded").format(
                    count=len(_preset_filtered_all)), key="bf_src_toggle_presets",
                    on_click=_set_presets_visible_cb, args=(False,))
        elif not _show_presets:
            with _fc[0]:
                st.button(get_text("source_presets_collapsed").format(
                    count=len(_preset_filtered_all)), key="bf_src_toggle_presets",
                    on_click=_set_presets_visible_cb, args=(True,))
        with _fc[1]:
            _restore_link()

    # ---- 分页器（>20 条才出现）----
    if _total_rows > 0:
        _page_text = get_text("source_page_info").format(
            page=_page, pages=_pages, start=_start_i + 1,
            end=min(_start_i + _SRC_PAGE_SIZE, _total_rows),
            total=_total_rows)
        if _pages > 1:
            _pc = st.columns([1, 3, 1])
            _pc[0].button(get_text("source_prev_page"), key="bf_src_prev_page",
                          disabled=_page <= 1, on_click=_page_step_cb, args=(-1,))
            with _pc[1]:
                st.caption(_page_text)
            _pc[2].button(get_text("source_next_page"), key="bf_src_next_page",
                          disabled=_page >= _pages, on_click=_page_step_cb, args=(1,))
        else:
            st.caption(get_text("source_page_only").format(total=_total_rows))

    # ---- 弹窗：添加数据源 / 编辑数据源 ----
    # 互斥：同一次脚本运行里只能开一个 dialog（Streamlit 会抛
    # StreamlitInvalidLayoutContextError: Only one dialog is allowed...），
    # 用 if/elif 让两个标记即使同时为真也只渲染一个，编辑优先（更贴近用户刚点的按钮）。
    _editing_id = st.session_state.get("bf_editing_source_id")
    _edit_rec = None
    if _editing_id:
        _edit_rec = next((r for r in records if r.get("id") == _editing_id), None)
        if _edit_rec is None:
            st.session_state.pop("bf_editing_source_id", None)
    if _edit_rec is not None:
        _show_edit_dialog(_edit_rec, categories, _lang)
    elif st.session_state.get("bf_show_add_dialog"):
        _show_add_dialog()


def _trigger_manual_push(subscriber_id: str) -> tuple:
    """「立即推送」：交给调度器在后台为该订阅者生成并推送（与定时任务同一条链路）。

    采集 → 生成 → 推送耗时可达数分钟，不能在脚本线程里同步执行（页面会一直
    显示运行中），所以放到后台线程；调度器自身对同一订阅者有重入保护。推送
    结果由调度器写入推送日志，可在「数据分析」查看。

    返回 ``(alert_level, message)`` 而不在函数里直接渲染：调用点位于行内窄列，
    提示必须在卡片整行宽度下显示，否则会被逐字折行成竖条。
    """
    try:
        from intelnexus.briefing.scheduler_registry import get_scheduler
        sched_obj = get_scheduler()
        if not callable(getattr(sched_obj, "trigger_now", None)):
            return ("warning", get_text("sched_off"))
        threading.Thread(
            target=sched_obj.trigger_now, args=(subscriber_id,),
            name="briefing-manual-push", daemon=True,
        ).start()
        return ("success", get_text("manual_push_triggered"))
    except Exception as e:
        logger.error("Manual push trigger failed for %s: %s", subscriber_id, e)
        return ("error", get_text("manual_push_failed"))


def render_subscriptions_panel():
    """订阅者管理面板（绿色标签条）"""
    st.markdown(f'''
    <div class="bf-panel bf-panel--sub">
        <div class="bf-label">
            <span class="bf-label__tag">Subscribers</span>
            <span class="bf-label__title">{get_text("subscription_management")}</span>
        </div>
    ''', unsafe_allow_html=True)

    try:
        from intelnexus.config.subscriptions import (
            get_all_subscribers, add_subscriber, remove_subscriber, update_subscriber,
            get_primary_email,
        )
        SUBSCRIPTION_AVAILABLE = True
    except ImportError:
        SUBSCRIPTION_AVAILABLE = False

    if not SUBSCRIPTION_AVAILABLE:
        st.markdown(f"<p class='bf-hint bf-hint--warn'>{get_text('module_unavailable')}</p>", unsafe_allow_html=True)
        st.markdown('</div>', unsafe_allow_html=True)
        return

    from intelnexus.config.email_settings import (
        get_email_settings, save_email_settings, test_email_settings
    )

    _render_scheduler_status_banner()

    with st.expander(get_text("email_settings"), expanded=False):
        stored_cfg = get_email_settings()

        col_smtp1, col_smtp2 = st.columns(2)
        with col_smtp1:
            smtp_server = st.text_input(
                get_text("smtp_server"),
                value=stored_cfg.get("smtp_server", ""),
                key="bf_smtp_server_input",
                autocomplete="off",
            )
            smtp_port = st.number_input(
                get_text("smtp_port"),
                value=int(stored_cfg.get("smtp_port", 587)),
                key="bf_smtp_port_input"
            )
        with col_smtp2:
            smtp_username = st.text_input(
                get_text("smtp_username"),
                value=stored_cfg.get("username", ""),
                key="bf_smtp_username_input",
                autocomplete="off"
            )
            smtp_password = st.text_input(
                get_text("smtp_password"),
                value=stored_cfg.get("password", ""),
                type="password",
                key="bf_smtp_password_input",
                # new-password 阻止浏览器密码管理器把旧密码视觉回填但不通知前端
                autocomplete="new-password"
            )
        smtp_use_tls = st.checkbox(
            get_text("smtp_use_tls"),
            value=bool(stored_cfg.get("use_tls", True)),
            key="bf_smtp_use_tls_input"
        )

        def _collect_email_cfg() -> dict:
            return {
                "smtp_server": smtp_server.strip(), "smtp_port": int(smtp_port),
                "username": smtp_username.strip(), "password": smtp_password,
                "use_tls": smtp_use_tls
            }

        if st.button(get_text("save_email_settings"), key="bf_save_email_btn"):
            if save_email_settings(_collect_email_cfg()):
                st.success(get_text("email_settings_saved"))
            else:
                st.error(get_text("save_failed"))

        st.caption(get_text("smtp_settings_hint"))
        # 服务端默认值：优先上次保存的测试收件人，否则用 SMTP 用户名（本身就是邮箱）。
        # 浏览器（Edge/Chrome）对邮箱类输入框会自动填充——只改外观、不触发输入事件，
        # 服务端读到的仍是空串；autocomplete="off" 拦不住，故必须给出非空默认值。
        _saved_test_to = str(stored_cfg.get("test_to") or "").strip()
        _default_test_to = _saved_test_to or (
            smtp_username.strip() if "@" in smtp_username.strip() else ""
        )
        test_to = st.text_input(get_text("test_email_to"), value=_default_test_to,
                                key="bf_test_email_to", autocomplete="off")
        if st.button(get_text("send_test_email"), key="bf_send_test_email_btn"):
            cfg_now = _collect_email_cfg()
            # 逐项列出缺失字段：旧版只说「请填写所有必填字段」，浏览器自动填充
            # 只改外观不触发输入事件时，用户看着满格却无从判断缺哪项
            _missing = []
            if not cfg_now["smtp_server"]:
                _missing.append(get_text("smtp_server"))
            if not cfg_now["username"]:
                _missing.append(get_text("smtp_username"))
            if not cfg_now["password"]:
                _missing.append(get_text("smtp_password"))
            if not test_to.strip():
                _missing.append(get_text("test_email_to"))
            if _missing:
                st.warning(get_text("email_test_missing_fields").format(
                    fields="、".join(_missing)))
            else:
                save_email_settings(cfg_now)
                with st.spinner(get_text("testing")):
                    ok = test_email_settings(test_to.strip())
                if ok:
                    st.success(get_text("test_email_sent_ok"))
                else:
                    st.error(get_text("test_email_failed"))

    with st.expander(get_text("add_subscriber")):
        sub_name = st.text_input(get_text("subscriber_name"), key="bf_sub_name_input")
        sub_email = st.text_input(get_text("subscriber_email"), key="bf_sub_email_input")

        st.markdown(f"**{get_text('push_channels')}**")
        col_ch1, col_ch2, col_ch3 = st.columns(3)
        with col_ch1:
            email_enabled = st.checkbox(get_text("push_channel_email"), value=True, key="bf_email_enabled")
        with col_ch2:
            wecom_enabled = st.checkbox(get_text("push_channel_wecom"), value=False, key="bf_wecom_enabled")
        with col_ch3:
            dingtalk_enabled = st.checkbox(get_text("push_channel_dingtalk"), value=False, key="bf_dingtalk_enabled")

        wecom_webhook = dingtalk_webhook = dingtalk_secret = ""
        if wecom_enabled:
            wecom_webhook = st.text_input(get_text("wecom_webhook"), key="bf_wecom_webhook_input")
        if dingtalk_enabled:
            dingtalk_webhook = st.text_input(get_text("dingtalk_webhook"), key="bf_dingtalk_webhook_input")
            dingtalk_secret = st.text_input(get_text("dingtalk_secret"), key="bf_dingtalk_secret_input")

        st.markdown(f"**{get_text('schedule_settings')}**")
        col_time, col_tz = st.columns(2)
        with col_time:
            from datetime import datetime as dt
            push_time = st.time_input(get_text("push_time"), value=dt(2026, 1, 1, 8, 0), key="bf_push_time")
        with col_tz:
            push_timezone = st.selectbox(
                get_text("push_timezone"),
                ["Asia/Shanghai", "America/New_York", "Europe/London", "Asia/Tokyo"],
                key="bf_push_tz"
            )

        day_options = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
        day_labels = [
            get_text("push_days_mon"), get_text("push_days_tue"), get_text("push_days_wed"),
            get_text("push_days_thu"), get_text("push_days_fri"), get_text("push_days_sat"), get_text("push_days_sun")
        ]
        push_days = st.multiselect(
            get_text("push_days"),
            day_options,
            default=["mon", "tue", "wed", "thu", "fri"],
            format_func=lambda x: day_labels[day_options.index(x)],
            key="bf_push_days"
        )

        st.markdown(f"**{get_text('watch_categories')}**")
        categories = _watch_category_options()
        selected_categories = []
        for cat_id, cat_name in categories.items():
            if st.checkbox(cat_name, value=True, key=f"bf_cat_{cat_id}"):
                selected_categories.append(cat_id)
        st.caption(get_text("subs_category_filter_hint"))

        if st.button(get_text("add_subscriber_btn"), key="bf_add_sub_btn"):
            if not sub_name or not sub_email:
                st.warning(get_text("fill_fields"))
            elif not re.match(_EMAIL_PATTERN, sub_email):
                st.warning(get_text("invalid_email"))
            else:
                channels = {
                    "email": {"enabled": email_enabled, "address": sub_email},
                    "wecom": {"enabled": wecom_enabled, "webhook": wecom_webhook},
                    "dingtalk": {"enabled": dingtalk_enabled, "webhook": dingtalk_webhook, "secret": dingtalk_secret}
                }
                schedule = {
                    "time": push_time.strftime("%H:%M"),
                    "timezone": push_timezone,
                    "enabled": True,
                    "days": push_days
                }
                new_sub_id = add_subscriber(sub_name, sub_email, channels, schedule, selected_categories)
                if new_sub_id:
                    from intelnexus.briefing.scheduler_registry import on_subscriber_changed
                    on_subscriber_changed(new_sub_id, "add")
                    _flash_then_rerun(get_text("subscriber_added"))
                else:
                    st.error(get_text("subscriber_add_failed"))

    subscribers = get_all_subscribers()
    if subscribers:
        with st.expander(get_text("manage_subscribers")):
            # 搜索过滤
            _sub_search = st.text_input(
                get_text("search_placeholder"),
                key="bf_sub_search",
                placeholder=get_text("search_placeholder"),
                label_visibility="collapsed",
            )
            _sub_query = _sub_search.strip().lower()
            _filtered_sub = [
                s for s in subscribers
                if not _sub_query
                or _sub_query in s.get("name", "").lower()
                or _sub_query in get_primary_email(s).lower()
            ]

            for sub in _filtered_sub:
                _sid = sub["id"]
                _confirm_flag = f"confirm_del_sub_{_sid}"
                _confirming = bool(st.session_state.get(_confirm_flag))
                _push_feedback = None

                # 每位订阅者一张卡片：信息在左（名称+状态点 / 邮箱），操作在右。
                # 按钮用横向容器按内容宽度排列，不再塞进等宽三等分窄列
                # （那样「立即推送」会被截成「立即推…」）。
                with st.container(key=f"bf_sub_card_{_sid}"):
                    _info_col, _act_col = st.columns([5, 4], vertical_alignment="center")
                    with _info_col:
                        _sub_enabled = bool((sub.get("schedule") or {}).get("enabled"))
                        _dot_cls = "active" if _sub_enabled else "error"
                        _status_txt = get_text(
                            "sub_sched_enabled" if _sub_enabled else "sub_sched_disabled")
                        # 红点必须带文字：无图例的红点会被当成装饰/告警，
                        # 用户看不出「定时推送已停用」（审计 2026-12-28）
                        _dot_html = (
                            f"<span class='status-dot {_dot_cls}' title='{_status_txt}'></span>"
                        )
                        _off_html = (
                            "" if _sub_enabled else
                            f"<span class='bf-sub-off' style='color: var(--accent-red);"
                            f" font-size: 0.85em;'>{_status_txt}</span>"
                        )
                        st.markdown(
                            f"**{html.escape(str(sub.get('name', '')))}**　"
                            f"{_dot_html} {_off_html}",
                            unsafe_allow_html=True,
                        )
                        st.caption(get_primary_email(sub))
                    with _act_col:
                        if not _confirming:
                            with st.container(horizontal=True,
                                              horizontal_alignment="right", gap="small"):
                                if st.button(get_text("manual_push_now"), key=f"bf_push_{_sid}",
                                             help=get_text("manual_push")):
                                    _push_feedback = _trigger_manual_push(_sid)
                                if st.button(get_text("edit"), key=f"bf_edit_sub_{_sid}",
                                             help=get_text("edit_subscriber_help")):
                                    st.session_state[f"editing_sub_{_sid}"] = True
                                    st.rerun()
                                if st.button(get_text("delete"), key=f"delbtn_sub_{_sid}"):
                                    st.session_state[_confirm_flag] = True
                                    st.rerun()

                    # 操作反馈占卡片整行宽度（放在列之外），不再被窄列折成竖条
                    if _push_feedback:
                        _level, _message = _push_feedback
                        getattr(st, _level)(_message)

                    # 删除确认条同样占整行：两按钮不再挤在行内按钮子列里
                    if _confirming:
                        with st.container(horizontal=True, gap="small"):
                            if st.button(get_text("confirm_delete"),
                                         key=f"delyes_sub_{_sid}", type="primary"):
                                if remove_subscriber(_sid):
                                    from intelnexus.briefing.scheduler_registry import \
                                        on_subscriber_changed
                                    on_subscriber_changed(_sid, "remove")
                                    st.session_state.pop(_confirm_flag, None)
                                    st.rerun()
                            if st.button(get_text("cancel"), key=f"delno_sub_{_sid}"):
                                st.session_state[_confirm_flag] = False
                                st.rerun()

                    # 详情收进真正的 expander（原来是「查看详情」纯文本 caption
                    # 假链接 + 永远展开的三行列表）
                    _channels = sub.get("channels", {})
                    _active_channels = [k for k, v in _channels.items()
                                        if isinstance(v, dict) and v.get("enabled")]
                    _schedule = sub.get("schedule", {})
                    _cats = sub.get("categories", [])
                    _cat_names = _watch_category_options()
                    with st.expander(get_text("view_details"), expanded=False,
                                     key=f"bf_sub_details_{_sid}"):
                        st.markdown(
                            f"- {get_text('sub_sched_status')}: {_status_txt}\n"
                            f"- {get_text('push_channels')}: {', '.join(_active_channels) or '—'}\n"
                            f"- {get_text('schedule_settings')}: {_schedule.get('time', '—')} ({_schedule.get('timezone', '—')})\n"
                            f"- {get_text('watch_categories')}: {', '.join(_cat_names.get(c, c) for c in _cats) if _cats else '—'}"
                        )

                # 编辑表单
                # 必须整体包在 st.form 里：裸 text_input 的值在失焦/回车时才提交，
                # 改完直接点「保存」时点击触发的 rerun 可能先跑，保存读到的是旧值；
                # 表单提交会把所有控件值一次性打包，消除这个时序竞态。
                if st.session_state.get(f"editing_sub_{sub['id']}"):
                    _ch = sub.get("channels", {}) or {}
                    _sch = sub.get("schedule", {}) or {}
                    with st.form(key=f"bf_edit_sub_form_{sub['id']}", border=True):
                        st.caption(get_text("edit_label"))
                        edit_name = st.text_input(get_text("name_label"), value=sub.get('name', ''),
                                                  key=f"bf_edit_sub_name_{sub['id']}")
                        edit_email = st.text_input(get_text("subscriber_email"), value=get_primary_email(sub),
                                                   key=f"bf_edit_sub_email_{sub['id']}")

                        e_ch1, e_ch2, e_ch3 = st.columns(3)
                        with e_ch1:
                            edit_email_on = st.checkbox(get_text("push_channel_email"),
                                                        value=(_ch.get("email", {}) or {}).get("enabled", False),
                                                        key=f"bf_ech_email_{sub['id']}")
                        with e_ch2:
                            edit_wecom_on = st.checkbox(get_text("push_channel_wecom"),
                                                        value=(_ch.get("wecom", {}) or {}).get("enabled", False),
                                                        key=f"bf_ech_wecom_{sub['id']}")
                        with e_ch3:
                            edit_ding_on = st.checkbox(get_text("push_channel_dingtalk"),
                                                       value=(_ch.get("dingtalk", {}) or {}).get("enabled", False),
                                                       key=f"bf_ech_ding_{sub['id']}")
                        # webhook/secret 在表单内常驻渲染：表单不会因勾选变化即时 rerun，
                        # 若按勾选条件隐藏，取消勾选再保存时隐藏字段的默认空串会覆盖已存配置
                        edit_wecom_webhook = st.text_input(
                            get_text("wecom_webhook"),
                            value=(_ch.get("wecom", {}) or {}).get("webhook", ""),
                            key=f"bf_ewh_wecom_{sub['id']}")
                        edit_ding_webhook = st.text_input(
                            get_text("dingtalk_webhook"),
                            value=(_ch.get("dingtalk", {}) or {}).get("webhook", ""),
                            key=f"bf_ewh_ding_{sub['id']}")
                        edit_ding_secret = st.text_input(
                            get_text("dingtalk_secret"),
                            value=(_ch.get("dingtalk", {}) or {}).get("secret", ""),
                            type="password",
                            key=f"bf_esec_ding_{sub['id']}")

                        e_sch1, e_sch2 = st.columns(2)
                        with e_sch1:
                            from datetime import time as dtime
                            try:
                                _hh, _mm = map(int, (_sch.get("time", "08:00")).split(":"))
                            except Exception:
                                _hh, _mm = 8, 0
                            edit_push_time = st.time_input(get_text("push_time"),
                                                           value=dtime(_hh, _mm), key=f"bf_etime_{sub['id']}")
                        with e_sch2:
                            _tz_options = ["Asia/Shanghai", "America/New_York", "Europe/London", "Asia/Tokyo"]
                            _cur_tz = _sch.get("timezone", "Asia/Shanghai")
                            edit_tz = st.selectbox(
                                get_text("push_timezone"),
                                _tz_options,
                                index=_tz_options.index(_cur_tz) if _cur_tz in _tz_options else 0,
                                key=f"bf_etz_{sub['id']}"
                            )
                        _day_options = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
                        _day_labels = [
                            get_text("push_days_mon"), get_text("push_days_tue"), get_text("push_days_wed"),
                            get_text("push_days_thu"), get_text("push_days_fri"), get_text("push_days_sat"),
                            get_text("push_days_sun")
                        ]
                        edit_days = st.multiselect(
                            get_text("push_days"),
                            _day_options,
                            default=_sch.get("days", ["mon", "tue", "wed", "thu", "fri"]),
                            format_func=lambda x: _day_labels[_day_options.index(x)],
                            key=f"bf_edays_{sub['id']}"
                        )
                        edit_enabled = st.toggle(get_text("enabled_label"),
                                                 value=_sch.get("enabled", False), key=f"bf_een_{sub['id']}")

                        edit_cats = []
                        for cat_id, cat_name in categories.items():
                            if st.checkbox(cat_name, value=cat_id in _cats, key=f"bf_edit_sub_cat_{sub['id']}_{cat_id}"):
                                edit_cats.append(cat_id)

                        ecol1, ecol2 = st.columns(2)
                        with ecol1:
                            _save_clicked = st.form_submit_button(get_text("save"),
                                                                  key=f"bf_save_sub_{sub['id']}")
                        with ecol2:
                            _cancel_clicked = st.form_submit_button(get_text("cancel"),
                                                                    key=f"bf_cancel_sub_{sub['id']}")

                    if _cancel_clicked:
                        st.session_state[f"editing_sub_{sub['id']}"] = False
                        st.rerun()
                    if _save_clicked:
                        # 与新增表单同一套校验：必填齐全 + 邮箱格式
                        name = edit_name.strip()
                        email = edit_email.strip()
                        if not name or not email or not edit_days:
                            st.warning(get_text("fill_fields"))
                        elif not re.match(_EMAIL_PATTERN, email):
                            st.warning(get_text("invalid_email"))
                        elif update_subscriber(sub['id'], {
                            "name": name,
                            "email": email,
                            "categories": edit_cats,
                            "channels": {
                                "email": {"enabled": edit_email_on, "address": email},
                                "wecom": {"enabled": edit_wecom_on,
                                          "webhook": edit_wecom_webhook.strip()},
                                "dingtalk": {"enabled": edit_ding_on,
                                             "webhook": edit_ding_webhook.strip(),
                                             "secret": edit_ding_secret.strip()}
                            },
                            "schedule": {
                                "time": edit_push_time.strftime("%H:%M"),
                                "timezone": edit_tz,
                                "days": edit_days,
                                "enabled": edit_enabled
                            }
                        }):
                            from intelnexus.briefing.scheduler_registry import on_subscriber_changed
                            on_subscriber_changed(sub['id'], "update")
                            st.session_state[f"editing_sub_{sub['id']}"] = False
                            # 保存成功必须留可见提示：否则卡片沿用原样式无变化时，
                            # 用户分不清「保存成功」和「没保存上」
                            _flash_then_rerun(get_text("subscriber_saved"))
                        else:
                            st.error(get_text("save_failed"))
    else:
        st.markdown(
            f"<p class='bf-hint'>{get_text('no_subscribers')} —— {get_text('welcome_step_subscribers_desc')}</p>",
            unsafe_allow_html=True
        )

    st.markdown('</div>', unsafe_allow_html=True)


def render_watch_categories_panel():
    """关注点管理面板（紫标签条）：新增/编辑/删除关注点，可配置化"""
    st.markdown(f'''
    <div class="bf-panel bf-panel--cat">
        <div class="bf-label">
            <span class="bf-label__tag">Watch</span>
            <span class="bf-label__title">{get_text("watch_categories_mgmt")}</span>
        </div>
    ''', unsafe_allow_html=True)

    try:
        from intelnexus.config.watch_categories import (
            get_all_categories, add_category, remove_category, update_category,
            get_disabled_categories, restore_category, generate_category_id,
        )
        CAT_AVAILABLE = True
    except ImportError:
        CAT_AVAILABLE = False

    if not CAT_AVAILABLE:
        st.markdown(f"<p class='bf-hint bf-hint--warn'>{get_text('module_unavailable')}</p>", unsafe_allow_html=True)
        st.markdown('</div>', unsafe_allow_html=True)
        return

    cats = get_all_categories()

    with st.expander(get_text("add_watch_category")):
        # 关注点 ID 由系统按名称自动生成（内部主键，界面不展示），用户只需填名称/查询
        new_name = st.text_input(get_text("category_name"), key="bf_cat_new_name")
        new_queries = st.text_area(
            get_text("category_queries"),
            placeholder=get_text("category_queries_ph"),
            key="bf_cat_new_queries"
        )
        if st.button(get_text("add_watch_category_btn"), key="bf_cat_add_btn"):
            name = new_name.strip()
            queries = [q.strip() for q in new_queries.splitlines() if q.strip()]
            # 先归一化再判空：只输入空白的「查询」不是有效输入，不能建出没有采集条件的关注点
            if not name or not queries:
                st.warning(get_text("fill_fields"))
            else:
                cfg = {
                    "name": name,
                    "name_en": name,
                    "description": "",
                    "icon": "info",
                    "search_queries": queries,
                    "enabled": True,
                }
                if add_category(generate_category_id(name), cfg):
                    _flash_then_rerun(get_text("watch_category_added"))
                else:
                    st.error(get_text("watch_category_failed"))

    if cats:
        from intelnexus.briefing.config import WATCH_CATEGORIES as _default_cats
        with st.expander(get_text("manage_watch_categories")):
            # 搜索过滤
            _cat_search = st.text_input(
                get_text("search_placeholder"),
                key="bf_cat_search",
                placeholder=get_text("search_placeholder"),
                label_visibility="collapsed",
            )
            _cat_query = _cat_search.strip().lower()
            _filtered_cats = {
                cid: cfg for cid, cfg in cats.items()
                if not _cat_query
                or _cat_query in cfg.get("name", "").lower()
                or _cat_query in cid.lower()
            }

            for cid, cfg in _filtered_cats.items():
                is_enabled = cfg.get("enabled", True)
                col_info, col_toggle, col_actions = st.columns([4, 1, 2])
                with col_info:
                    status_icon = "●" if is_enabled else "○"
                    st.write(f"{status_icon} **{cfg.get('name', cid)}**")
                    st.caption(get_text("category_query_count").format(
                        n=len(cfg.get('search_queries', []))))
                with col_toggle:
                    new_enabled = st.toggle(
                        get_text("enabled_label"), value=is_enabled,
                        key=f"bf_toggle_cat_{cid}",
                        label_visibility="collapsed"
                    )
                    if new_enabled != is_enabled:
                        update_category(cid, {"enabled": new_enabled})
                        st.rerun()
                with col_actions:
                    act_cols = st.columns(2)
                    with act_cols[0]:
                        if st.button(get_text("edit"), key=f"bf_edit_cat_{cid}",
                                     help=get_text("edit_category_help")):
                            st.session_state[f"editing_cat_{cid}"] = True
                            st.rerun()
                    with act_cols[1]:
                        is_default_cat = cid in _default_cats
                        del_label = get_text("disable_default") if is_default_cat else get_text("delete")
                        del_help = (
                            get_text("delete_default_help") if is_default_cat else get_text("delete_custom_help")
                        )
                        if is_default_cat:
                            if st.button(del_label, key=f"bf_del_cat_{cid}", help=del_help):
                                if remove_category(cid):
                                    _flash_then_rerun(get_text("watch_category_disabled"))
                        else:
                            if _delete_with_confirm(f"cat_{cid}", label=del_label, help=del_help):
                                if remove_category(cid):
                                    _flash_then_rerun(get_text("watch_category_deleted"))

                if st.session_state.get(f"editing_cat_{cid}"):
                    with st.container():
                        st.caption(get_text("edit_label"))
                        edit_name = st.text_input(get_text("name_label"), value=cfg.get('name', ''), key=f"bf_edit_cat_name_{cid}")
                        edit_queries = st.text_area(
                            get_text("category_queries"),
                            value='\n'.join(cfg.get('search_queries', [])),
                            key=f"bf_edit_cat_queries_{cid}"
                        )
                        ecol1, ecol2 = st.columns(2)
                        _cat_err = None
                        with ecol1:
                            if st.button(get_text("save"), key=f"bf_save_cat_{cid}"):
                                # 先归一化再判空：空白行不算查询，否则会把采集条件静默清空
                                name = edit_name.strip()
                                queries = [q.strip() for q in edit_queries.splitlines() if q.strip()]
                                if not name or not queries:
                                    _cat_err = get_text("fill_fields")
                                else:
                                    update_category(cid, {
                                        "name": name, "name_en": name,
                                        "search_queries": queries,
                                    })
                                    st.session_state[f"editing_cat_{cid}"] = False
                                    st.rerun()
                        with ecol2:
                            if st.button(get_text("cancel"), key=f"bf_cancel_cat_{cid}"):
                                st.session_state[f"editing_cat_{cid}"] = False
                                st.rerun()
                        # 校验提示占满表单宽度，不挤在 1/2 宽的保存列里
                        if _cat_err:
                            st.warning(_cat_err)

    # 恢复区同时覆盖内置与自定义关注点：自定义关注点被停用后同样会从上面的列表消失，
    # 不在这里给出入口的话，它既恢复不了也删不掉。
    disabled_cats = get_disabled_categories()
    if disabled_cats:
        with st.expander(get_text("restore_defaults")):
            for _dc in disabled_cats:
                did = _dc["id"]
                r_info, r_act = st.columns([4, 1])
                with r_info:
                    st.caption(_dc["name"])
                with r_act:
                    if st.button(get_text("restore_btn"), key=f"bf_restore_cat_{did}"):
                        if restore_category(did):
                            _flash_then_rerun(get_text("watch_category_restored"))

    st.markdown('</div>', unsafe_allow_html=True)



def render_generate_top():
    """置顶生成主操作区（卡片头 + 下方「已选概览▾」折叠 + 右侧「生成简报」主按钮）

    默认已选好类目、推送开启，用户一眼可见直接点「生成简报」。
    卡片头与三个配置面板（Sources/Subscribers/Watch）保持同一视觉语言。
    """
    st.markdown(f'''
    <div class="bf-panel bf-panel--gen">
        <div class="bf-label">
            <span class="bf-label__tag">Generate</span>
            <span class="bf-label__title">{get_text("generate_briefing")}</span>
        </div>
    ''', unsafe_allow_html=True)

    from intelnexus.ui.briefing_runner import render_briefing_generate_controls
    render_briefing_generate_controls(key_prefix="bf", model=None, compact=False, top=True)

    st.markdown('</div>', unsafe_allow_html=True)


def render_briefing_settings():
    """可折叠配置区：用单个 toggle 收起三个配置面板，内部以横向 radio 组织

    点击引导条 step 会设置 st.session_state.bf_expand_settings / bf_active_tab，
    这里用 st.radio 的 index 参数控制默认选中，实现从引导条跳转到对应 tab。
    """
    # 用 toggle 控制配置区显隐（替代 st.expander，避免与面板内二级 expander 嵌套报错）
    expand_state = st.session_state.get("bf_expand_settings", False)
    st.session_state.bf_expand_settings = st.toggle(
        get_text("briefing_settings"),
        value=expand_state,
        key="bf_settings_toggle",
    )
    if not st.session_state.bf_expand_settings:
        return

    with st.container():
        _render_flash()

        tab_labels = [
            get_text("data_source_management"),
            get_text("subscription_management"),
            get_text("watch_categories_mgmt"),
            get_text("analytics_dashboard"),
            get_text("health_tab"),
        ]
        tab_keys = ["sources", "subs", "watch", "analytics", "health"]

        # Marker 供 CSS 把配置区 radio 渲染成 tab 样式
        st.markdown('<div class="bf-settings-tabs-marker" style="display:none"></div>', unsafe_allow_html=True)

        # 用 radio 替代 st.tabs。不传 index：带 key 的 radio 由自身维护选中状态，
        # 若传 index 会在每次 rerun 强制重置选中项，导致要点两下才生效。
        # 切到别的主 Tab 期间本 radio 不渲染，其 widget 状态会被清理；回来时按上次
        # 停留的分区（bf_active_tab）在实例化前回写 key，否则会落回第一个分区。
        last_active = st.session_state.get("bf_active_tab")
        if "bf_settings_tab_radio" not in st.session_state and last_active in tab_keys:
            st.session_state["bf_settings_tab_radio"] = tab_labels[tab_keys.index(last_active)]

        selected_label = st.radio(
            get_text("settings_tabs_label"),
            tab_labels,
            horizontal=True,
            label_visibility="collapsed",
            key="bf_settings_tab_radio",
        )
        active = tab_keys[tab_labels.index(selected_label)]
        st.session_state.bf_active_tab = active

        if active == "sources":
            render_data_sources_panel()
        elif active == "subs":
            render_subscriptions_panel()
        elif active == "analytics":
            from intelnexus.ui.analytics import render_analytics_dashboard
            render_analytics_dashboard()
        elif active == "health":
            from intelnexus.ui.health_dashboard import render_health_overview
            render_health_overview()
        else:
            render_watch_categories_panel()


def _render_onboarding():
    """简报中心 3 步引导条（纯展示 + 悬停提示，不跳转）

    用 session_state 中已有的数据源/订阅者配置进度标注当前到第几步；
    每个步骤为只读卡片，仅通过 help 提供悬停说明，不做点击跳转。
    """
    try:
        from intelnexus.config.sources import get_all_sources
        from intelnexus.config.subscriptions import get_all_subscribers
        sources = get_all_sources()
        subs = get_all_subscribers()
    except ImportError:
        sources, subs = {}, []

    step1_done = bool(sources.get("subscription_sources") or sources.get("custom_sources"))
    step2_done = bool(subs)

    steps = [
        (get_text("welcome_step_sources"), get_text("welcome_step_sources_desc"), step1_done, "sources"),
        (get_text("welcome_step_subscribers"), get_text("welcome_step_subscribers_desc"), step2_done, "subs"),
        (get_text("welcome_step_generate"), get_text("welcome_step_generate_desc"), False, None),
    ]

    st.markdown(f'<p style="color: var(--wb-text-secondary); font-size: 14px; margin: 0 0 12px 0;">{get_text("briefing_welcome_desc")}</p>', unsafe_allow_html=True)

    cols = st.columns(3)
    for i, (title, desc, done, tab_key) in enumerate(steps):
        if done:
            state_class = "bf-step--done"
            icon = "✓"
        elif i == 0 or (i == 1 and step1_done):
            # 当前应做的下一步：前一步已完成则为 current
            state_class = "bf-step--current"
            icon = "→"
        else:
            state_class = "bf-step--pending"
            icon = str(i + 1)
        label = f"{icon}  {title}"
        with cols[i]:
            # 隐藏 marker：携带状态类，供 CSS 经 :has() 给本列 button 上色
            st.markdown(
                f'<div class="bf-step-marker {state_class}" style="display:none"></div>',
                unsafe_allow_html=True,
            )
            # 纯展示卡片：仅悬停提示，点击不跳转（disabled 阻止交互但仍保留 help）
            st.button(
                label,
                key=f"bf_step_{tab_key or 'gen'}",
                use_container_width=True,
                help=desc,
                type="secondary",
                disabled=True,
            )


def render_briefing_center():
    """
    Briefing Center 主渲染函数（方案 A 布局重构）

    布局自上而下：
    - 隐藏标记（CSS :has() 作用域）
    - 3 步引导条（可点击跳转配置区）
    - 置顶生成主操作区（类目/推送/按钮同行 + 高级折叠模型）
    - 可折叠配置区（container + toggle 显隐 + 横向 tab 组织三个面板）
    - 结果输出区（预览 / 条目 / 历史 toggle + 历史列表）
    """
    # 隐藏标记 — 用于 CSS :has() 选择器将 workbench 样式限定到简报 Tab
    st.markdown('<div class="bf-workbench-scope"></div>', unsafe_allow_html=True)

    # 引导条（可点击）
    _render_onboarding()

    # 置顶生成主操作区
    render_generate_top()

    # 可折叠配置区
    render_briefing_settings()

    # 输出区
    render_briefing_preview()
    render_briefing_entries()

    # 历史记录常驻入口（toggle 替代原隐藏 session_state 开关）
    # 消费 load_briefing_for_preview 设置的 pending override：
    # 在 widget 实例化前注入默认值，避免实例化后修改 widget key 报错。
    _pending = st.session_state.pop("_pending_toggle_override", None)
    _toggle_default = _pending if _pending is not None else st.session_state.get("show_briefing_history", False)
    col_hist_toggle, _ = st.columns([2, 4])
    with col_hist_toggle:
        show_hist = st.toggle(
            get_text("show_history"),
            value=_toggle_default,
            key="bf_history_toggle",
        )
        st.session_state.show_briefing_history = show_hist
    render_briefing_history()
