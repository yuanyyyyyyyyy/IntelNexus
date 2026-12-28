"""知识库命中透明化：注入了报告 / 简报的历史收藏要摆到明面上。

背景（2026-12-27 审计）：知识库上下文此前只进 prompt 不进界面——用户不知道
报告参考了什么，这些陈述也不在证据链里，无从核验。现在搜索管线把命中条目
（轻量摘要）带到结果页与历史快照，简报管线带到统计区。
"""
import inspect

from streamlit.testing.v1 import AppTest

from intelnexus.config.history import SNAPSHOT_KEYS, SearchHistory

HITS = [
    {"id": "kb_1", "title": "关于 ·Ox Alpha", "url": "https://a.example/x",
     "type": "search_result", "source": "S", "kb_similarity": 0.569},
    {"id": "kb_2", "title": "NSED [v0.5.1](https://evil.example) <b>x</b>",
     "url": "javascript:alert(1)", "type": "note", "source": "",
     "kb_similarity": 0.564, "kb_matched_query": "Trust your agents"},
]


def _run(script, state=None, timeout=60) -> AppTest:
    at = AppTest.from_function(script, default_timeout=timeout)
    for key, value in (state or {}).items():
        at.session_state[key] = value
    at.run()
    assert not at.exception, at.exception
    return at


# ---------------------------------------------------------------------------
# 搜索结果页
# ---------------------------------------------------------------------------


def _render_snapshot_results():
    import streamlit as st
    from intelnexus.ui.results_view import ResultsView, render_full_results
    render_full_results(ResultsView(st.session_state["_snap"]))


def _snapshot(**extra):
    base = {"query": "q", "streamed_summary": "# 报告正文", "results": [], "filtered": []}
    base.update(extra)
    return base


class TestSearchResultsPanel:
    def test_panel_lists_hits_below_report(self):
        at = _run(_render_snapshot_results, {"_snap": _snapshot(kb_hits=HITS)})
        md = [m.value for m in at.markdown]
        report_idx = next(i for i, v in enumerate(md) if "报告正文" in v)
        panel_idx = next(i for i, v in enumerate(md) if "参考的历史收藏" in v)
        assert panel_idx > report_idx, "面板应在报告之后"
        hit_lines = [v for v in md if v.startswith("- 关于 ·Ox Alpha")]
        assert len(hit_lines) == 1
        line = hit_lines[0]
        assert "搜索结果" in line and "0.57" in line
        assert "](https://a.example/x)" in line, "合法 http(s) 链接保留"

    def test_no_hits_no_panel(self):
        at = _run(_render_snapshot_results, {"_snap": _snapshot()})
        assert not any("参考的历史收藏" in m.value for m in at.markdown)
        at = _run(_render_snapshot_results, {"_snap": _snapshot(kb_hits=[])})
        assert not any("参考的历史收藏" in m.value for m in at.markdown)

    def test_matched_query_is_shown(self):
        at = _run(_render_snapshot_results, {"_snap": _snapshot(kb_hits=HITS)})
        line = [m.value for m in at.markdown if m.value.startswith("- NSED")][0]
        assert "Trust your agents" in line and "笔记" in line

    def test_external_text_cannot_inject_links_or_html(self):
        """标题是外部网页文本：伪协议链接不渲染，markdown 链接与 HTML 标签失效。"""
        at = _run(_render_snapshot_results, {"_snap": _snapshot(kb_hits=HITS)})
        md = [m.value for m in at.markdown]
        assert not any("](javascript:" in v for v in md), "伪协议 URL 不得成为链接"
        line = [v for v in md if v.startswith("- NSED")][0]
        assert "[v0.5.1](" not in line and "\\[v0.5.1\\]" in line
        assert "<b>x</b>" not in line and "&lt;b&gt;x&lt;/b&gt;" in line

    def test_malformed_hits_do_not_break_rendering(self):
        bad = ["junk", {"title": None, "kb_similarity": "n/a"}, None] + HITS
        at = _run(_render_snapshot_results, {"_snap": _snapshot(kb_hits=bad)})
        assert any(m.value.startswith("- 关于 ·Ox Alpha") for m in at.markdown)


# ---------------------------------------------------------------------------
# 实时路径：结果写入 session_state 后同一面板渲染；新搜索前清掉上一轮命中
# ---------------------------------------------------------------------------


def _render_live():
    # AppTest 只序列化函数源码：数据经 session_state 注入，模块级常量在脚本里不可见
    import streamlit as st
    from intelnexus.ui.search_pipeline import _apply_search_results
    from intelnexus.ui.results import render_kb_references
    st.session_state["_hits"] = list(st.session_state["_hits"])   # 防止被下游就地修改
    _apply_search_results({"success": True, "query": "q", "kb_hits": st.session_state["_hits"]})
    render_kb_references()


class TestLivePath:
    def test_hits_reach_session_state_and_panel(self):
        at = _run(_render_live, {"_hits": HITS})
        assert at.session_state["kb_hits"] == HITS
        assert any(m.value.startswith("- 关于 ·Ox Alpha") for m in at.markdown)

    def test_new_search_clears_previous_hits(self):
        """结构绑定：启动新搜索时的清理表与结果落 session_state 的键表都含 kb_hits。"""
        from intelnexus.ui import search_pipeline

        src = inspect.getsource(search_pipeline)
        assert src.count('"kb_hits"') >= 2, "清理表或结果写入表漏了 kb_hits"


# ---------------------------------------------------------------------------
# 历史快照回放
# ---------------------------------------------------------------------------


class TestHistorySnapshot:
    def test_snapshot_keeps_hits(self):
        assert "kb_hits" in SNAPSHOT_KEYS
        snapshot = SearchHistory.build_snapshot({"query": "q", "kb_hits": HITS})
        assert snapshot["kb_hits"] == HITS

    def test_snapshot_without_hits_has_no_key(self):
        assert "kb_hits" not in (SearchHistory.build_snapshot({"query": "q"}) or {})


# ---------------------------------------------------------------------------
# 简报统计区
# ---------------------------------------------------------------------------


def _render_stats_compact():
    import streamlit as st
    from intelnexus.ui.briefing_runner import _render_stats
    _render_stats("t", True, st.session_state["_result"])


def _render_stats_full():
    import streamlit as st
    from intelnexus.ui.briefing_runner import _render_stats
    _render_stats("t", False, st.session_state["_result"])


class TestBriefingStats:
    def test_hits_listed_in_expander(self):
        result = {"md": "## 简报", "collected_counts": {"ai": 3}, "pushed": 0, "elapsed": 1.0,
                  "warnings": [], "kb_hits": HITS}
        for script in (_render_stats_compact, _render_stats_full):
            at = _run(script, {"_result": result})
            labels = [e.label for e in at.expander]
            assert any("2" in (label or "") for label in labels), f"{script.__name__}: 应有命中条数折叠区"
            assert any(m.value.startswith("- 关于 ·Ox Alpha") for m in at.markdown)

    def test_no_hits_no_expander(self):
        result = {"md": "## 简报", "collected_counts": {"ai": 3}, "pushed": 0, "elapsed": 1.0,
                  "warnings": []}
        at = _run(_render_stats_full, {"_result": result})
        assert not at.expander
