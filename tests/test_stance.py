"""舆情分布程序化统计回归（analysis.stance + 报告 09 板块）。

覆盖审计（docs/audit/情报报告舆情分析设计审计-20270101.md）要求的行为契约：
- 查询类型路由：主体类输出评价倾向，漏洞/攻击类只输出资料主题分组，不做正负评价；
- 极性口径固定：off_subject 不计入分母；防御/缓解指南不判正负；
- 样本规模由代码从候选集计算，不采信 LLM 自报的样本数；
- n < MIN_SAMPLE 时不输出任何百分比（不是给了数字再加免责声明）；
- 每条记录保留 URL 与证据句，报告中的比例可由逐条记录复算；
- 分类失败 / 解析失败 / LLM 不可用时整体降级为「不输出比例」，绝不部分渲染数字。
"""

import json

import pytest
from langchain_core.runnables import RunnableLambda

from intelnexus.config import topic_taxonomy as taxonomy
from intelnexus.analysis.stance import (
    MIN_SAMPLE,
    QUERY_KIND_MIXED,
    QUERY_KIND_SUBJECT,
    QUERY_KIND_THREAT,
    THREAT_LABELS,
    aggregate_stance,
    analyze_stance,
    classify_query_kind,
    summarize_stance_snapshot,
)


def _result(i, *, title=None, source="Baidu", url=None, text=None,
            weak=False, credibility=0.6, publisher="example.com"):
    url = url or f"https://example.com/p/{i}"
    return {
        "title": title or f"资料标题 {i}",
        "source": source,
        "url": url,
        "publisher": publisher,
        "weak_related": weak,
        "credibility_score": credibility,
        "description": text or f"关于主题的描述内容 {i}",
    }


def _fake_llm(payload, captured=None):
    def _fn(prompt_value):
        if captured is not None:
            captured.append(prompt_value.to_string())
        return payload
    return RunnableLambda(_fn)


def _lens_aware_llm(subject_payload, threat_payload=None):
    """按提示词是「评价倾向」还是「信息类型」返回对应载荷（供混合口径用）。"""
    def _fn(prompt_value):
        text = prompt_value.to_string()
        if "评价倾向" in text:
            return subject_payload
        return threat_payload if threat_payload is not None else subject_payload
    return RunnableLambda(_fn)


def _raising_llm():
    def _fn(_prompt_value):
        raise RuntimeError("classifier boom")
    return RunnableLambda(_fn)


class TestQueryKindRouting:
    def test_cve_query_is_threat(self):
        assert classify_query_kind("CVE-2021-44228") == QUERY_KIND_THREAT

    def test_attack_event_query_is_threat(self):
        assert classify_query_kind("近期勒索软件攻击事件") == QUERY_KIND_THREAT

    def test_brand_query_is_subject(self):
        assert classify_query_kind("华盛顿华尔道夫酒店") == QUERY_KIND_SUBJECT

    def test_threat_intel_source_dominance_is_threat(self):
        results = [_result(i, source="NVD") for i in range(4)]
        results += [_result(9, source="Bing")]
        assert classify_query_kind("log4j", results) == QUERY_KIND_THREAT

    def test_single_noise_source_does_not_flip_kind(self):
        results = [_result(i, source="Baidu") for i in range(5)]
        results.append(_result(9, source="NVD"))
        assert classify_query_kind("某品牌", results) == QUERY_KIND_SUBJECT

    # ---- 混合口径（subject+event）：主体名词 + 威胁事件词 ----

    @pytest.mark.parametrize("query", [
        "某公司数据泄露事件",
        "某厂商勒索防护产品",
        "某机构遭勒索软件攻击",
        "某医院系统 漏洞",
        "Acme Corp data breach",
    ])
    def test_subject_plus_event_is_mixed(self, query):
        assert classify_query_kind(query) == QUERY_KIND_MIXED

    def test_event_without_subject_noun_stays_threat(self):
        # 威胁词被剔除后只剩事件描述，不得误判成混合
        assert classify_query_kind("近期勒索软件攻击事件") == QUERY_KIND_THREAT
        assert classify_query_kind("勒索软件 防护指南") == QUERY_KIND_THREAT

    def test_cve_query_always_threat_even_with_subject_word(self):
        assert classify_query_kind("CVE-2021-44228 影响 某公司") == QUERY_KIND_THREAT


class TestAggregateStance:
    def _rec(self, label, score=0.6):
        return {"label": label, "credibility_score": score}

    def test_below_threshold_yields_no_numbers(self):
        records = [self._rec("support") for _ in range(MIN_SAMPLE - 1)]
        agg = aggregate_stance(records, kind=QUERY_KIND_SUBJECT)
        assert agg["status"] == "insufficient"
        assert agg["sample_n"] == MIN_SAMPLE - 1
        assert agg["counts"] is None
        assert agg["pct"] is None
        assert agg["weighted_pct"] is None

    def test_at_threshold_computes_pct_summing_to_100(self):
        records = [self._rec("support")] * 3 + [self._rec("oppose")] * 2
        agg = aggregate_stance(records, kind=QUERY_KIND_SUBJECT)
        assert agg["status"] == "ok"
        assert agg["sample_n"] == 5
        assert agg["counts"] == {"support": 3, "oppose": 2, "neutral": 0}
        assert agg["pct"] == {"support": 60, "oppose": 40, "neutral": 0}
        assert sum(agg["pct"].values()) == 100

    def test_three_way_counts_still_sum_to_100(self):
        records = [self._rec("support"), self._rec("oppose"), self._rec("neutral"),
                   self._rec("support"), self._rec("oppose")]
        agg = aggregate_stance(records, kind=QUERY_KIND_SUBJECT)
        assert sum(agg["pct"].values()) == 100

    def test_off_subject_excluded_from_denominator(self):
        records = [self._rec("neutral")] * 5 + [self._rec("off_subject")] * 2
        agg = aggregate_stance(records, kind=QUERY_KIND_SUBJECT)
        assert agg["sample_n"] == 5
        assert agg["counts"]["neutral"] == 5
        assert agg["pct"] == {"support": 0, "oppose": 0, "neutral": 100}
        assert agg["excluded"]["off_subject"] == 2

    def test_off_subject_alone_cannot_reach_threshold(self):
        records = [self._rec("off_subject")] * 8
        agg = aggregate_stance(records, kind=QUERY_KIND_SUBJECT)
        assert agg["status"] == "insufficient"
        assert agg["pct"] is None

    def test_weighted_pct_uses_credibility(self):
        records = [
            self._rec("support", 0.9), self._rec("support", 0.9),
            self._rec("oppose", 0.1), self._rec("oppose", 0.1),
            self._rec("oppose", 0.1),
        ]
        agg = aggregate_stance(records, kind=QUERY_KIND_SUBJECT)
        assert agg["weighted_pct"] is not None
        assert sum(agg["weighted_pct"].values()) == 100
        assert agg["weighted_pct"]["support"] > agg["pct"]["support"]

    def test_missing_credibility_disables_weighted_view(self):
        records = [self._rec("support", None)] * 5
        agg = aggregate_stance(records, kind=QUERY_KIND_SUBJECT)
        assert agg["weighted_pct"] is None

    def test_threat_kind_uses_topic_labels_only(self):
        labels = ["attack_service", "defense_tech", "incident_report",
                  "vendor_watch", "research"]
        records = [self._rec(label) for label in labels]
        agg = aggregate_stance(records, kind=QUERY_KIND_THREAT)
        assert agg["status"] == "ok"
        assert set(agg["counts"]) == set(THREAT_LABELS)
        assert "support" not in agg["counts"]
        assert sum(agg["pct"].values()) == 100


class TestAnalyzeStance:
    def _subject_payload(self, n=6):
        # 6 条：3 support / 1 oppose / 1 neutral / 1 off_subject
        rows = []
        labels = ["support", "support", "support", "oppose", "neutral", "off_subject"]
        for i, label in enumerate(labels[:n], start=1):
            rows.append({
                "id": i,
                "stance": label,
                "target_entity": "目标主体",
                "evidence": f"原文摘句 {i}",
                "sample_size": 999,  # 模型自报样本数必须被忽略
            })
        return json.dumps(rows, ensure_ascii=False)

    def test_end_to_end_subject_counts_from_records_not_llm(self):
        results = [_result(i) for i in range(1, 7)]
        captured = []
        data = analyze_stance("目标品牌评价", results, scraped={},
                              llm=_fake_llm(self._subject_payload(), captured))
        assert data["status"] == "ok"
        assert data["kind"] == QUERY_KIND_SUBJECT
        assert data["total_candidates"] == 6
        assert data["sample_n"] == 5  # off_subject 剔除；不是 LLM 说的 999
        assert data["pct"] == {"support": 60, "oppose": 20, "neutral": 20}
        assert len(data["records"]) == 6
        assert all(r["url"].startswith("https://") for r in data["records"])
        assert all(r["evidence"] for r in data["records"])
        # 提示词把资料包在不可信界定块里，避免网页注入分类任务
        assert captured and "UNTRUSTED_SOURCE_START" in captured[0]

    def test_weak_results_excluded_and_candidates_capped(self):
        results = [_result(i, weak=True) for i in range(1, 4)]
        results += [_result(i) for i in range(4, 30)]
        payload = json.dumps([{"id": i, "stance": "neutral", "evidence": ""}
                              for i in range(1, 21)])
        data = analyze_stance("目标品牌", results, scraped={},
                              llm=_fake_llm(payload))
        assert data["total_candidates"] == 20
        titles = {r["title"] for r in data["records"]}
        # 弱相关条（1-3）不进入候选池
        assert not ({"资料标题 1", "资料标题 2", "资料标题 3"} & titles)
        assert data["sample_n"] == 20

    def test_parse_failure_is_unavailable_without_numbers(self):
        results = [_result(i) for i in range(1, 6)]
        data = analyze_stance("目标品牌", results, scraped={},
                              llm=_fake_llm("这不是 JSON"))
        assert data["status"] == "unavailable"
        assert data["pct"] is None and data["counts"] is None
        assert data["sample_n"] == 0
        assert data["reason"]

    def test_llm_exception_is_unavailable_without_numbers(self):
        results = [_result(i) for i in range(1, 6)]
        data = analyze_stance("目标品牌", results, scraped={},
                              llm=_raising_llm())
        assert data["status"] == "unavailable"
        assert data["pct"] is None
        assert "调用失败" in data["reason"]

    def test_no_llm_is_unavailable(self):
        results = [_result(i) for i in range(1, 6)]
        data = analyze_stance("目标品牌", results, scraped={}, llm=None)
        assert data["status"] == "unavailable"
        assert data["pct"] is None

    def test_threat_query_returns_topic_groups(self):
        results = [_result(i, source="Baidu") for i in range(1, 7)]
        payload = json.dumps([
            {"id": 1, "category": "attack_service"},
            {"id": 2, "category": "incident_report"},
            {"id": 3, "category": "incident_report"},
            {"id": 4, "category": "defense_tech"},
            {"id": 5, "category": "vendor_watch"},
            {"id": 6, "category": "noise"},
        ])
        data = analyze_stance("CVE-2021-44228", results, scraped={},
                              llm=_fake_llm(payload))
        assert data["kind"] == QUERY_KIND_THREAT
        assert data["status"] == "ok"
        assert data["counts"]["incident_report"] == 2
        assert "support" not in data["counts"]

    def test_missing_classification_marks_unclassified(self):
        results = [_result(i) for i in range(1, 7)]
        # 只回了 5 条，丢掉 1 条 → unclassified=1，n=5 仍达阈值
        rows = [{"id": i, "stance": "support", "evidence": "e"} for i in range(1, 6)]
        data = analyze_stance("目标品牌", results, scraped={},
                              llm=_fake_llm(json.dumps(rows)))
        assert data["status"] == "ok"
        assert data["unclassified"] == 1
        assert data["sample_n"] == 5

    def test_scraped_fulltext_preferred_over_title(self):
        results = [_result(1)]
        scraped = {"https://example.com/p/1": "完整正文内容"}
        captured = []
        analyze_stance("目标品牌", results, scraped=scraped,
                       llm=_fake_llm(json.dumps([{"id": 1, "stance": "support"}]),
                                     captured))
        assert captured and "完整正文内容" in captured[0]


class TestStanceReportRendering:
    def _report(self, stance_data):
        from intelnexus.export.report_builder import build_intelligence_report
        llm_output = (
            "## 二、核心摘要\n\n事实\n\n"
            "## 六、证据链\n\n结论\n\n"
            "## 九、影响评估\n\n无\n"
        )
        return build_intelligence_report(
            query="目标品牌评价", search_mode="all", model="m",
            llm_output=llm_output, results=[], source_counts={}, source_stats={},
            stance_data=stance_data,
        )

    def _section(self, report):
        return report.split("## 九、舆情与主题分布")[1].split("## 十、")[0]

    def test_ok_section_renders_single_table_without_repeated_excerpts(self):
        results = [_result(i, url=f"https://example.com/proof/{i}") for i in range(1, 7)]
        rows = [{"id": i, "stance": "support" if i <= 3 else "oppose",
                 "evidence": f"证据句{i}"} for i in range(1, 7)]
        data = analyze_stance("目标品牌评价", results, scraped={},
                              llm=_fake_llm(json.dumps(rows)))
        section = self._section(self._report(data))
        assert "### 主体评价倾向" in section
        assert "有效样本 6 条" in section
        assert "50%" in section
        # 不再重复摘录与 URL（完整条目在「十五、原始证据」）
        assert "https://example.com/proof/" not in section
        assert "| 倾向 |" in section and "占比" in section
        assert "正面" in section and "负面" in section

    def test_insufficient_section_has_no_percent_sign(self):
        results = [_result(i) for i in range(1, 4)]
        rows = [{"id": i, "stance": "support"} for i in range(1, 4)]
        data = analyze_stance("目标品牌评价", results, scraped={},
                              llm=_fake_llm(json.dumps(rows)))
        assert data["status"] == "insufficient"
        section = self._section(self._report(data))
        assert "不输出比例" in section
        assert "%" not in section

    def test_unavailable_section_has_no_numbers(self):
        data = analyze_stance("目标品牌评价", [_result(1)], scraped={}, llm=None)
        section = self._section(self._report(data))
        assert "不输出任何比例" in section
        assert "%" not in section

    def test_labels_attached_to_key_intel_and_evidence(self):
        results = [_result(i, url=f"https://example.com/proof/{i}") for i in range(1, 7)]
        payload = json.dumps([{"id": i, "category": "attack_service"} for i in range(1, 7)])
        data = analyze_stance("CVE-2021-44228", results, scraped={},
                              llm=_fake_llm(payload))
        from intelnexus.export.report_builder import build_intelligence_report
        report = build_intelligence_report(
            query="CVE-2021-44228", search_mode="all", model="m",
            llm_output="## 二、核心摘要\n\n事实\n\n## 六、证据链\n\n结论\n\n## 九、影响评估\n\n无\n",
            results=results, source_counts={}, source_stats={}, stance_data=data,
        )
        # 分组标签挂到「五、关键情报」每条与「十五、原始证据」上
        assert "- **分组**：主题：攻击服务与招揽" in report
        assert "- 分组：主题：攻击服务与招揽" in report

    def test_threat_section_is_topic_groups_not_polarity(self):
        results = [_result(i, source="Baidu") for i in range(1, 7)]
        payload = json.dumps([
            {"id": 1, "category": "attack_service"},
            {"id": 2, "category": "incident_report"},
            {"id": 3, "category": "incident_report"},
            {"id": 4, "category": "defense_tech"},
            {"id": 5, "category": "vendor_watch"},
            {"id": 6, "category": "research"},
        ])
        data = analyze_stance("CVE-2021-44228", results, scraped={},
                              llm=_fake_llm(payload))
        section = self._section(self._report(data))
        assert "### 资料主题分组" in section
        assert "不做正负评价" in section
        assert "攻击服务与招揽" in section
        assert "正面" not in section


@pytest.mark.parametrize("pct_total", [5, 6, 7, 10, 20])
def test_pct_columns_always_sum_to_100(pct_total):
    records = []
    for i in range(pct_total):
        records.append({"label": ["support", "oppose", "neutral"][i % 3],
                        "credibility_score": 0.5 + (i % 3) * 0.1})
    agg = aggregate_stance(records, kind=QUERY_KIND_SUBJECT)
    assert sum(agg["pct"].values()) == 100
    assert sum(agg["weighted_pct"].values()) == 100


# ===========================================================================
# 跨轮对比（P2）：event_store 快照聚合 + 报告 09 趋势块
# ===========================================================================

_SUBJECT_PCT_A = {"support": 50, "oppose": 25, "neutral": 25}
_SUBJECT_PCT_B = {"support": 33, "oppose": 33, "neutral": 34}
_SUBJECT_COUNTS_A = {"support": 3, "oppose": 1, "neutral": 2}
_SUBJECT_COUNTS_B = {"support": 2, "oppose": 2, "neutral": 2}


def _stance_payload(pct=None, kind=QUERY_KIND_SUBJECT, n=6, status="ok"):
    if status != "ok":
        return {"kind": kind, "status": status, "pct": None, "counts": None,
                "sample_n": 0}
    pct = pct or _SUBJECT_PCT_A
    counts = {k: max(1, sum(_SUBJECT_COUNTS_A.values()) * v // 100) for k, v in pct.items()}
    return {"kind": kind, "status": "ok", "sample_n": n, "pct": dict(pct), "counts": counts}


def _prop_snapshot(stance):
    # 单向兼容：传单个口径 dict 时包成口径列表（新格式），None 原样
    if isinstance(stance, dict):
        stance = [stance]
    return {
        "identity_status": "unknown", "heat_level": 10, "risk_level": "低",
        "key_findings": [], "source_count": 1, "result_count": 1,
        "stance": stance,
    }


@pytest.fixture
def store(tmp_path, monkeypatch):
    from intelnexus.analysis import event_store as es
    monkeypatch.setattr(es, "_DATA_DIR", tmp_path)
    monkeypatch.setattr(es, "_STORE_PATH", tmp_path / "event_store.json")
    return es.EventStore()


class TestStanceSnapshotPayload:
    def test_ok_stance_compressed_without_records(self):
        results = [_result(i) for i in range(1, 7)]
        rows = [{"id": i, "stance": "support"} for i in range(1, 7)]
        data = analyze_stance("目标品牌评价", results, scraped={},
                              llm=_fake_llm(json.dumps(rows)))
        payloads = summarize_stance_snapshot(data)
        assert isinstance(payloads, list) and len(payloads) == 1
        payload = payloads[0]
        assert payload["status"] == "ok"
        assert payload["kind"] == QUERY_KIND_SUBJECT
        assert payload["sample_n"] == 6
        assert sum(payload["pct"].values()) == 100
        assert "records" not in payload
        assert "https://" not in json.dumps(payload)

    def test_insufficient_and_unavailable_return_none(self):
        results = [_result(i) for i in range(1, 4)]
        rows = [{"id": i, "stance": "support"} for i in range(1, 4)]
        low = analyze_stance("目标品牌评价", results, scraped={},
                             llm=_fake_llm(json.dumps(rows)))
        assert summarize_stance_snapshot(low) is None
        unavail = analyze_stance("目标品牌评价", [_result(1)], scraped={}, llm=None)
        assert summarize_stance_snapshot(unavail) is None
        assert summarize_stance_snapshot(None) is None


class TestEventStoreStanceChange:
    def test_delta_between_two_ok_snapshots(self, store):
        store.save_snapshot("品牌X", _prop_snapshot(_stance_payload(_SUBJECT_PCT_A)))
        changes = store.detect_changes(
            "品牌X", _prop_snapshot(_stance_payload(_SUBJECT_PCT_B, n=10)))
        scs = changes["stance_change"]
        assert isinstance(scs, list) and len(scs) == 1
        sc = scs[0]
        assert sc["kind"] == QUERY_KIND_SUBJECT
        assert sc["from_pct"] == _SUBJECT_PCT_A
        assert sc["to_pct"] == _SUBJECT_PCT_B
        assert sc["delta"] == {"support": -17, "oppose": 8, "neutral": 9}
        assert sum(sc["delta"].values()) == 0
        assert sc["from_sample_n"] == 6 and sc["to_sample_n"] == 10
        assert sc["from_timestamp"]
        assert sc["days_between"] >= 0

    def test_no_history_or_no_prev_ok(self, store):
        # 首次：第一条快照本身不比较
        store.save_snapshot("品牌Y", _prop_snapshot(None))
        changes = store.detect_changes("品牌Y", _prop_snapshot(_stance_payload()))
        assert changes["stance_change"] is None

    def test_insufficient_snapshot_skipped_to_previous_ok(self, store):
        store.save_snapshot("品牌Z", _prop_snapshot(_stance_payload(_SUBJECT_PCT_A)))
        store.save_snapshot("品牌Z", _prop_snapshot(None))  # 样本不足，无 stance
        changes = store.detect_changes(
            "品牌Z", _prop_snapshot(_stance_payload(_SUBJECT_PCT_B)))
        scs = changes["stance_change"]
        assert scs and len(scs) == 1
        sc = scs[0]
        assert sc["from_pct"] == _SUBJECT_PCT_A  # 跨过 None 与更早的有效快照比较
        assert sc["delta"]["support"] == -17

    def test_kind_mismatch_not_compared(self, store):
        threat_pct = {k: 0 for k in ("official_advisory", "media_report", "vendor_notice",
                                     "research_analysis", "community_discussion",
                                     "darkweb_trade", "mitigation_guide", "other")}
        threat_pct["official_advisory"] = 100
        store.save_snapshot("主题", _prop_snapshot(_stance_payload(_SUBJECT_PCT_A)))
        changes = store.detect_changes(
            "主题", _prop_snapshot(_stance_payload(threat_pct, kind=QUERY_KIND_THREAT)))
        assert changes["stance_change"] is None

    def test_new_snapshot_without_stance_no_change(self, store):
        store.save_snapshot("主题2", _prop_snapshot(_stance_payload(_SUBJECT_PCT_A)))
        changes = store.detect_changes("主题2", _prop_snapshot(None))
        assert changes["stance_change"] is None

    def test_snapshot_persists_stance(self, store):
        store.save_snapshot("主题3", _prop_snapshot(_stance_payload(_SUBJECT_PCT_A)))
        latest = store.get_latest_snapshot("主题3")
        assert latest["stance"][0]["pct"] == _SUBJECT_PCT_A

    def test_legacy_dict_stance_still_compared(self, store):
        """真实事件库里 21:40–21:58 期间写入的是单口径 dict，需向后兼容。"""
        legacy = _stance_payload(_SUBJECT_PCT_A)  # dict 形态
        store.save_snapshot("旧格式", {
            "identity_status": "unknown", "heat_level": 10, "risk_level": "低",
            "key_findings": [], "source_count": 1, "result_count": 1,
            "stance": legacy,
        })
        changes = store.detect_changes(
            "旧格式", _prop_snapshot(_stance_payload(_SUBJECT_PCT_B)))
        scs = changes["stance_change"]
        assert scs and scs[0]["delta"]["support"] == -17


class TestStanceTrendRendering:
    def _render(self, stance_data, event_changes=None):
        from intelnexus.export.report_builder import build_intelligence_report
        return build_intelligence_report(
            query="目标品牌评价", search_mode="all", model="m",
            llm_output="## 二、核心摘要\n\n事实\n\n## 六、证据链\n\n结论\n\n## 九、影响评估\n\n无\n",
            results=[], source_counts={}, source_stats={},
            stance_data=stance_data, event_changes=event_changes,
        )

    def _ok_stance(self):
        results = [_result(i) for i in range(1, 7)]
        rows = [{"id": i, "stance": "support"} for i in range(1, 7)]
        return analyze_stance("目标品牌评价", results, scraped={},
                              llm=_fake_llm(json.dumps(rows)))

    def _change(self):
        return {
            "kind": QUERY_KIND_SUBJECT,
            "from_timestamp": "2027-01-01T10:00:00",
            "from_sample_n": 6, "to_sample_n": 10,
            "from_pct": dict(_SUBJECT_PCT_A),
            "to_pct": dict(_SUBJECT_PCT_B),
            "delta": {"support": -17, "oppose": 8, "neutral": 9},
            "days_between": 2,
        }

    def test_without_change_heading_fixed_and_no_delta_columns(self):
        report = self._render(self._ok_stance())
        assert "## 九、舆情与主题分布" in report
        assert "舆情趋势" not in report
        section = report.split("## 九、舆情与主题分布")[1].split("## 十、")[0]
        assert "上次" not in section and "变化" not in section

    def test_with_change_keeps_fixed_heading_and_adds_delta_columns(self):
        report = self._render(
            self._ok_stance(),
            {"has_history": True, "search_count": 2,
             "stance_change": self._change()},
        )
        assert "## 九、舆情与主题分布" in report
        assert "舆情趋势" not in report
        section = report.split("## 九、舆情与主题分布")[1].split("## 十、")[0]
        assert "| 上次 | 变化 |" in section
        assert "2027-01-01" in section
        # 上次占比与百分点差直接写进同一张表
        assert "| 正面 | 6 | 100% | 100% | 50% | -17 |" in section
        assert "| 中性 | 0 | 0% | 0% | 25% | +9 |" in section
        assert "| 负面 | 0 | 0% | 0% | 25% | +8 |" in section
        assert "非同一批资料" in section  # 分母差异说明

    def test_history_section_renders_stance_delta_line(self):
        from intelnexus.export.report_builder import build_event_history
        out = build_event_history({
            "has_history": True, "search_count": 2,
            "stance_change": self._change(),
        })
        assert "舆情分布变化" in out
        assert "正面 50% → 33%（-17）" in out

    def test_invalid_stance_change_renders_no_delta_columns(self):
        # 样本不足（无 stance_change）或 None：标题固定，不出现「上次/变化」列
        report = self._render(self._ok_stance(), {"has_history": True,
                                                  "stance_change": None})
        assert "## 九、舆情与主题分布" in report
        section = report.split("## 九、舆情与主题分布")[1].split("## 十、")[0]
        assert "上次" not in section and "变化" not in section


# ===========================================================================
# 混合口径（mixed）：主体评价倾向 + 资料主题分组 双口径并列
# ===========================================================================

_MIXED_SUBJECT_PAYLOAD = json.dumps([
    {"id": i, "stance": label, "target_entity": "目标公司", "evidence": f"主体摘句{i}"}
    for i, label in enumerate(
        ["support", "support", "support", "oppose", "neutral", "off_subject"], start=1)
], ensure_ascii=False)

_MIXED_THREAT_PAYLOAD = json.dumps([
    {"id": i, "category": cat, "evidence": f"主题摘句{i}"}
    for i, cat in enumerate(
        ["attack_service", "attack_service", "incident_report",
         "incident_report", "vendor_watch", "defense_tech"], start=1)
], ensure_ascii=False)


def _mixed_data(subject_payload=None, threat_payload=None):
    results = [_result(i, url=f"https://example.com/proof/{i}") for i in range(1, 7)]
    return analyze_stance(
        "某公司数据泄露事件", results, scraped={},
        llm=_lens_aware_llm(subject_payload or _MIXED_SUBJECT_PAYLOAD,
                            threat_payload or _MIXED_THREAT_PAYLOAD),
    )


class TestMixedLensAnalysis:
    def test_mixed_runs_both_lenses_independently(self):
        data = _mixed_data()
        assert data["kind"] == QUERY_KIND_MIXED
        assert data["status"] == "ok"
        assert set(data["lenses"]) == {QUERY_KIND_SUBJECT, QUERY_KIND_THREAT}
        subj = data["lenses"][QUERY_KIND_SUBJECT]
        threat = data["lenses"][QUERY_KIND_THREAT]
        assert subj["status"] == "ok" and subj["sample_n"] == 5
        assert subj["pct"] == {"support": 60, "oppose": 20, "neutral": 20}
        assert threat["status"] == "ok" and threat["sample_n"] == 6
        assert threat["counts"]["attack_service"] == 2
        assert "support" not in threat["counts"]
        # 顶层不混出单口径数字，防止调用方误读
        assert data["counts"] is None and data["pct"] is None
        assert data["records"] == []

    def test_mixed_threshold_gate_per_lens(self):
        # 主体口径只剩 1 条有效样本（5 条 off_subject）→ insufficient；
        # 威胁口径 6 条都有效 → ok。两口径互不拖累，也不共享分母。
        mostly_off = json.dumps(
            [{"id": 1, "stance": "support", "evidence": "e"}]
            + [{"id": i, "stance": "off_subject", "evidence": ""} for i in range(2, 7)]
        )
        data = _mixed_data(subject_payload=mostly_off)
        subj = data["lenses"][QUERY_KIND_SUBJECT]
        threat = data["lenses"][QUERY_KIND_THREAT]
        assert subj["status"] == "insufficient" and subj["pct"] is None
        assert threat["status"] == "ok" and threat["pct"] is not None
        assert data["status"] == "ok"

    def test_mixed_snapshot_has_two_lenses(self):
        payloads = summarize_stance_snapshot(_mixed_data())
        assert {p["kind"] for p in payloads} == {QUERY_KIND_SUBJECT, QUERY_KIND_THREAT}
        assert all("records" not in p for p in payloads)

    def test_mixed_snapshot_drops_insufficient_lens(self):
        mostly_off = json.dumps(
            [{"id": 1, "stance": "support", "evidence": "e"}]
            + [{"id": i, "stance": "off_subject", "evidence": ""} for i in range(2, 7)]
        )
        payloads = summarize_stance_snapshot(_mixed_data(subject_payload=mostly_off))
        assert [p["kind"] for p in payloads] == [QUERY_KIND_THREAT]

    def test_mixed_calls_classifier_twice_one_payload_each(self):
        prompts = []

        def _fn(prompt_value):
            text = prompt_value.to_string()
            prompts.append(text)
            if "评价倾向" in text:
                return _MIXED_SUBJECT_PAYLOAD
            return _MIXED_THREAT_PAYLOAD

        results = [_result(i) for i in range(1, 7)]
        analyze_stance("某公司数据泄露事件", results, scraped={},
                       llm=RunnableLambda(_fn))
        assert len(prompts) == 2
        assert any("评价倾向" in p for p in prompts)
        assert any("内容主题" in p for p in prompts)

    def test_single_lens_kind_unchanged_by_mixed_support(self):
        # 回归：纯主体查询仍走单口径，不因新增 mixed 分支变成 lenses 结构
        results = [_result(i) for i in range(1, 7)]
        data = analyze_stance("目标品牌评价", results, scraped={},
                              llm=_fake_llm(_MIXED_SUBJECT_PAYLOAD))
        assert data["kind"] == QUERY_KIND_SUBJECT
        assert "lenses" not in data
        assert data["sample_n"] == 5


class TestMixedTrendAndRendering:
    _T_PCT_A = {"attack_service": 50, "incident_report": 50, "defense_tech": 0,
                "vendor_watch": 0, "research": 0, "policy": 0, "other": 0, "noise": 0}
    _T_PCT_B = {"attack_service": 33, "incident_report": 67, "defense_tech": 0,
                "vendor_watch": 0, "research": 0, "policy": 0, "other": 0, "noise": 0}

    def _threat_lens(self, pct, n=6):
        return {"kind": QUERY_KIND_THREAT, "status": "ok", "sample_n": n,
                "pct": dict(pct), "counts": dict(pct),
                "taxonomy_version": taxonomy.version_label()}

    def _mixed_changes(self):
        return [
            {"kind": QUERY_KIND_SUBJECT, "from_timestamp": "2027-01-01T10:00:00",
             "from_sample_n": 6, "to_sample_n": 10,
             "from_pct": dict(_SUBJECT_PCT_A), "to_pct": dict(_SUBJECT_PCT_B),
             "delta": {"support": -17, "oppose": 8, "neutral": 9},
             "days_between": 2},
            {"kind": QUERY_KIND_THREAT, "from_timestamp": "2027-01-01T10:00:00",
             "from_sample_n": 8, "to_sample_n": 12,
             "from_pct": dict(self._T_PCT_A), "to_pct": dict(self._T_PCT_B),
             "delta": {"attack_service": -17, "incident_report": 17},
             "days_between": 2},
        ]

    def test_mixed_snapshot_delta_has_two_entries(self, store):
        prev = [_stance_payload(_SUBJECT_PCT_A),
                self._threat_lens(self._T_PCT_A, n=8)]
        nxt = [_stance_payload(_SUBJECT_PCT_B, n=10),
               self._threat_lens(self._T_PCT_B, n=12)]
        store.save_snapshot("某公司", _prop_snapshot(prev))
        changes = store.detect_changes("某公司", _prop_snapshot(nxt))
        scs = changes["stance_change"]
        assert [c["kind"] for c in scs] == [QUERY_KIND_SUBJECT, QUERY_KIND_THREAT]
        assert scs[0]["delta"] == {"support": -17, "oppose": 8, "neutral": 9}
        threat_delta = {k: v for k, v in scs[1]["delta"].items() if v != 0}
        assert threat_delta == {"attack_service": -17, "incident_report": 17}
        assert sum(scs[1]["delta"].values()) == 0

    def test_mixed_delta_skips_kind_missing_in_history(self, store):
        # 历史快照只有主体口径（旧单口径或当时威胁口径不足）：只比主体
        store.save_snapshot("某公司2", _prop_snapshot([_stance_payload(_SUBJECT_PCT_A)]))
        changes = store.detect_changes("某公司2", _prop_snapshot(
            [_stance_payload(_SUBJECT_PCT_B), self._threat_lens(self._T_PCT_B)]))
        scs = changes["stance_change"]
        assert [c["kind"] for c in scs] == [QUERY_KIND_SUBJECT]

    def _render(self, event_changes=None):
        from intelnexus.export.report_builder import build_intelligence_report
        return build_intelligence_report(
            query="某公司数据泄露事件", search_mode="all", model="m",
            llm_output="## 二、核心摘要\n\n事实\n\n## 六、证据链\n\n结论\n\n## 九、影响评估\n\n无\n",
            results=[], source_counts={}, source_stats={},
            stance_data=_mixed_data(), event_changes=event_changes,
        )

    def test_mixed_report_renders_two_sub_sections(self):
        report = self._render()
        assert "## 九、舆情与主题分布" in report
        section = report.split("## 九、舆情与主题分布")[1].split("## 十、")[0]
        assert "### 主体评价倾向" in section
        assert "### 资料主题分组" in section
        assert "对查询主体的评价倾向" in section
        assert "不做正负评价" in section
        assert "攻击服务与招揽" in section
        assert section.count("| 倾向 |") == 1 and section.count("| 主题 |") == 1
        assert section.count("> 口径") == 2
        # 不再重复摘录与 URL
        assert "https://example.com/proof/" not in section

    def test_mixed_report_with_changes_adds_delta_columns_per_lens(self):
        report = self._render({"has_history": True, "search_count": 2,
                               "stance_change": self._mixed_changes()})
        assert "## 九、舆情与主题分布" in report
        section = report.split("## 九、舆情与主题分布")[1].split("## 十、")[0]
        assert section.count("| 上次 | 变化 |") == 2
        assert "| 正面 | 3 | 60% | 60% | 50% | -17 |" in section
        assert "| 攻击服务与招揽 | 2 | 33% | 33% | 50% | -17 |" in section
        # 两个口径块互不串表：主体块里不出现主题分组标签，主题块里不出现倾向标签
        subj_block, threat_block = section.split("### 资料主题分组")
        assert "攻击服务与招揽" not in subj_block
        assert "正面" not in threat_block

    def test_mixed_history_section_labels_each_lens(self):
        from intelnexus.export.report_builder import build_event_history
        out = build_event_history({
            "has_history": True, "search_count": 2,
            "stance_change": self._mixed_changes(),
        })
        assert "舆情分布变化·主体评价" in out
        assert "舆情分布变化·主题分组" in out
        assert "正面 50% → 33%（-17）" in out
        assert "攻击服务与招揽 50% → 33%（-17）" in out


# ===========================================================================
# 主题码本：两级词表 / other-noise 拆分 / 版本门禁 / 细类展示
# ===========================================================================

def _threat_payload(items):
    """items: [(bucket, subtopic), ...] → JSON 数组（按 1..n 顺序）。"""
    return json.dumps([
        {"id": i, "category": b, "subtopic": s, "evidence": f"摘句{i}"}
        for i, (b, s) in enumerate(items, start=1)
    ], ensure_ascii=False)


class TestTaxonomyDrivenThreatLens:
    def _run(self, items, query="近期勒索软件攻击事件"):
        results = [_result(i, source="Baidu") for i in range(1, len(items) + 1)]
        return analyze_stance(query, results, scraped={},
                              llm=_fake_llm(_threat_payload(items)))

    def test_prompt_carries_codebook_definitions_and_subtopic_rules(self):
        results = [_result(1)]
        captured = []
        analyze_stance("CVE-2021-44228", results, scraped={},
                       llm=_fake_llm("[]", captured))
        prompt = captured[0]
        tx = taxonomy.get_taxonomy()
        for b in taxonomy.bucket_list(tx):
            assert b["key"] in prompt
            assert b["label"] in prompt
            assert b["definition"] in prompt
        assert "subtopic" in prompt
        assert "hire_hacker" in prompt
        assert "其他（相关但未归类）" in prompt

    def test_other_and_noise_are_separate_buckets(self):
        data = self._run([
            ("attack_service", "hire_hacker"),
            ("attack_service", "雇佣黑客/黑客出租"),
            ("incident_report", "勒索事件"),
            ("policy", "法规标准"),
            ("other", "招聘信息"),
            ("other", "CTF 题解"),
            ("noise", ""),
        ])
        assert data["status"] == "ok"
        assert data["counts"]["other"] == 2
        assert data["counts"]["noise"] == 1
        assert data["sample_n"] == 7
        assert sum(data["pct"].values()) == 100

    def test_subtopic_normalized_and_free_phrase_kept(self):
        data = self._run([
            ("attack_service", "雇佣黑客/黑客出租"),
            ("attack_service", "hire_hacker"),
            ("attack_service", "新出现的黑话"),
            ("other", "招聘信息"),
            ("other", "招聘信息"),
            ("noise", ""),
        ])
        by_id = {r["id"]: r for r in data["records"]}
        assert by_id[1]["subtopic"] == "hire_hacker"
        assert by_id[2]["subtopic"] == "hire_hacker"
        assert by_id[3]["subtopic"] == "新出现的黑话"
        assert by_id[4]["subtopic"] == "招聘信息"

    def test_lens_carries_taxonomy_version(self):
        data = self._run([("attack_service", "hire_hacker")] * 5)
        assert data["taxonomy_version"] == taxonomy.version_label()

    def test_report_renders_subtopic_line_and_top_excludes_fallbacks(self):
        # other 条数最多（3），但「最多」结论只能落在内容桶上
        data = self._run([
            ("other", "招聘信息"), ("other", "招聘信息"), ("other", "CTF 题解"),
            ("attack_service", "hire_hacker"), ("attack_service", "hire_hacker"),
            ("incident_report", "勒索事件"), ("noise", ""),
        ])
        from intelnexus.export.report_builder import build_stance_analysis
        out = build_stance_analysis(data)
        assert "最多的是「攻击服务与招揽」" in out
        assert "细类（仅展示，不参与统计与跨轮）" in out
        assert "招聘信息 2" in out and "CTF 题解 1" in out
        assert "雇佣黑客/黑客出租 2" in out
        assert "其他（相关但未归类）" in out
        assert taxonomy.version_label() in out
        # 其他桶 3/7 = 43% ≥ 阈值 → 词表缺口提示
        assert "词表缺口提示" in out

    def test_small_other_share_has_no_gap_hint(self):
        data = self._run([
            ("attack_service", "hire_hacker"), ("attack_service", "hire_hacker"),
            ("defense_tech", "hardening"), ("defense_tech", "detection"),
            ("incident_report", "ransomware"), ("policy", "regulation"),
            ("other", "招聘信息"),
        ])
        from intelnexus.export.report_builder import build_stance_analysis
        out = build_stance_analysis(data)
        assert "细类（仅展示" in out
        assert "其他（相关但未归类） → 招聘信息 1" in out
        assert "词表缺口提示" not in out

    def test_old_taxonomy_version_refuses_to_render_numbers(self):
        data = self._run([("attack_service", "hire_hacker")] * 6)
        data["taxonomy_version"] = "intel_topics@1999.01"
        from intelnexus.export.report_builder import build_stance_analysis
        out = build_stance_analysis(data)
        assert "旧版词表" in out
        assert "%" not in out

    def test_threat_snapshot_carries_version_subject_does_not(self):
        threat = self._run([("attack_service", "hire_hacker")] * 6)
        payloads = summarize_stance_snapshot(threat)
        assert payloads[0]["taxonomy_version"] == taxonomy.version_label()

        results = [_result(i) for i in range(1, 7)]
        rows = [{"id": i, "stance": "support"} for i in range(1, 7)]
        subj = analyze_stance("目标品牌评价", results, scraped={},
                              llm=_fake_llm(json.dumps(rows)))
        assert "taxonomy_version" not in summarize_stance_snapshot(subj)[0]


class TestTaxonomyVersionGate:
    _A = {"attack_service": 50, "defense_tech": 50, "incident_report": 0,
          "vendor_watch": 0, "research": 0, "policy": 0, "other": 0, "noise": 0}
    _B = {"attack_service": 33, "defense_tech": 67, "incident_report": 0,
          "vendor_watch": 0, "research": 0, "policy": 0, "other": 0, "noise": 0}

    def _lens(self, pct, version="intel_topics@2027.01", n=6):
        lens = {"kind": QUERY_KIND_THREAT, "status": "ok", "sample_n": n,
                "pct": dict(pct), "counts": dict(pct)}
        if version is not None:
            lens["taxonomy_version"] = version
        return lens

    def test_same_version_compared(self, store):
        store.save_snapshot("勒索", _prop_snapshot([self._lens(self._A)]))
        changes = store.detect_changes("勒索", _prop_snapshot([self._lens(self._B)]))
        scs = changes["stance_change"]
        assert scs and scs[0]["delta"]["attack_service"] == -17

    def test_version_mismatch_skipped(self, store):
        store.save_snapshot(
            "勒索2", _prop_snapshot([self._lens(self._A, "intel_topics@2026.12")]))
        changes = store.detect_changes("勒索2", _prop_snapshot([self._lens(self._B)]))
        assert changes["stance_change"] is None

    def test_legacy_threat_snapshot_without_version_skipped(self, store):
        store.save_snapshot("勒索3", _prop_snapshot([self._lens(self._A, None)]))
        changes = store.detect_changes("勒索3", _prop_snapshot([self._lens(self._B)]))
        assert changes["stance_change"] is None
