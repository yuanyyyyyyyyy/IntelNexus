"""博查（Bocha）站内检索后端声明。"""
from intelnexus.core.search.spec import CredField, LocalizedText, ProviderSpec
from intelnexus.core.search.sitesearch.bocha import BochaBackend

PROVIDER = ProviderSpec(
    id="bocha",
    label=LocalizedText("博查 Bocha", "Bocha"),
    priority=10,
    fields=(
        CredField(
            key="bocha_api_key",
            label=LocalizedText("博查 API Key", "Bocha API Key"),
            secret=True,
            required=True,
            env="BOCHA_API_KEY",
            placeholder=LocalizedText("粘贴博查 API Key", "Paste your Bocha API key"),
        ),
    ),
    apply_hint=LocalizedText(
        "open.bochaai.com → 控制台 → API KEY 管理创建密钥；国内可直连、无需代理，充值制（403 表示余额不足）",
        "open.bochaai.com -> Dashboard -> API KEY management; reachable directly from China with no proxy, prepaid (HTTP 403 means insufficient balance)",
    ),
    note=LocalizedText("国内直连，按次计费", "Direct from China, pay per query"),
    badge=LocalizedText("推荐 · 国内直连", "Recommended · direct from China"),
    error_hints=(
        ("quota", LocalizedText(
            "博查 403 通常为余额不足或权限受限",
            "Bocha HTTP 403 usually means insufficient balance or restricted permission")),
    ),
    build=lambda cfg: BochaBackend(api_key=cfg.get("bocha_api_key", "")),
)
