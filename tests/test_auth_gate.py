"""auth_gate 纯逻辑单测：口令比对与会话锁定。

渲染层（render_auth_gate）依赖 Streamlit 运行时，不在单测覆盖范围；
此处覆盖可纯函数化测试的比对/锁定逻辑，以及 ui.py 的调用顺序约束
（口令门必须在 set_page_config 之后、缓存预热之前）。
"""

from pathlib import Path

from intelnexus.ui import auth_gate

UI_PY = Path(__file__).resolve().parent.parent / "ui.py"


class TestCheckAccessPassword:
    def test_correct_password_passes(self):
        assert auth_gate.check_access_password("s3cret!", "s3cret!") is True

    def test_wrong_password_rejected(self):
        assert auth_gate.check_access_password("wrong", "s3cret!") is False

    def test_candidate_whitespace_stripped(self):
        # 输入端去首尾空白（输入体验）；期望口令原样比对
        assert auth_gate.check_access_password("  s3cret! ", "s3cret!") is True

    def test_expected_whitespace_not_stripped(self):
        # 口令本身的首尾空白是语义的一部分，不做 strip
        assert auth_gate.check_access_password("s3cret!", " s3cret! ") is False

    def test_non_string_rejected(self):
        assert auth_gate.check_access_password(None, "s3cret!") is False
        assert auth_gate.check_access_password(123, "s3cret!") is False
        assert auth_gate.check_access_password("s3cret!", None) is False

    def test_empty_expected_rejects_everything(self):
        # 空口令 = 未启用保护，比对必须一律拒绝（防「空口令即放行」）
        assert auth_gate.check_access_password("", "") is False
        assert auth_gate.check_access_password("x", "") is False


class TestSessionLockout:
    def test_not_locked_initially(self):
        assert auth_gate.is_locked_out({}) is False

    def test_attempt_counter_returns_running_count(self):
        state = {}
        assert auth_gate.register_failed_attempt(state) == 1
        assert auth_gate.register_failed_attempt(state) == 2

    def test_below_max_attempts_not_locked(self):
        state = {}
        for _ in range(auth_gate.MAX_ATTEMPTS - 1):
            auth_gate.register_failed_attempt(state)
        assert auth_gate.is_locked_out(state) is False

    def test_locks_after_max_attempts(self):
        state = {}
        for _ in range(auth_gate.MAX_ATTEMPTS):
            auth_gate.register_failed_attempt(state)
        assert auth_gate.is_locked_out(state) is True

    def test_reset_attempts_unlocks(self):
        state = {}
        for _ in range(auth_gate.MAX_ATTEMPTS):
            auth_gate.register_failed_attempt(state)
        auth_gate.reset_attempts(state)
        assert auth_gate.is_locked_out(state) is False

    def test_max_attempts_sane_floor(self):
        # 锁定阈值至少为 3：太小的阈值会误伤真实用户
        assert auth_gate.MAX_ATTEMPTS >= 3


class TestUiGateOrdering:
    def test_gate_called_before_cache_warmup(self):
        """ui.py 必须先过口令门再做 warm_ui_caches（防匿名访客触发预热）。"""
        src = UI_PY.read_text(encoding="utf-8")
        assert "render_auth_gate()" in src
        assert "warm_ui_caches()" in src
        assert src.index("render_auth_gate()") < src.index("warm_ui_caches()")

    def test_gate_called_after_page_config(self):
        """set_page_config 必须仍是首个 Streamlit 命令，口令门紧随其后。"""
        src = UI_PY.read_text(encoding="utf-8")
        assert src.index("st.set_page_config") < src.index("render_auth_gate()")
