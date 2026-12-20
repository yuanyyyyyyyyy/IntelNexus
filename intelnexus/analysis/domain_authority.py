"""
域名权威度分层解析器（R20，2026-11-19）
自学习
========================================
把 M-SCORE 的域名权威度从「credibility.py 类常量硬编码」迁移为
「数据文件 + 分层解析 + 经验自学习」，解决硬编码方案的四个结构性问题：

1. 覆盖率：人工策展 ~100 条，实际检索遇到的出版方长尾（nesbitt.io /
   jerrygamblin.com / meilvtong.com …）全部落在固定 0.45，无区分度；
2. 出处：分值无来源、无版本、无依据（为什么 nytimes 0.85 而 cnn 0.80），
   口径不可辩护；
3. 维护：领域知识是数据不是代码——调一个分值要改代码、发版、重启；
4. 静态：平台每次检索都在产出「跨源一致性/内容深度」信号，却从不沉淀，
   长尾域名永远无法从使用中变准。

分层解析顺序（高层优先）::

    Layer 0  用户覆盖   data/domain_scores.user.json      手工覆盖，最高优先
    Layer 1  内置种子   intelnexus/analysis/data/domain_scores.json
                        原 TRUSTED/PLATFORM/TLD 三张表外置 + 去重 + 版本化
    Layer 2  经验权威度  data/domain_stats.json             跨检索自学习
    Layer 3  在线分     OpenPageRank（可选，30 天缓存）     只补「未收录长尾」
    Layer 4  基线       0.45（语义不变，reason 不变）

关键边界（防止「真实出版方评分反而更低」类倒挂复发）：

- **种子 > 经验**：人工策展不允许可被统计信号覆盖——nvd.nist.gov 不会因
  几条单薄页面被拖低；
- **经验层只补长尾**且 clamp 到 [0.25, 0.75]：永远够不到策展高分区间
  （0.80+），也永远不会低于 0.25；观测次数 n < 3 不生效（防单次噪声）；
- **在线层只补「种子/经验都未覆盖」的域名**：OpenPageRank 本质是流行度
  而非可信度，归一化刻意压到 [0.35, 0.75] 且缺 rank 的域名不加成。

公开 API::

    resolver = DomainAuthorityResolver()
    score, tier = resolver.resolve("nvd.nist.gov")   # (0.95, "seed")
    store = DomainStatsStore()
    store.observe(credibility_details_list)          # 每次检索后沉淀
"""

import json
import os
import re
import threading
import time
from datetime import date, datetime, timezone
from urllib.parse import urlparse

from intelnexus.core.logger import get_logger
from intelnexus.config.paths import get_data_dir

logger = get_logger(__name__)

# 种子分表：随包分发（intelnexus/analysis/data/）
_SEED_FILE = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "data", "domain_scores.json")

# 运行时可写文件：跟随数据目录；测试用 conftest 会话级重定向（同 HEALTH_FILE 先例）
USER_SCORES_FILE = os.path.join(get_data_dir(), "domain_scores.user.json")
DOMAIN_STATS_FILE = os.path.join(get_data_dir(), "domain_stats.json")
DOMAIN_RANK_CACHE_FILE = os.path.join(get_data_dir(), "domain_rank_cache.json")

# 经验权威度参数（有意常量化并写进测试，调参须连带改测试——防静默漂移）
_LEARN_MIN_OBS = 3          # 观测次数下限，低于此不生效
_LEARN_EWMA_ALPHA = 0.3     # EWMA 平滑系数：单次检索的权重
_LEARN_CLAMP = (0.25, 0.75) # 经验分层防御边界：当前权重下理论值域实为 [0.275, 0.575]
                            # （0.45 ± 0.20*0.5 ± 0.15*0.5），clamp 只在改权重时防越界
_LEARN_W_CONS = 0.20        # 一致性权重
_LEARN_W_DEPTH = 0.15       # 深度权重
_LEARN_NEUTRAL = 0.45       # 无信号时回到基线

# 在线分层参数
_ONLINE_TTL_SECONDS = 30 * 24 * 3600    # 30 天缓存
_ONLINE_CLAMP = (0.35, 0.75)            # 流行度 ≠ 可信度，归一化刻意保守
_ONLINE_BATCH = 100                     # OpenPageRank 单次最多 100 域名
_ONLINE_TIMEOUT = 6.0

# 每域名单次最多记 5 条（同一域名一次检索命中几十条是常态，
# EWMA 只需要「本次检索的代表性水平」，取前 5 条足够且防长尾刷分）
_OBS_PER_DOMAIN_PER_RUN = 5


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _mean_or(vals, default=0.5):
    """安全均值：只接受数值元素（0.0 是合法信号，不得被 truthiness 吞掉），
    全部缺失时回退 default。"""
    nums = [v for v in vals if isinstance(v, (int, float))]
    return sum(nums) / len(nums) if nums else default


def _read_json(path, default=None):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except Exception as e:
        logger.warning("读取 %s 失败（%s），按缺失处理", path, e)
        return default


def _write_json_atomic(path, data):
    """原子写盘：tmp + os.replace，并发写不会产生半截 JSON。"""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def normalize_online_rank(rank) -> float | None:
    """OpenPageRank 0-10 分 → 保守的权威度分值。

    流行度只是可信度的弱代理（bilibili.com 流行度远超 cert.org.cn，
    但权威度语义相反），因此归一化刻意压到 [0.35, 0.75]：
    - rank 缺失 / 0（未收录）→ None，不加成也不惩罚；
    - rank 10（google.com 级）→ 0.75，仍低于任何策展高分域名；
    - rank <= 2 的长尾 → 0.35-0.43，比固定 0.45 略有区分度。

    纯函数，便于测试。
    """
    try:
        r = float(rank)
    except (TypeError, ValueError):
        return None
    if r <= 0:
        return None
    lo, hi = _ONLINE_CLAMP
    score = lo + (min(r, 10.0) / 10.0) * (hi - lo)
    return round(score, 3)


class _MtimeCache:
    """带 mtime 校验的文件缓存：文件变了自动重读，没变直接命中。"""

    def __init__(self, path):
        self._path = path
        self._mtime = None
        self._data = None

    def get(self):
        try:
            mtime = os.path.getmtime(self._path)
        except OSError:
            self._mtime, self._data = None, None
            return None
        if mtime != self._mtime:
            self._data = _read_json(self._path)
            self._mtime = mtime
        return self._data

    def invalidate(self):
        self._mtime, self._data = None, None


class DomainStatsStore:
    """经验权威度存储：跨检索聚合每域名的「一致性 / 内容深度」EWMA。

    数据形态（data/domain_stats.json）::

        { "_meta": {...},
          "domains": { "nesbitt.io": {
              "n": 7, "ewma_consistency": 0.61, "ewma_depth": 0.58,
              "last_seen": "2026-11-19" } } }
    """

    def __init__(self, path: str = None):
        self._path = path or DOMAIN_STATS_FILE
        self._lock = threading.Lock()
        self._cache = None   # {host: {...}}，写盘后同步
        self._loaded = False

    # ---- 读 ----
    def _load(self) -> dict:
        if self._loaded:
            return self._cache or {}
        data = _read_json(self._path, {}) or {}
        self._cache = data.get("domains", {}) if isinstance(data, dict) else {}
        self._loaded = True
        return self._cache

    def learned_score(self, host: str):
        """经验权威度分值；观测不足或无记录返回 None。纯读，不落盘。"""
        with self._lock:
            rec = self._load().get(host)
        if not rec or rec.get("n", 0) < _LEARN_MIN_OBS:
            return None
        cons = rec.get("ewma_consistency", 0.5)
        depth = rec.get("ewma_depth", 0.5)
        score = (_LEARN_NEUTRAL
                 + _LEARN_W_CONS * (cons - 0.5)
                 + _LEARN_W_DEPTH * (depth - 0.5))
        lo, hi = _LEARN_CLAMP
        return round(max(lo, min(hi, score)), 3)

    def stats_for(self, host: str):
        with self._lock:
            return dict(self._load().get(host) or {})

    # ---- 写 ----
    def observe(self, details_list) -> int:
        """检索后沉淀：入参为 credibility_details 字典列表（每条含
        publisher / consistency_score / content_depth_score）。

        返回更新的域名数。任何异常都只记日志不打断评分主流程。
        """
        if not details_list:
            return 0
        try:
            per_domain = {}
            for d in details_list:
                host = (d.get("publisher") or "").strip().lower()
                if not host:
                    continue
                bucket = per_domain.setdefault(host, [])
                if len(bucket) < _OBS_PER_DOMAIN_PER_RUN:
                    bucket.append(d)
            if not per_domain:
                return 0

            with self._lock:
                domains = self._load()
                today = date.today().isoformat()
                for host, bucket in per_domain.items():
                    rec = domains.setdefault(host, {
                        "n": 0,
                        "ewma_consistency": 0.5,
                        "ewma_depth": 0.5,
                        "last_seen": today,
                    })
                    rec["n"] += len(bucket)
                    rec["last_seen"] = today
                    # EWMA：越新的检索权重越高（_LEARN_EWMA_ALPHA）
                    a = _LEARN_EWMA_ALPHA
                    cons = _mean_or([d.get("consistency_score") for d in bucket])
                    depth = _mean_or([d.get("content_depth_score") for d in bucket])
                    rec["ewma_consistency"] = round(
                        (1 - a) * rec["ewma_consistency"] + a * cons, 4)
                    rec["ewma_depth"] = round(
                        (1 - a) * rec["ewma_depth"] + a * depth, 4)

                _write_json_atomic(self._path, {
                    "_meta": {"updated": _now_iso(),
                              "alpha": _LEARN_EWMA_ALPHA,
                              "min_obs": _LEARN_MIN_OBS},
                    "domains": domains,
                })
                return len(per_domain)
        except Exception as e:
            logger.warning("经验权威度沉淀失败（不影响评分主流程）: %s", e)
            return 0


class OpenPageRankClient:
    """可选在线分：OpenPageRank（domcop/keywords-everywhere 公开 API）。

    - 仅当 OPENPAGERANK_API_KEY 配置且 DOMAIN_AUTHORITY_ONLINE 未显式关闭时启用；
    - 每域名缓存 30 天（domain_rank_cache.json），命中缓存不发请求；
    - 批量 100 域名/次，网络失败静默降级为「无在线分」。
    """

    _API_URL = "https://openpagerank.com/api/v1.0/getpagerank"

    def __init__(self, api_key: str = None, cache_path: str = None):
        self._api_key = api_key or os.getenv("OPENPAGERANK_API_KEY", "")
        self._cache_path = cache_path or DOMAIN_RANK_CACHE_FILE
        self._lock = threading.Lock()
        self._cache = None
        self._loaded = False
        self.enabled = bool(self._api_key) and \
            os.getenv("DOMAIN_AUTHORITY_ONLINE", "1") != "0"

    def _load_cache(self) -> dict:
        if not self._loaded:
            data = _read_json(self._cache_path, {}) or {}
            self._cache = data.get("domains", {}) if isinstance(data, dict) else {}
            self._loaded = True
        return self._cache

    def lookup(self, hosts) -> dict:
        """{host: rank_float}，只包含有分值的域名；失败静默返回 {}。"""
        if not self.enabled or not hosts:
            return {}
        try:
            return self._lookup_impl(list(dict.fromkeys(
                h.lower().strip() for h in hosts if h)))
        except Exception as e:
            logger.warning("OpenPageRank 查询失败（降级为无在线分）: %s", e)
            return {}

    def _lookup_impl(self, hosts) -> dict:
        now = time.time()
        result, pending = {}, []
        with self._lock:
            cache = self._load_cache()
            for h in hosts:
                ent = cache.get(h)
                if ent and now - ent.get("ts", 0) < _ONLINE_TTL_SECONDS:
                    rank = ent.get("rank")
                    if rank and rank > 0:
                        result[h] = rank
                else:
                    pending.append(h)
            if not pending:
                return result

            fetched = self._fetch(pending)
            for h, rank in fetched.items():
                cache[h] = {"rank": rank, "ts": now}
                if rank and rank > 0:
                    result[h] = rank
            if fetched:
                _write_json_atomic(self._cache_path, {
                    "_meta": {"updated": _now_iso(), "ttl_days": 30},
                    "domains": cache,
                })
            return result

    def _fetch(self, hosts) -> dict:
        import requests
        fetched = {}
        for i in range(0, len(hosts), _ONLINE_BATCH):
            batch = hosts[i:i + _ONLINE_BATCH]
            resp = requests.get(
                self._API_URL,
                params=[("domains[]", h) for h in batch],
                headers={"API-OPR": self._api_key},
                timeout=_ONLINE_TIMEOUT,
            )
            resp.raise_for_status()
            payload = resp.json() or {}
            for ent in payload.get("response", []):
                host = (ent.get("domain") or "").lower()
                if host:
                    fetched[host] = ent.get("page_rank_integer") or 0
        return fetched


class DomainAuthorityResolver:
    """M-SCORE 域名权威度统一入口。

    resolve(host) -> (score 0-1, tier str)
    tier ∈ user / seed_trusted / seed_platform / seed_tld /
          learned / online / baseline
    """

    def __init__(self, seed_path: str = None, user_path: str = None,
                 stats_store: DomainStatsStore = None,
                 online_client: OpenPageRankClient = None):
        self._seed_cache = _MtimeCache(seed_path or _SEED_FILE)
        self._user_cache = _MtimeCache(user_path or USER_SCORES_FILE)
        self._stats = stats_store or DomainStatsStore()
        self._online = online_client or OpenPageRankClient()
        self._online_done = set()   # 本次进程内已触发过在线查询的域名（防重复）

    # ---- 种子层 ----
    def _seed(self) -> dict:
        data = self._seed_cache.get()
        if not isinstance(data, dict):
            return {"trusted": {}, "platform": {}, "tld": {}}
        return {
            "trusted": data.get("trusted") or {},
            "platform": data.get("platform") or {},
            "tld": data.get("tld") or {},
        }

    def _match_table(self, host, table, join_dot=True) -> float | None:
        """域名表匹配：精确名或子域后缀。

        join_dot=True（trusted/platform，键不带前导点）→ 子域按
        ``host.endswith('.' + dom)`` 匹配；
        join_dot=False（tld 表，键自带前导点如 '.gov.cn'）→ 直接
        ``host.endswith(dom)``——与旧实现逐条等价（'x.gov.cn' 命中
        trusted 的 'gov.cn' 时在 trusted 层就已返回，tld 表只处理
        键自带点的情况）。
        """
        for dom, score in table.items():
            if host == dom:
                return float(score)
            suffix = ("." + dom) if join_dot else dom
            if host.endswith(suffix):
                return float(score)
        return None

    def resolve(self, host) -> tuple:
        """域名权威度自学习 
            5 层解析链：用户覆盖 > 内置种子 > 经验 EWMA > OpenPageRank > 基线 0.45
            防倒挂三件套：种子先返回、经验层 clamp (0.25, 0.75)（:66）、
            观测 <3 不生效（:64）；EWMA α=0.3
        """
        if not host:
            return 0.45, "baseline"
        host = host.strip().lower()
        if host.startswith("www."):
            host = host[4:]

        # Layer 0 用户覆盖
        user = self._user_cache.get() or {}
        if isinstance(user, dict):
            hit = self._match_table(host, user.get("domains") or {})
            if hit is not None:
                return hit, "user"

        # Layer 1 内置种子（tld 键自带前导点，匹配时不重复拼点）
        seed = self._seed()
        hit = self._match_table(host, seed["trusted"])
        if hit is not None:
            return hit, "seed_trusted"
        hit = self._match_table(host, seed["tld"], join_dot=False)
        if hit is not None:
            return hit, "seed_tld"
        hit = self._match_table(host, seed["platform"])
        if hit is not None:
            return hit, "seed_platform"

        # Layer 2 经验权威度（只补长尾；n<3 不生效）
        learned = self._stats.learned_score(host)
        if learned is not None:
            return learned, "learned"

        # Layer 3 在线分（只补种子/经验都未覆盖的域名）
        if self._online.enabled and host not in self._online_done:
            self._online_done.add(host)
            ranks = self._online.lookup([host])
            if ranks:
                score = normalize_online_rank(ranks.get(host))
                if score is not None:
                    return score, "online"

        # Layer 4 基线（语义与 v1 完全一致）
        return 0.45, "baseline"

    def seed_section(self, key, default=None):
        """按节名读取种子 JSON（mtime 缓存，文件变更自动重读）。

        R20b：credibility.py 的 publisher 解析（redirect_hosts）与引擎回退
        （engine_fallback.aggregators/news_sources/trust_keywords）也走这里，
        使「域名/来源计分数据」全部收敛到同一个种子文件。
        """
        data = self._seed_cache.get()
        if not isinstance(data, dict):
            return default
        return data.get(key, default)

    def explain(self, host) -> dict:
        """诊断用：返回解析到每一层的中间信息（不出现在评分主流程）。"""
        score, tier = self.resolve(host)
        out = {"host": host, "score": score, "tier": tier}
        if tier == "learned":
            out["stats"] = self._stats.stats_for(host.strip().lower())
        return out
