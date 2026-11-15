"""
搜索历史面板
=============
对齐简报中心的历史记录 UI：搜索过滤 / 日期范围 / 软删除恢复 / 单条操作 / toggle 控制。
"""

import html
from datetime import datetime

import streamlit as st
from streamlit.runtime.scriptrunner import get_script_run_ctx

from intelnexus.core.logger import get_logger
from intelnexus.ui.i18n import get_text
from intelnexus.ui.icons import icon
from intelnexus.ui import main_tabs

logger = get_logger(__name__)


def _panel_rerun() -> None:
    """面板内 rerun：fragment rerun 中只刷面板，整页 run 语境回退整页。

    streamlit 1.62 的 ``st.rerun(scope="fragment")`` 在整页 run 中（包括
    fragment 函数体随整页内联执行、或点击与表单提交竞态被合并成整页时）会抛
    StreamlitAPIException，因此按 ``ctx.fragment_ids_this_run`` 判定当前
    run 类型后再选 scope；AppTest 的模拟 run 对 fragment 无感知，同样回退。
    """
    ctx = get_script_run_ctx()
    if ctx and ctx.fragment_ids_this_run:
        st.rerun(scope="fragment")
    st.rerun()


@st.cache_data(show_spinner=False, max_entries=16)
def _load_snapshot_cached(entry_id: str, signature: tuple):
    """按变更签名缓存快照读取（R17 Phase1）。

    快照 / KG / 雷达图均为写后不改的产物文件：签名（快照路径 + 三个 mtime）
    不变即命中，免去每次面板交互重复解析约 1MB 快照 JSON（实测 ~29ms/次）。
    st.cache_data 命中返回深拷贝，渲染侧改写不会污染缓存；max_entries=16
    以 LRU 限制长会话内存占用。
    """
    from intelnexus.config.history import get_history_manager

    return get_history_manager().get_snapshot(entry_id)


# ---------------------------------------------------------------------------
# 辅助：两段式删除确认（与 briefing_viewer._delete_with_confirm 同模式）
# ---------------------------------------------------------------------------

def _delete_with_confirm(key: str, label: str = None, use_container_width: bool = False) -> bool:
    """两段式删除确认。返回 True 表示用户已确认。"""
    flag = f"sh_confirm_del_{key}"
    btn_label = label if label is not None else get_text("delete")
    if not st.session_state.get(flag):
        if st.button(btn_label, key=f"sh_delbtn_{key}",
                     use_container_width=use_container_width):
            st.session_state[flag] = True
            _panel_rerun()
        return False
    c_yes, c_no = st.columns(2)
    with c_yes:
        confirmed = st.button(get_text("confirm_delete"), key=f"sh_delyes_{key}",
                              type="primary", use_container_width=use_container_width)
    with c_no:
        cancelled = st.button(get_text("cancel"), key=f"sh_delno_{key}",
                              use_container_width=use_container_width)
    if confirmed:
        st.session_state.pop(flag, None)
        return True
    if cancelled:
        st.session_state.pop(flag, None)
        _panel_rerun()
    return False


# ---------------------------------------------------------------------------
# 辅助：相对时间
# ---------------------------------------------------------------------------

def _relative_time(iso_ts: str) -> str:
    """将 ISO 时间戳转为人类可读的相对时间字符串。"""
    try:
        dt = datetime.fromisoformat(iso_ts)
    except Exception:
        return ""
    now = datetime.now()
    diff = now - dt
    seconds = int(diff.total_seconds())
    if seconds < 60:
        return get_text("search_history_agojust")
    minutes = seconds // 60
    if minutes < 60:
        return get_text("search_history_ago_min").format(n=minutes)
    hours = minutes // 60
    if hours < 24:
        return get_text("search_history_ago_hour").format(n=hours)
    days = hours // 24
    return get_text("search_history_ago_day").format(n=days)


# ---------------------------------------------------------------------------
# 辅助：模式标签
# ---------------------------------------------------------------------------

def _mode_label(mode: str) -> str:
    """将内部模式键映射为 i18n 显示标签。"""
    _MODE_I18N_MAP = {
        "all": "mode_all",
        "web": "mode_web",
        "news": "mode_news",
        "darkweb": "mode_darkweb",
        "threat": "mode_threat",
        "smart": "mode_smart",
        "smart_general": "mode_smart",
    }
    i18n_key = _MODE_I18N_MAP.get(mode, mode)
    label = get_text(i18n_key)
    if label == i18n_key and i18n_key.startswith("mode_"):
        return i18n_key[5:]
    return label


# ---------------------------------------------------------------------------
# 辅助：解析时间戳为日期+时间字符串
# ---------------------------------------------------------------------------

def _parse_timestamp(ts: str):
    """返回 (date_str, time_str) 元组。"""
    try:
        dt = datetime.fromisoformat(ts)
        return dt.strftime("%Y-%m-%d"), dt.strftime("%H:%M")
    except Exception:
        return "", ""


# ---------------------------------------------------------------------------
# 列表分页（R17「卡墙」残余治理）
# ---------------------------------------------------------------------------

# 单页条数：点「查看」触发整页 rerun 时，旧树（列表）与新树（预览）在前端
# delta 重放中短暂互叠（R17 Phase1-revert 记录的现象），互叠时长随元素数
# 增长——65 条 × 每条数个 widget 的全量列表是「乱码方块」体感的主要来源。
# 12 条/页把差量压到原来的 ~1/5。
_HISTORY_PAGE_SIZE = 12


def paginate_entries(entries, page=1, per_page=_HISTORY_PAGE_SIZE):
    """历史列表分页（纯函数）：页码越界自动钳制到有效范围。

    Returns:
        (page_entries, total_pages, page)
    """
    total_pages = max(1, -(-len(entries) // per_page))
    page = min(max(1, int(page)), total_pages)
    start = (page - 1) * per_page
    return entries[start:start + per_page], total_pages, page


# ---------------------------------------------------------------------------
# 辅助：历史回放状态
# ---------------------------------------------------------------------------

def _clear_replay_state(entry_id: str = ""):
    """清理历史回放遗留的 widget 状态（分页游标 / 下载格式选择等）。

    传 ``entry_id`` 时保留该条目的状态（分页游标需在渲染期间存活），
    仅清理其它条目遗留；不传则清空全部 ``hist_`` 前缀键（关闭预览时用）。
    避免 session_state 随查看过的条目数无限累积。
    """
    keep = f"hist_{entry_id}_" if entry_id else ""
    for key in [k for k in st.session_state.keys() if str(k).startswith("hist_")]:
        if keep and str(key).startswith(keep):
            continue
        st.session_state.pop(key, None)


# ---------------------------------------------------------------------------
# 预览渲染（对齐简报中心 render_briefing_preview）
# ---------------------------------------------------------------------------

def render_search_preview():
    """渲染搜索历史预览区域（对齐简报中心 render_briefing_preview）。

    守卫条件：st.session_state.current_search_view 存在且非空
    显示内容：完整搜索报告 + 关闭按钮
    """
    view = st.session_state.get("current_search_view")
    if not view:
        return

    entry_id = view.get("id", "")

    # 切换条目时清理上一条目遗留的回放状态（保留当前条目，分页游标需存活）
    _clear_replay_state(entry_id)

    header_cols = st.columns([5, 1])
    with header_cols[0]:
        st.markdown(f'<div class="sh-output__header">{get_text("search_history_preview")}</div>', unsafe_allow_html=True)
    with header_cols[1]:
        if st.button(get_text("close"), key="sh_preview_close", use_container_width=True):
            st.session_state.current_search_view = None
            _clear_replay_state()
            _panel_rerun()

    rendered = False

    # 有完整快照时，还原搜索当时页面上的全部内容
    # （查询卡/统计条/报告+TL;DR/可信度/摘要/冲突/图谱/证据链/行动项/下载/结果列表）
    if view.get("has_snapshot"):
        # 延迟 import：results_view 反向依赖多个结果渲染模块，避免模块级环依赖
        from intelnexus.ui.results_view import render_history_snapshot
        try:
            from intelnexus.config.history import get_history_manager
            _mgr = get_history_manager()
            _sig = _mgr.snapshot_signature(entry_id)
            # R17 Phase1：签名不变直接命中缓存，免重复解析约 1MB 快照 JSON
            snapshot = _load_snapshot_cached(entry_id, _sig) if _sig else None
        except Exception:
            logger.exception(f"读取搜索快照失败: {entry_id}")
            snapshot = None
        if snapshot:
            # key_prefix 隔离 widget 命名空间：历史详情与实时结果可能同页共存。
            # 快照是磁盘上的持久文件（可能被手改/半写入），渲染同样兜底：
            # 异常时降级为报告文本，避免整页报错。
            try:
                with st.container(key="sh-output"):
                    rendered = render_history_snapshot(
                        snapshot, key_prefix=f"hist_{entry_id}_")
            except Exception:
                logger.exception(f"历史快照渲染失败，降级为报告文本: {entry_id}")
                rendered = False
        if not rendered:
            # 快照缺失/损坏/渲染失败：提示后降级为报告文本
            st.caption(get_text("search_history_snapshot_missing"))

    if not rendered:
        report_content = view.get("report_content", "")

        with st.container(key="sh-output"):
            if report_content:
                # 显示完整报告内容（对齐简报中心 st.markdown(current_briefing)）
                st.markdown(report_content)
            else:
                # 旧记录无报告内容，回退显示元数据
                query_text = view.get("query", "")
                mode_lbl = _mode_label(view.get("mode", ""))
                model = view.get("model", "")
                count = view.get("results_count", 0)
                ts = view.get("timestamp", "")
                date_str, time_str = _parse_timestamp(ts)
                rel_time = _relative_time(ts)

                st.markdown(
                    f'<div class="sh-preview__row">'
                    f'<span class="sh-preview__label">{get_text("search_history_query")}:</span>'
                    f'<span class="sh-preview__value">{html.escape(query_text)}</span>'
                    f'</div>',
                    unsafe_allow_html=True,
                )
                st.markdown(
                    f'<div class="sh-preview__row">'
                    f'<span class="sh-preview__label">{get_text("search_history_mode")}:</span>'
                    f'<span class="sh-preview__badge">{html.escape(mode_lbl)}</span>'
                    f'</div>',
                    unsafe_allow_html=True,
                )
                if model:
                    st.markdown(
                        f'<div class="sh-preview__row">'
                        f'<span class="sh-preview__label">{get_text("search_history_model")}:</span>'
                        f'<span class="sh-preview__value">{html.escape(model)}</span>'
                        f'</div>',
                        unsafe_allow_html=True,
                    )
                st.markdown(
                    f'<div class="sh-preview__row">'
                    f'<span class="sh-preview__label">{get_text("search_history_time")}:</span>'
                    f'<span class="sh-preview__value">{date_str} {time_str} ({html.escape(rel_time)})</span>'
                    f'</div>',
                    unsafe_allow_html=True,
                )
                st.markdown(
                    f'<div class="sh-preview__row">'
                    f'<span class="sh-preview__label">{get_text("search_history_results_label")}:</span>'
                    f'<span class="sh-preview__value">{count}</span>'
                    f'</div>',
                    unsafe_allow_html=True,
                )

        # 操作按钮：重新搜索（不再放关闭按钮，头部已有关闭）
        btn_cols = st.columns(2)
        with btn_cols[0]:
            query_text = view.get("query", "")
            if st.button(get_text("search_history_rerun"), key="sh_preview_rerun", use_container_width=True):
                st.session_state.query_input = query_text
                st.session_state.search_mode = view.get("mode", "all")
                st.session_state["_sh_pending_query"] = query_text
                st.session_state.current_search_view = None
                main_tabs.request_tab(st.session_state, main_tabs.TAB_SEARCH)
                st.rerun()


# ---------------------------------------------------------------------------
# 主渲染
# ---------------------------------------------------------------------------

def render_search_history():
    """渲染搜索历史面板（对齐简报中心 render_briefing_history）。

    守卫条件：st.session_state.show_search_history 为 True

    R17 Phase1 曾将整个面板包进 @st.fragment（面板内交互只 rerun 面板）。
    Phase1-revert（2026-10-21 演示日下午）：真实浏览器实测发现 fragment
    rerun 中子树形状剧变（列表↔预览切换、条目数可变）时，1.62 前端 delta
    重放会把后续元素错放进横向块——历史条目横向流排、按钮挤成一字宽竖排、
    预览与列表同屏，且定型态不自愈。AppTest 对 fragment 零感知（点击走
    整页回退路径），故单测无法拦截。演示日稳定性优先，回退整页 rerun；
    R17 基础修复（预览让位/弱相关分页/反馈预载/快照签名缓存）全部保留，
    转场混排已压缩到秒级。_panel_rerun 保留（现恒走整页分支），待
    Streamlit 升级或 Phase 2 重设计后再评估重新启用 fragment。
    """
    if not st.session_state.get("show_search_history"):
        return

    # R17：正在查看某条记录时，预览「替换」整张列表——点「查看」应直接呈现
    # 该记录内容，而不是在其下方继续渲染整张历史列表（58 条 × 十余个 widget）。
    # 旧行为两个代价：① 点「查看」后的整页 rerun 中，新旧两棵元素树在前端
    # 原地互叠，铺出一屏排版错乱的「卡墙」；② 每次查看/翻页都要多渲染上千个
    # 列表元素。点「关闭」返回列表。
    if st.session_state.get("current_search_view"):
        render_search_preview()
        return

    # 无预览时渲染列表（render_search_preview 内部空守卫，保持防御调用）
    render_search_preview()

    from intelnexus.config.history import get_history_manager
    history_mgr = get_history_manager()

    # 读全量（含软删除）以便恢复面板使用
    all_entries = history_mgr.get_history(limit=100, include_deleted=True)
    visible = [e for e in all_entries if not e.get("deleted")]
    deleted = [e for e in all_entries if e.get("deleted")]

    with st.container(key="sh-history"):
        # 标题行
        header_html = f"""
        <div class="sh-header">
            <div class="sh-title-row">
                {icon('history', size='sm', color='blue')}
                <span class="sh-title">{get_text('search_history_title')}</span>
                <span class="sh-count">{len(visible)}</span>
            </div>
        </div>
        """
        st.markdown(header_html, unsafe_allow_html=True)

        if not visible and not deleted:
            st.markdown(
                f'<div class="sh-empty">{icon("search", "sm", "gray")} '
                f'{get_text("search_history_empty")}</div>',
                unsafe_allow_html=True,
            )
            return

        # ---- 搜索 & 日期过滤栏 ----
        f_search, f_from, f_to = st.columns([3, 1, 1])
        with f_search:
            search_q = st.text_input(
                get_text("history_search"),
                key="sh_hist_search",
                placeholder=get_text("history_search"),
                label_visibility="collapsed",
            )
        with f_from:
            date_from = st.date_input(
                get_text("history_date_from"),
                value=None,
                key="sh_hist_date_from",
                label_visibility="collapsed",
            )
        with f_to:
            date_to = st.date_input(
                get_text("history_date_to"),
                value=None,
                key="sh_hist_date_to",
                label_visibility="collapsed",
            )

        # 过滤逻辑
        def _match(entry):
            q = search_q.strip().lower()
            if q:
                query_text = (entry.get("query") or "").lower()
                mode_text = _mode_label(entry.get("mode", "")).lower()
                model_text = (entry.get("model") or "").lower()
                if q not in query_text and q not in mode_text and q not in model_text:
                    return False
            ts = entry.get("timestamp", "")
            if ts:
                try:
                    dt = datetime.fromisoformat(ts).date()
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

        # ---- 清除 / 物理清除按钮行 ----
        clear_col, purge_col, _ = st.columns([1, 1, 4])
        with clear_col:
            if visible and st.button(get_text("search_history_clear"), key="sh_clear_all_btn",
                                     use_container_width=True):
                st.session_state["_sh_confirm_clear_all"] = True
                _panel_rerun()
        with purge_col:
            if deleted and st.button(
                get_text("search_history_purged").format(n=len(deleted)),
                key="sh_purge_btn",
                use_container_width=True,
            ):
                n = history_mgr.purge_deleted(days=0)
                if n:
                    st.toast(get_text("search_history_purged").format(n=n))
                    _panel_rerun()

        # 全量清除二次确认
        if st.session_state.pop("_sh_confirm_clear_all", False):
            st.warning(get_text("search_history_clear_confirm"))
            col_yes, col_no, _ = st.columns([1, 1, 4])
            with col_yes:
                if st.button(get_text("confirm_delete"), key="sh_clear_yes", type="primary",
                             use_container_width=True):
                    history_mgr.clear_history()
                    st.toast(get_text("search_history_cleared"))
                    _panel_rerun()
            with col_no:
                if st.button(get_text("cancel"), key="sh_clear_no", use_container_width=True):
                    _panel_rerun()

        # ---- 分页 ----
        st.session_state.setdefault("sh_list_page", 1)
        page_entries, total_pages, page = paginate_entries(
            filtered, st.session_state["sh_list_page"])
        st.session_state["sh_list_page"] = page
        if total_pages > 1:
            pager_cols = st.columns([1, 1.5, 3.5])
            with pager_cols[0]:
                if page > 1 and st.button(get_text("prev_page"), key="sh_list_prev"):
                    st.session_state["sh_list_page"] = page - 1
                    _panel_rerun()
            with pager_cols[1]:
                st.markdown(
                    f"**{get_text('history_showing').format(page=page, total_pages=total_pages, total=len(filtered))}**")
            with pager_cols[2]:
                if page < total_pages and st.button(get_text("next_page"), key="sh_list_next"):
                    st.session_state["sh_list_page"] = page + 1
                    _panel_rerun()

        # ---- 正常列表 ----
        for entry in page_entries:
            date_str, time_str = _parse_timestamp(entry.get("timestamp", ""))
            query_text = entry.get("query", "")
            mode_lbl = _mode_label(entry.get("mode", ""))
            count = entry.get("results_count", 0)
            rel_time = _relative_time(entry.get("timestamp", ""))
            entry_id = entry.get("id", "")

            # 单条记录用 st.container 包裹，避免开/闭 div 分次渲染产生间隙
            with st.container(key=f"sh_entry_{entry_id}"):
                row_cols = st.columns([4, 3])
                info_col, act_col = row_cols
                with info_col:
                    time_label = f"{date_str} {time_str}".strip()
                    st.markdown(
                        f'<div class="sh-entry__time">{html.escape(time_label)}'
                        f' <span style="color:var(--text-tertiary);font-size:12px;">({html.escape(rel_time)})</span>'
                        f'</div>',
                        unsafe_allow_html=True,
                    )
                    st.markdown(
                        f'<div class="sh-entry__meta">'
                        f'<span class="sh-entry__query">{html.escape(query_text)}</span>'
                        f'<span class="sh-entry__sep">&middot;</span>'
                        f'<span class="sh-entry__badge">{html.escape(mode_lbl)}</span>'
                        f'<span class="sh-entry__sep">&middot;</span>'
                        f'<span class="sh-entry__count">{get_text("search_history_results").format(count=count)}</span>'
                        f'</div>',
                        unsafe_allow_html=True,
                    )
                with act_col:
                    v_col, r_col, d_col = st.columns(3)
                    with v_col:
                        if st.button(get_text("view"), key=f"sh_view_{entry_id}",
                                     use_container_width=True):
                            st.session_state.current_search_view = entry
                            _panel_rerun()
                    with r_col:
                        if st.button(get_text("search_history_rerun"), key=f"sh_rerun_{entry_id}",
                                     use_container_width=True):
                            st.session_state.query_input = query_text
                            st.session_state.search_mode = entry.get("mode", "all")
                            st.session_state["_sh_pending_query"] = query_text
                            main_tabs.request_tab(st.session_state, main_tabs.TAB_SEARCH)
                            st.rerun()
                    with d_col:
                        if _delete_with_confirm(entry_id, use_container_width=True):
                            history_mgr.delete_entry(entry_id)
                            st.toast(get_text("search_history_deleted"))
                            _panel_rerun()

        # ---- 已删除条目恢复区 ----
        if deleted:
            with st.expander(f"{get_text('restore')} ({len(deleted)})", expanded=False):
                for entry in deleted:
                    date_str, time_str = _parse_timestamp(
                        entry.get("deleted_at") or entry.get("timestamp", "")
                    )
                    query_text = entry.get("query", "")
                    entry_id = entry.get("id", "")
                    st.markdown(
                        f'<div class="sh-entry" style="opacity:0.5">'
                        f'<div class="sh-entry__time">{date_str} {time_str}'
                        f' &mdash; {html.escape(query_text)}</div>'
                        f'</div>',
                        unsafe_allow_html=True,
                    )
                    if st.button(get_text("restore"), key=f"sh_restore_{entry_id}",
                                 use_container_width=True):
                        history_mgr.restore_entry(entry_id)
                        st.success(get_text("search_history_restored"))
                        _panel_rerun()
