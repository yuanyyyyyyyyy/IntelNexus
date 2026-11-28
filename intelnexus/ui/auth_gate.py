"""应用层访问口令门（公网部署加固）
==================================
公网部署（云主机 / Streamlit Community Cloud）时注入 ``INTELNEXUS_ACCESS_PASSWORD``
（云主机走 .env，SCC 填 Secrets 面板——st.secrets 会把顶层标量键提升为环境
变量，两种注入方式等价）即可启用整站口令：

- 口令通过前，ui.py 不渲染任何页面、不执行 warm_ui_caches、不加载搜索
  注册表——匿名访客无法触发 LLM 调用、把服务器当公共爬虫或改动数据；
- 口令未配置 → 本地模式直通，EXE / 本地开发行为零变化；
- 口令比对使用 ``hmac.compare_digest``（常量时间），输入端去首尾空白；
- 失败锁定为「会话级」：MAX_ATTEMPTS 次失败后本次会话拒绝（刷新/新会话
  即重置）。这只是提高脚本化爆破成本的软限制，主防线应是网络层
  nginx basic auth（见 DEPLOY.md / DEPLOY-STUDENT.md）。

调用位置有硬约束：ui.py 中 ``st.set_page_config`` 之后、一切渲染/预热之前
（tests/test_auth_gate.py 有源码顺序回归检查）。
"""

import hmac

import streamlit as st

from intelnexus.ui.i18n import get_text

# 会话内最大失败尝试次数（达到即锁定本次会话）
MAX_ATTEMPTS = 5

_STATE_KEY = "_auth_ok"
_ATTEMPTS_KEY = "_auth_failed_attempts"


def resolve_access_password() -> str:
    """读取访问口令：root config 已合并 st.secrets 与环境变量，这里只取值。"""
    try:
        from config import INTELNEXUS_ACCESS_PASSWORD
        return (INTELNEXUS_ACCESS_PASSWORD or "").strip()
    except Exception:
        return ""


def is_access_protected() -> bool:
    """口令是否已配置（非空即启用口令门）。"""
    return bool(resolve_access_password())


def check_access_password(candidate, expected) -> bool:
    """常量时间口令比对。

    - 非字符串输入一律拒绝；空期望口令一律拒绝（空=未启用保护，
      绝不能构成「空口令即放行」）；
    - 候选值去首尾空白（用户输入体验），期望口令原样比对
      （口令本身的首尾空白是语义的一部分）。
    """
    if not isinstance(candidate, str) or not isinstance(expected, str) or not expected:
        return False
    return hmac.compare_digest(candidate.strip(), expected)


def is_locked_out(state) -> bool:
    """会话失败次数达到上限即锁定。state 传 st.session_state 或普通 dict。"""
    return int(state.get(_ATTEMPTS_KEY, 0)) >= MAX_ATTEMPTS


def register_failed_attempt(state) -> int:
    """登记一次失败尝试并返回当前累计次数。"""
    state[_ATTEMPTS_KEY] = int(state.get(_ATTEMPTS_KEY, 0)) + 1
    return state[_ATTEMPTS_KEY]


def reset_attempts(state) -> None:
    """清空失败计数（登录成功后调用）。"""
    state.pop(_ATTEMPTS_KEY, None)


def render_auth_gate() -> None:
    """整站口令门入口。口令未配置时直通；未通过时渲染登录卡片并 st.stop()。"""
    expected = resolve_access_password()
    if not expected:
        return  # 本地模式：口令未配置，直通
    if st.session_state.get(_STATE_KEY):
        return
    if is_locked_out(st.session_state):
        st.error(get_text("auth_locked"))
        st.stop()

    with st.container(border=True):
        st.markdown(
            f'<div class="auth-title">{get_text("auth_title")}</div>',
            unsafe_allow_html=True,
        )
        st.markdown(
            f'<div class="auth-subtitle">{get_text("auth_subtitle")}</div>',
            unsafe_allow_html=True,
        )
        with st.form("auth_login_form", clear_on_submit=True):
            pw = st.text_input(
                get_text("auth_password_label"),
                type="password",
                key="auth_password_input",
            )
            submitted = st.form_submit_button(
                get_text("auth_login_btn"),
                use_container_width=True,
                type="primary",
            )
        st.caption(get_text("auth_hint"))

    if submitted:
        if check_access_password(pw, expected):
            st.session_state[_STATE_KEY] = True
            reset_attempts(st.session_state)
            st.rerun()
        attempts = register_failed_attempt(st.session_state)
        if is_locked_out(st.session_state):
            st.error(get_text("auth_locked"))
        else:
            st.error(get_text("auth_wrong").format(left=MAX_ATTEMPTS - attempts))
        st.stop()
