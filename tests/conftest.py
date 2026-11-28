"""Shared test fixtures for IntelNexus test suite."""

import os
import sys


def pytest_configure(config):
    """注册自定义标记：slow 表示需要真实模型/长耗时，可用 -m 'not slow' 跳过。"""
    config.addinivalue_line(
        "markers", "slow: 需要真实模型或长耗时（如加载 BERTScore 多语言基座）")

    # 会话级永久重定向源健康表：**不是** monkeypatch，因此不会在用例结束时撤销。
    #
    # 为什么必须这样做（实测踩过两次）：
    # registry.collect() 在超时后会 shutdown(wait=False) 放弃慢源线程，该线程
    # 仍会在若干秒后完成并调用 update_health 写盘。若只用函数级 monkeypatch
    # 隔离，这个「迟到线程」会在 teardown 之后才写，此时 HEALTH_FILE 已恢复成
    # 真实路径 → 直接写进开发机的 data/source_health.json（实测把 arXiv / CNVD
    # 的 fail_count 从 9 推到 19，并反复刷新 updated_at）。
    #
    # 会话级重定向把「基线」本身改成临时目录，迟到线程无论何时写都落在临时目录；
    # 需要独立路径的用例仍可用 monkeypatch 覆盖（撤销后回到这里的基线）。
    import tempfile
    from intelnexus.core.search import health as _health_mod
    _health_dir = tempfile.mkdtemp(prefix="intelnexus-health-")
    _health_mod.HEALTH_FILE = os.path.join(_health_dir, "source_health.json")

    # R20（2026-11-19）：域名权威度的三个可写文件同样做会话级重定向。
    # SourceScorer.evaluate() 每次评分都会沉淀经验权威度（EWMA 跨检索聚合），
    # 若不重定向，全量回归会把测试语料的域名统计写进开发机 data/domain_stats.json，
    # 且多次跑测试会让 random-blog.com 等用例域名累积观测数（n>=3）后激活
    # 经验层，test_unknown_domain_low_score 的 0.45 断言随跑随变。
    from intelnexus.analysis import domain_authority as _da_mod
    _da_dir = tempfile.mkdtemp(prefix="intelnexus-domainauthority-")
    _da_mod.USER_SCORES_FILE = os.path.join(_da_dir, "domain_scores.user.json")
    _da_mod.DOMAIN_STATS_FILE = os.path.join(_da_dir, "domain_stats.json")
    _da_mod.DOMAIN_RANK_CACHE_FILE = os.path.join(_da_dir, "domain_rank_cache.json")


# Add project root first (so `import config` resolves to root config.py,
# and the single intelnexus package is importable without sys.path hacks).
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

# Inject config for shared library
from intelnexus.core.settings import set as set_config
set_config({
    "OLLAMA_BASE_URL": os.getenv("OLLAMA_BASE_URL", "http://localhost:11434"),
    "OPENROUTER_BASE_URL": os.getenv("OPENROUTER_BASE_URL", ""),
    "OPENROUTER_API_KEY": os.getenv("OPENROUTER_API_KEY", ""),
    "GOOGLE_API_KEY": os.getenv("GOOGLE_API_KEY", ""),
    "NEWS_API_KEY": os.getenv("NEWS_API_KEY", ""),
})

# Inject feature flags for new sources
os.environ.setdefault("ENABLE_OTX", "true")
os.environ.setdefault("OTX_API_KEY", "test-key")
os.environ.setdefault("ENABLE_HN", "true")
os.environ.setdefault("ENABLE_EXPLOITDB", "false")
os.environ.setdefault("ENABLE_VISUALIZATION", "true")

import pytest


@pytest.fixture
def sample_search_results():
    """10 mock search results with varying quality."""
    return [
        {
            "title": "AI Regulation Overview - Reuters",
            "link": "https://www.reuters.com/technology/ai-regulation-2025",
            "description": "Comprehensive overview of AI regulation globally.",
            "source": "Reuters",
        },
        {
            "title": "New AI Model Released by OpenAI",
            "link": "https://techcrunch.com/2025/07/openai-new-model",
            "description": "OpenAI announces GPT-5 with improved reasoning.",
            "source": "TechCrunch",
        },
        {
            "title": "AI Safety Research Advances",
            "link": "https://www.bbc.com/news/technology-ai-safety",
            "description": "New breakthroughs in AI alignment research.",
            "source": "BBC",
        },
        {
            "title": "Machine Learning in Healthcare",
            "link": "https://example.com/ml-healthcare",
            "description": "How ML is transforming medical diagnostics.",
            "source": "Example",
        },
        {
            "title": "China AI Development Report",
            "link": "https://www.gov.cn/ai-report-2025",
            "description": "Official report on China's AI development.",
            "source": "gov.cn",
        },
        {
            "title": "AI Ethics Discussion",
            "link": "https://arxiv.org/abs/2025.12345",
            "description": "Academic paper on AI ethics frameworks.",
            "source": "arXiv",
        },
        {
            "title": "Tech Giants AI Investment",
            "link": "https://www.bloomberg.com/ai-investment",
            "description": "Major tech companies increase AI spending.",
            "source": "Bloomberg",
        },
        {
            "title": "Open Source AI Tools",
            "link": "https://github.com/awesome-ai-tools",
            "description": "Collection of open source AI tools.",
            "source": "GitHub",
        },
        {
            "title": "AI in Education",
            "link": "https://stanford.edu/ai-education",
            "description": "Stanford research on AI in classrooms.",
            "source": "Stanford",
        },
        {
            "title": "AI Startup Funding",
            "link": "https://techcrunch.com/2025/ai-startup-funding",
            "description": "Record funding for AI startups in Q2 2025.",
            "source": "TechCrunch",
        },
    ]


@pytest.fixture
def sample_scraped_content():
    """Mock scraped content dict {url: text}."""
    return {
        "https://www.reuters.com/technology/ai-regulation-2025": (
            "Artificial intelligence regulation has become a major focus for "
            "governments worldwide in 2025. The European Union's AI Act took "
            "effect in January, establishing risk-based classifications for AI "
            "systems. The United States has proposed bipartisan legislation to "
            "regulate high-risk AI applications. China continues to enforce "
            "its existing AI governance framework."
        ),
        "https://techcrunch.com/2025/07/openai-new-model": (
            "OpenAI has released GPT-5, its most advanced language model to "
            "date. The model features improved reasoning capabilities and "
            "better multilingual support. CEO Sam Altman described it as a "
            "significant step toward artificial general intelligence."
        ),
        "https://www.bbc.com/news/technology-ai-safety": (
            "Researchers at leading AI safety labs have made significant "
            "progress in alignment techniques. New methods for interpreting "
            "neural network internals could help prevent AI systems from "
            "behaving unexpectedly. The findings were published in Nature."
        ),
        "https://example.com/ml-healthcare": (
            "Machine learning is revolutionizing medical diagnostics. "
            "New AI systems can detect certain cancers with 95% accuracy, "
            "outperforming human radiologists in controlled studies."
        ),
        "https://www.gov.cn/ai-report-2025": (
            "China's AI industry reached a market size of 500 billion yuan "
            "in 2025, representing 30% growth year-over-year. The government "
            "has invested 100 billion yuan in AI research and development."
        ),
    }


@pytest.fixture
def sample_report():
    """Mock LLM-generated intelligence report."""
    return """## 一、执行摘要

人工智能领域在2025年经历了重大变革。监管框架逐步完善，技术突破持续涌现。

## 二、背景与概述

### 2.1 背景介绍
人工智能技术的发展已经进入了一个新的阶段。

## 三、核心发现

### 发现一：监管进展
全球多个国家已经出台了AI相关法规。欧盟AI法案于2025年1月生效。

### 发现二：技术突破
OpenAI发布了GPT-5模型，在推理能力方面取得了显著提升。

### 发现三：安全研究
AI安全领域的研究取得了重要进展，新的对齐技术可以帮助预防AI系统异常行为。

## 四、多角度分析

### 4.1 技术维度
大语言模型的能力持续提升，多模态融合成为趋势。

### 4.2 商业维度
AI创业公司在2025年第二季度获得了创纪录的融资。

## 五、关键数据

| 指标 | 数值 |
|------|------|
| 全球AI市场规模 | 5000亿美元 |
| 同比增长 | 30% |

## 六、风险与建议

### 6.1 主要风险
监管不确定性可能影响创新。

### 6.2 行动建议
密切关注各国AI政策动态。

## 七、信息来源

- Reuters: AI Regulation Overview
- TechCrunch: OpenAI Model Release
- BBC: AI Safety Research
"""


@pytest.fixture
def mock_llm():
    """Mock LLM instance that returns fixed content."""

    class MockLLM:
        def __init__(self):
            self.callbacks = []

        def invoke(self, *args, **kwargs):
            return "Mock intelligence report content."

        def __or__(self, other):
            return self

        def __ror__(self, other):
            return other

    return MockLLM()


@pytest.fixture(autouse=True)
def _isolate_health_file(tmp_path, monkeypatch):
    """把源健康表重定向到临时目录，禁止任何测试写真实 data/source_health.json。

    回归：``test_registry.py`` 会真实跑 ``registry.collect()``，其中每个源结束
    都会调 ``update_health`` → 直接落盘到开发机上的真实健康表。实测跑一次
    全量测试就把 arXiv / CNVD / HuggingFace / AlienVault_OTX 的 ``fail_count``
    从 9 推到 18，并给它们盖上「刚刚失败」的时间戳——等于用测试数据伪造了
    生产状态，还会让这些源在 30 分钟冷却期内被排除出检索。

    需要自定义路径的用例（如 ``tmp_health_file``）在自己的 fixture 里再
    ``monkeypatch.setattr`` 一次即可覆盖本默认值。
    """
    from intelnexus.core.search import health as health_mod
    monkeypatch.setattr(
        health_mod, "HEALTH_FILE",
        str(tmp_path / "source_health.json"), raising=True)


@pytest.fixture(autouse=True)
def _isolate_health_file(tmp_path, monkeypatch):
    """把源健康表重定向到临时目录，禁止任何测试写真实 data/source_health.json。

    回归：``test_registry.py`` 会真实跑 ``registry.collect()``，其中每个源结束
    都会调 ``update_health`` → 直接落盘到开发机上的真实健康表。实测跑一次
    全量测试就把 arXiv / CNVD / HuggingFace / AlienVault_OTX 的 ``fail_count``
    从 9 推到 18，并给它们盖上「刚刚失败」的时间戳——等于用测试数据伪造了
    生产状态，还会让这些源在 30 分钟冷却期内被排除出检索。

    需要自定义路径的用例（如 ``tmp_health_file``）在自己的 fixture 里再
    ``monkeypatch.setattr`` 一次即可覆盖本默认值。
    """
    from intelnexus.core.search import health as health_mod
    monkeypatch.setattr(
        health_mod, "HEALTH_FILE",
        str(tmp_path / "source_health.json"), raising=True)
