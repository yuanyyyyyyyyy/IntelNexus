"""Brave Search 站内检索后端声明。"""
from intelnexus.core.search.spec import CredField, LocalizedText, ProviderSpec
from intelnexus.core.search.sitesearch.brave import BraveBackend

PROVIDER = ProviderSpec(
    id="brave",
    label=LocalizedText("Brave Search", "Brave Search"),
    priority=20,
    fields=(
        CredField(
            key="brave_api_key",
            label=LocalizedText("Brave API Key", "Brave API Key"),
            secret=True,
            required=True,
            env="BRAVE_API_KEY",
            placeholder=LocalizedText("粘贴 Brave API Key", "Paste your Brave API key"),
        ),
    ),
    apply_hint=LocalizedText(
        "在 api.search.brave.com 申请；据第三方资料截至 2026-12 已改按量计费且需绑卡，以官网当前条款为准",
        "Sign up at api.search.brave.com; third-party reports as of 2026-12 say metered billing with a required credit card — verify current terms on the official site",
    ),
    note=LocalizedText("海外服务，可能需代理", "Overseas service, proxy may be required"),
    error_hints=(
        ("quota", LocalizedText(
            "Brave 触发速率限制（免费档约 1 请求/秒）",
            "Brave rate limited (free tier allows ~1 request/second)")),
    ),
    build=lambda cfg: BraveBackend(api_key=cfg.get("brave_api_key", "")),
)
