"""
知识库UI模块
============
显示用户收藏的简报条目、搜索结果和笔记。

列表交互（2026-12-27 审计 / 2026-12-29 分页复审）：
- 分页：取全量后按 ``KB_PAGE_SIZE``（6 条/页，卡片高、12 条太长）切片；
  分页条放在列表**下方**，列表上方常驻计数行（单页也显示「共 N 条」）；
  筛选条件变化回到第 1 页，页码越界时把钳制后的页码写回 session_state。
  旧实现走 ``get_items()`` 默认的 50 条上限，统计卡片却显示真实总数——第 51 条起
  既看不到也删不掉。
- 搜索与排序（P2-1）：关键词对标题 / 内容 / 来源做大小写不敏感的子串匹配，
  独占一行全宽输入框；排序「最新优先（默认）/ 最早优先」按 ``created_at``。
  搜索词与排序都计入筛选签名，变化即回第 1 页。
- 删除：两段式确认（第一次点击只进入确认态，笔记额外提示不可找回），与
  briefing_viewer / search_history 的 ``_delete_with_confirm`` 同模式。确认行
  渲染在卡片自己的操作行下方，而不是挤进「删除」那一小列里。

标签（标签表 = 条目上实际使用的标签的并集，见 config.knowledge_base）：
- 每张卡片都有「编辑标签」：收藏进来的搜索结果 / 简报条目也能打标签；
- 标签编辑与笔记表单都只有一个「选择或输入新标签」多选框（``accept_new_options``）：
  条目当前标签就是框里的选中项，新增/取消在同一个控件里完成；保存以当前选择为准
  （旧实现把「已有标签」和「新标签」拆成两个控件、保存时合并，新标签不会回选到多选，
  再点一次保存就被清掉）；
- 选中某个标签筛选时可整表删除该标签（从所有条目上一并移除），同样两段式确认。
"""
import html
import re

import streamlit as st
from intelnexus.ui.i18n import get_text
from intelnexus.ui.icons import icon
from intelnexus.ui.pagers import paginate_entries, render_pager

# 知识库卡片比历史列表的行高得多（标题/标签/摘要/编辑标签/按钮/分隔线 ≈ 230–300px），
# 12 张一页约 4~5 屏；单独用 6 条/页，搜索历史与简报历史仍用 pagers.PAGE_SIZE = 12
KB_PAGE_SIZE = 6

_TAG_ALL = "__all__"

# 笔记表单的控件 key：提交成功后要在**下一次运行、控件实例化之前**清掉，
# 否则 Streamlit 会拒绝在控件已实例化的那次运行里改它的 session_state
_NOTE_FORM_KEYS = ("note_title", "note_content", "note_tags")
_NOTE_FORM_CLEAR_FLAG = "_kb_clear_note_form"

# 标签输入的分隔符：中英文逗号、顿号、分号（空格不算——"AI 安全" 是一个标签）
_TAG_SPLIT_RE = re.compile(r"[,，、;；]")

# 内容预览截断长度：超过时另给「展开本地内容」——收藏的是内容本身，
# 原站下线/改版后仍能在知识库页读到已存下的正文
_CONTENT_PREVIEW_CHARS = 150

# 网页存档入口（Wayback）：原链接死链（域名到期、子域下线、404）时的兜底
_WAYBACK_PREFIX = "https://web.archive.org/web/2026/"


def _clean_tags(values) -> list:
    """把多选框的值整理成去空白、去空、去重的标签列表；单个值里的分隔符也会拆开。"""
    out = []
    for value in values or []:
        for tag in _TAG_SPLIT_RE.split(str(value or "")):
            tag = tag.strip()
            if tag and tag not in out:
                out.append(tag)
    return out


def _tag_chip(tag: str) -> str:
    """标签的行内代码展示；反引号会提前闭合代码段，替换掉。"""
    return f"`{str(tag).replace('`', 'ˋ')}`"


def _render_tag_pick_hint(all_tags: list, selected) -> None:
    """下拉里已无可选项时，提示可以直接键入新标签（否则下拉只剩「No results」）。

    accept_new_options 多选框在「已有标签全被选中 / 库里还没有标签」时，
    Streamlit 的下拉只显示固定的 No results——看起来像点了没反应。
    此时补一行引导：在框内输入新标签按回车即可创建。
    """
    chosen = set(selected or ())
    if not [t for t in all_tags if t not in chosen]:
        st.caption(get_text("kb_tag_create_hint"))


def render_knowledge_base():
    """渲染知识库主界面"""
    from intelnexus.config.knowledge_base import filter_items, get_items, get_tags, get_stats

    _consume_note_form_clear()

    # 注入样式

    # 统计信息
    stats = get_stats()

    st.markdown(
        '<div class="bf-panel bf-panel--gen">'
        f'<div class="bf-label"><span class="bf-label__tag">KB</span>'
        f'<span class="bf-label__title">{get_text("knowledge_base")}</span></div>',
        unsafe_allow_html=True,
    )

    # 统计卡片
    col1, col2, col3, col4 = st.columns(4)
    with col1:
        st.metric(get_text("kb_stat_total"), stats["total"])
    with col2:
        st.metric(get_text("kb_briefing"), stats["by_type"].get("briefing_entry", 0))
    with col3:
        st.metric(get_text("kb_search"), stats["by_type"].get("search_result", 0))
    with col4:
        st.metric(get_text("kb_note"), stats["by_type"].get("note", 0))

    st.markdown("<br>", unsafe_allow_html=True)

    # 筛选栏
    col_filter1, col_filter2, col_filter3, col_filter4 = st.columns([2, 2, 1.5, 1])
    with col_filter1:
        # value = type ID (translation only for display); avoids breakage on
        # wording changes / language switches
        _type_display = {
            "all": get_text("kb_all"),
            "briefing_entry": get_text("kb_briefing"),
            "search_result": get_text("kb_search"),
            "note": get_text("kb_note"),
        }
        selected_type = st.selectbox(
            get_text("kb_filter_type"),
            list(_type_display.keys()),
            format_func=lambda v: _type_display[v],
            key="kb_type_filter"
        )
    with col_filter2:
        tags = get_tags()
        # 选中的标签已不存在（最后一个使用它的条目被删 / 被改）→ 回到「全部」。
        # 必须在 selectbox 实例化之前改写，且不能让一个不在选项里的旧值留下来。
        if st.session_state.get("kb_tag_filter") not in [_TAG_ALL] + tags:
            st.session_state["kb_tag_filter"] = _TAG_ALL
        # sentinel uses __all__ instead of translated kb_all so wording/lang
        # changes cannot break the filter logic
        selected_tag = st.selectbox(
            get_text("kb_filter_tag"),
            [_TAG_ALL] + tags,
            format_func=lambda v: get_text("kb_all") if v == _TAG_ALL else v,
            key="kb_tag_filter"
        )
    with col_filter3:
        sort_order = st.selectbox(
            get_text("kb_sort"),
            ["newest", "oldest"],
            format_func=lambda v: get_text("kb_sort_newest") if v == "newest" else get_text("kb_sort_oldest"),
            key="kb_sort_order"
        )
    with col_filter4:
        if st.button(get_text("kb_add_note"), key="kb_add_note_btn", type="primary"):
            st.session_state.show_add_note = True

    # 关键词搜索独占一行（全宽，避免挤在窄列里被截断）：标题 / 内容 / 来源子串匹配
    query = st.text_input(
        get_text("kb_search_query"),
        placeholder=get_text("kb_search_placeholder"),
        key="kb_search_query_input",
    )

    # 显示添加笔记表单
    if st.session_state.get("show_add_note"):
        _render_add_note_form()

    # 筛选类型
    filter_type = None if selected_type == "all" else selected_type
    tag_filter = None if selected_tag == _TAG_ALL else selected_tag

    # 获取条目：一次读全量，再按筛选条件内存过滤（默认的 50 条上限会把后面的条目藏掉；
    # 读全量也只读一次，标签管理行复用同一份数据）
    from intelnexus.config.knowledge_base import sort_items

    all_items = get_items(limit=None)
    items = filter_items(all_items, item_type=filter_type, tag=tag_filter, query=query)
    items = sort_items(items, sort_order)

    # 标签管理：选中某个标签时提供整表删除入口
    if tag_filter:
        _render_tag_manager(tag_filter, all_items)

    # 显示条目列表
    if not items:
        # 搜索词也算筛选条件：有搜索词时误报「知识库为空」会让人以为收藏全丢了
        has_filter = bool(filter_type or tag_filter or query.strip())
        st.info(get_text("kb_no_matching_items") if has_filter else get_text("kb_no_items"))
    else:
        # 筛选条件变化 → 回到第 1 页（与数据源管理页一致，行为可预期）
        _sig = (filter_type or "", selected_tag, query.strip(), sort_order)
        if st.session_state.get("_kb_filter_sig") != _sig:
            st.session_state["kb_list_page"] = 1
            st.session_state["_kb_filter_sig"] = _sig
        try:
            current = int(st.session_state.get("kb_list_page", 1))
        except (TypeError, ValueError):
            current = 1
        page_items, total_pages, page = paginate_entries(items, current, per_page=KB_PAGE_SIZE)
        # 回写钳制后的页码：删空最后一页后 session 里不残留越界页号
        st.session_state["kb_list_page"] = page
        # 计数行常驻：单页时没有分页条，也要让人看到筛选后的总数（与数据源页一致）
        if total_pages > 1:
            st.caption(get_text("kb_page_summary").format(
                total=len(items), page=page, pages=total_pages))
        else:
            st.caption(get_text("kb_list_total").format(total=len(items)))
        with st.container(key="kb-items"):
            for item in page_items:
                _render_kb_item(item)
        # 分页条放列表下方：卡片较高，看完最后一页不用滚回顶部翻页
        render_pager(page, total_pages, len(items), key_prefix="kb_list",
                     on_page_change=lambda new_page: _goto_page("kb_list_page", new_page))

    st.markdown('</div>', unsafe_allow_html=True)


def _goto_page(page_key: str, new_page) -> None:
    st.session_state[page_key] = new_page
    st.rerun()


def _consume_note_form_clear() -> None:
    """笔记提交成功后的下一次运行：在任何控件实例化之前清空表单输入。"""
    if st.session_state.pop(_NOTE_FORM_CLEAR_FLAG, False):
        for key in _NOTE_FORM_KEYS:
            st.session_state.pop(key, None)


def _render_tag_manager(tag: str, all_items=None) -> None:
    """标签筛选生效时的管理行：使用条数 + [删除此标签]（两段式确认，从所有条目上移除）。

    ``all_items`` 复用列表页已读到的全量条目，避免每次 rerun 再读一遍盘。
    """
    from intelnexus.config.knowledge_base import get_items, remove_tag

    if all_items is None:
        all_items = get_items(limit=None)
    in_use = sum(1 for item in all_items if tag in (item.get("tags") or []))
    st.caption(get_text("kb_tag_in_use").format(tag=tag, n=in_use))
    col1, col2, _ = st.columns([1, 1, 4])
    flag = "kb_confirm_del_tag"
    if not st.session_state.get(flag):
        with col1:
            if st.button(get_text("kb_delete_tag"), key="kb_tag_del"):
                st.session_state[flag] = True
                st.rerun()
        return

    _msg = None
    with col1:
        if st.button(get_text("confirm_delete"), key="kb_tag_delyes", type="primary"):
            if remove_tag(tag):
                st.session_state.pop(flag, None)
                # 筛选值不在这里改（selectbox 已实例化，Streamlit 禁止再改它的
                # session_state）；标签已不存在，下次运行开头的失效检查会回到「全部」
                st.toast(get_text("kb_tag_deleted"))
                st.rerun()
            _msg = ("error", get_text("kb_save_failed"))
    with col2:
        if st.button(get_text("cancel"), key="kb_tag_delno"):
            st.session_state[flag] = False
            st.rerun()
    # 提示放在按钮行下方整行显示：原先在 1/10 页宽的确认列里会被折成竖条
    if _msg:
        getattr(st, _msg[0])(_msg[1])


def _render_add_note_form():
    """渲染添加笔记表单"""
    from intelnexus.config.knowledge_base import add_item, get_tags

    with st.expander(get_text("kb_add_note"), expanded=True):
        title = st.text_input(get_text("kb_add_note_title"), key="note_title")
        content = st.text_area(get_text("kb_add_note_content"), key="note_content")

        all_tags = get_tags()
        picked = st.multiselect(
            get_text("kb_tags"),
            options=all_tags,
            accept_new_options=True,
            placeholder=get_text("kb_tag_placeholder"),
            key="note_tags",
        )
        _render_tag_pick_hint(all_tags, picked)

        col1, col2 = st.columns([1, 4])
        _msg = None
        with col1:
            if st.button(get_text("kb_add_note_btn"), key="kb_note_submit"):
                if not (title and content):
                    _msg = ("warning", get_text("kb_note_fill_hint"))
                else:
                    item_id = add_item(
                        item_type="note",
                        title=title.strip(),
                        content=content,
                        tags=_clean_tags(picked)
                    )
                    if item_id is None:
                        # 留在表单里，用户的输入不丢
                        _msg = ("error", get_text("kb_save_failed"))
                    else:
                        st.session_state.show_add_note = False
                        st.session_state[_NOTE_FORM_CLEAR_FLAG] = True
                        st.toast(get_text("kb_note_added"))
                        st.rerun()
        with col2:
            if st.button(get_text("cancel")):
                st.session_state.show_add_note = False
                st.rerun()
        # 提示占满整行：原先在 1/5 宽的按钮列里会折成竖条
        if _msg:
            getattr(st, _msg[0])(_msg[1])


def _render_tag_editor(item: dict):
    """卡片内的「编辑标签」：一个多选框里选已有标签或输入新标签，保存以当前选择为准。"""
    from intelnexus.config.knowledge_base import get_tags, update_item

    item_id = item.get("id", "")
    with st.expander(get_text("kb_edit_tags"), key=f"kb_tag_editor_{item_id}"):
        all_tags = get_tags()
        selected = st.multiselect(
            get_text("kb_tags"),
            options=all_tags,
            default=list(item.get("tags") or []),
            accept_new_options=True,
            placeholder=get_text("kb_tag_placeholder"),
            key=f"kb_tags_{item_id}",
        )
        _render_tag_pick_hint(all_tags, selected)
        if st.button(get_text("kb_save_tags"), key=f"kb_save_tags_{item_id}"):
            if update_item(item_id, {"tags": _clean_tags(selected)}):
                st.toast(get_text("kb_tags_saved"))
                st.rerun()
            st.error(get_text("kb_save_failed"))


def _render_kb_item(item: dict):
    """渲染单个知识库条目"""
    item_id = item.get("id", "")
    item_type = item.get("type", "")
    title = item.get("title", "")
    url = item.get("url", "")
    content = item.get("content", "")
    source = item.get("source", "")
    category = item.get("category", "")
    tags = item.get("tags", [])
    created_at = item.get("created_at", "")[:10]

    # 类型图标
    type_icons = {
        "briefing_entry": ("entry", "gray"),
        "search_result": ("result", "blue"),
        "note": ("note", "lavender")
    }
    icon_name, icon_color = type_icons.get(item_type, ("entry", "gray"))

    # 渲染条目卡片（title/source 为外部不可信输入，先转义再进 unsafe HTML，防存储型 XSS）
    st.markdown(
        f'<div class="bf-entry-row">'
        f'<div class="bf-entry-info">'
        f'<span class="bf-entry-title">{icon(icon_name, "sm", icon_color)} {html.escape(str(title or ""))[:80]}</span>'
        f'<span class="bf-entry-source">{html.escape(str(source or category or item_type or ""))}</span>'
        f'<span class="bf-entry-cred">{created_at}</span>'
        f'</div>'
        f'</div>',
        unsafe_allow_html=True,
    )

    # 显示标签
    if tags:
        tags_display = " ".join([_tag_chip(tag) for tag in tags])
        st.markdown(tags_display)

    # 显示内容预览：长内容截断显示 + 可展开本地全文（原站下线也读得到）
    if content:
        if len(content) > _CONTENT_PREVIEW_CHARS:
            st.caption(content[:_CONTENT_PREVIEW_CHARS] + "...")
            with st.expander(get_text("kb_view_local").format(n=len(content))):
                # 外部采集文本：纯文本展示，不走 markdown/HTML 解析
                st.text(content)
        else:
            st.caption(content)

    # 编辑标签（收藏进来的条目也能打标签）
    _render_tag_editor(item)

    # 操作按钮
    converted_topic_id = (item.get("metadata") or {}).get("converted_topic_id")
    col1, col2, col3, col4, col5 = st.columns([1, 1, 1, 1, 2])
    _watch_msg = None
    with col1:
        if url:
            st.link_button(get_text("view"), url)
    with col2:
        # 死链兜底：原站下线/改版（域名解析失败、改版删页）时走 Wayback 快照
        if url.lower().startswith(("http://", "https://")):
            st.link_button(get_text("kb_web_archive"), f"{_WAYBACK_PREFIX}{url}")
    with col3:
        if converted_topic_id:
            st.markdown(get_text("kb_watching"))
        elif st.button(get_text("kb_watch"), key=f"watch_{item_id}"):
            topic_id = _convert_item_to_topic(item)
            if topic_id:
                if _mark_item_watching(item_id, item, topic_id):
                    st.success(get_text("kb_watch_success"))
                    st.rerun()
                # 标记未落盘：留在原地提示（Topic 已建好，下次点击会提示已订阅）
                _watch_msg = ("error", get_text("kb_save_failed"))
            else:
                _watch_msg = ("info", get_text("topic_subscribed").format(name=(title or item_id)[:50]))
    with col4:
        # 两段式删除：第一次点击只进入确认态
        if st.button(get_text("delete"), key=f"kb_del_{item_id}"):
            st.session_state[f"kb_confirm_del_{item_id}"] = True
            st.rerun()
    # 关注提示占满整行：原先在 1/7 宽的按钮列里会被折成竖条
    if _watch_msg:
        getattr(st, _watch_msg[0])(_watch_msg[1])

    if st.session_state.get(f"kb_confirm_del_{item_id}"):
        _render_delete_confirmation(item)

    st.markdown("---")


def _mark_item_watching(item_id: str, item: dict, topic_id: str) -> bool:
    """在条目上记下「已转为持续关注」；返回是否已落盘。"""
    from intelnexus.config.knowledge_base import update_item
    return update_item(item_id, {"metadata": {
        **(item.get("metadata") or {}), "converted_topic_id": topic_id}})


def _render_delete_confirmation(item: dict):
    """删除确认行：[确认删除] 才真正落盘；写盘失败留在确认态并提示。"""
    from intelnexus.config.knowledge_base import remove_item

    item_id = item.get("id", "")
    title = (item.get("title") or item_id)[:50]
    hint_key = "kb_delete_note_hint" if item.get("type") == "note" else "kb_delete_hint"
    st.warning(get_text(hint_key).format(title=title))
    col1, col2, _ = st.columns([1, 1, 3])
    _msg = None
    with col1:
        if st.button(get_text("confirm_delete"), key=f"kb_delyes_{item_id}", type="primary"):
            if remove_item(item_id):
                st.session_state.pop(f"kb_confirm_del_{item_id}", None)
                st.toast(get_text("kb_item_deleted"))
                st.rerun()
            _msg = ("error", get_text("kb_save_failed"))
    with col2:
        if st.button(get_text("cancel"), key=f"kb_delno_{item_id}"):
            st.session_state.pop(f"kb_confirm_del_{item_id}", None)
            st.rerun()
    if _msg:
        getattr(st, _msg[0])(_msg[1])


def _convert_item_to_topic(item: dict):
    """把知识库条目转为常驻关注点进入简报巡防；已存在同类关注点时返回 None。"""
    from intelnexus.config.watch_categories import add_category, find_category_by_query
    import hashlib

    title = (item.get("title") or "").strip()
    if not title:
        return None
    if find_category_by_query(title):
        return None

    keywords = list(dict.fromkeys(
        [title] + [t for t in (item.get("tags") or []) if t]))[:5]
    topic_id = f"topic_{hashlib.md5(title.encode()).hexdigest()[:8]}"
    cfg = {
        "name": title[:50],
        "name_en": title[:50],
        "description": get_text("kb_convert_desc").format(title=title[:100]),
        "icon": "search",
        "search_queries": [title],
        "keywords_zh": keywords,
        "keywords_en": [title],
        "origin": "kb_item",
    }
    return topic_id if add_category(topic_id, cfg) else None
