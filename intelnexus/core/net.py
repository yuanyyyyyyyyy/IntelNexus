"""
统一 HTTP 出口层（批次F1, 2026-10-22）
====================================

把 requests 的代理语义收口为显式 policy，消掉 R7b/R17b 一类事故的土壤。

核心教训（写死在这里，别再靠人肉记）：
requests 在发请求时按「环境变量 > 请求级 proxies > 会话级 proxies」合并代理。
Session 默认 trust_env=True，即使设置了 session.proxies，.env 注入的
HTTP_PROXY 仍会在发请求时把它覆盖掉（R17b 事故：自定义 onion 源被 Clash
劫持，.onion 请求瞬间 502 空体）。因此本模块约定：

- 凡「显式指定的代理必须生效」的会话，一律 trust_env=False
  （tor / direct / explicit / config 四种 policy 都是）；
- 只有明确希望「跟随环境代理」的调用才用 policy="env"（requests 原生默认）。

policy 一览（信任边界从严到宽）：
- "direct"   强制直连：trust_env=False，无视 env/注册表的一切代理。
- "tor"      trust_env=False + socks5h://127.0.0.1:<port>（.onion 必经 Tor；
             socks5h 让 DNS 也走 Tor，.onion 域名解析必需）。
             端口缺省取 search_constants.get_tor_proxy_port()
             （TOR_PROXY_PORT env → 9150）。
- "explicit" trust_env=False + 调用方传入的 proxies dict
             （None/空 → 等价 direct）。
- "config"   trust_env=False + 显式应用 proxy_settings.get_effective_proxy()
             （UI 手动 > 系统注册表 > .env 三层合并）；未配置时等价 direct。
             保证 UI 配置的代理不会被环境变量偷偷覆盖。
- "env"      跟随环境代理（trust_env=True，requests 原生行为）。

依赖纪律：本模块只惰性导入 proxy_settings / search_constants（均在函数内），
不触碰 core.search 包——search_app.darkweb 因注册表循环导入不能依赖
core.search，但可以安全依赖本模块。
"""

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

__all__ = ["make_session", "http_request", "http_get", "http_post", "tor_proxies"]


def tor_proxies(port=None):
    """构造 Tor SOCKS5 代理 dict（socks5h：DNS 解析也走 Tor）。

    Args:
        port: Tor SOCKS 端口；None 时取 TOR_PROXY_PORT env，缺省 9150。
    """
    if port is None:
        from intelnexus.core.search_constants import get_tor_proxy_port
        port = get_tor_proxy_port()
    p = f"socks5h://127.0.0.1:{int(port)}"
    return {"http": p, "https": p}


def _build_retry_adapter(retries):
    """标准重试适配器（与 core.search.get_session 的历史配置完全同款）。"""
    retry = Retry(
        total=retries,
        read=retries,
        connect=retries,
        backoff_factor=0.3,
        status_forcelist=[500, 502, 503, 504],
    )
    return HTTPAdapter(max_retries=retry, pool_connections=20, pool_maxsize=20)


def make_session(policy="env", *, proxies=None, tor_port=None, retries=None):
    """按 policy 构造 requests.Session。

    Args:
        policy: "env" / "direct" / "tor" / "explicit" / "config"（见模块 docstring）。
        proxies: policy="explicit" 时的代理 dict；None/空按 direct 处理。
        tor_port: policy="tor" 时显式指定端口（UI 探测 2080/9150/9050 的结果）；
            None 走 TOR_PROXY_PORT env → 9150 兜底。
        retries: None=不挂重试适配器（裸会话，与手工 requests.Session 一致——
            迁移「失败即返回、由调用方兜底」的旧路径时必须保持 None）；
            int>0=挂标准 Retry（total/read/connect=retries, backoff 0.3,
            forcelist 500/502/503/504）。

    Returns:
        配置好的 requests.Session（调用方自行发请求，负责复用/关闭）。

    Raises:
        ValueError: policy 不认识时（防止静默走错通道）。
    """
    session = requests.Session()
    if policy == "env":
        # trust_env 默认 True：跟随环境代理，requests 原生行为
        pass
    elif policy == "direct":
        session.trust_env = False
    elif policy == "tor":
        session.trust_env = False
        session.proxies = tor_proxies(tor_port)
    elif policy == "explicit":
        session.trust_env = False
        if proxies:
            session.proxies = dict(proxies)
    elif policy == "config":
        session.trust_env = False
        try:
            from intelnexus.config.proxy_settings import get_effective_proxy
            merged = get_effective_proxy()
        except Exception:
            merged = None
        if merged:
            session.proxies = dict(merged)
    else:
        raise ValueError(
            f"未知 policy: {policy!r}（允许 env/direct/tor/explicit/config）"
        )

    if retries:
        adapter = _build_retry_adapter(retries)
        session.mount("http://", adapter)
        session.mount("https://", adapter)
    return session


def http_request(method, url, *, policy="env", proxies=None, tor_port=None,
                 retries=None, timeout=30, **kwargs):
    """一次性请求：按 policy 构造会话 → 请求 → 关闭。

    适合低频调用（webhook 通知、健康探测、连通性自检、单发探针）；
    高频抓取请改用 make_session 复用连接池，别每次重建。
    """
    session = make_session(
        policy, proxies=proxies, tor_port=tor_port, retries=retries)
    try:
        return session.request(method, url, timeout=timeout, **kwargs)
    finally:
        session.close()


def http_get(url, *, policy="env", **kwargs):
    """http_request 的 GET 薄包装（参数同 http_request）。"""
    return http_request("GET", url, policy=policy, **kwargs)


def http_post(url, *, policy="env", **kwargs):
    """http_request 的 POST 薄包装（参数同 http_request）。"""
    return http_request("POST", url, policy=policy, **kwargs)
