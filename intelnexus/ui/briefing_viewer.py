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


def _builtin_channel_rows() -> list:
    """内置检索通道行数据：完全由 ``source_specs()`` 生成。

    每行字段：name（源短名/健康表键）/ label（展示名）/ category / toggle_key
    （None=常开无开关）/ enabled / requires_provider / requires_ready。
    新增一个 ``sources/<x>.py``（导出 SOURCE）即自动多一行，无需改本文件。
    """
    try:
        from intelnexus.config.search_settings import get_source_toggles
        from intelnexus.core.search.spec import source_specs
        lang = st.session_state.get("lang", "zh")
        toggles = get_source_toggles()
        rows = []
        for spec in source_specs():
            key = spec.toggle_key or None
            rows.append({
                "name": spec.name,
                "label": spec.label.resolve(lang),
                "category": spec.category,
                "toggle_key": key,
                # 有开关的按开关值；常开的无开关，恒为启用
                "enabled": (bool(toggles.get(key, spec.default_enabled))
                            if key else True),
                "requires_provider": spec.requires_provider,
                "requires_ready": _provider_ready(spec.requires_provider),
            })
        return rows
    except Exception as e:
        logger.debug(f"内置检索通道读取失败: {e}")
        return []


def _last_test_text(source_model: dict) -> str:
    """列表行的「上次测试」文案（手动测试落盘的 last_test 字段）。"""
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


def render_data_sources_panel():
    """数据源管理面板（蓝色标签条）"""
    st.markdown(f'''
    <div class="bf-panel bf-panel--source">
        <div class="bf-label">
            <span class="bf-label__tag">Sources</span>
            <span class="bf-label__title">{get_text("data_source_management")}</span>
        </div>
    ''', unsafe_allow_html=True)

    try:
        from intelnexus.config.sources import (
            get_all_sources, add_source, remove_source, toggle_source,
            update_source, test_source, record_test_result, source_purposes,
            PURPOSE_SEARCH, PURPOSE_BRIEFING,
        )
        SOURCES_AVAILABLE = True
    except ImportError:
        SOURCES_AVAILABLE = False

    if not SOURCES_AVAILABLE:
        st.markdown(f"<p class='bf-hint bf-hint--warn'>{get_text('module_unavailable')}</p>", unsafe_allow_html=True)
        st.markdown('</div>', unsafe_allow_html=True)
        return

    with st.expander(get_text("add_data_source")):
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
                _type_by_ft = {
                    "rss": get_text("source_type_rss"),
                    "web_engine": get_text("source_type_web"),
                    "json_api": get_text("source_type_json_api"),
                    "css_list": get_text("source_type_css_list"),
                    "site_scoped": get_text("source_type_site_scoped"),
                }
                st.session_state["bf_source_name_input"] = _pl.get("name", "")
                st.session_state["bf_source_type_selector"] = _type_by_ft.get(
                    _ft, get_text("source_type_web"))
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
        _type_labels = [
            get_text("source_type_rss"),
            get_text("source_type_web"),
            get_text("source_type_json_api"),
            get_text("source_type_css_list"),
            get_text("source_type_site_scoped"),
            get_text("source_type_onion"),
        ]
        source_type = st.selectbox(
            get_text("source_type"),
            _type_labels,
            key="bf_source_type_selector"
        )
        _is_onion = source_type == get_text("source_type_onion")
        _is_site_scoped = source_type == get_text("source_type_site_scoped")
        _is_json_api = source_type == get_text("source_type_json_api")
        _is_css_list = source_type == get_text("source_type_css_list")
        _is_rss = source_type == get_text("source_type_rss")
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
            get_text("source_type_rss"): get_text("source_url_ph_rss"),
            get_text("source_type_web"): get_text("source_url_ph_web"),
            get_text("source_type_json_api"): get_text("source_json_url_ph"),
            get_text("source_type_css_list"): get_text("source_css_url_ph"),
            get_text("source_type_site_scoped"): get_text("source_domain_ph"),
            get_text("source_type_onion"): get_text("source_url_ph_onion"),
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
                        _flash_then_rerun(get_text("source_added"))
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
                        _flash_then_rerun(get_text("source_added"))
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
                        _flash_then_rerun(get_text("source_added"))
                    else:
                        st.error(get_text("source_css_add_failed"))
            else:
                _ft = (
                    "rss" if source_type == get_text("source_type_rss")
                    else ("onion" if _is_onion else "web_engine")
                )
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
                        _flash_then_rerun(get_text("source_added"))
                    else:
                        st.error(get_text("source_add_failed"))

    sources = get_all_sources()
    # 保留段位信息：无 purposes 字段的旧数据按段位推断用途
    _entries = []
    for _bucket in ("subscription_sources", "custom_sources"):
        for _s in sources.get(_bucket, []):
            _entries.append((_s, source_purposes(_s, _bucket)))
    all_sources_list = [s for s, _ in _entries]

    # OPML 批量导入 RSS
    with st.expander(get_text("import_opml")):
        opml_file = st.file_uploader(get_text("opml_upload"), type=["opml", "xml"], key="bf_opml_uploader")
        _cats_now = _watch_category_options()
        if opml_file is not None and _cats_now:
            opml_cat = st.selectbox(
                get_text("source_category"),
                list(_cats_now.keys()),
                format_func=lambda x: _cats_now[x],
                key="bf_opml_category"
            )
            if st.button(get_text("opml_import_btn"), key="bf_opml_import_btn"):
                try:
                    content = opml_file.getvalue().decode("utf-8", errors="replace")
                except Exception:
                    content = ""
                from intelnexus.config.sources import import_sources_opml
                r = import_sources_opml(content, opml_cat)
                if r.get("invalid") == -1:
                    st.error(get_text("opml_parse_failed"))
                else:
                    message = get_text("opml_import_result").format(
                        ok=r["imported"], dup=r["duplicates"])
                    if r["imported"]:
                        _flash_then_rerun(message)
                    st.success(message)
        elif opml_file is not None and not _cats_now:
            st.info(get_text("no_watch_categories"))

    # 内置检索通道（代码注册）与自定义源并入同一张列表：用户视角的「数据源」就是
    # 自己加的 + 系统自带的检索通道；拆成两处会出现「筛参与检索 0 行、侧边栏却 12 行」
    builtin_rows = _builtin_channel_rows()
    if builtin_rows or all_sources_list:
        with st.expander(get_text("manage_sources")):
            if builtin_rows:
                st.caption(get_text("builtin_sources_hint"))
            # 搜索过滤
            _src_search = st.text_input(
                get_text("search_placeholder"),
                key="bf_src_search",
                placeholder=get_text("search_placeholder"),
                label_visibility="collapsed",
            )
            _src_query = _src_search.strip().lower()
            _purpose_all, _purpose_inc, _purpose_exc = (
                get_text("purpose_all"),
                get_text("purpose_filter_search"),
                get_text("purpose_filter_briefing"),
            )
            _purpose_filter = st.selectbox(
                get_text("source_filter_purpose"),
                [_purpose_all, _purpose_inc, _purpose_exc],
                key="bf_src_purpose_filter",
            )
            _filtered_entries = []
            for _s, _ps in _entries:
                if _src_query and not (
                    _src_query in _s.get("name", "").lower()
                    or _src_query in _s.get("url", "").lower()
                ):
                    continue
                if _purpose_filter == _purpose_inc and PURPOSE_SEARCH not in _ps:
                    continue
                if _purpose_filter == _purpose_exc and PURPOSE_BRIEFING not in _ps:
                    continue
                _filtered_entries.append((_s, _ps))
            _filtered_src = [s for s, _ in _filtered_entries]

            # 内置通道只参与「检索」用途：筛「用于简报」时不出现
            _filtered_builtin = []
            if _purpose_filter != _purpose_exc:
                for _b in builtin_rows:
                    if _src_query and not (
                        _src_query in _b["name"].lower()
                        or _src_query in str(_b.get("label", "")).lower()
                        or _src_query in _builtin_cat_label(_b["category"]).lower()
                    ):
                        continue
                    _filtered_builtin.append(_b)

            # 搜索源健康点（一次读盘）：仅参与检索的源有健康统计，简报源无
            try:
                from intelnexus.core.search.health import get_health_map
                from intelnexus.ui.health_view import (
                    dot_class as _hv_dot_class, sample_count as _hv_sample_count,
                )
                _hn = [_b["name"] for _b in _filtered_builtin] + [
                    _s.get("name", "") for _s, _ps in _filtered_entries
                    if PURPOSE_SEARCH in _ps]
                _health_map = get_health_map(_hn) if _hn else {}
            except Exception:
                _health_map, _hv_dot_class, _hv_sample_count = {}, None, None

            # 批量测试
            if st.button(get_text("batch_test"), key="bf_src_batch_test"):
                st.session_state.bf_src_batch_running = True
            if st.session_state.get("bf_src_batch_running"):
                # 探测结论写入健康表（侧边栏/状态栏读盘），仅限注册表白名单：
                # subscription_sources 未注册，写入会被侧边栏 purge_stale_entries 清除。
                # 传参与侧边栏/其他调用点对齐，复用进程内注册表单例，避免重建第二个实例；
                # 失败回退空集（不落盘，仅展示）
                _probe_names = set()
                try:
                    from intelnexus.core.search.registry import get_registry
                    from intelnexus.config.search_settings import get_news_api_key
                    _probe_names = {s.name for s in get_registry(
                        news_api_key=get_news_api_key()).all_sources()}
                except Exception:
                    pass
                # st.rerun() 会丢弃本轮所有内联渲染：逐源结果先收集，经 session_state
                # 持久化，由下方固定渲染点在重绘后重新展示（保留至下次批量测试覆盖）
                _rows = []
                try:
                    with st.spinner(get_text("testing")):
                        for _bs in _filtered_src:
                            _ft = _bs.get("fetch_type", "web_engine")
                            if _ft == "json_api":
                                _br = test_source(_bs["url"], _ft, timeout=8, json_cfg=_bs)
                            elif _ft == "css_list":
                                _br = test_source(_bs["url"], _ft, timeout=8, css_cfg=_bs)
                            else:
                                _br = test_source(_bs["url"], _ft, timeout=8)
                            _rows.append({
                                "name": _bs.get("name", ""),
                                "success": bool(_br.get("success")),
                                "latency_ms": _br.get("latency_ms", "—"),
                            })
                            _bcls = "active" if _br["success"] else "error"
                            _bstatus = get_text("source_ok") if _br["success"] else get_text("source_fail")
                            st.markdown(
                                f'<span class="status-dot {_bcls}"></span> '
                                f'{html.escape(_bs["name"])} — {_bstatus} ({_br.get("latency_ms", "—")}ms)',
                                unsafe_allow_html=True,
                            )
                            # 同步落盘：失败置 degraded（不剔除出搜索管线），成功恢复 healthy；
                            # 写入失败绝不影响探测展示（全异常兜底）
                            try:
                                if _bs.get("name") in _probe_names:
                                    from intelnexus.core.search.health import record_probe_result
                                    record_probe_result(
                                        _bs["name"],
                                        bool(_br.get("success")),
                                        float(_br.get("latency_ms") or 0),
                                        error=None if _br.get("success") else _br.get("message"),
                                    )
                            except Exception:
                                pass
                            # 所有源（含仅简报）都落一条「上次测试」痕迹
                            try:
                                record_test_result(
                                    _bs.get("id", ""), bool(_br.get("success")),
                                    float(_br.get("latency_ms") or 0),
                                    str(_br.get("message") or ""),
                                )
                            except Exception:
                                pass
                finally:
                    # 中途异常也不残留旗标、不遗漏缓存失效；部分结果同样持久化。
                    # 各步独立兜底，单步失败不影响其余清理（RerunException 会跳过后续语句，
                    # 故旗标复位必须在 st.rerun() 之前）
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
                # 刷新页面：侧边栏明细（读盘）与汇总/状态栏/首页（缓存）下次渲染全部拿到最新口径；
                # 探测结果由下方固定渲染点重绘，不随 rerun 丢失
                st.rerun()

            # 批量测试结果固定渲染点：重绘上一轮探测结果（直到下次批量测试覆盖）
            if st.session_state.get("bf_src_batch_results"):
                for _row in st.session_state["bf_src_batch_results"]:
                    _bcls = "active" if _row.get("success") else "error"
                    _bstatus = get_text("source_ok") if _row.get("success") else get_text("source_fail")
                    st.markdown(
                        f'<span class="status-dot {_bcls}"></span> '
                        f'{html.escape(str(_row.get("name", "")))} — {_bstatus} ({_row.get("latency_ms", "—")}ms)',
                        unsafe_allow_html=True,
                    )

            if builtin_rows and not _entries:
                st.markdown(
                    f"<p class='bf-hint'>{get_text('no_custom_sources')}</p>",
                    unsafe_allow_html=True,
                )

            # ---- 内置检索通道行（只读 + 行内启停，开关与侧边栏「源开关」同源）----
            for _b in _filtered_builtin:
                _bname = _b["name"]
                _b_info, _b_toggle, _b_actions = st.columns([3, 1, 3])
                with _b_info:
                    _bdot = ""
                    if _hv_dot_class is not None:
                        _bhe = _health_map.get(_bname)
                        if _bhe is not None and (
                                _hv_sample_count(_bhe) > 0
                                or getattr(_bhe, "last_attempt", None)):
                            _bdot = f'<span class="status-dot {_hv_dot_class(_bhe)}"></span> '
                    _b_label = html.escape(str(_b.get("label") or _bname))
                    st.markdown(
                        f'{_bdot}**{_b_label}**　'
                        f'`{get_text("purpose_badge_builtin")}`　'
                        f'`{get_text("purpose_badge_search")}`',
                        unsafe_allow_html=True,
                    )
                    _b_note = (f'{_builtin_cat_label(_b["category"])} · '
                               f'{get_text("builtin_row_note")}')
                    if (_b.get("requires_provider")
                            and not _b.get("requires_ready", True)):
                        _b_note += f' · ⚠ {get_text("builtin_row_needs_site_search")}'
                    st.caption(_b_note)
                with _b_toggle:
                    if _b["toggle_key"]:
                        _b_on = st.toggle(
                            get_text("enabled_label"), value=_b["enabled"],
                            key=f"bf_btoggle_{_bname}",
                            label_visibility="collapsed",
                        )
                        if _b_on != _b["enabled"]:
                            try:
                                from intelnexus.config.search_settings import (
                                    set_source_toggle)
                                set_source_toggle(_b["toggle_key"], _b_on)
                            except Exception as e:
                                logger.warning(
                                    f"内置通道开关保存失败 {_b['toggle_key']}: {e}")
                            _invalidate_source_caches()
                            st.rerun()
                    else:
                        st.caption(get_text("builtin_row_always_on"))
                with _b_actions:
                    st.caption(get_text("builtin_row_readonly"))

            for source, _ps in _filtered_entries:
                col_info, col_toggle, col_actions = st.columns([3, 1, 3])
                with col_info:
                    _dot = ""
                    if PURPOSE_SEARCH in _ps and _hv_dot_class is not None:
                        _he = _health_map.get(source.get("name", ""))
                        if _he is not None and (
                                _hv_sample_count(_he) > 0
                                or getattr(_he, "last_attempt", None)):
                            _dot = f'<span class="status-dot {_hv_dot_class(_he)}"></span> '
                    st.markdown(
                        f'{_dot}**{html.escape(str(source["name"]))}**　`{_purpose_badge(_ps)}`',
                        unsafe_allow_html=True,
                    )
                    _ft_now = source.get("fetch_type", "web_engine")
                    _type_label = {
                        "rss": "RSS",
                        "onion": get_text("source_type_onion"),
                        "json_api": get_text("source_type_json_api"),
                        "css_list": get_text("source_type_css_list"),
                        "site_scoped": get_text("source_type_site_scoped"),
                    }.get(_ft_now, get_text("source_type_web"))
                    _cat_label = categories.get(source.get("category", ""), source.get("category", "—"))
                    st.caption(f"[{_type_label}] {_cat_label} · {source['url'][:60]}...")
                    st.caption(_last_test_text(source))
                with col_toggle:
                    enabled = st.toggle(get_text("enabled_label"), value=source.get("enabled", True), key=f"bf_toggle_{source['id']}", label_visibility="collapsed")
                    if enabled != source.get("enabled", True):
                        toggle_source(source['id'], enabled)
                        _invalidate_source_caches()
                        st.rerun()
                _test_result = None
                with col_actions:
                    act_cols = st.columns(3)
                    with act_cols[0]:
                        if st.button(get_text("test_source_btn"), key=f"bf_test_{source['id']}",
                                     help=get_text("test_source_help")):
                            fetch_type = source.get("fetch_type", "web_engine")
                            if fetch_type == "json_api":
                                _test_result = test_source(
                                    source['url'], fetch_type, json_cfg=source)
                            elif fetch_type == "css_list":
                                _test_result = test_source(
                                    source['url'], fetch_type, css_cfg=source)
                            else:
                                _test_result = test_source(source['url'], fetch_type)
                            try:
                                record_test_result(
                                    source['id'], bool(_test_result.get("success")),
                                    float(_test_result.get("latency_ms") or 0),
                                    str(_test_result.get("message") or ""),
                                )
                            except Exception:
                                pass
                            if fetch_type == "site_scoped":
                                # 域名源的测试就是站内检索自检：同步写入源健康表
                                try:
                                    from intelnexus.core.search.health import record_probe_result
                                    record_probe_result(
                                        source.get("name", ""),
                                        bool(_test_result.get("success")),
                                        float(_test_result.get("latency_ms") or 0),
                                        error=None if _test_result.get("success")
                                        else _test_result.get("message"),
                                    )
                                    from intelnexus.ui.status_metrics import invalidate_status_metrics
                                    invalidate_status_metrics()
                                except Exception:
                                    pass
                    with act_cols[1]:
                        if st.button(get_text("edit"), key=f"bf_edit_{source['id']}",
                                     help=get_text("edit_source_help")):
                            st.session_state[f"editing_source_{source['id']}"] = True
                            st.rerun()
                    with act_cols[2]:
                        if _delete_with_confirm(f"src_{source['id']}"):
                            if remove_source(source['id']):
                                _invalidate_source_caches()
                                st.rerun()

                # 测试结果占满整行：原先在 3/7 列里再切 1/3（约 130px）的按钮格里，
                # 长消息会被折成竖条
                if _test_result is not None:
                    _tmsg = str(_test_result.get("message") or "")
                    if _test_result.get("success"):
                        st.success(_tmsg)
                    else:
                        st.error(_tmsg)

                # 编辑表单
                if st.session_state.get(f"editing_source_{source['id']}"):
                    with st.container():
                        st.caption(get_text("edit_label"))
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
                            edit_url = st.text_input("URL", value=source['url'], key=f"bf_edit_url_{source['id']}")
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
                        ecol1, ecol2 = st.columns(2)
                        _save_err = None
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
                                elif (source.get("fetch_type") == "web_engine"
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
                                            "purposes": [PURPOSE_SEARCH]}):
                                        _invalidate_source_caches()
                                        st.session_state[f"editing_source_{source['id']}"] = False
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
                                    }
                                    if _je_token.strip():
                                        _jupd["json_token"] = _je_token.strip()
                                    if update_source(source['id'], _jupd):
                                        _invalidate_source_caches()
                                        st.session_state[f"editing_source_{source['id']}"] = False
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
                                    }
                                    if update_source(source['id'], _cupd):
                                        _invalidate_source_caches()
                                        st.session_state[f"editing_source_{source['id']}"] = False
                                        st.rerun()
                                    else:
                                        _save_err = ("error", get_text("source_css_add_failed"))
                                # url 变更经库层安全校验；被拒时给出可见提示且不关闭编辑表单
                                elif update_source(source['id'], {
                                        "name": name, "url": url,
                                        "category": edit_cat if edit_brief else "custom",
                                        "purposes": list(_new_purposes)}):
                                    _invalidate_source_caches()
                                    st.session_state[f"editing_source_{source['id']}"] = False
                                    st.rerun()
                                else:
                                    _save_err = ("error", get_text("sec_url_rejected"))
                        with ecol2:
                            if st.button(get_text("cancel"), key=f"bf_cancel_{source['id']}"):
                                st.session_state[f"editing_source_{source['id']}"] = False
                                st.rerun()
                        # 校验提示占满表单宽度：原先在 1/2 宽的按钮列里会折成竖条
                        if _save_err:
                            getattr(st, _save_err[0])(_save_err[1])
    else:
        st.markdown(
            f"<p class='bf-hint'>{get_text('no_sources')} —— {get_text('welcome_step_sources_desc')}</p>",
            unsafe_allow_html=True
        )

    st.markdown('</div>', unsafe_allow_html=True)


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

    try:
        from intelnexus.briefing.config import BRIEFING_SECTIONS as _sections
    except ImportError:
        _sections = []

    with st.expander(get_text("add_watch_category")):
        # 关注点 ID 由系统按名称自动生成（内部主键，界面不展示），用户只需填名称/板块/查询
        new_name = st.text_input(get_text("category_name"), key="bf_cat_new_name")
        _section_options = [""] + list(_sections)
        new_section = st.selectbox(
            get_text("category_section"),
            _section_options,
            format_func=lambda s: s if s else get_text("category_section_none"),
            key="bf_cat_new_section"
        )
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
                    "section": new_section,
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
                                    update_category(cid, {"name": name, "name_en": name, "search_queries": queries})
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
