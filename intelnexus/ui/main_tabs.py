"""主导航 Tab 层（radio-tab 方案）
====================================

背景：Streamlit 的 st.tabs 没有编程切换 API。简报条目「深入调查」按钮写入的
pending_forensic_* 任务由搜索 Tab 块内的代码消费——但 st.tabs 会把所有 Tab
内容都渲染，管线在用户看不见的后台 Tab 里跑完，用户视角是「点了没反应」。
session_state.switch_to_search 旗标自诞生起就没有任何读者（审计 P0#1）。

方案：用横向 radio 代替 st.tabs 作主导航。radio 的选中项可由 session_state
驱动（配合 index= 参数），从而实现真正的「跳转到搜索 Tab」。互斥渲染还顺带
消除了三 Tab 全量渲染的开销（简报中心 + 知识库不再同时注入各自的 workbench CSS）。

注意：本文件刻意不 import streamlit，保持纯函数以便无 st 会话环境下单测。
"""

# radio 选项值（内部键，显示标签由 ui.py 按 i18n 映射）
TAB_HOME = "home"
TAB_SEARCH = "search"
TAB_BRIEFING = "briefing"
TAB_KB = "kb"

_VALID_TABS = (TAB_HOME, TAB_SEARCH, TAB_BRIEFING, TAB_KB)

# 兼容旧旗标（仅能跳到搜索页）
SWITCH_FLAG = "switch_to_search"
# 通用跳转旗标：值为目标 tab 键，一次性消费
REQUEST_FLAG = "request_tab"

# 当前页在 URL 里的 query 参数名：?tab=search / briefing / kb（home 不写，地址栏保持干净）。
# Streamlit 刷新（F5）= 断 WebSocket + 新 session，session_state 全清；只有 URL 能跨刷新存活。
QUERY_KEY = "tab"


def tab_from_query(query_params) -> "str | None":
    """从 URL query 参数读取页键；缺失 / 非法 / 读取异常一律返回 None。

    Args:
        query_params: st.query_params 或任意 Mapping（dict 亦可）。
    """
    if query_params is None:
        return None
    try:
        value = query_params.get(QUERY_KEY)
    except Exception:
        return None
    if isinstance(value, (list, tuple)):
        value = value[0] if value else None
    return value if value in _VALID_TABS else None


def resolve_initial_tab(session_tab, query_params) -> str:
    """刷新 / 新会话时的起始页：本会话已选值优先，其次 URL 参数，最后首页。

    会话内已有合法值时以会话为准（用户刚点的页不必等 URL 往返）；
    F5 后 session_state 为空（None），此时由 URL 的 ?tab= 恢复当前页。
    """
    if session_tab in _VALID_TABS:
        return session_tab
    return tab_from_query(query_params) or TAB_HOME


def request_tab(session_state, tab_key: str) -> None:
    """写入一次性跳转旗标：下一次渲染时激活 ``tab_key``。

    非法目标静默忽略，避免把导航卡死在无效页。
    调用方在写入后应自行 ``st.rerun()``。

    Args:
        session_state: st.session_state 或任意支持 ``__setitem__`` 的 dict。
        tab_key: 目标页键（TAB_HOME/TAB_SEARCH/TAB_BRIEFING/TAB_KB）。
    """
    if tab_key not in _VALID_TABS:
        return
    try:
        session_state[REQUEST_FLAG] = tab_key
    except Exception:
        pass


def _consume_flag(session_state, flag: str) -> None:
    """就地清除旗标（消费即清零）；不支持 pop 时退化为置 False。"""
    try:
        session_state.pop(flag, None)
    except Exception:
        try:
            session_state[flag] = False
        except Exception:
            pass


def resolve_active_tab(current: str, session_state) -> str:
    """计算本次 rerun 应激活的 Tab。

    优先级：
    1. ``session_state[REQUEST_FLAG]`` 为合法 tab 键 → 返回该键并就地清除
       （一次性语义：跳转只发生一次，之后用户可自由切走）；
       值非法时同样清除旗标，防止脏值残留。
    2. ``session_state[SWITCH_FLAG]`` 为真值（旧机制兼容）→ 返回 TAB_SEARCH
       并就地清除。
    3. 否则沿用 current（用户上次的选择）；current 非法时兜底到 TAB_HOME。

    Args:
        current: 上一次选中的 tab 键。
        session_state: 任意支持 ``in`` / ``__getitem__`` / ``__setitem__`` /
            ``pop`` 的会话状态对象（st.session_state 或 dict 均可）。

    Returns:
        本次应渲染的 tab 键（home/search/briefing/kb 之一）。
    """
    # 1. 通用跳转旗标优先（含非法值清理）
    requested = None
    try:
        if REQUEST_FLAG in session_state:
            requested = session_state[REQUEST_FLAG]
    except Exception:
        requested = None

    if requested is not None:
        _consume_flag(session_state, REQUEST_FLAG)
        if requested in _VALID_TABS:
            return requested

    # 2. 旧旗标兼容：视为请求跳到搜索页
    has_flag = False
    try:
        has_flag = SWITCH_FLAG in session_state and bool(session_state[SWITCH_FLAG])
    except Exception:
        has_flag = False

    if has_flag:
        # pop 语义：消费即清零，防止后续每次 rerun 都强制跳回搜索
        _consume_flag(session_state, SWITCH_FLAG)
        return TAB_SEARCH

    # 3. 沿用用户选择，非法时兜底首页
    return current if current in _VALID_TABS else TAB_HOME
