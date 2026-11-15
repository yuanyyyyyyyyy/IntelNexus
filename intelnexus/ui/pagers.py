"""分页工具（leaf 模块）
====================

搜索历史与简报历史共用的列表分页：纯函数切片 + 对称分页条。

背景（R17「卡墙」残余治理）：点「查看」等触发整页 rerun 时，旧元素树与新
元素树在前端 delta 重放中短暂互叠（旧版秒级、分页后毫秒级），互叠时长随
旧树元素数增长——列表全量渲染是主要来源。单页 12 条把差量压到 ~1/5；
分页条两侧按钮恒渲染（disabled 表示边界），保证左右对称不塌陷。
"""

import streamlit as st

from intelnexus.ui.i18n import get_text

PAGE_SIZE = 12


def paginate_entries(entries, page=1, per_page=PAGE_SIZE):
    """历史列表分页（纯函数）：页码越界自动钳制到有效范围。

    Returns:
        (page_entries, total_pages, page)
    """
    total_pages = max(1, -(-len(entries) // per_page))
    page = min(max(1, int(page)), total_pages)
    start = (page - 1) * per_page
    return entries[start:start + per_page], total_pages, page


def render_pager(page, total_pages, total, *, key_prefix, on_page_change):
    """渲染对称分页条：居中指示行 + [上一页 | 页码 | 下一页]。

    Args:
        page / total_pages / total: 当前页（1 起始）/ 总页数 / 过滤后总条数
        key_prefix: widget key 前缀（同页两个面板共存时隔离命名空间）
        on_page_change: 翻页回调（new_page）——调用方写 session state 并 rerun；
            本函数不持有任何面板状态。
    """
    if total_pages <= 1:
        return

    # 指示行居中（原始 markdown 行内样式，免新增主题类）
    st.markdown(
        f'<div style="text-align:center;margin:2px 0 6px;">'
        f'<strong>{get_text("history_showing").format(page=page, total_pages=total_pages, total=total)}</strong>'
        f'</div>',
        unsafe_allow_html=True,
    )

    cols = st.columns([1] + [0.55] * total_pages + [1])
    with cols[0]:
        if st.button(get_text("prev_page"), key=f"{key_prefix}_prev",
                     disabled=page <= 1, use_container_width=True):
            on_page_change(page - 1)
    for i in range(total_pages):
        with cols[1 + i]:
            p = i + 1
            if st.button(str(p), key=f"{key_prefix}_p{p}",
                         type="primary" if p == page else "secondary",
                         disabled=p == page, use_container_width=True):
                on_page_change(p)
    with cols[-1]:
        if st.button(get_text("next_page"), key=f"{key_prefix}_next",
                     disabled=page >= total_pages, use_container_width=True):
            on_page_change(page + 1)
