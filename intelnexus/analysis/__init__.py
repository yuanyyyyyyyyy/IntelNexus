import gc
import threading
import os
import sys
import time

from intelnexus.core.logger import get_logger

logger = get_logger(__name__)

_shared_model = None
_model_load_lock = threading.Lock()

# 空闲卸载（2026-12-28，可选低内存模式，**默认关闭**）：
# 模型常驻约 0.8GB RSS / 2.2GB 提交内存。答辩演示要的是「随时搜索都很快」，
# 所以默认不卸载；显式设 EMBED_IDLE_UNLOAD_SECONDS（如 600）才启用：
# 加载后持续空闲超过阈值，看门狗线程把模型权重卸掉（torch 模块本身仍驻留
# 约 480MB，无法安全卸载），下次搜索/分析按需重载（本地权重约 4-6s）。
_MODEL_IDLE_UNLOAD_DEFAULT = 0.0  # 0=关闭（默认，答辩演示友好）
_UNLOAD_CHECK_INTERVAL = 30.0
_last_model_use = 0.0
_watchdog_started = False
_watchdog_start_lock = threading.Lock()
# 模型加载超时（秒）：超过则本次搜索降级，避免首次使用长时间挂起。
# 实测：import sentence_transformers ≈14s + 本地模型构造 ≈2.5s，冷启动合计
# ~17s——15s 窗口会让「本地缓存直载」也偶发超时降级，故放宽到 30s。
# 首次下载（约470MB权重）超过该窗口时本次降级，但下载线程继续断点续传，
# 后续搜索即可在窗口内完成加载（自愈设计）。
_MODEL_LOAD_TIMEOUT = 60  # R13：30s 在冷加载（torch import ~14s + 权重 + 内存压力）下不够

# 模型加载的最低内存余量（提交余量与物理可用取较小者）。torch 全家桶 import +
# 权重加载会瞬时申请数 GB 提交内存；Windows 页面文件偏小时，提交上限
# （物理内存 + 页面文件）容易被日常进程耗尽——此时 torch_cpu.dll 在**原生层**
# 直接崩溃（0xc0000005，try/except 无法拦截），连带整个进程退出、Streamlit
# 静默消失（2026-11-16 审计：事件日志显示 commit 20.9/23.2GB 时启动即崩，
# 崩溃模块 torch_cpu.dll，偏移恒定 0x8e4a269）。
# 预检不足即降级（语义排序关闭、App 保命），内存缓解后下次搜索自动恢复。
_MIN_MODEL_LOAD_HEADROOM = int(1.5 * (1 << 30))  # 1.5 GiB
_low_memory_warned = False


def _memory_headroom_ok() -> bool:
    """内存余量是否足够加载模型（提交余量与物理可用都需 ≥ 1.5 GiB）。

    Windows 用 GlobalMemoryStatusEx 读提交配额（ullAvailPageFile ≈
    提交上限 - 已提交），这正是 torch 分配失败时的瓶颈维度；
    其他平台回退 psutil 的物理可用。探测失败时放行（不阻塞正常加载）。
    """
    try:
        if sys.platform == "win32":
            import ctypes

            class MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            st = MEMORYSTATUSEX()
            st.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
                headroom = min(st.ullAvailPhys, st.ullAvailPageFile)
                return headroom >= _MIN_MODEL_LOAD_HEADROOM
            return True
        import psutil
        return psutil.virtual_memory().available >= _MIN_MODEL_LOAD_HEADROOM
    except Exception:
        return True  # 探测失败不阻塞正常加载

# sentence-transformer 开关：默认**启用**。历史默认 true 曾让语义排序/弱相关过滤
# （relevance.py 全链）在所有默认安装下静默失效。国内网络由 ModelScope 离线
# 下载兜底；确需关闭时显式设 DISABLE_SENTENCE_TRANSFORMER=true。
# 批次F5：env 改为调用期读取（禁模块级 env 读），语义不变。
def sentence_transformer_disabled() -> bool:
    return os.getenv("DISABLE_SENTENCE_TRANSFORMER", "false").lower() == "true"

# 锚定仓库根目录（不依赖进程 cwd）
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# 本地模型缓存目录：一旦就绪（.complete 标记），后续全部纯离线加载。
# 选型 paraphrase-multilingual-MiniLM-L12-v2：本项目查询/语料中英混合，
# 实测中文查询「九江」下它把相关条目排前、英文科技噪声降权；
# 英文单语的 all-MiniLM-L6-v2 对同一查询打分近乎噪声（0.819 给无关 CVE 新闻）。
_LOCAL_MODEL_DIR = os.path.join(_REPO_ROOT, "data", "models", "para-multi-minilm")

# ModelScope（阿里魔搭）镜像仓库。选型记录（2026-08 实测）：hf-mirror.com 的
# DNS 在本机所在网络被污染——解析到无关服务器，其证书 CN 为裸 IP，任何 TLS
# 校验策略都过不去；ModelScope 走阿里 CDN，无污染且稳定。
_MODELSCOPE_REPO = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
_MODEL_BASE_FILES = (
    "config.json",
    "modules.json",
    "1_Pooling/config.json",
    "tokenizer.json",
    "tokenizer_config.json",
)

# 下载单飞锁：15s 窗口超时后的重试线程不得并发截断彼此的下载进度
_download_lock = threading.Lock()


def _hf_reachable() -> bool:
    """huggingface.co 主站能否 2s 内直连可达（海外/代理用户走官方路径）。"""
    from intelnexus.core.net import http_request  # 批次F4：统一 HTTP 出口层
    try:
        http_request("HEAD", "https://huggingface.co", policy="direct", timeout=2)
        return True
    except Exception:
        return False


def _ensure_local_model_from_modelscope() -> str:
    """从 ModelScope 下载模型到本地目录（逐文件断点续传），返回目录路径。

    任一文件失败即抛异常由调用方降级；已完成文件在重试时跳过，
    半成品 .part 按 Range 续传不重来——「首次搜索降级 + 后台继续下载 +
    下次搜索恢复」是自愈过程。全局单飞锁：并发调用只允许一个下载者，
    避免 15s 窗口超时后的重试线程互相截断对方的进度。
    """
    from intelnexus.core.net import make_session  # 批次F4：统一 HTTP 出口层

    marker = os.path.join(_LOCAL_MODEL_DIR, ".complete")
    if os.path.exists(marker):
        return _LOCAL_MODEL_DIR

    with _download_lock:
        # 双检：等锁期间可能已被前一个持有者完成
        if os.path.exists(marker):
            return _LOCAL_MODEL_DIR

        base = f"https://www.modelscope.cn/{_MODELSCOPE_REPO}/resolve/master/"
        # 权重优先 safetensors（无 pickle 风险）；镜像缺失该文件则回退 pytorch 权重
        weights = "model.safetensors"
        # 批次F4：统一出口层 direct policy（trust_env=False，绕过环境/注册表代理）
        session = make_session("direct")
        try:
            head = session.head(base + weights, timeout=8)
            if head.status_code >= 400:
                raise RuntimeError(f"safetensors missing (HTTP {head.status_code})")
        except Exception:
            weights = "pytorch_model.bin"

        files = list(_MODEL_BASE_FILES) + [weights]
        os.makedirs(os.path.join(_LOCAL_MODEL_DIR, "1_Pooling"), exist_ok=True)

        for rel in files:
            dest = os.path.join(_LOCAL_MODEL_DIR, *rel.split("/"))
            if os.path.exists(dest) and os.path.getsize(dest) > 0:
                continue
            url = base + rel
            tmp = dest + ".part"
            resume_from = os.path.getsize(tmp) if os.path.exists(tmp) else 0
            headers = {"Range": f"bytes={resume_from}-"} if resume_from else {}
            with session.get(url, stream=True, timeout=(8, 300),
                             headers=headers) as r:
                if resume_from and r.status_code == 200:
                    # 服务端不支持 Range：从头来
                    resume_from = 0
                    mode = "wb"
                else:
                    r.raise_for_status()
                    mode = "ab" if resume_from and r.status_code == 206 else "wb"
                with open(tmp, mode) as f:
                    for chunk in r.iter_content(chunk_size=1 << 20):
                        if chunk:
                            f.write(chunk)
            os.replace(tmp, dest)
            if rel == weights:
                from intelnexus.core.logger import get_logger
                get_logger(__name__).info(
                    "语义模型权重已从 ModelScope 下载完成: %s (%.0f MB)",
                    rel, os.path.getsize(dest) / 1048576)

        open(marker, "w").close()
        return _LOCAL_MODEL_DIR


def _build_sentence_model():
    """构造 SentenceTransformer 实例，失败抛异常（由调用方捕获处理）。

    四级策略：
    ⓪ 内存预检：提交余量/物理可用不足 1.5GiB 时直接放弃——torch 在内存
       耗尽时于原生层崩溃（0xc0000005），无法被 try/except 捕获，会让
       整个 App 静默退出；主动降级比陪葬好（2026-11-16 审计新增）。
    ① 用户显式设置 HF_ENDPOINT → 尊重其配置在线加载；
    ② huggingface.co 可直连（海外网络）→ 官方端点在线加载；
    ③ 国内网络（主站被墙/DNS 污染）→ 从 ModelScope 下载到本地后离线加载。
    """
    global _low_memory_warned

    os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")

    # ⓪ 内存预检：不足即降级（只打一次 WARNING，避免每次搜索刷屏）
    if not _memory_headroom_ok():
        if not _low_memory_warned:
            _low_memory_warned = True
            logger.warning(
                "系统内存余量不足 1.5GiB，跳过语义模型加载（语义排序降级，"
                "防止 torch 在内存耗尽时原生崩溃拖垮整个进程；释放内存后"
                "下次搜索自动恢复）")
        raise MemoryError("内存余量不足 1.5GiB，跳过语义模型加载")

    # 注意：import sentence_transformers 本身就要 ~14s（torch 全家桶），因此
    # 「本地缓存直载」分支必须在任何 st 导入之前判断——否则 15s 加载窗口必然超时。

    # ① 已有本地副本：纯离线加载，零网络依赖
    if os.path.exists(os.path.join(_LOCAL_MODEL_DIR, ".complete")):
        from sentence_transformers import SentenceTransformer as _ST
        return _ST(_LOCAL_MODEL_DIR)

    if os.environ.get("HF_ENDPOINT"):
        from sentence_transformers import SentenceTransformer
        return SentenceTransformer("all-MiniLM-L6-v2")

    if _hf_reachable():
        from sentence_transformers import SentenceTransformer
        return SentenceTransformer("all-MiniLM-L6-v2")

    # ③ 国内网络：ModelScope 离线下载兜底
    local_dir = _ensure_local_model_from_modelscope()
    from sentence_transformers import SentenceTransformer
    return SentenceTransformer(local_dir)


def _model_idle_unload_seconds() -> float:
    """空闲卸载阈值（秒）；环境变量 EMBED_IDLE_UNLOAD_SECONDS 覆盖，0/负数=关闭。"""
    raw = os.getenv("EMBED_IDLE_UNLOAD_SECONDS")
    if raw is None or not str(raw).strip():
        return _MODEL_IDLE_UNLOAD_DEFAULT
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return _MODEL_IDLE_UNLOAD_DEFAULT


def _touch_model_use() -> None:
    """记录最近一次使用时间（供空闲卸载判定）。"""
    global _last_model_use
    _last_model_use = time.monotonic()


def _ensure_idle_watchdog() -> None:
    """首次加载模型后启动空闲卸载看门狗（进程内单例，daemon 线程）。"""
    global _watchdog_started
    if _watchdog_started:
        return
    with _watchdog_start_lock:
        if _watchdog_started:
            return
        _watchdog_started = True

    def _loop():
        while True:
            time.sleep(_UNLOAD_CHECK_INTERVAL)
            try:
                unload_sentence_model_if_idle()
            except Exception:
                logger.debug("语义模型空闲卸载检查失败", exc_info=True)

    threading.Thread(target=_loop, daemon=True, name="embed-idle-unload").start()


def unload_sentence_model_if_idle(now=None, idle_seconds=None) -> bool:
    """语义模型空闲卸载；返回是否真的卸掉了。

    未加载 / 未超时 / 阈值关闭（默认关闭）/ 正有线程在加载 时返回 False。
    """
    global _shared_model
    if _shared_model is None:
        return False
    if idle_seconds is None:
        idle_seconds = _model_idle_unload_seconds()
    if idle_seconds <= 0:
        return False  # 关闭空闲卸载
    if now is None:
        now = time.monotonic()
    # _last_model_use <= 0（从未记录）视作空闲，允许回收
    if _last_model_use > 0 and (now - _last_model_use) < idle_seconds:
        return False
    if _model_load_lock.locked():
        return False  # 有线程正在加载，别插手
    with _model_load_lock:
        if _shared_model is None:
            return False
        model = _shared_model
        _shared_model = None
    # 清空嵌入缓存：释放 numpy 数组，也避免旧缓存与新模型混用
    try:
        from intelnexus.analysis import embed_cache
        embed_cache.clear_cache()
    except Exception:
        pass
    del model
    gc.collect()
    logger.info("语义模型空闲超 %.0f 秒，已卸载释放内存（下次按需重载）", idle_seconds)
    return True


def load_sentence_model():
    """Load the shared SentenceTransformer model (lazy singleton).

    若模型尚未加载，会在后台线程中加载并最多等待 ``_MODEL_LOAD_TIMEOUT`` 秒。
    超时或加载失败时返回 ``None``，调用方应降级运行（使用默认分数）。

    历史：曾因 HuggingFace 主站被墙导致加载超时 20+ 分钟而整体默认禁用，
    造成语义排序静默失效；现以 ModelScope 离线下载兜底，恢复默认启用。
    2026-12-28：修复首载自锁（此前必卡 60s→None）；空闲卸载为可选（默认关闭）。
    """
    global _shared_model

    # 禁用检查：直接跳过，不尝试加载
    if sentence_transformer_disabled():
        return None

    if _shared_model is not None:
        _touch_model_use()
        _ensure_idle_watchdog()
        return _shared_model

    # 单飞：另一个线程正在加载时最多等 _MODEL_LOAD_TIMEOUT 秒；等不到本次降级
    if not _model_load_lock.acquire(timeout=_MODEL_LOAD_TIMEOUT):
        return None
    try:
        # 双检锁：等锁期间可能已由前一个持有者加载完成
        if _shared_model is not None:
            _touch_model_use()
            _ensure_idle_watchdog()
            return _shared_model

        result = {}

        def _do_load():
            # R13（2026-10-20）：后台加载成功后必须写回全局单例——原实现只写
            # 局部 dict，超时返回后结果被丢弃，导致「冷加载超时一次 → 本进程
            # 相关性排序永久降级」（注释宣称的自愈从未真正生效）。
            # 2026-12-28：这里**不得**再拿 _model_load_lock——调用方在 join 期间
            # 持有该非重入锁，子线程重入会让首次加载必卡满 60s 超时并返回
            # None（实测首次调用恒为 60.0s→None，模型 60s 后才可用）。
            global _shared_model
            try:
                m = _build_sentence_model()
            except Exception as e:
                result["error"] = e
                return
            if m is not None and _shared_model is None:
                _shared_model = m  # 属主线程尚未返回时也算数（超时后的自愈）
            result["model"] = m

        t = threading.Thread(target=_do_load, daemon=True)
        t.start()
        t.join(_MODEL_LOAD_TIMEOUT)

        if t.is_alive():
            # 加载线程仍未结束（通常是首次下载中）：本次降级，后台继续
            return None
        if "error" in result:
            # 加载失败（库缺失/网络异常等）：缓存失败标记，降级返回 None。
            # 语义排序是增强能力，绝不能让单次加载异常打断搜索主流程。
            logger.warning("语义模型加载失败，相关性排序降级: %s: %s",
                           type(result["error"]).__name__, result["error"])
            return None
        model = result.get("model")
        if model is not None:
            if _shared_model is None:
                _shared_model = model
            _touch_model_use()
            _ensure_idle_watchdog()
        return _shared_model
    finally:
        _model_load_lock.release()


def warm_up_models():
    """
    预热分析所需的重模型（sentence-transformers），非阻塞带超时。
    模型加载慢或失败时不会阻塞主流程，调用方负责降级处理。
    """
    try:
        load_sentence_model()
    except Exception:
        pass


def warm_up_models_async():
    """后台线程预热语义模型并立即返回（搜索入口调用）。

    与 ``warm_up_models`` 的区别是不在调用线程里等加载完成：加载与查询改写、
    抓取并行进行，后续真正用到语义编码的分析步骤调用 ``load_sentence_model``
    时会等它完成并复用同一单例。
    """
    if sentence_transformer_disabled() or _shared_model is not None:
        return
    threading.Thread(target=warm_up_models, daemon=True, name="embed-warmup").start()
