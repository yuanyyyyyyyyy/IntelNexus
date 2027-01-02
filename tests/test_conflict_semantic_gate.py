"""跨源冲突「同事件」语义门控回归（2027-01-01）

背景：11-28 同源互比排除后跨源冲突恒为 0，审计发现真正的跨源检测路径从未
工作过——标题关联过滤用 re.split(r'\\W+') 让中文整句成一个 token，中文跨源
对 Jaccard 恒 0（实测快照 618 对 0 通过）。本测试锁定：
  1. 语义门控：传 emb_by_url 时按正文余弦相似度判定「同事件」，标题无关；
  2. 标题门控：无 embedding 时中文按字符二元组，中文同事件能命中；
  3. 立场冲突补同源排除，且描述带句级摘录；
  4. last_stats 交代检测覆盖面（UI 无冲突提示的数据源）；
  5. 搜索/快照/会话字段接线不丢 conflict_stats。
"""
import inspect

import numpy as np
import pytest
from streamlit.testing.v1 import AppTest

from intelnexus.analysis.credibility import ConflictDetector

# 两条正文足够长（>=20 字），数值差 5 倍且量级差 <100 倍，ratio=0.8 应判 numeric
TEXT_A = "某公司今日公布季度财报，本季度营业收入达到 50 亿元，同比大幅增长，市场反应积极。"
TEXT_B = "另一家媒体同日报道，该公司本季度营业收入为 10 亿元，数据与前文存在明显出入。"

EMB_NEAR = {"u1": np.array([1.0, 0.0, 0.0]), "u2": np.array([0.99, 0.1, 0.0])}
EMB_FAR = {"u1": np.array([1.0, 0.0, 0.0]), "u2": np.array([0.0, 1.0, 0.0])}


def _results(t1, t2, s1="S1", s2="S2"):
    return [
        {"title": t1, "url": "u1", "source": s1},
        {"title": t2, "url": "u2", "source": s2},
    ]


class TestSemanticGate:
    def test_disjoint_titles_still_compared_by_semantics(self):
        """标题毫无关键词重叠，但正文语义同事件（余弦 0.995）→ 检出数值冲突。"""
        detector = ConflictDetector()
        conflicts = detector.detect(
            _results("Alpha Daily Report", "Beta Weekly Digest"),
            {"u1": TEXT_A, "u2": TEXT_B}, emb_by_url=EMB_NEAR)
        numeric = [c for c in conflicts if c["type"] == "numeric"]
        assert len(numeric) == 1
        assert detector.last_stats["gate"] == "embedding"
        assert detector.last_stats["cross_source_pairs"] == 1
        assert detector.last_stats["compared_pairs"] == 1
        assert detector.last_stats["conflict_count"] == len(conflicts)

    def test_unrelated_sources_not_compared(self):
        """正文语义不相关（余弦 0）→ 即使标题完全相同、数值差 5 倍也不报。"""
        detector = ConflictDetector()
        conflicts = detector.detect(
            _results("季度财报速递", "季度财报速递"),
            {"u1": TEXT_A, "u2": TEXT_B}, emb_by_url=EMB_FAR)
        assert conflicts == []
        assert detector.last_stats["cross_source_pairs"] == 1
        assert detector.last_stats["compared_pairs"] == 0

    def test_same_source_excluded_for_all_three_types(self):
        """同源互比一律不报（numeric/temporal/stance 统一口径）。"""
        detector = ConflictDetector()
        results = _results("季度财报速递", "季度财报速递", s1="S1", s2="S1")
        scraped = {"u1": TEXT_A, "u2": TEXT_B}
        assert detector.detect(results, scraped, emb_by_url=EMB_NEAR) == []
        assert detector.last_stats["cross_source_pairs"] == 0

    def test_stance_detected_across_sources_with_evidence(self):
        """跨源同事件的立场冲突：检出并带句级摘录（不再只有 positive vs negative）。"""
        detector = ConflictDetector()
        pos = "这项新政策是重大利好。企业普遍欢迎改革，认为将带来增长。"
        neg = "这项新政策存在明显风险。企业对此表示强烈质疑，担忧成本上升。"
        conflicts = detector.detect(
            _results("新政策落地", "新政策落地"),
            {"u1": pos, "u2": neg}, emb_by_url=EMB_NEAR)
        stance = [c for c in conflicts if c["type"] == "stance"]
        assert len(stance) == 1
        assert stance[0]["severity"] == 0.6
        assert "（「" in stance[0]["description"]
        assert stance[0]["sources"][0]["value"]

    def test_stance_same_source_excluded(self):
        """旧实现 stance 漏了同源排除：同源正负文段不再自相矛盾地报冲突。"""
        detector = ConflictDetector()
        pos = "这项新政策是重大利好。企业普遍欢迎改革，认为将带来增长。"
        neg = "这项新政策存在明显风险。企业对此表示强烈质疑，担忧成本上升。"
        results = _results("新政策落地", "新政策落地", s1="Ahmia", s2="Ahmia")
        conflicts = detector.detect(
            results, {"u1": pos, "u2": neg}, emb_by_url=EMB_NEAR)
        assert [c for c in conflicts if c["type"] == "stance"] == []


class TestTitleFallbackGate:
    def test_cjk_title_tokens_are_bigrams(self):
        assert ConflictDetector._title_tokens("数据泄露") == {"数据", "据泄", "泄露"}

    def test_chinese_same_event_survives_without_embeddings(self):
        """无 embedding 降级：中文同事件标题靠二元组命中（旧实现恒 0）。"""
        detector = ConflictDetector()
        conflicts = detector.detect(
            _results("某公司季度财报公布", "某公司季报数据引质疑"),
            {"u1": TEXT_A, "u2": TEXT_B})
        assert [c for c in conflicts if c["type"] == "numeric"]
        assert detector.last_stats["gate"] == "title"
        assert detector.last_stats["compared_pairs"] == 1

    def test_english_fallback_still_works(self):
        detector = ConflictDetector()
        conflicts = detector.detect(
            _results("Investment forecast update", "Investment forecast report"),
            {"u1": "Investment was 100 billion dollars",
             "u2": "Investment was 10 billion dollars"})
        assert [c for c in conflicts if c["type"] == "numeric"]

    def test_short_or_empty_texts_ignored(self):
        detector = ConflictDetector()
        conflicts = detector.detect(
            _results("同一事件", "同一事件"),
            {"u1": "", "u2": "太短"})
        assert conflicts == []
        assert detector.last_stats["cross_source_pairs"] == 0


class TestTemporalNoiseFilter:
    """2027-01-01 实测误报：ExploitDB 残留 HTTP 头 Expires 1981 被当事件日期。

    语义门控生效后首个真实检出就是这条误报（1981 vs 2025 相差 44 年）：
    抓取正文开头残留的响应头日期不是事件日期，新增两类排除。
    """

    def test_http_header_expires_year_excluded(self):
        detector = ConflictDetector()
        a = ("该勒索软件样本通过 C2 回连分发。Expires: Thu, 19 Nov 1981 "
             "08:52:00 GMT\n漏洞利用链已公开。")
        b = ("该勒索软件样本通过 C2 回连分发。供应商于 2025 年 4 月 1 日"
             "修复了该漏洞，利用链已公开。")
        conflicts = detector.detect(
            _results("勒索软件样本分析", "勒索软件样本分析"),
            {"u1": a, "u2": b}, emb_by_url=EMB_NEAR)
        assert [c for c in conflicts if c["type"] == "temporal"] == []

    def test_placeholder_epoch_dates_excluded(self):
        detector = ConflictDetector()
        a = ("服务默认配置带过期时间字段。Last-Modified: Thu, 01 Jan 1970 "
             "00:00:00 GMT，其余说明略。")
        b = "服务默认配置带过期时间字段。文档于 2024-05-06 更新，其余说明略。"
        conflicts = detector.detect(
            _results("配置说明", "配置说明"),
            {"u1": a, "u2": b}, emb_by_url=EMB_NEAR)
        assert [c for c in conflicts if c["type"] == "temporal"] == []

    def test_real_event_year_conflict_still_detected(self):
        detector = ConflictDetector()
        a = "该漏洞在 2020 年 3 月被首次披露，影响多个 gateway 版本。"
        b = "该漏洞在 2025 年 3 月被首次披露，影响多个 gateway 版本。"
        conflicts = detector.detect(
            _results("漏洞披露时间", "漏洞披露时间"),
            {"u1": a, "u2": b}, emb_by_url=EMB_NEAR)
        temporal = [c for c in conflicts if c["type"] == "temporal"]
        assert len(temporal) == 1
        assert "2020" in temporal[0]["claim"] and "2025" in temporal[0]["claim"]


class TestWiring:
    def test_search_worker_passes_embeddings_and_saves_stats(self):
        from intelnexus.ui import search_worker
        src = inspect.getsource(search_worker)
        assert "emb_by_url=_emb_by_url" in src
        assert "conflict_stats" in src

    def test_conflict_stats_in_snapshot_and_session_tables(self):
        from intelnexus.config.history import SNAPSHOT_KEYS
        from intelnexus.ui import search_pipeline
        assert "conflict_stats" in SNAPSHOT_KEYS
        src = inspect.getsource(search_pipeline)
        assert src.count('"conflict_stats"') >= 2, "清理表或结果写入表漏了 conflict_stats"


class TestConflictPanel:
    @staticmethod
    def _run(snapshot):
        def script():
            import streamlit as st
            from intelnexus.ui.results_view import ResultsView, render_full_results
            render_full_results(ResultsView(st.session_state["_snap"]))
        at = AppTest.from_function(script, default_timeout=60)
        at.session_state["_snap"] = snapshot
        at.run()
        assert not at.exception, at.exception
        return at

    def test_no_conflict_shows_coverage_hint(self):
        at = self._run({
            "query": "q", "streamed_summary": "# 报告正文", "results": [], "filtered": [],
            "conflicts": [],
            "conflict_stats": {"gate": "embedding", "cross_source_pairs": 10,
                               "compared_pairs": 2, "conflict_count": 0},
        })
        assert any("跨源信息冲突" in m.value for m in at.markdown)
        assert any("未检测到跨源冲突" in c.value and "10" in c.value and "2" in c.value
                   for c in at.caption)

    def test_old_snapshot_without_stats_keeps_hidden(self):
        at = self._run({
            "query": "q", "streamed_summary": "# 报告正文", "results": [], "filtered": [],
            "conflicts": [],
        })
        assert not any("跨源信息冲突" in m.value for m in at.markdown)

    def test_conflicts_still_rendered_when_present(self):
        at = self._run({
            "query": "q", "streamed_summary": "# 报告正文", "results": [], "filtered": [],
            "conflicts": [{"type": "numeric", "severity": 0.8,
                           "description": "来源间存在数值差异 (亿级别)",
                           "sources": [{"name": "S1", "value": "50 亿"},
                                       {"name": "S2", "value": "10 亿"}]}],
            "conflict_stats": {"gate": "embedding", "cross_source_pairs": 1,
                               "compared_pairs": 1, "conflict_count": 1},
        })
        assert any("跨源信息冲突" in m.value for m in at.markdown)
        assert any("数值差异" in (e.label or "") for e in at.expander)
