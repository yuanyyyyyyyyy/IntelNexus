"""凭证归属声明层单测（硬编码审计的回归锚点）。

核心口径：**凭证长在源上，不存在全局"服务清单"**——
- NewsAPI Key 是「新闻(News/RSS)」预置适配器声明的 config 字段，不再是全局服务；
- 站内检索凭证只在 ``requires_provider == "site_search"`` 的源编辑框里出现
  （小红书预置源 + 用户自建的站内检索域名源），凭证本身仍共用一份；
- 站内检索后端仍按 ProviderSpec 声明渲染（label 干净名称 / badge 策略词 /
  error_hints），界面不认识具体厂商；
- i18n 中英词条键集合对称，且不再残留旧版全局服务面板词条。
"""
from intelnexus.config import search_settings as settings
from intelnexus.core.search.adapters import (
    _normalize_config_value, adapter_spec, build_source_from_record,
)
from intelnexus.core.search.sitesearch import (
    provider_label, provider_missing_fields, provider_spec, provider_state,
)
from intelnexus.core.search.spec import (
    CredField, LocalizedText, ProviderSpec, SourceContext, cred_state,
)
from intelnexus.search_app.i18n import LANG


def _ss_cfg(**over):
    base = {"bocha_api_key": "", "google_cse_api_key": "",
            "google_cse_id": "", "brave_api_key": ""}
    base.update(over)
    return base


# ---------------------------------------------------------------------------
# 状态判定（修 H5：UI 自算与 is_configured() 分裂）
# ---------------------------------------------------------------------------

def test_provider_state_unset_when_no_credentials():
    cfg = _ss_cfg()
    assert provider_state("bocha", cfg) == "unset"
    assert provider_state("google_cse", cfg) == "unset"
    assert provider_state("brave", cfg) == "unset"
    assert provider_missing_fields("google_cse", cfg) == (
        "google_cse_api_key", "google_cse_id")


def test_provider_state_configured_when_all_required_present():
    cfg = _ss_cfg(google_cse_api_key="k", google_cse_id="cx")
    assert provider_state("google_cse", cfg) == "configured"
    assert provider_missing_fields("google_cse", cfg) == ()


def test_google_key_only_is_partial_not_configured():
    """只填 Key 未填 CX：旧逻辑显示「已配置」且不展开输入框，实际不可用。"""
    cfg = _ss_cfg(google_cse_api_key="AIza-key")
    assert provider_state("google_cse", cfg) == "partial"
    assert provider_missing_fields("google_cse", cfg) == ("google_cse_id",)


def test_provider_state_unknown_provider_is_unset():
    assert provider_state("no-such-backend", _ss_cfg()) == "unset"
    assert provider_missing_fields("no-such-backend", _ss_cfg()) == ()


def test_cred_state_partial_when_multi_field_incomplete():
    spec = ProviderSpec(
        id="multi", label=LocalizedText("多字段后端"), priority=1,
        fields=(
            CredField(key="multi_a", label=LocalizedText("A")),
            CredField(key="multi_b", label=LocalizedText("B")),
        ),
        build=lambda cfg: object(),
    )
    assert cred_state(spec, {}) == "unset"
    assert cred_state(spec, {"multi_a": "x"}) == "partial"
    assert cred_state(spec, {"multi_a": "x", "multi_b": "y"}) == "configured"


# ---------------------------------------------------------------------------
# 凭证挂在源上（NewsAPI → 新闻源 config 字段；站内检索 → 依赖它的源）
# ---------------------------------------------------------------------------

def test_newsapi_key_is_declared_on_news_adapter():
    ad = adapter_spec("news")
    assert ad is not None and ad.preset
    fields = {f.key: f for f in ad.config_fields}
    assert "news_api_key" in fields
    f = fields["news_api_key"]
    assert f.kind == "secret"
    assert f.default == ""
    assert f.label.zh and f.label.en
    assert f.help.zh and f.help.en


def test_news_record_config_overrides_ctx_and_blank_falls_back():
    """记录里填了 Key → 构造出的源实例用它；留空 → 回落 ctx（环境变量/旧配置）。"""
    from intelnexus.core.search.sources.news_source import NewsSearchSource

    ctx = SourceContext(news_api_key="ctx-key")
    rec = {"id": "preset_news", "type": "news", "name": "News",
           "origin": "preset", "enabled": True,
           "config": {"news_api_key": "rec-key"}}
    src = build_source_from_record(rec, ctx)
    assert isinstance(src, NewsSearchSource)
    assert src.api_key == "rec-key"

    rec_blank = dict(rec, config={"news_api_key": ""})
    src2 = build_source_from_record(rec_blank, ctx)
    assert isinstance(src2, NewsSearchSource)
    assert src2.api_key == "ctx-key"


def test_news_api_key_normalization():
    assert _normalize_config_value("news_api_key", "  sk-abc  ") == "sk-abc"
    assert _normalize_config_value("news_api_key", "") is None
    assert _normalize_config_value("news_api_key", None) is None


def test_site_search_sources_declare_provider_dependency():
    """预置小红书与用户自建站内检索源都声明依赖站内检索服务。"""
    assert adapter_spec("xiaohongshu").requires_provider == "site_search"
    assert adapter_spec("site_scoped").requires_provider == "site_search"
    # 不依赖站内检索的源不应被误判（否则编辑框会莫名多出凭证区）
    assert adapter_spec("news").requires_provider == ""
    assert adapter_spec("rss").requires_provider == ""


def test_no_global_service_spec_registry_left():
    """旧的全局服务声明（core/search/services）已删除，避免"固定服务清单"复活。"""
    from intelnexus.core.search import spec as spec_mod

    assert not hasattr(spec_mod, "ServiceSpec")
    assert not hasattr(spec_mod, "discover_service_specs")


def test_search_settings_keep_legacy_news_api_key_fallback():
    """旧 search_settings.json / NEWS_API_KEY 环境变量仍可兜底（向下兼容）。"""
    assert "news_api_key" in settings._DEFAULTS
    assert settings._ENV_MAP["news_api_key"] == "NEWS_API_KEY"


# ---------------------------------------------------------------------------
# label / badge 分离、error_hints
# ---------------------------------------------------------------------------

def test_provider_labels_are_clean_names_without_policy_words():
    assert provider_label("bocha", "zh") == "博查 Bocha"
    assert "推荐" not in provider_label("bocha", "zh")
    assert "存量" not in provider_label("google_cse", "zh")
    assert "direct from China" not in provider_label("bocha", "en")
    assert provider_label("brave", "zh") == "Brave Search"


def test_provider_badges_hold_policy_words():
    assert "推荐" in provider_spec("bocha").badge.zh
    assert "存量" in provider_spec("google_cse").badge.zh
    assert provider_spec("brave").badge.zh == ""


def test_provider_error_hints_cover_quota_and_are_localized():
    for pid in ("bocha", "brave", "google_cse"):
        hints = dict(provider_spec(pid).error_hints)
        assert "quota" in hints, pid
        assert hints["quota"].zh and hints["quota"].en


def test_unknown_error_hint_kind_is_rejected():
    bad = ProviderSpec(
        id="bad", label=LocalizedText("Bad"), priority=1,
        fields=(CredField(key="bad_key", label=LocalizedText("Bad Key")),),
        build=lambda cfg: object(),
        error_hints=(("no_such_kind", LocalizedText("x")),),
    )
    from intelnexus.core.search import spec as spec_mod
    try:
        spec_mod._validate_provider_specs([bad])
    except ValueError as e:
        assert "错误类别" in str(e)
    else:  # pragma: no cover
        raise AssertionError("未知错误类别应被校验拒绝")


# ---------------------------------------------------------------------------
# i18n 键集合中英对称 + 旧服务面板词条清理
# ---------------------------------------------------------------------------

def test_search_app_i18n_keys_are_symmetric_zh_en():
    zh = set(LANG["zh"])
    en = set(LANG["en"])
    assert zh - en == set(), f"缺少英文词条: {sorted(zh - en)}"
    assert en - zh == set(), f"缺少中文词条: {sorted(en - zh)}"


def test_removed_hardcoded_keys_are_gone():
    """旧版写死厂商/站点与全局服务面板的词条已删除，避免维护噪音复活。"""
    removed = (
        "bocha_api_key", "google_cse_api_key", "google_cse_id", "brave_api_key",
        "site_search_section", "site_search_trial_hint",
        "newsapi_key", "newsapi_key_hint", "newsapi_key_placeholder",
        "newsapi_saved", "newsapi_change", "newsapi_clear",
        "newsapi_confirm_clear", "newsapi_unchanged", "newsapi_cleared",
        "search_service_settings", "search_service_key_hint",
        "search_service_saved", "search_service_change", "search_service_clear",
        "search_service_confirm_clear", "search_service_unchanged",
        "search_service_cleared",
    )
    for lang in ("zh", "en"):
        for key in removed:
            assert key not in LANG[lang], f"{lang} 仍残留旧词条 {key}"


def test_site_search_copy_has_no_hardcoded_vendor_or_site_names():
    """站内检索词条不得再写死「博查」「小红书」等具体名（改由 spec/源声明拼）。"""
    for lang in ("zh", "en"):
        table = LANG[lang]
        for key, text in table.items():
            if key.startswith("site_search_"):
                assert "优先博查" not in text
                assert "小红书" not in text, f"{lang}/{key} 仍写死站点名"
                assert "Xiaohongshu" not in text, f"{lang}/{key} 仍写死站点名"
                assert "Bocha" not in text, f"{lang}/{key} 仍写死厂商名"
