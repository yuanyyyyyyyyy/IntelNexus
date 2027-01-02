"""侧栏 UI 冒烟与脱敏辅助。

存在动机：本轮曾出现「函数注解引用未导入的 ``Dict``，模块导入即 NameError」——
core 层单测再全也覆盖不到这条路径（侧栏只在真实运行时才被导入），必须用
import 级冒烟把这类错误挡在 CI 里。
"""
import intelnexus.ui.sidebar as sidebar
import intelnexus.ui.site_search_settings as sss


def test_sidebar_module_imports():
    """导入级冒烟：注解/导入错误在这里暴露，而不是等用户打开页面才发现。"""
    assert callable(sidebar.render_sidebar)
    assert callable(sss.render_site_search_config)
    assert callable(sss._run_site_search_trial)


def test_mask_secret_keeps_only_edges():
    assert sss._mask_secret("sk-abcdefghijklmnop") == "sk-a****mnop"


def test_mask_secret_short_value_fully_masked():
    """短凭证不得保留首尾各 4 位——那样掩码几乎等于明文。

    Google CSE 的 cx、自挂 Provider 的短 token 都属于这一类。
    """
    assert sss._mask_secret("abcd1234") == "****"
    assert sss._mask_secret("short") == "****"
    assert sss._mask_secret("a" * 12) == "****"


def test_mask_secret_blank():
    assert sss._mask_secret("") == ""
    assert sss._mask_secret(None) == ""


def test_site_search_masked_empty_when_unset():
    cfg = {"bocha_api_key": "", "brave_api_key": "",
           "google_cse_api_key": "", "google_cse_id": ""}
    assert sss._site_search_masked(cfg, "bocha") == ""
    assert sss._site_search_masked(cfg, "brave") == ""


def test_site_search_masked_joins_all_credential_fields():
    """多字段 Provider（Google CSE 需 key + cx）要逐项掩码后一并展示。"""
    cfg = {"bocha_api_key": "sk-abcdefghijklmnop",
           "google_cse_api_key": "AIzaSyabcdefghijkl",
           "google_cse_id": "cx-1234567890"}
    assert sss._site_search_masked(cfg, "bocha") == "sk-a****mnop"
    masked = sss._site_search_masked(cfg, "google_cse")
    assert " / " in masked
    assert "AIzaSyabcdefghijkl" not in masked
    assert "1234567890" not in masked


# ===== 侧边栏任务进度与主区进度同步（2027-01-01 用户报「侧边栏进度条不同步」） =====

import inspect

from streamlit.testing.v1 import AppTest


class _FakeTaskRunner:
    """最小 TaskRunner 替身：只为侧边栏指示器提供快照。"""

    def __init__(self, search=None, briefing=None):
        self._states = {
            "search": search or {"status": "idle"},
            "briefing": briefing or {"status": "idle"},
        }

    def get_snapshot(self, task_id):
        return self._states.get(task_id, {"status": "idle"})


def _run_in_sidebar(monkeypatch, fake, stmt="sb._render_task_status_indicator_mount()"):
    monkeypatch.setattr("intelnexus.core.task_runner.get_task_runner", lambda: fake)
    script = f"""
import streamlit as st
import intelnexus.ui.sidebar as sb
with st.sidebar:
    {stmt}
"""
    at = AppTest.from_string(script, default_timeout=60).run()
    assert not at.exception, [e.value for e in at.exception]
    return at


def test_task_indicator_live_is_1s_polling_fragment():
    """运行期指示器必须是 1s 轮询 fragment，与主区进度 fragment 同频。"""
    src = inspect.getsource(sidebar._render_task_status_indicator_live)
    assert "@st.fragment(run_every=timedelta(seconds=1))" in src
    assert "_render_task_status_indicator()" in src


def test_task_indicator_mount_skips_polling_when_idle(monkeypatch):
    """空闲时不挂载轮询 fragment（否则每个会话每秒白跑一次 fragment rerun）。"""
    called = []
    monkeypatch.setattr(sidebar, "_render_task_status_indicator_live",
                        lambda: called.append(1))
    at = _run_in_sidebar(monkeypatch, _FakeTaskRunner())
    assert called == []
    assert at.markdown == [] or all("width:" not in m.value for m in at.markdown)


def test_task_indicator_mount_spawns_polling_when_running(monkeypatch):
    fake = _FakeTaskRunner(search={"status": "running", "phase": "evidence",
                                   "message": "追踪证据链...", "progress": 0.85})
    called = []
    monkeypatch.setattr(sidebar, "_render_task_status_indicator_live",
                        lambda: called.append(1))
    _run_in_sidebar(monkeypatch, fake)
    assert called == [1]


def test_task_indicator_renders_current_snapshot_progress(monkeypatch):
    """每次渲染读的是快照当前值：任务推进到 85% 时侧边栏必须显示 85%。"""
    fake = _FakeTaskRunner(search={"status": "running", "phase": "evidence",
                                   "message": "追踪证据链...", "progress": 0.85})
    at = _run_in_sidebar(monkeypatch, fake, "sb._render_task_status_indicator()")
    html = "\n".join(m.value for m in at.markdown)
    assert "追踪证据链..." in html
    assert "width:85%" in html


def test_task_indicator_follows_progress_advance(monkeypatch):
    """同一任务进度推进后再次渲染得到新阶段与新百分比（模拟下一次轮询）。"""
    fake = _FakeTaskRunner(search={"status": "running", "phase": "refining",
                                   "message": "优化查询...", "progress": 0.05})
    at1 = _run_in_sidebar(monkeypatch, fake, "sb._render_task_status_indicator()")
    html1 = "\n".join(m.value for m in at1.markdown)
    assert "优化查询..." in html1 and "width:5%" in html1

    fake._states["search"] = {"status": "running", "phase": "evidence",
                              "message": "追踪证据链...", "progress": 0.85}
    at2 = _run_in_sidebar(monkeypatch, fake, "sb._render_task_status_indicator()")
    html2 = "\n".join(m.value for m in at2.markdown)
    assert "追踪证据链..." in html2 and "width:85%" in html2


def test_task_indicator_renders_briefing_task_too(monkeypatch):
    fake = _FakeTaskRunner(briefing={"status": "running", "phase": "save",
                                     "message": "保存简报...", "progress": 0.8})
    at = _run_in_sidebar(monkeypatch, fake, "sb._render_task_status_indicator()")
    html = "\n".join(m.value for m in at.markdown)
    assert "保存简报..." in html
    assert "width:80%" in html


# ===== 侧边栏任务进度与主区进度同步（2027-01-01 用户报「侧边栏进度条不同步」） =====

import inspect

from streamlit.testing.v1 import AppTest


class _FakeTaskRunner:
    """最小 TaskRunner 替身：只为侧边栏指示器提供快照。"""

    def __init__(self, search=None, briefing=None):
        self._states = {
            "search": search or {"status": "idle"},
            "briefing": briefing or {"status": "idle"},
        }

    def get_snapshot(self, task_id):
        return self._states.get(task_id, {"status": "idle"})


def _run_in_sidebar(monkeypatch, fake, stmt="sb._render_task_status_indicator_mount()"):
    monkeypatch.setattr("intelnexus.core.task_runner.get_task_runner", lambda: fake)
    script = f"""
import streamlit as st
import intelnexus.ui.sidebar as sb
with st.sidebar:
    {stmt}
"""
    at = AppTest.from_string(script, default_timeout=60).run()
    assert not at.exception, [e.value for e in at.exception]
    return at


def test_task_indicator_live_is_1s_polling_fragment():
    """运行期指示器必须是 1s 轮询 fragment，与主区进度 fragment 同频。"""
    src = inspect.getsource(sidebar._render_task_status_indicator_live)
    assert "@st.fragment(run_every=timedelta(seconds=1))" in src
    assert "_render_task_status_indicator()" in src


def test_task_indicator_mount_skips_polling_when_idle(monkeypatch):
    """空闲时不挂载轮询 fragment（否则每个会话每秒白跑一次 fragment rerun）。"""
    called = []
    monkeypatch.setattr(sidebar, "_render_task_status_indicator_live",
                        lambda: called.append(1))
    at = _run_in_sidebar(monkeypatch, _FakeTaskRunner())
    assert called == []
    assert at.markdown == [] or all("width:" not in m.value for m in at.markdown)


def test_task_indicator_mount_spawns_polling_when_running(monkeypatch):
    fake = _FakeTaskRunner(search={"status": "running", "phase": "evidence",
                                   "message": "追踪证据链...", "progress": 0.85})
    called = []
    monkeypatch.setattr(sidebar, "_render_task_status_indicator_live",
                        lambda: called.append(1))
    _run_in_sidebar(monkeypatch, fake)
    assert called == [1]


def test_task_indicator_renders_current_snapshot_progress(monkeypatch):
    """每次渲染读的是快照当前值：任务推进到 85% 时侧边栏必须显示 85%。"""
    fake = _FakeTaskRunner(search={"status": "running", "phase": "evidence",
                                   "message": "追踪证据链...", "progress": 0.85})
    at = _run_in_sidebar(monkeypatch, fake, "sb._render_task_status_indicator()")
    html = "\n".join(m.value for m in at.markdown)
    assert "追踪证据链..." in html
    assert "width:85%" in html


def test_task_indicator_follows_progress_advance(monkeypatch):
    """同一任务进度推进后再次渲染得到新阶段与新百分比（模拟下一次轮询）。"""
    fake = _FakeTaskRunner(search={"status": "running", "phase": "refining",
                                   "message": "优化查询...", "progress": 0.05})
    at1 = _run_in_sidebar(monkeypatch, fake, "sb._render_task_status_indicator()")
    html1 = "\n".join(m.value for m in at1.markdown)
    assert "优化查询..." in html1 and "width:5%" in html1

    fake._states["search"] = {"status": "running", "phase": "evidence",
                              "message": "追踪证据链...", "progress": 0.85}
    at2 = _run_in_sidebar(monkeypatch, fake, "sb._render_task_status_indicator()")
    html2 = "\n".join(m.value for m in at2.markdown)
    assert "追踪证据链..." in html2 and "width:85%" in html2


def test_task_indicator_renders_briefing_task_too(monkeypatch):
    fake = _FakeTaskRunner(briefing={"status": "running", "phase": "save",
                                     "message": "保存简报...", "progress": 0.8})
    at = _run_in_sidebar(monkeypatch, fake, "sb._render_task_status_indicator()")
    html = "\n".join(m.value for m in at.markdown)
    assert "保存简报..." in html
    assert "width:80%" in html
