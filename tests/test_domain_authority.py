"""R20：域名权威度分层解析器测试。

覆盖：
- 种子层（trusted/platform/tld）与旧硬编码实现逐条等价的关键样本
- 分层优先级：用户覆盖 > 种子 > 经验 > 基线
- 经验权威度：EWMA 聚合、min_obs 门控、clamp 边界、不覆盖种子域名
- 在线分归一化（纯函数）：流行度≠可信度的保守映射
- SourceScorer 集成：authority_source 透传 + 评分沉淀不破坏 0.45 基线
"""

import json

import pytest

from intelnexus.analysis import domain_authority as da
from intelnexus.analysis.domain_authority import (
    DomainAuthorityResolver,
    DomainStatsStore,
    OpenPageRankClient,
    normalize_online_rank,
)


# ---------------------------------------------------------------------------
# 种子层与基线
# ---------------------------------------------------------------------------

class TestSeedLayers:
    @pytest.fixture
    def resolver(self):
        return DomainAuthorityResolver()

    def test_seed_trusted_exact(self, resolver):
        score, tier = resolver.resolve("nvd.nist.gov")
        assert (score, tier) == (0.95, "seed_trusted")

    def test_seed_trusted_subdomain(self, resolver):
        score, tier = resolver.resolve("www.reuters.com")
        assert (score, tier) == (0.90, "seed_trusted")

    def test_seed_tld_with_leading_dot(self, resolver):
        # TLD 键自带前导点（'.org.cn'），匹配不得重复拼点（R20 实测踩过的 bug）
        score, tier = resolver.resolve("foo.org.cn")
        assert (score, tier) == (0.70, "seed_tld")
        score, tier = resolver.resolve("a.b.gov")
        assert (score, tier) == (0.90, "seed_tld")

    def test_seed_platform(self, resolver):
        score, tier = resolver.resolve("csdn.net")
        assert (score, tier) == (0.55, "seed_platform")
        score, tier = resolver.resolve("blog.xiaohongshu.com")
        assert (score, tier) == (0.5, "seed_platform")

    def test_baseline_for_long_tail(self, resolver):
        score, tier = resolver.resolve("nesbitt.io")
        assert (score, tier) == (0.45, "baseline")

    def test_empty_host(self, resolver):
        assert resolver.resolve("") == (0.45, "baseline")
        assert resolver.resolve(None) == (0.45, "baseline")

    def test_seed_counts_match_extraction(self, resolver):
        """种子表规模守卫：外置 64 条后 R20b 移除遮蔽项 gov.cn → 63。"""
        seed = resolver._seed()
        assert len(seed["trusted"]) == 63
        assert len(seed["platform"]) == 32
        assert len(seed["tld"]) == 8


# ---------------------------------------------------------------------------
# 用户覆盖层
# ---------------------------------------------------------------------------

class TestUserOverride:
    def test_user_beats_seed(self, tmp_path):
        user_file = tmp_path / "user.json"
        user_file.write_text(json.dumps({
            "domains": {"reuters.com": 0.99}
        }), encoding="utf-8")
        r = DomainAuthorityResolver(user_path=str(user_file))
        score, tier = r.resolve("reuters.com")
        assert (score, tier) == (0.99, "user")

    def test_user_subdomain(self, tmp_path):
        user_file = tmp_path / "user.json"
        user_file.write_text(json.dumps({
            "domains": {"blog.example.org": 0.3}
        }), encoding="utf-8")
        r = DomainAuthorityResolver(user_path=str(user_file))
        score, tier = r.resolve("www.blog.example.org")
        assert (score, tier) == (0.3, "user")

    def test_user_file_missing(self, tmp_path):
        r = DomainAuthorityResolver(user_path=str(tmp_path / "nope.json"))
        score, tier = r.resolve("reuters.com")
        assert (score, tier) == (0.90, "seed_trusted")


# ---------------------------------------------------------------------------
# 经验权威度
# ---------------------------------------------------------------------------

class TestLearnedLayer:
    @pytest.fixture
    def stats(self, tmp_path):
        return DomainStatsStore(path=str(tmp_path / "domain_stats.json"))

    @staticmethod
    def _detail(publisher, cons, depth):
        return {"publisher": publisher,
                "consistency_score": cons,
                "content_depth_score": depth}

    def test_below_min_obs_stays_baseline(self, stats):
        """观测 < 3 不生效（防单次噪声），长尾域名保持 0.45。"""
        for _ in range(2):
            stats.observe([self._detail("blog.io", 0.9, 0.9)])
        assert stats.learned_score("blog.io") is None

    def test_learned_activates_at_min_obs(self, stats):
        for _ in range(3):
            stats.observe([self._detail("blog.io", 0.9, 0.9)])
        score = stats.learned_score("blog.io")
        # EWMA 从中性先验 0.5 出发（α=0.3）：3 次观测后 ewma = 0.5*0.7³ + 0.9*(1-0.7³)
        a = da._LEARN_EWMA_ALPHA
        ewma = 0.5 * (1 - a) ** 3 + 0.9 * (1 - (1 - a) ** 3)
        expected = da._LEARN_NEUTRAL + (da._LEARN_W_CONS + da._LEARN_W_DEPTH) * (ewma - 0.5)
        assert score == pytest.approx(expected, abs=0.001)

    def test_learned_clamped_to_range(self, stats):
        """极端信号向边界收敛但受 EWMA 惯性约束；无论怎么喂都不会越界。"""
        for _ in range(5):
            stats.observe([self._detail("suspicious.xyz", 0.0, 0.0)])
        score = stats.learned_score("suspicious.xyz")
        lo, hi = da._LEARN_CLAMP
        assert lo <= score <= hi
        # 5 次全 0：ewma = 0.5*(1-α)⁵，分数 = 0.45 + 0.35*(ewma-0.5)
        a = da._LEARN_EWMA_ALPHA
        ewma = 0.5 * (1 - a) ** 5
        expected = da._LEARN_NEUTRAL + (da._LEARN_W_CONS + da._LEARN_W_DEPTH) * (ewma - 0.5)
        assert score == pytest.approx(expected, abs=0.001)

    def test_learned_converges_to_floor_region(self, stats):
        """喂足够多次全 0 信号后收敛到理论下界 0.275（=0.45-0.10-0.075）。

        注：当前权重下经验层理论值域是 [0.275, 0.575]，clamp [0.25, 0.75]
        是调参防御边界，正常公式下不会触底——这一条守卫改权重时不越界。
        """
        for _ in range(30):
            stats.observe([self._detail("flooded.xyz", 0.0, 0.0)])
        assert stats.learned_score("flooded.xyz") == pytest.approx(
            da._LEARN_NEUTRAL - (da._LEARN_W_CONS + da._LEARN_W_DEPTH) * 0.5,
            abs=0.001)

    def test_resolver_uses_learned_for_long_tail(self, tmp_path):
        store = DomainStatsStore(path=str(tmp_path / "stats.json"))
        for _ in range(4):
            store.observe([self._detail("nesbitt.io", 0.8, 0.8)])
        r = DomainAuthorityResolver(stats_store=store)
        score, tier = r.resolve("nesbitt.io")
        assert tier == "learned"
        assert da._LEARN_CLAMP[0] <= score <= da._LEARN_CLAMP[1]

    def test_resolver_never_lets_learned_override_seed(self, tmp_path):
        """种子优先于经验：nvd.nist.gov 分值不因经验层漂移。"""
        store = DomainStatsStore(path=str(tmp_path / "stats.json"))
        for _ in range(6):
            store.observe([self._detail("nvd.nist.gov", 0.0, 0.0)])
        r = DomainAuthorityResolver(stats_store=store)
        score, tier = r.resolve("nvd.nist.gov")
        assert (score, tier) == (0.95, "seed_trusted")

    def test_ewma_ignores_unresolved_publishers(self, stats):
        n = stats.observe([self._detail("", 0.9, 0.9), self._detail(None, 0.9, 0.9)])
        assert n == 0

    def test_atomic_file_written(self, stats, tmp_path):
        stats.observe([self._detail("ok.io", 0.6, 0.6)])
        p = tmp_path / "domain_stats.json"
        data = json.loads(p.read_text(encoding="utf-8"))
        assert data["domains"]["ok.io"]["n"] == 1
        assert not p.with_suffix(".json.tmp").exists()

    def test_per_run_per_domain_cap(self, stats):
        """同一域名单次命中几十条只记前 5 条（防长尾刷分）。"""
        details = [self._detail("flood.io", 0.0, 0.0) for _ in range(50)]
        stats.observe(details)
        rec = stats.stats_for("flood.io")
        assert rec["n"] == da._OBS_PER_DOMAIN_PER_RUN


# ---------------------------------------------------------------------------
# 在线分层（纯函数部分；网络请求不在单测覆盖范围）
# ---------------------------------------------------------------------------

class TestNormalizeOnlineRank:
    def test_none_for_unranked(self):
        assert normalize_online_rank(0) is None
        assert normalize_online_rank(None) is None
        assert normalize_online_rank("abc") is None

    def test_conservative_range(self):
        lo, hi = da._ONLINE_CLAMP
        assert normalize_online_rank(10) == hi
        assert lo <= normalize_online_rank(5) <= hi
        assert normalize_online_rank(1) < 0.45  # 长尾略低于基线，有区分度

    def test_top_rank_still_below_curated(self):
        """rank 10（google 级）也只能到 0.75，低于任何策展高分域名。"""
        assert normalize_online_rank(10) < 0.80

    def test_client_disabled_without_key(self):
        client = OpenPageRankClient(api_key="")
        assert client.enabled is False
        assert client.lookup(["example.com"]) == {}

    def test_client_disabled_by_env(self, monkeypatch):
        monkeypatch.setenv("OPENPAGERANK_API_KEY", "dummy")
        monkeypatch.setenv("DOMAIN_AUTHORITY_ONLINE", "0")
        assert OpenPageRankClient().enabled is False


# ---------------------------------------------------------------------------
# SourceScorer 集成
# ---------------------------------------------------------------------------

class _StubModel:
    """最小桩模型：避免加载 sentence-transformers。"""

    def encode(self, texts, show_progress_bar=False):
        import numpy as np
        vecs = []
        for t in texts:
            v = np.array([float(len(t) % 37 + i % 11) for i in range(384)])
            vecs.append(v / (v.sum() + 1e-9))
        return vecs


@pytest.fixture
def scorer(tmp_path, monkeypatch):
    """带独立经验存储的 SourceScorer（不污染会话级重定向路径）。"""
    monkeypatch.setattr(
        "intelnexus.analysis.credibility.load_sentence_model",
        lambda: _StubModel())
    monkeypatch.setattr(
        "intelnexus.analysis.credibility.DomainStatsStore",
        lambda: DomainStatsStore(path=str(tmp_path / "stats.json")))
    from intelnexus.analysis.credibility import SourceScorer
    return SourceScorer()


class TestScorerIntegration:
    def test_details_expose_authority_source(self, scorer):
        results = [{"title": "t", "link": "https://www.reuters.com/a", "source": "Reuters"}]
        scraped = {"https://www.reuters.com/a": "x" * 500}
        out = scorer.evaluate(results, scraped)
        assert out[0]["credibility_details"]["authority_source"] == "seed_trusted"
        assert out[0]["credibility_details"]["domain_score"] == 0.90

    def test_engine_fallback_tier(self, scorer):
        results = [{"title": "t", "link": "https://r.search.yahoo.com/x", "source": "Bing"}]
        scraped = {"https://r.search.yahoo.com/x": "x" * 300}
        out = scorer.evaluate(results, scraped)
        assert out[0]["credibility_details"]["authority_source"] == "engine"
        assert out[0]["credibility_details"]["domain_score"] == 0.5

    def test_baseline_reason_unchanged(self, scorer):
        """未收录域名：分值 0.45 语义不变（测试守卫，防经验层泄漏到单次评分）。"""
        results = [{"title": "t", "link": "https://fresh-domain-a.io/p", "source": "S"}]
        scraped = {"https://fresh-domain-a.io/p": "x" * 500}
        out = scorer.evaluate(results, scraped)
        assert out[0]["credibility_details"]["domain_score"] == 0.45
        assert out[0]["credibility_details"]["authority_source"] == "baseline"

    def test_observe_runs_after_evaluate(self, scorer, tmp_path):
        """evaluate 会把本批结果沉淀进经验存储（文件落盘）。"""
        results = [{"title": "t", "link": "https://observed.io/p", "source": "S"}]
        scraped = {"https://observed.io/p": "x" * 800}
        scorer.evaluate(results, scraped)
        p = tmp_path / "stats.json"
        assert p.exists()
        data = json.loads(p.read_text(encoding="utf-8"))
        assert data["domains"]["observed.io"]["n"] == 1
