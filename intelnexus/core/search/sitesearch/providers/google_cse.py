"""Google Custom Search JSON API 站内检索后端声明。"""
from intelnexus.core.search.spec import CredField, LocalizedText, ProviderSpec
from intelnexus.core.search.sitesearch.google_cse import GoogleCSEBackend

PROVIDER = ProviderSpec(
    id="google_cse",
    label=LocalizedText("Google Custom Search（仅存量 Key）", "Google Custom Search (existing keys only)"),
    priority=30,
    fields=(
        CredField(
            key="google_cse_api_key",
            label=LocalizedText("Google CSE API Key", "Google CSE API Key"),
            secret=True,
            required=True,
            env="GOOGLE_CSE_API_KEY",
            placeholder=LocalizedText("粘贴 Google API Key", "Paste your Google API key"),
        ),
        CredField(
            key="google_cse_id",
            label=LocalizedText("搜索引擎 ID（CX）", "Search engine ID (CX)"),
            secret=True,
            required=True,
            env="GOOGLE_CSE_ID",
            placeholder=LocalizedText("粘贴 CX", "Paste your CX"),
        ),
    ),
    apply_hint=LocalizedText(
        "Google 官方已声明不再向新客户开放，仅存量 Key 可用（2027-01-01 前需迁移）；免费额度 100 次/天",
        "Google states this API is no longer available to new customers; existing keys must migrate by 2027-01-01. Free tier: 100 queries/day",
    ),
    note=LocalizedText("需 Key + CX 两项凭证", "Requires both API key and CX"),
    build=lambda cfg: GoogleCSEBackend(
        api_key=cfg.get("google_cse_api_key", ""),
        cse_id=cfg.get("google_cse_id", ""),
    ),
)
