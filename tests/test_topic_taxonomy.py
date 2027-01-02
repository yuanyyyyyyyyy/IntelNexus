"""主题码本（config/topic_taxonomy.json）与黄金标注集的结构校验。

码本是数据：加载即校验、结构不合规直接抛 ValueError（宁可不启动也不出假数）；
黄金集（tests/fixtures/topic_taxonomy_golden.json）是改词表/改提示词的回归靶子，
用 ``scripts/eval_topic_golden.py`` 跑真实模型比对。
"""

import copy
import json
from pathlib import Path

import pytest

from intelnexus.analysis import stance
from intelnexus.config import topic_taxonomy as taxonomy

GOLDEN_PATH = Path(__file__).parent / "fixtures" / "topic_taxonomy_golden.json"


def _golden():
    return json.loads(GOLDEN_PATH.read_text("utf-8"))


class TestCodebook:
    def test_current_codebook_loads_and_has_two_levels(self):
        tx = taxonomy.get_taxonomy()
        assert tx["id"] == "intel_topics"
        assert tx["version"]
        assert taxonomy.version_label(tx).startswith("intel_topics@")
        assert len(taxonomy.content_keys(tx)) == 6
        assert len(taxonomy.non_top_keys(tx)) == 2
        # 每个一级桶都要有定义、正例、反例；内容桶还要有二级细类
        for b in taxonomy.bucket_list(tx):
            assert b["definition"].strip()
            assert b["examples"], b["key"]
            assert b["counter_examples"], b["key"]
            if b["key"] in taxonomy.content_keys(tx):
                assert b["children"], b["key"]
        # 兜底桶的键与内容桶不重叠
        assert not set(taxonomy.content_keys(tx)) & set(taxonomy.non_top_keys(tx))

    def test_bucket_keys_are_ordered_and_unique(self):
        keys = taxonomy.bucket_keys()
        assert len(keys) == len(set(keys))
        # 兜底桶排在内容桶之后
        content = list(taxonomy.content_keys())
        assert list(keys[:len(content)]) == content

    @pytest.mark.parametrize("mutate", [
        lambda tx: tx["buckets"][0].pop("definition"),
        lambda tx: tx["buckets"][1].__setitem__("key", tx["buckets"][0]["key"]),
        lambda tx: tx.__setitem__("buckets", []),
        lambda tx: [b.__setitem__("role", "noise") for b in tx["buckets"]
                    if b["key"] == "other"],
        lambda tx: tx["buckets"][0].__setitem__("role", "weird"),
    ])
    def test_invalid_codebook_raises(self, mutate):
        bad = copy.deepcopy(taxonomy.load_taxonomy())
        mutate(bad)
        with pytest.raises(ValueError):
            taxonomy.validate_taxonomy(bad)

    def test_alias_map_and_subtopic_resolution(self):
        tx = taxonomy.get_taxonomy()
        aliases = taxonomy.alias_map(tx)
        assert aliases["攻击服务与招揽"] == "attack_service"
        assert aliases["雇佣黑客/黑客出租"] == "attack_service"
        assert aliases["其他"] == "other"
        assert taxonomy.resolve_subtopic(tx, "attack_service", "雇佣黑客/黑客出租") == "hire_hacker"
        assert taxonomy.resolve_subtopic(tx, "attack_service", "hire_hacker") == "hire_hacker"
        assert taxonomy.resolve_subtopic(tx, "attack_service", "新出现的黑话") == "新出现的黑话"
        assert taxonomy.resolve_subtopic(tx, "other", "招聘信息") == "招聘信息"
        assert taxonomy.subtopic_display(tx, "attack_service", "hire_hacker") == "雇佣黑客/黑客出租"
        assert taxonomy.subtopic_display(tx, "other", "招聘信息") == "招聘信息"


class TestCodebookDrivesStance:
    def test_prompt_is_built_from_codebook(self):
        tx = taxonomy.get_taxonomy()
        prompt = stance.build_threat_prompt("近期勒索软件攻击事件", tx)
        for b in taxonomy.bucket_list(tx):
            assert b["key"] in prompt
            assert b["label"] in prompt
            assert b["definition"] in prompt
        for child in taxonomy.children_of(tx, "attack_service"):
            assert child["key"] in prompt
            assert child["label"] in prompt
        assert "subtopic" in prompt
        assert "近期勒索软件攻击事件" in prompt

    def test_swapping_codebook_changes_prompt_and_aggregation(self, monkeypatch):
        tx = copy.deepcopy(taxonomy.load_taxonomy())
        tx["version"] = "test.01"
        tx["buckets"].insert(0, {
            "key": "supply_chain",
            "label": "供应链投毒",
            "role": "content",
            "definition": "针对软件供应链的投毒与仿冒包传播。",
            "examples": ["仿冒 npm 包植入后门"],
            "counter_examples": ["普通软件更新说明"],
            "children": [{"key": "typosquat", "label": "仿冒包"}],
        })
        prompt = stance.build_threat_prompt("近期勒索软件攻击事件", tax=tx)
        assert "supply_chain" in prompt and "供应链投毒" in prompt
        monkeypatch.setattr(taxonomy, "get_taxonomy", lambda: tx)
        agg = stance.aggregate_stance(
            [{"label": "supply_chain", "credibility_score": 0.6}] * stance.MIN_SAMPLE,
            kind=stance.QUERY_KIND_THREAT,
        )
        assert agg["status"] == "ok"
        assert agg["counts"]["supply_chain"] == stance.MIN_SAMPLE
        assert "supply_chain" in agg["pct"]

    def test_normalize_label_uses_codebook_aliases(self):
        tx = taxonomy.get_taxonomy()
        allowed = taxonomy.bucket_keys(tx)
        assert stance._normalize_label("攻击服务", allowed, tax=tx) == "attack_service"
        assert stance._normalize_label("雇佣黑客/黑客出租", allowed, tax=tx) == "attack_service"
        assert stance._normalize_label("未归类", allowed, tax=tx) == "other"
        assert stance._normalize_label("无关/噪音", allowed, tax=tx) == "noise"
        assert stance._normalize_label("不存在的标签", allowed, tax=tx) == "不存在的标签"


class TestGoldenSet:
    def test_golden_file_covers_every_bucket_with_valid_subtopics(self):
        rows = _golden()
        assert len(rows) >= 30
        assert len({r["id"] for r in rows}) == len(rows)
        tx = taxonomy.get_taxonomy()
        keys = set(taxonomy.bucket_keys(tx))
        assert {r["bucket"] for r in rows} == keys
        for r in rows:
            assert r["bucket"] in keys, r["id"]
            assert str(r["text"]).strip(), r["id"]
            subtopic = str(r.get("subtopic") or "").strip()
            assert subtopic, r["id"]
            if r["bucket"] in taxonomy.content_keys(tx):
                child_keys = {c["key"] for c in taxonomy.children_of(tx, r["bucket"])}
                assert subtopic in child_keys, (r["id"], subtopic)
        for key in taxonomy.content_keys(tx):
            assert sum(1 for r in rows if r["bucket"] == key) >= 3, key
        for key in taxonomy.non_top_keys(tx):
            assert sum(1 for r in rows if r["bucket"] == key) >= 2, key

    def test_golden_subtopics_resolve_through_taxonomy(self):
        tx = taxonomy.get_taxonomy()
        for r in _golden():
            resolved = taxonomy.resolve_subtopic(tx, r["bucket"], r["subtopic"])
            assert resolved == r["subtopic"], r["id"]
            assert taxonomy.subtopic_display(tx, r["bucket"], resolved), r["id"]


class TestGoldenEvaluation:
    @staticmethod
    def _load_script():
        import importlib.util

        path = Path(__file__).parent.parent / "scripts" / "eval_topic_golden.py"
        spec = importlib.util.spec_from_file_location("eval_topic_golden", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_evaluate_scores_perfect_and_partial_predictions(self):
        import json as _json

        from langchain_core.runnables import RunnableLambda

        module = self._load_script()
        rows = _golden()
        tx = taxonomy.get_taxonomy()
        perfect = _json.dumps([
            {"id": i, "category": r["bucket"], "subtopic": r["subtopic"]}
            for i, r in enumerate(rows, start=1)
        ], ensure_ascii=False)
        res = module.evaluate(RunnableLambda(lambda pv: perfect), rows, tx)
        assert res["total"] == len(rows)
        assert res["bucket"] == len(rows)
        assert res["subtopic"] == len(rows)
        assert res["misses"] == []

        wrong = _json.loads(perfect)
        wrong[0]["category"] = "noise"
        res2 = module.evaluate(
            RunnableLambda(lambda pv: _json.dumps(wrong, ensure_ascii=False)), rows, tx)
        assert res2["bucket"] == len(rows) - 1
        assert len(res2["misses"]) == 1
        assert res2["misses"][0]["id"] == rows[0]["id"]
