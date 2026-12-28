import os
from dotenv import load_dotenv

load_dotenv()


def _get_secret(key: str, default=None):
    """优先从 Streamlit secrets 读取，回退到环境变量。

    Streamlit Community Cloud 通过 UI Secrets 面板注入配置，
    不使用 .env 文件。本地开发时走 .env（dotenv 已 load）。

    注意：仅在 Streamlit 运行时上下文（ui.py 脚本执行、Cloud 部署）探测
    secrets。CLI 启动进程（`streamlit run` 之前的 bootstrap 阶段）里访问
    st.secrets 会触发首次配置解析，而 bootstrap 的二次解析会把
    STREAMLIT_SERVER_* 环境变量经 click flags 写入 [server] 段，两次解析
    不一致即触发 "An update to the [server] config option section was
    detected" 警告。runtime.exists() 为 False 时跳过探测，保证 CLI 进程
    不发生首次解析。
    """
    # 1) 尝试 Streamlit secrets（仅在 Streamlit 运行时可用）
    try:
        from streamlit import runtime
        if runtime.exists():
            import streamlit as st
            if hasattr(st, "secrets") and key in st.secrets:
                return st.secrets[key]
    except Exception:
        pass
    # 2) 回退到环境变量
    return os.getenv(key, default)


# ========== LLM配置 ==========
# 模型仅支持「本地 Ollama」与「用户在界面添加的自定义模型」，不内置任何云端预设。
# Ollama 本地服务地址（必填，用于自动探测本地模型）
OLLAMA_BASE_URL = _get_secret("OLLAMA_BASE_URL", "http://127.0.0.1:11434")
# 以下为可选：仅当你在「自定义模型」中选择 OpenRouter / Google 类型并留空密钥时作为兜底，
# 实际密钥优先取自自定义模型自身配置。
OPENROUTER_BASE_URL = _get_secret("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1")
OPENROUTER_API_KEY = _get_secret("OPENROUTER_API_KEY")
GOOGLE_API_KEY = _get_secret("GOOGLE_API_KEY")

# ========== 公网部署加固 ==========
# 整站访问口令（公网部署建议必填）：非空即启用应用层口令门，口令通过前
# ui.py 不渲染任何页面、不预热缓存。本地留空即直通（EXE/本地开发零变化）。
# 云主机走 .env；Streamlit Community Cloud 填在 Secrets 面板——st.secrets
# 会把顶层标量键提升为环境变量，两种注入方式等价。
INTELNEXUS_ACCESS_PASSWORD = _get_secret("INTELNEXUS_ACCESS_PASSWORD", "")
# 云端模式：true 时「自定义模型/供应商 base_url」强制严格 SSRF 校验
# （拒绝回环/私网/云元数据端点，校验器异常时 fail-close），见
# intelnexus/core/llm/models.py 的 _base_url_guard_ok。
INTELNEXUS_CLOUD_MODE = (
    _get_secret("INTELNEXUS_CLOUD_MODE", "false").strip().lower() == "true"
)

# ========== 搜索配置 ==========
NEWS_API_KEY = _get_secret("NEWS_API_KEY", "")
if NEWS_API_KEY and NEWS_API_KEY.startswith("your_"):
    NEWS_API_KEY = ""

# ========== 功能开关（ENABLE_* 为兼容别名，已 deprecated） ==========
# 权威开关状态在 intelnexus.config.search_settings.get_source_toggles()：
# 默认值来自各数据源 core/search/sources/*.py 的 SOURCE spec，环境变量兜底，
# data/search_settings.json 的 source_toggles 最优先。新代码请读 get_source_toggles()
# 或 spec，不要再读这里的模块常量（保留仅为兼容尚未改造的调用方与旧测试）。
ENABLE_DARKWEB = os.getenv("ENABLE_DARKWEB", "false").lower() == "true"
TOR_PROXY_PORT = int(os.getenv("TOR_PROXY_PORT", "9150"))
ENABLE_CREDIBILITY = os.getenv("ENABLE_CREDIBILITY", "true").lower() == "true"
ENABLE_OTX = os.getenv("ENABLE_OTX", "false").lower() == "true"  # OTX SSL证书异常，暂时禁用
ENABLE_HN = os.getenv("ENABLE_HN", "true").lower() == "true"
# 小红书数据源：经「站内检索后端」（博查 Bocha / Brave / Google CSE）按站内限定
# 语义检索小红书笔记。不直连小红书接口、不模拟登录/签名、不绕过任何反爬。
# 【实测 2026-09-15】公共网页引擎一律不可用，故必须先配置站内检索后端 Key：
#   - cn.bing.com 与 bing.com?format=rss 均忽略 site: 算子（不同 site: 查询返回同一结果集）
#   - www.baidu.com 返回「百度安全验证」反爬页；html.duckduckgo.com 返回 HTTP 202
# 推荐博查（国内直连免代理，充值制）；Google CSE 官方已「不再向新客户开放」，
# 仅存量 Key 可用，故其优先级最低。未配置 Key 时本源会给出「未配置站内检索后端」
# 的明确失败提示（不静默返回空）。默认关闭；在「搜索服务设置」填写 Key 后再开启。
ENABLE_XIAOHONGSHU = os.getenv("ENABLE_XIAOHONGSHU", "false").lower() == "true"
# Exploit-DB：经 GitLab raw CSV（约 10MB，本地缓存 24h）。此前因 requires_proxy=True
# 在未配置代理时被整体跳过，已修正为可直连；默认关闭，可在「搜索服务设置」开启。
ENABLE_EXPLOITDB = os.getenv("ENABLE_EXPLOITDB", "false").lower() == "true"
ENABLE_VISUALIZATION = os.getenv("ENABLE_VISUALIZATION", "true").lower() == "true"
# NVD 2.0 端点与 keywordSearch 参数实测正常（2026-09-15 HTTP 200）；旧注释
# 「API查询格式错误（404）」已失效。默认关闭，可在「搜索服务设置」开启；
# 无 API key 时限速 6s/请求。
ENABLE_NVD = os.getenv("ENABLE_NVD", "false").lower() == "true"
# CISA KEV在中国被墙（超时30s），暂时禁用
ENABLE_CISA_KEV = os.getenv("ENABLE_CISA_KEV", "false").lower() == "true"
# CNVD 已修正为官方域名（www.cnvd.org.cn，原 cvd.org.cn 为非官方域名）；
# 但站点当前启用加速乐 JS 反爬校验（HTTP 521 + __jsl_clearance），纯 HTTP 抓不到
# 数据，命中校验时优雅降级返回空，故默认关闭。
ENABLE_CNVD = os.getenv("ENABLE_CNVD", "false").lower() == "true"
# arXiv在中国不稳定，暂时禁用
ENABLE_ARXIV = os.getenv("ENABLE_ARXIV", "false").lower() == "true"
# HuggingFace在中国被墙，暂时禁用
ENABLE_HUGGINGFACE = os.getenv("ENABLE_HUGGINGFACE", "false").lower() == "true"
# 抓取时用 trafilatura 提取正文主内容（去导航/广告/侧栏），失败自动降级整页文本
ENABLE_MAIN_CONTENT_EXTRACTION = os.getenv("ENABLE_MAIN_CONTENT_EXTRACTION", "true").lower() == "true"

# 搜索源开关兼容别名覆盖：把 data/search_settings.json 里已保存的源开关值
# 同步到上面的 ENABLE_* 全局变量（仅供尚未改造的旧调用方读取）。
# 这里只做「读文件 + 赋值」，绝不调用 get_source_toggles()——那会触发数据源
# 发现并提前导入暗网模块，使保存的 ENABLE_DARKWEB 在启动时被导入期默认值锁死。
try:
    from intelnexus.config.search_settings import peek_saved_source_toggles as _pst
    for _k, _v in _pst().items():
        globals()[_k] = bool(_v)
except Exception:
    pass

# ========== 代理配置（统一由 proxy_settings 模块管理） ==========
# 旧环境变量方式仍兼容（proxy_settings 会读取 HTTP_PROXY/HTTPS_PROXY 作为兜底），
# 但实际代理地址由 intelnexus.config.proxy_settings.get_effective_proxy() 统一提供。
# 此处保留变量仅为向后兼容，新代码应直接使用 proxy_settings 模块。
try:
    from intelnexus.config.proxy_settings import get_proxy_settings as _gps
    _proxy_cfg = _gps()
    HTTP_PROXY = _proxy_cfg.get("proxy_url", "") or None
    HTTPS_PROXY = HTTP_PROXY
except Exception:
    HTTP_PROXY = os.getenv("HTTP_PROXY") or os.getenv("http_proxy")
    HTTPS_PROXY = os.getenv("HTTPS_PROXY") or os.getenv("https_proxy")
USE_TOR = os.getenv("USE_TOR", "false").lower() == "true"
