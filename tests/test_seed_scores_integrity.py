"""R20b：种子分表（domain_scores.json）完整性守卫。

种子表是「数据即配置」的单一事实来源，任何手改/合并/生成错误都必须在
测试阶段暴露，而不是静默进入评分（重复键取末值、双表死配置、分值越界
在 JSON 里都是无声错误）。本文件用例全部只读种子文件，不依赖网络。
"""

import json
from pathlib import Path

import pytest

SEED_PATH = Path(__file__).resolve().parent.parent / \
    "intelnexus" / "analysis" / "data" / "domain_scores.json"


def _load_no_dups(path: Path):
    """json.load 对重复键静默取末值——用 object_pairs_hook 显式抓出来。"""
    dups = []

    def _hook(pairs):
        seen = set()
        for k, _ in pairs:
            if k in seen:
                dups.append(k)
            seen.add(k)
        return dict(pairs)

    data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_hook)
    return data, dups


@pytest.fixture(scope="module")
def seed():
    assert SEED_PATH.exists(), f"种子分表缺失: {SEED_PATH}"
    data, dups = _load_no_dups(SEED_PATH)
    return data, dups


class TestSeedIntegrity:
    def test_no_duplicate_keys(self, seed):
        """重复键在 JSON 解析层静默取末值——必须为零。"""
        _, dups = seed
        assert dups == []

    def test_expected_sections(self, seed):
        data, _ = seed
        assert {"_meta", "trusted", "platform", "tld",
                "redirect_hosts", "engine_fallback"} <= set(data.keys())

    def test_meta_versioned(self, seed):
        data, _ = seed
        meta = data["_meta"]
        assert meta.get("version"), "_meta.version 缺失——改种子必须带版本号"
        assert meta.get("updated"), "_meta.updated 缺失"

    def test_scores_in_unit_range(self, seed):
        data, _ = seed
        for section in ("trusted", "platform", "tld"):
            for dom, score in data[section].items():
                assert 0 <= float(score) <= 1, f"{section}/{dom} = {score} 越界"
        kw = data["engine_fallback"]["trust_keywords"]
        for kw_name, score in kw.items():
            assert 0 <= float(score) <= 1, f"trust_keywords/{kw_name} = {score} 越界"

    def test_sections_pairwise_disjoint(self, seed):
        """跨节互斥：同名域名出现在多节时低优先节是死配置（R20 实锤问题）。"""
        data, _ = seed
        t, p = set(data["trusted"]), set(data["platform"])
        assert not (t & p), f"trusted/platform 重复: {sorted(t & p)}"
        # tld 键自带前导点，语义是后缀——与精确域名表不冲突，但也不允许完全同名
        tld_names = {k.lstrip(".") for k in data["tld"]}
        assert not (t & tld_names), f"trusted/tld 同名: {sorted(t & tld_names)}"

    def test_no_www_or_dot_keys(self, seed):
        """www. 前缀键永远不被命中（解析层已剥 www），是无效配置。"""
        data, _ = seed
        for section in ("trusted", "platform"):
            bad = [k for k in data[section]
                   if k.startswith("www.") or k.endswith(".") or k.startswith(".")]
            assert bad == []

    def test_redirect_hosts_clean(self, seed):
        data, _ = seed
        hosts = data["redirect_hosts"]
        assert len(hosts) == len(set(hosts))
        assert all(isinstance(h, str) and "." in h for h in hosts)

    def test_engine_fallback_structure(self, seed):
        data, _ = seed
        ef = data["engine_fallback"]
        assert {"aggregators", "news_sources", "trust_keywords"} <= set(ef.keys())
        assert len(ef["aggregators"]) >= 5   # 6 引擎，Bing/Baidu/Google…至少 5
        assert len(ef["news_sources"]) >= 20
        assert len(ef["trust_keywords"]) >= 25

    def test_meta_counts_match_content(self, seed):
        """_meta.counts 自一致性：计数与实际内容漂移说明手工改漏了。"""
        data, _ = seed
        counts = data["_meta"].get("counts", {})
        assert counts.get("trusted") == len(data["trusted"])
        assert counts.get("platform") == len(data["platform"])
        assert counts.get("tld") == len(data["tld"])
        assert counts.get("redirect_hosts") == len(data["redirect_hosts"])
        ef_counts = counts.get("engine_fallback", {})
        assert ef_counts.get("aggregators") == len(data["engine_fallback"]["aggregators"])
        assert ef_counts.get("news_sources") == len(data["engine_fallback"]["news_sources"])
        assert ef_counts.get("trust_keywords") == len(data["engine_fallback"]["trust_keywords"])

    def test_resolver_reads_same_seed(self, seed):
        """解析器与种子文件同源：等价性冒烟（ trusted/tld/platform/baseline）。"""
        from intelnexus.analysis.domain_authority import DomainAuthorityResolver
        data, _ = seed
        r = DomainAuthorityResolver()
        assert r.resolve("nvd.nist.gov") == (data["trusted"]["nvd.nist.gov"], "seed_trusted")
        assert r.resolve("foo.org.cn") == (data["tld"][".org.cn"], "seed_tld")
        assert r.resolve("csdn.net") == (data["platform"]["csdn.net"], "seed_platform")
        assert r.resolve("not-in-any-table.example") == (0.45, "baseline")
