"""批次F6：last_error 统一通道契约测试（R7a 底线）。"""
from intelnexus.core.search.errchan import append_last_error, set_last_error


class _Src:
    def __init__(self, last_error=None):
        self.last_error = last_error


def test_set_ignores_none_and_empty():
    """R7a 底线①：None/空串不得冲掉已有信号。"""
    s = _Src("已有信号")
    set_last_error(s, None)
    assert s.last_error == "已有信号"
    set_last_error(s, "")
    assert s.last_error == "已有信号"


def test_set_overwrites_with_non_empty():
    s = _Src("旧原因")
    set_last_error(s, "新原因")
    assert s.last_error == "新原因"


def test_set_on_empty_source():
    s = _Src(None)
    set_last_error(s, "Tor SOCKS 代理不可达")
    assert s.last_error == "Tor SOCKS 代理不可达"


def test_append_joins_with_sep():
    s = _Src("已有原因")
    append_last_error(s, "自定义源失败 — A: HTTP 502")
    assert s.last_error == "已有原因; 自定义源失败 — A: HTTP 502"


def test_append_from_empty():
    s = _Src(None)
    append_last_error(s, "自定义源失败 — A: HTTP 502")
    assert s.last_error == "自定义源失败 — A: HTTP 502"


def test_append_ignores_empty_detail():
    """空 detail 不得制造悬空的 '; ' 尾巴。"""
    s = _Src("已有原因")
    append_last_error(s, "")
    assert s.last_error == "已有原因"
