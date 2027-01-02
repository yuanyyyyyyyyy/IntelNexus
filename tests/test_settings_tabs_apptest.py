"""简报中心「设置」区 5 个分区的 UI 级回归（Streamlit AppTest 驱动真实 ui.py）。

分区：数据源管理 / 订阅管理 / 关注点管理 / 数据分析 / 源健康检查
（intelnexus/ui/briefing_viewer.py: render_briefing_settings）。

进入路径与真实用户一致：简报中心 → 打开「设置」开关 → 切换分区 radio。
每个用例独立 AppTest + 独立 tmp 数据目录；所有联网/对外动作（数据源测试、
SMTP、立即推送、联网探测）一律打桩，测试进程绝不发请求、不发邮件。

本文件首轮走查发现的缺陷（整页崩溃、死按钮、静默保存等）均已修复，对应用例
转为常规回归断言。服务层用例见 tests/test_settings_stores.py。
"""

import json
import os
import socket
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[1]

# 进程级兜底：在任何 intelnexus 导入之前把数据目录指到临时位置、关闭口令门。
# 全量跑时其它测试模块可能已先导入，所以真正的隔离靠下面的 env fixture。
# 用固定目录而不是 mkdtemp：每跑一次 pytest 就多留一个空目录没有意义。
_PROCESS_DATA_DIR = os.path.join(tempfile.gettempdir(), "intelnexus-settings-ui-data")
os.makedirs(_PROCESS_DATA_DIR, exist_ok=True)
os.environ["INTELNEXUS_DATA_DIR"] = _PROCESS_DATA_DIR
os.environ["INTELNEXUS_ACCESS_PASSWORD"] = ""
os.environ.setdefault("DISABLE_SENTENCE_TRANSFORMER", "true")

import streamlit as st  # noqa: E402
from streamlit.testing.v1 import AppTest  # noqa: E402

import config  # noqa: E402  # 仓库根目录的 config.py
import intelnexus.analysis as analysis  # noqa: E402
from intelnexus.briefing import scheduler_registry  # noqa: E402
from intelnexus.briefing.config import WATCH_CATEGORIES  # noqa: E402
from intelnexus.config import briefing_history as bh  # noqa: E402
from intelnexus.config import email_settings  # noqa: E402
from intelnexus.config import feedback  # noqa: E402
from intelnexus.config import history as search_history  # noqa: E402
from intelnexus.config import paths as config_paths  # noqa: E402
from intelnexus.config import push_log  # noqa: E402
from intelnexus.config import sources as src_store  # noqa: E402
from intelnexus.config import subscriptions as sub_store  # noqa: E402
from intelnexus.config import watch_categories as cat_store  # noqa: E402
from intelnexus.core.search import health  # noqa: E402
from intelnexus.core.search.probe import ProbeOutcome  # noqa: E402
from intelnexus.core.security import url_guard  # noqa: E402
from intelnexus.ui import _caches  # noqa: E402
from intelnexus.ui import health_dashboard as hd  # noqa: E402
from intelnexus.ui import main_tabs  # noqa: E402
from intelnexus.ui.analytics import _gen_trend_bars  # noqa: E402
from intelnexus.ui.i18n import get_text  # noqa: E402

T = get_text  # 文案一律取自 i18n，避免硬编码漂移

TAB_LABEL_KEYS = {
    "sources": "data_source_management",
    "subs": "subscription_management",
    "watch": "watch_categories_mgmt",
    "analytics": "analytics_dashboard",
    "health": "health_tab",
}
TAB_LABELS = {k: T(v) for k, v in TAB_LABEL_KEYS.items()}
DEFAULT_CAT_IDS = list(WATCH_CATEGORIES.keys())
OTHER_CAT = DEFAULT_CAT_IDS[-1]  # 「归属关注点」里换选的另一个内置关注点
HEALTH_NAMES = ["Alpha", "Beta", "Gamma", "Delta", "Epsilon"]
PUBLIC_IP = "93.184.216.34"
RSS_URL = "https://example.com/feed.xml"
WORKDAYS = ["mon", "tue", "wed", "thu", "fri"]
SRC_KEY = "src_alpha"  # _source("Alpha", ...) 的 id；两步删除按钮键为 delbtn_{id}
OPML = """<?xml version="1.0" encoding="UTF-8"?>
<opml version="2.0"><head><title>t</title></head><body>
  <outline text="g" title="g">
    <outline type="rss" text="Feed One" xmlUrl="https://one.example.com/rss"/>
    <outline type="rss" text="Feed Two" xmlUrl="https://two.example.com/rss"/>
  </outline>
</body></opml>"""


# ---------------------------------------------------------------------------
# 替身与夹具
# ---------------------------------------------------------------------------

def _fake_addr(ip):
    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    return [(family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, 0))]


def _fake_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0, **kwargs):
    """url_guard 用的 DNS 桩：任何域名都解析到公网 IP（离线且确定）。"""
    return _fake_addr(PUBLIC_IP)


class _StubCallable:
    """替换 @st.cache_data 包装函数：可直接调用，并保留 .clear()。"""

    def __init__(self, fn):
        self._fn = fn

    def __call__(self, *args, **kwargs):
        return self._fn(*args, **kwargs)

    def clear(self):
        pass


class _StubSource:
    def __init__(self, name, enabled=True):
        self.name = name
        self.enabled = enabled


class _StubRegistry:
    def __init__(self, *sources):
        self._sources = list(sources)

    def all_sources(self):
        return list(self._sources)


class _StubJob:
    def __init__(self, next_run_time):
        self.next_run_time = next_run_time


class _StubScheduler:
    """真实 AIBriefingScheduler 的方法面替身：只记录调用，不做任何真实推送。"""

    def __init__(self, jobs=()):
        self.scheduler = SimpleNamespace(get_jobs=lambda: list(jobs))
        self.updates, self.removals, self.triggers = [], [], []

    def update_subscriber_schedule(self, subscriber_id):
        self.updates.append(subscriber_id)

    def remove_subscriber_schedule(self, subscriber_id):
        self.removals.append(subscriber_id)

    def trigger_now(self, subscriber_id):
        self.triggers.append(subscriber_id)


def _source(name, url, type_="rss", enabled=True, category="cyber_vuln", sid=None):
    return {
        "id": sid or f"src_{name.lower()}", "name": name, "url": url, "type": type_,
        "category": category, "enabled": enabled,
        "fetch_type": "rss" if type_ == "rss" else "web_engine",
        "added_at": datetime.now().isoformat(),
    }


def _subscriber(name="订阅者甲", email="sub@example.com", sid="sub_seed", enabled=True,
                categories=None):
    return {
        "id": sid, "name": name, "email": email,
        "channels": {"email": {"enabled": True, "address": email}},
        "schedule": {"time": "08:00", "timezone": "Asia/Shanghai",
                     "enabled": enabled, "days": list(WORKDAYS)},
        "categories": DEFAULT_CAT_IDS if categories is None else categories,
        "created_at": datetime.now().isoformat(), "last_sent": None,
    }


class _Stores:
    """用例专属数据目录 + 便捷读写/种子方法。"""

    def __init__(self, root):
        self.root = root
        self.sources = root / "sources.json"
        self.subs = root / "subscriptions.json"
        self.watch = root / "watch_categories.json"
        self.health = root / "source_health.json"

    def read(self, path, default=None):
        data = json.loads(path.read_text("utf-8")) if path.exists() else default
        if path == self.sources and isinstance(data, dict) and data.get("version") == 2:
            # 统一存储 v2 → 旧两段视图（仅自建源，预置源不在此视图中），沿用既有断言
            buckets = {"subscription_sources": [], "custom_sources": []}
            for rec in data.get("sources", []):
                if rec.get("origin") == "preset":
                    continue
                key = ("custom_sources" if "search" in (rec.get("purposes") or [])
                       else "subscription_sources")
                buckets[key].append(rec)
            return buckets
        return data

    def all_sources(self):
        data = self.read(self.sources) or {}
        return data.get("subscription_sources", []) + data.get("custom_sources", [])

    def seed_sources(self, *records):
        data = {"subscription_sources": [], "custom_sources": []}
        for rec in records:
            table = "subscription_sources" if rec["type"] == "rss" else "custom_sources"
            data[table].append(dict(rec))
        self.sources.write_text(json.dumps(data, ensure_ascii=False), "utf-8")

    def seed_subscribers(self, *records):
        self.subs.write_text(
            json.dumps({"subscribers": list(records)}, ensure_ascii=False), "utf-8")

    def seed_health(self, *entries):
        for entry in entries:
            health.save_health(entry)


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    """隔离一切：存储文件、数据目录、单例、口令门、调度器、网络与重型缓存。

    autouse：本模块任何用例都不得碰开发机 data/（侧边栏会在渲染时把「上次选择的
    模型」写进 get_data_dir()/ui_settings.json，所以 DATA_DIR 本身也必须重定向）。
    需要种子数据的用例按名请求本夹具拿 _Stores。
    """
    monkeypatch.chdir(REPO)
    st.cache_data.clear()
    st.cache_resource.clear()

    stores = _Stores(tmp_path)
    # ---- 存储：数据目录与各文件常量全部指向 tmp ----
    monkeypatch.setattr(config_paths, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(src_store, "SOURCES_FILE", str(stores.sources))
    monkeypatch.setattr(sub_store, "SUBSCRIPTIONS_FILE", str(stores.subs))
    monkeypatch.setattr(cat_store, "WATCH_CATEGORIES_FILE", str(stores.watch))
    monkeypatch.setattr(push_log, "PUSH_LOG_FILE", str(tmp_path / "push_log.json"))
    monkeypatch.setattr(feedback, "FEEDBACK_FILE", str(tmp_path / "feedback.json"))
    monkeypatch.setattr(feedback, "BEHAVIOR_FILE", str(tmp_path / "user_behavior.json"))
    monkeypatch.setattr(feedback, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(email_settings, "EMAIL_SETTINGS_FILE", str(tmp_path / "email_settings.json"))
    monkeypatch.setattr(health, "HEALTH_FILE", str(stores.health))
    from intelnexus.config import search_settings as search_settings_store
    monkeypatch.setattr(search_settings_store, "SEARCH_SETTINGS_FILE",
                        str(tmp_path / "search_settings.json"))
    for env_name in email_settings._ENV_MAP.values():
        monkeypatch.delenv(env_name, raising=False)
    # 单例（简报历史 / 搜索历史）重建到 tmp
    monkeypatch.setattr(bh, "_briefing_history_instance",
                        bh.BriefingHistory(storage_dir=str(tmp_path / "briefings")))
    monkeypatch.setattr(search_history, "_history_instance",
                        search_history.SearchHistory(storage_dir=str(tmp_path / "search_history")))

    # ---- 口令门 / 首次引导 ----
    monkeypatch.setattr(config, "INTELNEXUS_ACCESS_PASSWORD", "")

    # ---- 调度器：默认未运行（--no-scheduler）；用例可用 sched 夹具换入替身 ----
    monkeypatch.setattr(scheduler_registry, "_scheduler", None)
    scheduler_registry.set_model_status(None, False, "")

    # ---- 网络 / 重型缓存：全部打桩 ----
    # DNS 桩只替换 url_guard 模块里的 socket 引用（它用的是全局 socket 模块），
    # 不动全局 getaddrinfo——否则页面里其它真实 HTTP 调用（urllib3 传 4 个参数）会被打坏。
    monkeypatch.setattr(url_guard, "socket",
                        SimpleNamespace(**{**vars(socket), "getaddrinfo": _fake_getaddrinfo}))
    monkeypatch.setattr(_caches, "warm_ui_caches", lambda: None)
    monkeypatch.setattr(_caches, "cached_model_choices", _StubCallable(lambda: ["stub-model"]))
    monkeypatch.setattr(_caches, "cached_tor_state", _StubCallable(lambda: (None, False)))
    monkeypatch.setattr(_caches, "cached_system_proxy", _StubCallable(lambda: ""))
    monkeypatch.setattr(_caches, "cached_registry",
                        _StubCallable(lambda news_api_key=None: _StubRegistry()))
    # 这两处绕过缓存层直接取模型列表（内含 Ollama HTTP 探测），同样打桩保证不触网
    import intelnexus.ui.briefing_runner as briefing_runner
    import intelnexus.ui.model_setup_wizard as model_setup_wizard
    monkeypatch.setattr(briefing_runner, "get_model_choices", lambda: ["stub-model"])
    monkeypatch.setattr(model_setup_wizard, "get_model_choices", lambda: ["stub-model"])
    monkeypatch.setattr(analysis, "warm_up_models", lambda *a, **k: None)
    # 试抓预览 / CSS 自动探测：默认桩成功（测试进程不发任何网络请求）
    import intelnexus.ui.briefing_viewer as bv
    monkeypatch.setattr(
        bv, "_preview_user_source",
        lambda cfg, query="": {
            "success": True, "message": "抓取成功（3 条）",
            "items": [{"title": f"样例 {i}", "url": f"https://example.com/{i}",
                       "description": ""} for i in (1, 2, 3)],
        })
    monkeypatch.setattr(
        bv, "_detect_css_selectors",
        lambda url, query="": {
            "success": True, "message": "探测到 1 个候选选择器",
            "candidates": [{"selector": "article.item", "title_selector": "a",
                            "link_selector": "a", "count": 4,
                            "samples": [{"title": "样例", "url": "https://example.com/1"}]}],
        })
    return stores


@pytest.fixture
def sched(monkeypatch):
    """换入调度器替身（方法面与真实 AIBriefingScheduler 一致）。"""
    def _install(jobs=()):
        stub = _StubScheduler(jobs)
        monkeypatch.setattr(scheduler_registry, "_scheduler", stub)
        return stub
    return _install


@pytest.fixture
def active_health_names(monkeypatch):
    """健康分区的注册表白名单：让源名可控，不依赖真实注册表。"""
    names = list(HEALTH_NAMES)
    monkeypatch.setattr(hd, "_active_source_names", lambda: list(names))
    return names


# ---------------------------------------------------------------------------
# AppTest 工具
# ---------------------------------------------------------------------------

def _exceptions(at):
    return [f"{e.value}\n{e.stack_trace[-800:] if e.stack_trace else ''}" for e in at.exception]


def _has(seq, key):
    return any(getattr(e, "key", None) == key for e in seq)


def _has_expander(at, label):
    return any(e.label == label for e in at.expander)


def _click(at, key):
    at.button(key=key).click().run()
    assert not at.exception, _exceptions(at)


def _submit(at, key):
    """点击 st.form 内的 form_submit_button；提交值随本次点击一次性打包。"""
    at.form_submit_button(key=key).click().run()
    assert not at.exception, _exceptions(at)


def _preview(at):
    """点「试抓 3 条预览」（env 夹具已桩成功），满足保存前的试抓门禁。"""
    _click(at, "bf_preview_source_btn")


def _wait_for(pred, timeout=5.0):
    """后台线程里的调用（立即推送）最终一致：轮询到谓词为真为止。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return pred()


def _text(at):
    parts = []
    for group in (at.markdown, at.caption, at.text, at.info, at.success, at.warning, at.error):
        parts.extend(e.value for e in group)
    return "\n".join(parts)


def _alert(at, kind, fragment):
    return [e.value for e in getattr(at, kind) if fragment in e.value]


def _metric(at, label):
    return next(m for m in at.metric if m.label == label).value


def _src_rows(at):
    """数据源列表的行 → [(第 1 行 名称+标签, 第 2 行 元信息)]，按渲染顺序。

    两行式行的每一行是相邻的两个 st.markdown（第 2 行以 .bf-src-line2 包裹）。
    """
    vals = [e.value for e in at.markdown]
    return [(v, vals[i + 1]) for i, v in enumerate(vals[:-1])
            if 'class="bf-src-tags"' in v]


def open_app():
    at = AppTest.from_file(str(REPO / "ui.py"), default_timeout=120)
    at.session_state["onboarding_completed"] = True  # 跳过首次引导向导，直达主界面
    at.run()
    assert not at.exception, _exceptions(at)
    return at


def open_tab(at, key):
    """简报中心 → 打开「设置」开关 → 选中分区。"""
    at.radio(key="main_nav_radio").set_value(main_tabs.TAB_BRIEFING).run()
    if not _has(at.radio, "bf_settings_tab_radio"):
        at.toggle(key="bf_settings_toggle").set_value(True).run()
    at.radio(key="bf_settings_tab_radio").set_value(TAB_LABELS[key]).run()
    assert not at.exception, _exceptions(at)
    assert at.session_state["bf_active_tab"] == key
    return at


def _open(key, stores=None):
    return open_tab(open_app(), key)


def _open_add(at):
    """打开「添加数据源」弹窗（单条添加页签）。"""
    _click(at, "bf_open_add_dialog")
    assert _has(at.text_input, "bf_source_name_input"), "添加弹窗未渲染"
    return at


def _open_opml(at):
    """打开「添加数据源」弹窗并切到批量导入 OPML 页签。"""
    _click(at, "bf_open_opml_dialog")
    assert _has(at.file_uploader, "bf_opml_uploader"), "OPML 弹窗未渲染"
    return at


def _ok(url, latency=120, message="RSS 源可用"):
    return {"success": True, "latency_ms": latency, "message": message}


def _fail(url=None, latency=0, message="响应状态码 503"):
    return {"success": False, "latency_ms": latency, "message": message}


# ===========================================================================
# 导航 / 容器
# ===========================================================================

class TestNavigation:

    def test_settings_hidden_by_default(self):
        at = open_app()
        at.radio(key="main_nav_radio").set_value(main_tabs.TAB_BRIEFING).run()
        assert not at.exception, _exceptions(at)
        assert at.toggle(key="bf_settings_toggle").value is False
        assert not _has(at.radio, "bf_settings_tab_radio")
        assert T("data_source_management") not in _text(at)

    def test_toggle_shows_five_tabs_in_order_defaulting_to_sources(self):
        at = open_app()
        at.radio(key="main_nav_radio").set_value(main_tabs.TAB_BRIEFING).run()
        at.toggle(key="bf_settings_toggle").set_value(True).run()
        radio = at.radio(key="bf_settings_tab_radio")
        assert list(radio.options) == [T(k) for k in TAB_LABEL_KEYS.values()]
        assert radio.value == TAB_LABELS["sources"]
        assert at.session_state["bf_active_tab"] == "sources"

    @pytest.mark.parametrize("key", list(TAB_LABELS))
    def test_each_tab_renders_its_own_title_without_exception(self, key, active_health_names):
        at = _open(key)
        titles = "".join(m.value for m in at.markdown if "bf-label__title" in m.value)
        assert T(TAB_LABEL_KEYS[key]) in titles
        assert at.session_state["bf_active_tab"] == key

    def test_tab_selection_survives_main_tab_switch(self, active_health_names):
        at = _open("health")
        at.radio(key="main_nav_radio").set_value(main_tabs.TAB_HOME).run()
        at.radio(key="main_nav_radio").set_value(main_tabs.TAB_BRIEFING).run()
        assert at.radio(key="bf_settings_tab_radio").value == TAB_LABELS["health"]
        assert at.session_state["bf_active_tab"] == "health"


# ===========================================================================
# ① 数据源管理
# ===========================================================================

class TestSourcesTab:

    def test_empty_state_hint_and_no_manage_section(self, monkeypatch):
        """没有任何数据源（预置源与自建源都为空）时显示空态与引导，不出搜索框。"""
        monkeypatch.setattr(src_store, "list_source_records", lambda: [])
        at = _open("sources")
        assert T("no_sources") in _text(at)
        assert not _has(at.text_input, "bf_src_search")

    def test_add_requires_all_fields(self, env):
        at = _open_add(_open("sources"))
        _click(at, "bf_add_source_btn")
        assert _alert(at, "warning", T("fill_fields"))
        assert env.all_sources() == []
        at.text_input(key="bf_source_name_input").input("只有名字")
        _click(at, "bf_add_source_btn")
        assert _alert(at, "warning", T("fill_fields"))
        assert env.all_sources() == []

    def test_add_rejects_unsafe_url(self, env):
        from intelnexus.core.security.url_guard import validate_external_url

        at = _open_add(_open("sources"))
        at.text_input(key="bf_source_name_input").input("内网源")
        at.text_input(key="bf_source_url_input").input("http://127.0.0.1/rss")
        _click(at, "bf_add_source_btn")
        _, reason = validate_external_url("http://127.0.0.1/rss")
        assert _alert(at, "error", T(f"sec_url_{reason}"))
        assert env.all_sources() == []

    def test_add_rss_source_success_and_persisted(self, env):
        at = _open_add(_open("sources"))
        at.text_input(key="bf_source_name_input").input("测试RSS")
        at.text_input(key="bf_source_url_input").input(RSS_URL)
        _preview(at)
        _click(at, "bf_add_source_btn")
        data = env.read(env.sources)
        # 表单默认只勾「参与情报搜索」→ 落 custom_sources（registry 只读这段），不归属关注点
        assert data["subscription_sources"] == []
        recs = data["custom_sources"]
        assert len(recs) == 1
        rec = recs[0]
        assert rec["name"] == "测试RSS" and rec["url"] == RSS_URL
        assert rec["fetch_type"] == "rss" and rec["enabled"] is True
        assert rec["purposes"] == ["search"]
        assert rec["category"] == "custom"
        # rerun 后列表出现，空态提示消失
        assert "**测试RSS**" in _text(at)
        assert T("no_sources") not in _text(at)
        assert _has(at.text_input, "bf_src_search")

    def test_add_rss_briefing_only_lands_in_subscription_sources(self, env):
        at = _open_add(_open("sources"))
        at.checkbox(key="bf_source_purpose_search").set_value(False).run()
        at.checkbox(key="bf_source_purpose_briefing").set_value(True).run()
        at.selectbox(key="bf_source_category_selector").select(OTHER_CAT).run()
        at.text_input(key="bf_source_name_input").input("仅简报RSS")
        at.text_input(key="bf_source_url_input").input(RSS_URL)
        _preview(at)
        _click(at, "bf_add_source_btn")
        data = env.read(env.sources)
        assert data["custom_sources"] == []
        rec = data["subscription_sources"][0]
        assert rec["name"] == "仅简报RSS" and rec["purposes"] == ["briefing"]
        assert rec["category"] == OTHER_CAT

    def test_briefing_source_requires_explicit_category(self, env):
        at = _open_add(_open("sources"))
        # 默认只勾检索 → 不出现关注点下拉
        assert not _has(at.selectbox, "bf_source_category_selector")
        at.checkbox(key="bf_source_purpose_briefing").set_value(True).run()
        assert _has(at.selectbox, "bf_source_category_selector")
        at.text_input(key="bf_source_name_input").input("简报源")
        at.text_input(key="bf_source_url_input").input(RSS_URL)
        _click(at, "bf_add_source_btn")
        assert _alert(at, "error", T("source_category_required"))
        assert env.all_sources() == []
        at.selectbox(key="bf_source_category_selector").select(OTHER_CAT).run()
        _preview(at)
        _click(at, "bf_add_source_btn")
        rec = env.read(env.sources)["custom_sources"][0]
        assert rec["category"] == OTHER_CAT
        assert sorted(rec["purposes"]) == ["briefing", "search"]

    def test_add_web_template_requires_query_placeholder(self, env):
        at = _open_add(_open("sources"))
        at.selectbox(key="bf_source_type_selector").select("web_engine")
        at.text_input(key="bf_source_name_input").input("无占位模板")
        at.text_input(key="bf_source_url_input").input("https://example.com/")
        _click(at, "bf_add_source_btn")
        assert _alert(at, "error", T("source_query_required"))
        assert env.all_sources() == []

    def test_add_web_source_lands_in_custom_sources(self, env):
        at = _open_add(_open("sources"))
        at.selectbox(key="bf_source_type_selector").select("web_engine")
        at.text_input(key="bf_source_name_input").input("门户")
        at.text_input(key="bf_source_url_input").input("https://example.com/search?q={query}")
        _preview(at)
        _click(at, "bf_add_source_btn")
        data = env.read(env.sources)
        assert data["subscription_sources"] == []
        rec = data["custom_sources"][0]
        assert rec["name"] == "门户" and rec["fetch_type"] == "web_engine"
        assert rec["category"] == "custom"
        assert rec["purposes"] == ["search"]

    def test_add_duplicate_url_variant_fails(self, env):
        env.seed_sources(_source("已有", RSS_URL))
        at = _open_add(_open("sources"))
        at.text_input(key="bf_source_name_input").input("重复")
        at.text_input(key="bf_source_url_input").input("https://EXAMPLE.com/feed.xml/")
        _preview(at)
        _click(at, "bf_add_source_btn")
        assert _alert(at, "error", T("source_add_failed"))
        assert [s["name"] for s in env.all_sources()] == ["已有"]

    def test_web_and_onion_hide_briefing_checkbox(self, env):
        """能力矩阵：只有 RSS 可勾「简报」，网页模板/洋葱源固定仅检索。"""
        at = _open_add(_open("sources"))
        assert _has(at.checkbox, "bf_source_purpose_briefing")  # 默认 RSS 可见
        at.selectbox(key="bf_source_type_selector").select("web_engine").run()
        assert not _has(at.checkbox, "bf_source_purpose_briefing")
        assert T("source_search_only_purpose_note") in _text(at)
        at.selectbox(key="bf_source_type_selector").select("onion").run()
        assert not _has(at.checkbox, "bf_source_purpose_briefing")
        assert T("source_search_only_purpose_note") in _text(at)

    def test_add_site_scoped_domain_source(self, env):
        """用户填「显示名 + 域名」即可加站内检索源：自动归一域名、只用于检索。"""
        at = _open_add(_open("sources"))
        at.selectbox(key="bf_source_type_selector").select("site_scoped")
        at.text_input(key="bf_source_name_input").input("知乎")
        at.text_input(key="bf_source_url_input").input("https://www.zhihu.com/question/1")
        _click(at, "bf_add_source_btn")
        assert not at.exception, _exceptions(at)
        rec = env.read(env.sources)["custom_sources"][0]
        assert rec["name"] == "知乎"
        assert rec["url"] == "https://zhihu.com"
        assert rec["fetch_type"] == "site_scoped"
        assert rec["site_domain"] == "zhihu.com"
        assert rec["purposes"] == ["search"]
        # 列表出现新源并标出类型，用途勾选框隐藏（固定检索）
        assert "**知乎**" in _text(at)
        assert T("src_type_short_site_scoped") in _text(at)
        assert not _has(at.checkbox, "bf_source_purpose_briefing")
        # 重复域名（不同写法）被拒：弹窗已在保存后关闭，重新打开再填
        _open_add(at)
        at.selectbox(key="bf_source_type_selector").select("site_scoped").run()
        at.text_input(key="bf_source_name_input").input("知乎二号")
        at.text_input(key="bf_source_url_input").input("www.zhihu.com")
        _click(at, "bf_add_source_btn")
        assert _alert(at, "error", T("source_domain_add_failed"))
        assert len(env.all_sources()) == 1

    def test_add_site_scoped_rejects_invalid_domain(self, env):
        at = _open_add(_open("sources"))
        at.selectbox(key="bf_source_type_selector").select("site_scoped")
        at.text_input(key="bf_source_name_input").input("坏域名")
        at.text_input(key="bf_source_url_input").input("不是域名")
        _click(at, "bf_add_source_btn")
        assert _alert(at, "error", T("source_domain_invalid"))
        assert env.all_sources() == []

    def test_add_json_api_source(self, env, monkeypatch):
        """用户填「URL 模板 + 字段路径」即可加 JSON 接口源：默认标题/链接字段、只用于检索。"""
        from intelnexus.core.security import url_guard
        monkeypatch.setattr(url_guard, "validate_external_url",
                            lambda url, **kw: (True, "ok"))
        at = _open_add(_open("sources"))
        at.selectbox(key="bf_source_type_selector").select("json_api").run()
        at.text_input(key="bf_source_name_input").input("演练接口")
        at.text_input(key="bf_source_url_input").input(
            "https://api.example.com/search?q={query}")
        at.text_input(key="bf_source_json_items").input("data.items")
        at.text_input(key="bf_source_json_url_field").input("link")
        at.text_input(key="bf_source_json_summary").input("summary")
        at.text_input(key="bf_source_json_date").input("published_at")
        _preview(at)
        _click(at, "bf_add_source_btn")
        assert not at.exception, _exceptions(at)
        rec = env.read(env.sources)["custom_sources"][0]
        assert rec["name"] == "演练接口"
        assert rec["fetch_type"] == "json_api"
        assert rec["purposes"] == ["search"]
        assert rec["json_items"] == "data.items"
        assert rec["json_url"] == "link"
        assert rec["json_summary"] == "summary"
        assert rec["json_date"] == "published_at"
        assert rec["json_title"] == "title"          # 默认值
        assert "json_token" not in rec
        # 列表出现新源并标出类型，用途勾选框隐藏（固定检索）
        assert "**演练接口**" in _text(at)
        assert T("src_type_short_json_api") in _text(at)
        assert not _has(at.checkbox, "bf_source_purpose_briefing")

    def test_add_json_api_requires_query_placeholder(self, env, monkeypatch):
        from intelnexus.core.security import url_guard
        monkeypatch.setattr(url_guard, "validate_external_url",
                            lambda url, **kw: (True, "ok"))
        at = _open_add(_open("sources"))
        at.selectbox(key="bf_source_type_selector").select("json_api").run()
        at.text_input(key="bf_source_name_input").input("缺占位符")
        at.text_input(key="bf_source_url_input").input("https://api.example.com/search")
        _click(at, "bf_add_source_btn")
        assert _alert(at, "error", T("source_json_query_required"))
        assert env.all_sources() == []

    def test_add_requires_preview_before_save(self, env):
        """必过试抓才保存：只填表单不点预览，保存被拒。"""
        at = _open_add(_open("sources"))
        at.text_input(key="bf_source_name_input").input("未预览")
        at.text_input(key="bf_source_url_input").input(RSS_URL)
        _click(at, "bf_add_source_btn")
        assert _alert(at, "error", T("source_preview_required"))
        assert env.all_sources() == []

    def test_add_css_list_source_with_detect_and_preview(self, env):
        """CSS 列表源：自动探测 → 使用候选 → 试抓预览 → 保存落库。"""
        at = _open_add(_open("sources"))
        at.selectbox(key="bf_source_type_selector").select("css_list").run()
        at.text_input(key="bf_source_name_input").input("新闻列表")
        at.text_input(key="bf_source_url_input").input("https://example.com/list")
        _click(at, "bf_detect_css_btn")
        assert _has(at.checkbox, "bf_source_css_use_candidate")
        _preview(at)
        _click(at, "bf_add_source_btn")
        rec = env.read(env.sources)["custom_sources"][0]
        assert rec["name"] == "新闻列表"
        assert rec["fetch_type"] == "css_list"
        assert rec["css_item"] == "article.item"
        assert rec["purposes"] == ["search"]
        assert T("src_type_short_css_list") in _text(at)
        assert not _has(at.checkbox, "bf_source_purpose_briefing")

    def test_template_prefills_form_then_preview_and_save(self, env):
        """示例模板只预填表单字段：不直接落库，仍要走试抓预览 → 添加。"""
        at = _open_add(_open("sources"))
        assert env.read(env.sources)["custom_sources"] == []
        at.selectbox(key="bf_source_template_pick").select(3).run()   # GitHub 仓库搜索
        assert not at.exception, _exceptions(at)
        assert env.read(env.sources)["custom_sources"] == []
        assert at.text_input(key="bf_source_name_input").value == "GitHub 仓库"
        assert at.text_input(key="bf_source_url_input").value.startswith(
            "https://api.github.com/search/repositories?q={query}")
        assert at.selectbox(key="bf_source_type_selector").value == "json_api"
        assert at.text_input(key="bf_source_json_items").value == "items"
        assert at.text_input(key="bf_source_json_url_field").value == "html_url"
        # 未试抓直接保存 → 被门禁拦下，不落库
        _click(at, "bf_add_source_btn")
        assert env.read(env.sources)["custom_sources"] == []
        _preview(at)
        _click(at, "bf_add_source_btn")
        recs = env.read(env.sources)["custom_sources"]
        assert len(recs) == 1
        assert recs[0]["fetch_type"] == "json_api"
        assert recs[0]["json_items"] == "items" and recs[0]["json_url"] == "html_url"
        assert "**GitHub 仓库**" in _text(at)

    def test_search_filters_by_name_and_url(self, env):
        env.seed_sources(
            _source("Alpha", "https://alpha.example.com/rss"),
            _source("Beta", "https://beta.example.com/rss"),
        )
        at = _open("sources")
        assert "**Alpha**" in _text(at) and "**Beta**" in _text(at)
        at.text_input(key="bf_src_search").input("alpha").run()
        assert "**Alpha**" in _text(at) and "**Beta**" not in _text(at)
        at.text_input(key="bf_src_search").input("BETA.example").run()
        assert "**Beta**" in _text(at) and "**Alpha**" not in _text(at)
        at.text_input(key="bf_src_search").input("zzz-无匹配").run()
        assert "**Alpha**" not in _text(at) and "**Beta**" not in _text(at)

    def test_toggle_enables_and_disables(self, env):
        env.seed_sources(_source("Alpha", RSS_URL))
        at = _open("sources")
        at.toggle(key="bf_toggle_src_alpha").set_value(False).run()
        assert env.all_sources()[0]["enabled"] is False
        at.toggle(key="bf_toggle_src_alpha").set_value(True).run()
        assert env.all_sources()[0]["enabled"] is True

    @pytest.mark.parametrize("result,kind", [
        (_ok(RSS_URL, 88), "success"), (_fail(RSS_URL, message="响应状态码 503"), "error"),
    ])
    def test_single_source_test_button(self, env, monkeypatch, result, kind):
        seen = []

        def _stub(url, fetch_type="web_engine", timeout=10):
            seen.append((url, fetch_type))
            return result

        monkeypatch.setattr(src_store, "test_source", _stub)
        env.seed_sources(_source("Alpha", RSS_URL))
        at = _open("sources")
        _click(at, "bf_test_src_alpha")
        assert seen == [(RSS_URL, "rss")]
        assert _alert(at, kind, result["message"])

    def test_batch_test_writes_health_only_for_exercised_registry_sources(
            self, env, monkeypatch):
        # 注册表只含 Alpha 与预置 Web；Beta 不在注册表内
        monkeypatch.setattr("intelnexus.core.search.registry.get_registry",
                            lambda **kwargs: _StubRegistry(_StubSource("Alpha"),
                                                           _StubSource("Web")))
        preset_ids = {r["id"] for r in src_store.list_source_records()
                      if r.get("origin") == "preset"}
        assert preset_ids, "预置源应已播种"

        def _stub(rec, timeout=8):
            if rec.get("origin") == "preset":
                # 预置源探针只做前置条件检查：自述没走检索路径
                return {**_ok(rec.get("name"), 20, "内置源可用"), "exercised_search": False}
            if rec.get("url") == RSS_URL:
                return {**_ok(RSS_URL, 150), "exercised_search": True}
            return {**_fail(rec.get("url"), message="连接失败，请检查 URL 或代理配置"),
                    "exercised_search": True}

        monkeypatch.setattr(src_store, "test_source_record", _stub)
        env.seed_sources(_source("Alpha", RSS_URL), _source("Beta", "https://beta.example.com/rss"))
        at = _open("sources")
        _click(at, "bf_src_batch_test")
        rows = at.session_state["bf_src_batch_results"]
        assert [(r["name"], r["success"], r["latency_ms"]) for r in rows[:2]] == [
            ("Alpha", True, 150), ("Beta", False, 0)]
        assert {r["name"] for r in rows[2:]} == {
            r["name"] for r in src_store.list_source_records()
            if r.get("origin") == "preset"}
        assert at.session_state["bf_src_batch_running"] is False
        text = _text(at)
        assert "Alpha — " + T("source_ok") in text
        assert "Beta — " + T("source_fail") in text
        # 只有「注册表内 + 走了检索路径」的结论才写健康表：Alpha 记一次成功；
        # 预置 Web 虽在注册表内且测试成功，但没走检索路径，不落盘；
        # Beta 走了检索路径但不在注册表内，也不落盘
        alpha = health.get_health("Alpha")
        assert alpha.success_count == 1 and alpha.fail_count == 0 and alpha.status == "healthy"
        web = health.get_health("Web")
        assert web.success_count == 0 and web.fail_count == 0
        beta = health.get_health("Beta")
        assert beta.success_count == 0 and beta.fail_count == 0

    def test_edit_source_prefilled_and_saved(self, env):
        env.seed_sources(_source("Alpha", RSS_URL))
        at = _open("sources")
        _click(at, "bf_edit_src_alpha")
        assert at.text_input(key="bf_edit_name_src_alpha").value == "Alpha"
        assert at.text_input(key="bf_edit_url_src_alpha").value == RSS_URL
        at.text_input(key="bf_edit_name_src_alpha").input("Alpha-改名")
        at.selectbox(key="bf_edit_cat_src_alpha").select(OTHER_CAT)
        _click(at, "bf_save_src_alpha")
        rec = env.all_sources()[0]
        assert rec["name"] == "Alpha-改名" and rec["category"] == OTHER_CAT
        assert not _has(at.button, "bf_save_src_alpha")  # 表单已关闭

    def test_edit_source_rejects_unsafe_url_and_keeps_form(self, env):
        env.seed_sources(_source("Alpha", RSS_URL))
        at = _open("sources")
        _click(at, "bf_edit_src_alpha")
        at.text_input(key="bf_edit_name_src_alpha").input("Alpha-改名")
        at.text_input(key="bf_edit_url_src_alpha").input("http://192.168.1.5/x")
        _click(at, "bf_save_src_alpha")
        assert _alert(at, "error", T("sec_url_rejected"))
        assert env.all_sources()[0]["name"] == "Alpha"
        assert _has(at.button, "bf_save_src_alpha")  # 表单保留

    def test_edit_source_cancel_leaves_unchanged(self, env):
        env.seed_sources(_source("Alpha", RSS_URL))
        at = _open("sources")
        _click(at, "bf_edit_src_alpha")
        at.text_input(key="bf_edit_name_src_alpha").input("不该保存")
        _click(at, "bf_cancel_src_alpha")
        assert env.all_sources()[0]["name"] == "Alpha"
        assert not _has(at.button, "bf_save_src_alpha")

    def test_edit_dialog_shows_meta_header(self, env):
        """编辑弹窗头部给出来源身份（来源 · 上次测试），类型由类型选择器显式展示。"""
        env.seed_sources(_source("Alpha", RSS_URL))
        at = _open("sources")
        _click(at, "bf_edit_src_alpha")
        cap = "\n".join(e.value for e in at.caption)
        assert T("source_origin_user") in cap
        assert T("source_never_tested") in cap
        assert at.selectbox(key="bf_edit_type_src_alpha").value == "rss"

    def test_edit_dialog_type_switch_updates_fetch_type(self, env):
        """编辑弹窗可选数据源类型：RSS → 网页搜索模板，保存后 fetch_type 跟随变化。"""
        env.seed_sources(_source("Alpha", RSS_URL))
        at = _open("sources")
        _click(at, "bf_edit_src_alpha")
        assert at.selectbox(key="bf_edit_type_src_alpha").value == "rss"
        assert _has(at.button, "bf_edit_preview_src_alpha")  # RSS 可试抓
        at.selectbox(key="bf_edit_type_src_alpha").select("web_engine").run()
        assert not at.exception, _exceptions(at)
        assert at.text_input(key="bf_edit_url_src_alpha").value == RSS_URL
        # 网页搜索模板只支持检索：简报复选框消失，URL 需带 {query} 才能保存
        assert not _has(at.checkbox, "bf_edit_brief_src_alpha")
        at.text_input(key="bf_edit_url_src_alpha").input(
            "https://example.com/search?q={query}")
        _click(at, "bf_save_src_alpha")
        rec = env.all_sources()[0]
        assert rec["fetch_type"] == "web_engine"
        assert rec["type"] == "web_engine"
        assert rec["url"] == "https://example.com/search?q={query}"
        assert rec["purposes"] == ["search"]

    def test_edit_dialog_preset_type_locked(self, env):
        """预置源的类型字段只读展示，不能切换。"""
        at = _open("sources")
        _click(at, "bf_edit_preset_web")
        ti = at.text_input(key="bf_edit_type_preset_web")
        assert getattr(ti, "disabled", True) is True
        assert not _has(at.selectbox, "bf_edit_type_preset_web")

    def test_edit_dialog_preview_button(self, env):
        """编辑弹窗支持试抓预览：打桩成功时显示成功提示与 3 条样例。"""
        env.seed_sources(_source("Alpha", RSS_URL))
        at = _open("sources")
        _click(at, "bf_edit_src_alpha")
        assert _has(at.button, "bf_edit_preview_src_alpha")
        _click(at, "bf_edit_preview_src_alpha")
        assert _alert(at, "success", T("source_preview_ok").format(count=3))
        text = _text(at)
        assert "样例 1" in text and "https://example.com/1" in text

    def test_edit_clears_stale_add_dialog_flag(self, env):
        """回归：点 X 关掉「添加数据源」后标记残留，再点「编辑」必须只弹编辑窗。

        旧实现两个弹窗是并列 if，标记同时为真时同一脚本运行里先弹添加、再弹编辑，
        Streamlit 抛 StreamlitInvalidLayoutContextError（Only one dialog is allowed），
        编辑窗不出现，用户只看到「添加数据源」。
        """
        env.seed_sources(_source("Alpha", RSS_URL))
        at = _open("sources")
        _open_add(at)
        assert at.session_state["bf_show_add_dialog"] is True
        # 模拟用户点弹窗右上角 X 关闭（前端关闭，标记残留在会话里）
        _click(at, "bf_edit_src_alpha")
        assert at.session_state["bf_show_add_dialog"] is False
        assert at.session_state["bf_editing_source_id"] == "src_alpha"
        assert at.text_input(key="bf_edit_name_src_alpha").value == "Alpha"
        assert not _has(at.text_input, "bf_source_name_input")  # 添加表单没有同时渲染

    def test_stale_add_flag_never_blocks_edit_even_if_set(self, env):
        """即使两个标记被同时置真（外部残留），渲染层也必须只开一个弹窗。"""
        env.seed_sources(_source("Alpha", RSS_URL))
        at = _open("sources")
        at.session_state["bf_show_add_dialog"] = True
        at.session_state["bf_editing_source_id"] = "src_alpha"
        at.run()
        assert not at.exception, _exceptions(at)
        assert _has(at.text_input, "bf_edit_name_src_alpha")
        assert not _has(at.text_input, "bf_source_name_input")

    def test_open_add_clears_stale_edit_flag(self, env):
        """反向互斥：编辑标记残留时点「添加数据源」，只弹添加窗。"""
        env.seed_sources(_source("Alpha", RSS_URL))
        at = _open("sources")
        at.session_state["bf_editing_source_id"] = "src_alpha"
        _click(at, "bf_open_add_dialog")
        assert "bf_editing_source_id" not in at.session_state
        assert _has(at.text_input, "bf_source_name_input")
        assert not _has(at.text_input, "bf_edit_name_src_alpha")

    def test_purpose_badge_and_filter(self, env):
        src_store.add_source("rss", "仅简报源", RSS_URL, OTHER_CAT, purposes=["briefing"])
        src_store.add_source("web", "检索源", "https://example.com/search?q={query}",
                             OTHER_CAT, purposes=["search"])
        at = _open("sources")
        text = _text(at)
        assert T("purpose_badge_briefing") in text and T("purpose_badge_search") in text
        at.selectbox(key="bf_src_purpose_filter").select(T("purpose_filter_search")).run()
        text = _text(at)
        assert "**检索源**" in text and "**仅简报源**" not in text
        at.selectbox(key="bf_src_purpose_filter").select(T("purpose_filter_briefing")).run()
        text = _text(at)
        assert "**仅简报源**" in text and "**检索源**" not in text

    def test_edit_purpose_switches_bucket_keeping_id(self, env):
        env.seed_sources(_source("Alpha", RSS_URL))
        at = _open("sources")
        _click(at, "bf_edit_src_alpha")
        at.checkbox(key="bf_edit_search_src_alpha").set_value(True).run()
        _click(at, "bf_save_src_alpha")
        data = env.read(env.sources)
        assert data["subscription_sources"] == []
        rec = data["custom_sources"][0]
        assert rec["id"] == "src_alpha"
        assert sorted(rec["purposes"]) == ["briefing", "search"]

    def test_delete_requires_confirmation_and_cancel_keeps(self, env):
        env.seed_sources(_source("Alpha", RSS_URL))
        at = _open("sources")
        _click(at, f"delbtn_src_{SRC_KEY}")       # 面板在 id 前再加一层 src_ 前缀
        assert _has(at.button, f"delyes_src_{SRC_KEY}") and _has(at.button, f"delno_src_{SRC_KEY}")
        _click(at, f"delno_src_{SRC_KEY}")
        assert [s["name"] for s in env.all_sources()] == ["Alpha"]
        assert _has(at.button, f"delbtn_src_{SRC_KEY}")

    def test_delete_confirmed_removes_source(self, env):
        env.seed_sources(_source("Alpha", RSS_URL), _source("Beta", "https://beta.example.com/rss"))
        at = _open("sources")
        _click(at, f"delbtn_src_{SRC_KEY}")
        _click(at, f"delyes_src_{SRC_KEY}")
        assert [s["name"] for s in env.all_sources()] == ["Beta"]
        assert "**Alpha**" not in _text(at)

    def test_opml_dialog_previews_before_import_and_defaults_to_search(self, env):
        """OPML 上传后先解析预览：默认用途仅检索（无关注点下拉），可切到简报。"""
        at = _open_opml(_open("sources"))
        assert not _has(at.button, "bf_opml_import_btn")
        at.file_uploader(key="bf_opml_uploader").set_value(
            ("feeds.opml", OPML.encode("utf-8"), "text/xml")).run()
        assert not at.exception, _exceptions(at)
        assert _has(at.radio, "bf_opml_purpose")       # 选用途在预览之后
        assert not _has(at.selectbox, "bf_opml_category")
        assert _has(at.button, "bf_opml_import_btn")
        assert T("opml_preview_summary").format(
            total=2, ok=2, dup=0, invalid=0) in _text(at)
        # 切到简报用途 → 出现关注点下拉（必选）
        at.radio(key="bf_opml_purpose").set_value("briefing").run()
        assert _has(at.selectbox, "bf_opml_category")

    def test_opml_import_success_persists(self, env):
        at = _open_opml(_open("sources"))
        at.file_uploader(key="bf_opml_uploader").set_value(
            ("feeds.opml", OPML.encode("utf-8"), "text/xml")).run()
        at.radio(key="bf_opml_purpose").set_value("briefing").run()
        at.selectbox(key="bf_opml_category").select(OTHER_CAT).run()
        _click(at, "bf_opml_import_btn")
        recs = env.read(env.sources)["subscription_sources"]
        assert [r["name"] for r in recs] == ["Feed One", "Feed Two"]
        assert all(r["category"] == OTHER_CAT for r in recs)
        assert _alert(at, "success",
                      T("opml_import_result").format(ok=2, dup=0, invalid=0))
        assert not _has(at.button, "bf_opml_import_btn")     # 导入后弹窗关闭

    def test_opml_import_defaults_to_search_and_flags_duplicates(self, env):
        """默认仅检索 → 落自建检索源；同文件重传全部判重，不出现确认按钮。"""
        at = _open_opml(_open("sources"))
        at.file_uploader(key="bf_opml_uploader").set_value(
            ("feeds.opml", OPML.encode("utf-8"), "text/xml")).run()
        _click(at, "bf_opml_import_btn")
        recs = env.read(env.sources)["custom_sources"]
        assert [r["name"] for r in recs] == ["Feed One", "Feed Two"]
        assert all(r["purposes"] == ["search"] and r["category"] == "custom"
                   for r in recs)
        assert len(env.all_sources()) == 2
        _open_opml(at)
        at.file_uploader(key="bf_opml_uploader").set_value(
            ("feeds.opml", OPML.encode("utf-8"), "text/xml")).run()
        assert not _has(at.button, "bf_opml_import_btn")
        assert T("opml_nothing_to_import") in _text(at)
        assert T("opml_preview_summary").format(
            total=2, ok=0, dup=2, invalid=0) in _text(at)
        assert len(env.all_sources()) == 2

    def test_opml_preview_counts_invalid_entries(self, env):
        """OPML 里混入非法链接：预览标无效并给出原因，合法条目仍可导入。"""
        bad = OPML.replace("https://two.example.com/rss", "ftp://two.example.com/rss")
        at = _open_opml(_open("sources"))
        at.file_uploader(key="bf_opml_uploader").set_value(
            ("feeds.opml", bad.encode("utf-8"), "text/xml")).run()
        assert T("opml_preview_summary").format(
            total=2, ok=1, dup=0, invalid=1) in _text(at)
        assert T("opml_import_confirm").format(n=1) in _text(at) or (
            at.button(key="bf_opml_import_btn").label
            == T("opml_import_confirm").format(n=1))

    def test_opml_invalid_xml_shows_parse_error(self, env):
        at = _open_opml(_open("sources"))
        at.file_uploader(key="bf_opml_uploader").set_value(
            ("bad.opml", b"<<< not xml", "text/xml")).run()
        assert _alert(at, "error", T("opml_parse_failed"))
        assert not _has(at.button, "bf_opml_import_btn")
        assert env.all_sources() == []

    def test_page_survives_when_all_categories_are_disabled(self, env):
        """全部关注点都停用：选项为空但页面不得崩溃（内置源仍正常列出）。"""
        env.watch.write_text(json.dumps({cid: {"enabled": False} for cid in DEFAULT_CAT_IDS}),
                             "utf-8")
        at = _open("sources")
        assert "**网页(Web)**" in _text(at)
        open_tab(at, "watch")
        assert _has(at.button, "bf_restore_cat_" + DEFAULT_CAT_IDS[0])

    def test_add_source_shows_success_feedback(self, env):
        """成功提示必须撑过紧随其后的重绘（flash），且只显示一次。"""
        at = _open_add(_open("sources"))
        at.text_input(key="bf_source_name_input").input("测试RSS")
        at.text_input(key="bf_source_url_input").input(RSS_URL)
        _preview(at)
        _click(at, "bf_add_source_btn")
        assert _alert(at, "success", T("source_added"))
        assert "**测试RSS**" in _text(at)          # 列表已刷新
        _sid = env.read(env.sources)["custom_sources"][0]["id"]
        at.button(key=f"bf_edit_{_sid}").click().run()  # 下一次交互后提示消失
        assert not _alert(at, "success", T("source_added"))

    def test_edit_source_with_empty_fields_shows_feedback(self, env):
        env.seed_sources(_source("甲", RSS_URL, sid="src_a"))
        at = _open("sources")
        _click(at, "bf_edit_src_a")
        at.text_input(key="bf_edit_name_src_a").input("  ")
        _click(at, "bf_save_src_a")
        assert _alert(at, "warning", T("fill_fields"))
        assert env.all_sources()[0]["name"] == "甲"
        assert _has(at.button, "bf_save_src_a")    # 编辑表单保留

    def test_preset_rows_join_unified_list_with_same_controls(self, env):
        at = _open("sources")
        text = _text(at)
        # 预置源与自建源同表：默认名显示本地化标签，行内标签「预置 · 检索」
        assert "**网页(Web)**" in text and "**NVD 漏洞库**" in text
        assert T("source_origin_preset") in text
        assert T("purpose_badge_builtin_search") in text
        assert T("purpose_badge_both") not in text
        # 两行说明不再常驻页头正文，收进「系统内置通道」分区头的一句
        assert T("builtin_sources_section_note") in text
        assert _has(at.text_input, "bf_src_search")    # 有预置源即可筛选，不再空态
        assert T("no_custom_sources") in text
        # 每行同构控件：开关 / 测试 / 编辑 / 删除
        for pid in ("preset_web", "preset_nvd"):
            assert _has(at.toggle, f"bf_toggle_{pid}")
            assert _has(at.button, f"bf_test_{pid}")
            assert _has(at.button, f"bf_edit_{pid}")
            assert _has(at.button, f"delbtn_src_{pid}")
        # 没有已删除的内置源时，不渲染恢复入口（原先是一个常驻的居中大按钮）
        assert not _has(at.button, "bf_src_restore_presets")

    def test_header_is_three_bands(self, env):
        """页头三段：标题行挂「导入 OPML / 添加」、摘要行挂「仅测试异常 / 批量测试」、工具条。"""
        at = _open("sources")
        assert not at.exception, _exceptions(at)
        assert _has(at.button, "bf_open_add_dialog") and _has(at.button, "bf_open_opml_dialog")
        assert _has(at.button, "bf_src_batch_test")            # 批量测试不再独占一段
        assert _has(at.checkbox, "bf_src_test_only_abnormal")
        # 内置说明只留分区头一句：页头不再常驻两行说明，也不在两处重复
        assert _text(at).count(T("builtin_sources_section_note")) == 1

    def test_rows_are_two_line_without_divider(self, env, monkeypatch):
        """行间不再插 st.divider；预置源第二行给健康表状态，不再重复显示名、不再「未测试」。"""
        import sys

        import intelnexus.ui.briefing_viewer as bv
        callers = []
        monkeypatch.setattr(bv.st, "divider",
                            lambda *a, **k: callers.append(sys._getframe(1).f_code.co_name))
        # 注册表含 Web / NVD / HackerNews；CNVD 已停用不在其中
        monkeypatch.setattr("intelnexus.core.search.registry.get_registry",
                            lambda **kwargs: _StubRegistry(
                                _StubSource("Web"), _StubSource("NVD"),
                                _StubSource("HackerNews")))
        src_store.toggle_source("preset_nvd", True)
        src_store.toggle_source("preset_cnvd", False)
        env.seed_health(health.SourceHealth(
            source_name="Web", status="healthy", success_count=9, fail_count=1,
            last_success="2027-01-02T13:56:29"))
        # 带时间锚点才是 down：没有时间戳的失败信号读作「待复核」
        env.seed_health(health.SourceHealth(
            source_name="NVD", status="down", consecutive_failures=6, fail_count=6,
            last_attempt=datetime.now().isoformat()))
        at = _open("sources")
        assert not at.exception, _exceptions(at)
        assert "render_data_sources_panel" not in callers        # 列表里一条分隔线都没有
        rows = _src_rows(at)
        assert len(rows) == len(src_store.list_source_records())
        text = "\n".join(line2 for _, line2 in rows)

        def _line1(fragment):
            return next(l1 for l1, _ in rows if fragment in l1)

        def _line2(fragment):
            return next(l2 for l1, l2 in rows if fragment in l1)

        # 有观测的注册表源：状态 · 成功率 · 最近成功 / 从未成功 · 类别（重要的在前，
        # 主列 ~400px 截断只截得到末尾的类别）
        assert "[网页(Web)] 网页" not in text                      # 不再把显示名重复一遍
        assert "系统内置" not in text and "未测试" not in text     # 分区头已说明来源
        assert "status-dot active" in _line1("**网页(Web)**")
        web = _line2("**网页(Web)**")
        assert web.startswith('<div class=\'bf-src-line2\'><span class="bf-src-st-healthy">')
        assert T("src_meta_rate").format(rate="90%") in web
        assert T("src_meta_last_ok").format(ts="01-02 13:56") in web   # 省去年份
        assert web.endswith("网页</div>")                               # 类别排在最后
        assert "status-dot error" in _line1("**NVD 漏洞库**")
        nvd = _line2("**NVD 漏洞库**")
        assert 'class="bf-src-st-down"' in nvd
        assert T("src_meta_never_ok").format(n=6) in nvd
        # 从未观测过的注册表源：明说「尚无检索记录」，不冒充「未测试」也不假装正常
        assert T("src_meta_no_obs") in _line2("**Hacker News**")
        assert "status-dot" not in _line1("**Hacker News**")
        # 已停用且不在注册表内的预置源：没有健康统计，第二行只给「已停用 · 类别」
        # （默认就有若干停用的预置源，如 CNVD / 暗网），不再挂「未测试」
        disabled = [l2 for _, l2 in rows if T("source_status_disabled") in l2]
        assert disabled, "默认应有停用的预置源"
        for l2 in disabled:
            head = f"<div class='bf-src-line2'>{T('source_status_disabled')}"
            assert l2 == head + "</div>" or l2.startswith(head + " · "), l2
            assert not any(k in l2 for k in ("bf-src-st-", "成功率", "未测试"))

    def test_disabled_but_registered_preset_shows_both_state_and_health(self, env, monkeypatch):
        """常驻注册表的预置源（如暗网）停用后仍在管线里：第二行同时给「已停用」与健康状态。"""
        monkeypatch.setattr("intelnexus.core.search.registry.get_registry",
                            lambda **kwargs: _StubRegistry(_StubSource("Web")))
        src_store.toggle_source("preset_web", False)
        env.seed_health(health.SourceHealth(
            source_name="Web", status="healthy", success_count=3))
        at = _open("sources")
        line2 = _src_rows(at)[0][1]
        assert line2.startswith(
            f"<div class='bf-src-line2'>{T('source_status_disabled')} · "
            '<span class="bf-src-st-healthy">')

    def test_user_row_line2_has_type_category_url_and_last_test(self, env):
        env.seed_sources(_source("Alpha", RSS_URL),
                         _source("Beta", "https://example.org/b.xml", sid="src_beta"),
                         _source("Gamma", "https://example.org/c.xml", sid="src_gamma"))
        src_store.record_test_result("src_alpha", True, 88, "")
        src_store.record_test_result("src_beta", False, 0, "HTTP 403 Forbidden")
        at = _open("sources")
        assert not at.exception, _exceptions(at)
        rows = {l1: l2 for l1, l2 in _src_rows(at)}
        ok = next(l2 for l1, l2 in rows.items() if "**Alpha**" in l1)
        # 上次测试结论排在网址前面（原先网址在前，常驻列宽下结论被整个截掉）；结论着色
        assert "[RSS]" in ok
        assert ok.index("连通") < ok.index("example.com/feed.xml")    # 网址去协议头
        assert "https://" not in ok
        assert f'<span class="bf-src-st-healthy">{T("source_ok")}</span> · 88ms' in ok
        bad = next(l2 for l1, l2 in rows.items() if "**Beta**" in l1)
        assert f'<span class="bf-src-st-down">{T("source_fail")}</span> · HTTP 403 Forbidden' in bad
        never = next(l2 for l1, l2 in rows.items() if "**Gamma**" in l1)
        assert T("source_never_tested") in never and "bf-src-st-" not in never

    def test_purpose_filter_hides_presets_in_briefing_and_keeps_in_search(self, env):
        at = _open("sources")
        at.selectbox(key="bf_src_purpose_filter").select(T("purpose_filter_search")).run()
        assert "**网页(Web)**" in _text(at) and "**NVD 漏洞库**" in _text(at)
        at.selectbox(key="bf_src_purpose_filter").select(T("purpose_filter_briefing")).run()
        text = _text(at)
        assert "**网页(Web)**" not in text and "**NVD 漏洞库**" not in text
        assert T("builtin_excluded_from_briefing_filter") in text

    def test_preset_row_toggle_writes_record_and_legacy_toggle(self, env, monkeypatch):
        # 开关副作用会写 config.ENABLE_* 兼容别名：先打上 monkeypatch 让 teardown 复原
        monkeypatch.setattr(config, "ENABLE_NVD", config.ENABLE_NVD)
        pid = "preset_nvd"
        before = next(r for r in src_store.list_source_records() if r["id"] == pid)["enabled"]
        at = _open("sources")
        at.toggle(key=f"bf_toggle_{pid}").set_value(not before).run()
        assert not at.exception, _exceptions(at)
        rec = next(r for r in src_store.list_source_records() if r["id"] == pid)
        assert rec["enabled"] is (not before)
        stored = env.read(env.root / "search_settings.json")
        assert stored["source_toggles"].get("ENABLE_NVD") is (not before)
        assert config.ENABLE_NVD is (not before)

    def test_preset_row_test_button_uses_probe_and_records_last_test(self, env, monkeypatch):
        seen = []

        def _probe(rec, timeout=8):
            seen.append(rec["id"])
            return _ok("内置源可用", 42, "内置源可用")

        monkeypatch.setattr("intelnexus.core.search.adapters.probe_source", _probe)
        at = _open("sources")
        _click(at, "bf_test_preset_secrss")
        assert seen == ["preset_secrss"]
        assert _alert(at, "success", "内置源可用")
        rec = next(r for r in src_store.list_source_records() if r["id"] == "preset_secrss")
        assert rec["last_test"]["success"] is True
        assert rec["last_test"]["latency_ms"] == 42
        # 预置源探针没走检索路径：last_test 照记，健康表不写
        assert health.get_health("SecRSS").success_count == 0

    def test_preset_test_success_cannot_clear_down_breaker(self, env, monkeypatch):
        """审计 P1：预置源探针的「成功」不得把熔断中的源刷回 healthy。"""
        monkeypatch.setattr("intelnexus.core.search.adapters.probe_source",
                            lambda rec, timeout=8: _ok("Web", 0, "复合来源，无需单独测试"))
        env.seed_health(health.SourceHealth(
            source_name="Web", status="down", consecutive_failures=6, fail_count=12))
        at = _open("sources")
        _click(at, "bf_test_preset_web")
        assert not at.exception, _exceptions(at)
        rec = next(r for r in src_store.list_source_records() if r["id"] == "preset_web")
        assert rec["last_test"]["success"] is True          # 上次测试照常落盘
        web = health.get_health("Web")
        assert web.status == "down" and web.consecutive_failures == 6   # 熔断状态原样

    def test_abnormal_ignores_stale_failed_test_when_health_is_ok(self, env, monkeypatch):
        """审计方案 3：注册表内的源只认健康表，旧的 last_test=False 不再把正常源算成异常。"""
        monkeypatch.setattr("intelnexus.core.search.registry.get_registry",
                            lambda **kwargs: _StubRegistry(_StubSource("Web")))
        env.seed_health(health.SourceHealth(source_name="Web", status="healthy", success_count=1))
        src_store.record_test_result("preset_web", False, 0, "HTTP 403")
        at = _open("sources")
        n = len(src_store.list_source_records())
        assert T("source_summary").format(total=n, user=0, preset=n, abnormal=0) in _text(at)
        at.selectbox(key="bf_src_status_filter").select("abnormal").run()
        assert not at.exception, _exceptions(at)
        assert not _has(at.button, "bf_test_preset_web")

    def test_abnormal_follows_health_even_when_last_test_ok(self, env, monkeypatch):
        monkeypatch.setattr("intelnexus.core.search.registry.get_registry",
                            lambda **kwargs: _StubRegistry(_StubSource("Web")))
        env.seed_health(health.SourceHealth(source_name="Web", status="degraded",
                                            consecutive_failures=4))
        src_store.record_test_result("preset_web", True, 10, "可达")
        at = _open("sources")
        n = len(src_store.list_source_records())
        assert T("source_summary").format(total=n, user=0, preset=n, abnormal=1) in _text(at)
        at.selectbox(key="bf_src_status_filter").select("abnormal").run()
        assert not at.exception, _exceptions(at)
        assert _has(at.button, "bf_test_preset_web")

    def test_preset_row_edit_renames_and_shows_note(self, env):
        at = _open("sources")
        _click(at, "bf_edit_preset_secrss")
        assert at.text_input(key="bf_edit_name_preset_secrss").value == "SecRSS"
        assert T("preset_edit_note") in _text(at)
        at.text_input(key="bf_edit_name_preset_secrss").input("安全资讯-SecRSS")
        _click(at, "bf_save_preset_secrss")
        rec = next(r for r in src_store.list_source_records() if r["id"] == "preset_secrss")
        assert rec["name"] == "安全资讯-SecRSS"
        assert "**安全资讯-SecRSS**" in _text(at)
        assert not _has(at.button, "bf_save_preset_secrss")

    def test_preset_config_fields_edit_and_validation(self, env):
        at = _open("sources")
        _click(at, "bf_edit_preset_secrss")
        cfg_input = at.text_input(key="bf_edit_cfg_preset_secrss_base_url")
        assert cfg_input.value == "https://www.secrss.com"
        cfg_input.input("https://mirror.example.com")
        _click(at, "bf_save_preset_secrss")
        rec = next(r for r in src_store.list_source_records() if r["id"] == "preset_secrss")
        assert rec["config"]["base_url"] == "https://mirror.example.com"

        # 列表型配置（tech_community.feeds）：非法 JSON 拒绝保存并保留表单
        _click(at, "bf_edit_preset_tech_community")
        at.text_area(key="bf_edit_cfg_preset_tech_community_feeds").input("{not json")
        _click(at, "bf_save_preset_tech_community")
        assert _alert(at, "error", T("preset_config_json_invalid").format(
            field="RSS 子源列表（JSON）"))
        assert _has(at.button, "bf_save_preset_tech_community")
        old_feeds = next(
            r for r in src_store.list_source_records()
            if r["id"] == "preset_tech_community")["config"]["feeds"]
        assert old_feeds[0]["name"] == "V2EX"
        # 合法 JSON：保存生效
        at.text_area(key="bf_edit_cfg_preset_tech_community_feeds").input(
            '[{"name": "X", "url": "https://x.example/feed", "type": "rss"}]')
        _click(at, "bf_save_preset_tech_community")
        rec = next(r for r in src_store.list_source_records()
                   if r["id"] == "preset_tech_community")
        assert rec["config"]["feeds"] == [
            {"name": "X", "url": "https://x.example/feed", "type": "rss"}]

    def test_preset_secret_field_blank_keeps_existing(self, env):
        at = _open("sources")
        _click(at, "bf_edit_preset_nvd")
        secret = at.text_input(key="bf_edit_cfg_preset_nvd_api_key")
        assert secret.value == ""
        secret.input("my-nvd-key")
        _click(at, "bf_save_preset_nvd")
        rec = next(r for r in src_store.list_source_records() if r["id"] == "preset_nvd")
        assert rec["config"]["api_key"] == "my-nvd-key"
        # 再次打开留空保存：密钥不被清空
        _click(at, "bf_edit_preset_nvd")
        _click(at, "bf_save_preset_nvd")
        rec = next(r for r in src_store.list_source_records() if r["id"] == "preset_nvd")
        assert rec["config"]["api_key"] == "my-nvd-key"

    def test_preset_news_newsapi_key_is_edited_inside_the_source(self, env):
        """NewsAPI Key 不再有侧边栏全局面板：它长在「新闻(News/RSS)」源的编辑框里。"""
        at = _open("sources")
        _click(at, "bf_edit_preset_news")
        inp = at.text_input(key="bf_edit_cfg_preset_news_news_api_key")
        assert inp.value == ""  # 密码框不回显
        assert "NewsAPI" in inp.label
        inp.input("news-key-123")
        _click(at, "bf_save_preset_news")
        rec = next(r for r in src_store.list_source_records() if r["id"] == "preset_news")
        assert rec["config"]["news_api_key"] == "news-key-123"

        # 再次打开：已保存的密钥不回显，但出现「清除已保存的密钥」勾选
        _click(at, "bf_edit_preset_news")
        assert at.text_input(key="bf_edit_cfg_preset_news_news_api_key").value == ""
        clear_box = at.checkbox(key="bf_edit_cfg_clear_preset_news_news_api_key")
        assert clear_box.value is False
        clear_box.set_value(True).run()
        _click(at, "bf_save_preset_news")
        rec = next(r for r in src_store.list_source_records() if r["id"] == "preset_news")
        assert rec["config"]["news_api_key"] == ""

    def test_xiaohongshu_edit_hosts_site_search_credentials(self, env, tmp_path):
        """站内检索凭证入口嵌在依赖它的源编辑框里（不再是全局服务面板）。"""
        at = _open("sources")
        _click(at, "bf_edit_preset_xiaohongshu")
        assert _has(at.selectbox, "bf_ss_preset_xiaohongshu_provider_select")
        assert _has(at.text_input, "bf_ss_preset_xiaohongshu_field_bocha_api_key")
        at.text_input(
            key="bf_ss_preset_xiaohongshu_field_bocha_api_key"
        ).input("sk-bocha-123456789")
        _click(at, "bf_ss_preset_xiaohongshu_save_btn")
        stored = json.loads((tmp_path / "search_settings.json").read_text("utf-8"))
        assert stored["bocha_api_key"] == "sk-bocha-123456789"
        # 保存后留在当前源的编辑态（不丢上下文）
        assert _has(at.button, "bf_save_preset_xiaohongshu")

    def test_user_site_scoped_edit_hosts_site_search_credentials(self, env):
        """用户自建的站内检索域名源：编辑框里同样出现站内检索凭证块。"""
        rec = _source("微博源", "https://weibo.com", type_="web_engine", sid="src_weibo")
        rec.update({"fetch_type": "site_scoped", "site_domain": "weibo.com",
                    "purposes": ["search"]})
        env.seed_sources(rec)
        at = _open("sources")
        _click(at, "bf_edit_src_weibo")
        assert _has(at.text_input, "bf_edit_url_src_weibo")
        assert _has(at.selectbox, "bf_ss_src_weibo_provider_select")
        assert _has(at.text_input, "bf_ss_src_weibo_field_bocha_api_key")

    def test_plain_sources_edit_has_no_site_search_block(self, env):
        """不依赖站内检索的源编辑框不应多出凭证区（只有需要它的源才有）。"""
        at = _open("sources")
        _click(at, "bf_edit_preset_secrss")
        assert not any(k.endswith("_provider_select") for k in
                       [getattr(e, "key", "") or "" for e in at.selectbox])
        assert not _has(at.text_input, "bf_ss_preset_secrss_field_bocha_api_key")

    def test_delete_preset_stays_deleted_and_restore_brings_it_back(self, env):
        at = _open("sources")
        _click(at, "delbtn_src_preset_qianxin")
        _click(at, "delyes_src_preset_qianxin")
        ids = {r["id"] for r in src_store.list_source_records()}
        assert "preset_qianxin" not in ids
        assert "**奇安信**" not in _text(at)
        # 重新打开页面（等同刷新/重启）不复活
        at2 = _open("sources")
        assert "**奇安信**" not in _text(at2)
        assert "preset_qianxin" not in {
            r["id"] for r in src_store.list_source_records()}
        # 有缺失时恢复入口才出现：内置区分区头上的文字链，带缺失数量
        assert at2.button(key="bf_src_restore_presets").label == \
            T("restore_deleted_presets_btn").format(n=1)
        # 恢复默认：缺失的预置回来，已删除标记清除
        _click(at2, "bf_src_restore_presets")
        assert _alert(at2, "success", T("restore_default_sources_done").format(count=1))
        ids = {r["id"] for r in src_store.list_source_records()}
        assert "preset_qianxin" in ids
        assert "**奇安信**" in _text(at2)
        assert not _has(at2.button, "bf_src_restore_presets")   # 没有缺失了，入口随之消失

    def test_edit_search_only_source_keeps_custom_category(self, env):
        src_store.add_source("web", "模板源", "https://example.com/s?q={query}",
                             "custom", purposes=["search"])
        sid = env.read(env.sources)["custom_sources"][0]["id"]
        at = _open("sources")
        _click(at, f"bf_edit_{sid}")
        assert not _has(at.selectbox, f"bf_edit_cat_{sid}")  # 仅检索不显示关注点
        at.text_input(key=f"bf_edit_name_{sid}").input("模板源2")
        _click(at, f"bf_save_{sid}")
        rec = env.read(env.sources)["custom_sources"][0]
        assert rec["name"] == "模板源2" and rec["category"] == "custom"

    # ---- 2026-12-28 交互重构新增回归：弹窗/分页/筛选/批量/预置折叠 ----

    def test_add_dialog_closes_after_save(self, env):
        at = _open_add(_open("sources"))
        at.text_input(key="bf_source_name_input").input("测试RSS")
        at.text_input(key="bf_source_url_input").input(RSS_URL)
        _preview(at)
        _click(at, "bf_add_source_btn")
        assert _alert(at, "success", T("source_added"))
        assert not _has(at.button, "bf_add_source_btn")      # 保存后弹窗关闭
        assert "**测试RSS**" in _text(at)

    def test_add_continue_keeps_dialog_open_and_resets_form(self, env):
        at = _open_add(_open("sources"))
        at.checkbox(key="bf_source_add_continue").set_value(True).run()
        at.text_input(key="bf_source_name_input").input("继续源")
        at.text_input(key="bf_source_url_input").input(RSS_URL)
        _preview(at)
        _click(at, "bf_add_source_btn")
        assert _alert(at, "success", T("source_added"))
        assert _has(at.button, "bf_add_source_btn")          # 弹窗仍开
        assert at.text_input(key="bf_source_name_input").value == ""   # 表单已清空
        assert at.text_input(key="bf_source_url_input").value == ""
        assert len(env.all_sources()) == 1

    def test_pagination_caps_rows_and_resets_on_filter_change(self, env):
        env.seed_sources(*[
            _source(f"源{i:02d}", f"https://s{i}.example.com/rss", sid=f"src_p{i:02d}")
            for i in range(25)])
        at = _open("sources")
        text = _text(at)
        assert "**源00**" in text and "**源19**" in text
        assert "**源20**" not in text                # 第 1 页只渲染前 20 条
        assert T("source_page_info").format(
            page=1, pages=2, start=1, end=20, total=25) in text
        _click(at, "bf_src_next_page")
        text = _text(at)
        assert "**源20**" in text and "**源24**" in text
        assert "**源00**" not in text
        assert at.session_state["bf_src_page"] == 2
        # 筛选条件变化 → 页号回到第 1 页
        at.text_input(key="bf_src_search").input("源0").run()
        assert at.session_state["bf_src_page"] == 1
        assert "**源00**" in _text(at)

    def test_presets_collapsed_with_custom_sources_and_toggle_expands(self, env):
        env.seed_sources(_source("Alpha", RSS_URL))
        at = _open("sources")
        assert "**网页(Web)**" not in _text(at)       # 有自建源时预置区默认折叠
        assert _has(at.button, "bf_src_toggle_presets")
        _click(at, "bf_src_toggle_presets")
        assert "**网页(Web)**" in _text(at)
        n_preset = len([r for r in src_store.list_source_records()
                        if r.get("origin") == "preset"])
        assert at.button(key="bf_src_toggle_presets").label == T(
            "source_presets_expanded").format(count=n_preset)

    def test_origin_and_status_filters(self, env):
        env.seed_sources(
            _source("Alpha", RSS_URL),
            _source("Beta", "https://beta.example.com/rss", enabled=False))
        at = _open("sources")
        at.selectbox(key="bf_src_origin_filter").select("preset").run()
        text = _text(at)
        assert "**网页(Web)**" in text and "**Alpha**" not in text
        at.selectbox(key="bf_src_origin_filter").select("all").run()
        at.selectbox(key="bf_src_status_filter").select("disabled").run()
        text = _text(at)
        assert "**Beta**" in text and "**Alpha**" not in text

    def test_bulk_disable_and_delete_selected(self, env):
        env.seed_sources(
            _source("Alpha", RSS_URL),
            _source("Beta", "https://beta.example.com/rss"))
        at = _open("sources")
        at.checkbox(key="bf_sel_src_alpha").set_value(True).run()
        at.checkbox(key="bf_sel_src_beta").set_value(True).run()
        assert T("source_bulk_selected").format(n=2) in _text(at)
        _click(at, "bf_bulk_disable")
        assert all(not s["enabled"] for s in env.all_sources())
        _click(at, "bf_bulk_delete")
        assert _has(at.button, "bf_bulk_del_yes")
        _click(at, "bf_bulk_del_no")
        assert len(env.all_sources()) == 2
        _click(at, "bf_bulk_delete")
        _click(at, "bf_bulk_del_yes")
        assert env.all_sources() == []


# ===========================================================================
# ② 订阅管理
# ===========================================================================

def _banner(at):
    return {
        "info": _alert(at, "info", T("sched_off")),
        "no_jobs": _alert(at, "warning", T("sched_no_jobs")),
        "all_disabled": [e.value for e in at.warning
                         if e.value.startswith(T("sched_all_disabled").split("{")[0])],
        "on": [s for s in at.success if s.value.startswith(T("sched_on").split("{")[0])],
        "llm_degraded": _alert(at, "warning", T("sched_llm_degraded")),
        "smtp_missing": _alert(at, "warning", T("sched_smtp_missing")),
    }


def _jobs():
    return [_StubJob(datetime(2030, 1, 2, 8, 0)), _StubJob(datetime(2030, 1, 2, 18, 30))]


class TestSubscriptionsTab:

    def test_banner_says_scheduler_not_running(self):
        at = _open("subs")
        banner = _banner(at)
        assert banner["info"] and not banner["on"]

    def test_banner_warns_when_scheduler_has_no_jobs(self, sched):
        sched(jobs=())
        banner = _banner(_open("subs"))
        assert banner["no_jobs"] and not banner["on"]

    def test_banner_names_disabled_subscribers_instead_of_generic_no_jobs(self, sched, env):
        """有订阅者但定时全部停用：横幅点名「已停用」并给恢复入口，不再只说无任务。"""
        env.seed_subscribers(_subscriber("墨", "m@example.com", sid="sub_a", enabled=False))
        sched(jobs=())
        banner = _banner(_open("subs"))
        assert banner["all_disabled"]
        assert T("sched_all_disabled").format(count=1) in banner["all_disabled"][0]
        assert not banner["no_jobs"]

    def test_banner_keeps_add_hint_when_no_subscribers(self, sched):
        sched(jobs=())
        banner = _banner(_open("subs"))
        assert banner["no_jobs"] and not banner["all_disabled"]

    def test_banner_shows_next_run_and_ready_model(self, sched, env):
        sched(jobs=_jobs())
        scheduler_registry.set_model_status("qwen2.5:7b", degraded=False)
        email_settings.save_email_settings({"smtp_server": "smtp.example.com", "username": "u"})
        at = _open("subs")
        expected = T("sched_on").format(n="01-02 08:00", count=2)
        assert _alert(at, "success", expected)
        assert any(T("sched_llm_ok").format(model="qwen2.5:7b") in c.value for c in at.caption)
        assert not _banner(at)["smtp_missing"]  # SMTP 已配置 → 无警告
        assert not _banner(at)["llm_degraded"]

    def test_banner_warns_on_degraded_model_and_missing_smtp(self, sched):
        sched(jobs=_jobs())
        scheduler_registry.set_model_status(None, degraded=True, reason="Ollama 不可达")
        at = _open("subs")
        banner = _banner(at)
        assert banner["llm_degraded"] and "Ollama 不可达" in banner["llm_degraded"][0]
        assert banner["smtp_missing"]

    def test_empty_state_hint(self):
        at = _open("subs")
        assert T("no_subscribers") in _text(at)
        assert not _has(at.text_input, "bf_sub_search")

    def test_email_settings_prefilled_and_saved(self, env):
        email_settings.save_email_settings({"smtp_server": "smtp.old.com", "username": "u@example.com"})
        at = _open("subs")
        assert at.text_input(key="bf_smtp_server_input").value == "smtp.old.com"
        assert at.text_input(key="bf_smtp_username_input").value == "u@example.com"
        assert at.number_input(key="bf_smtp_port_input").value == 587
        assert at.checkbox(key="bf_smtp_use_tls_input").value is True
        at.text_input(key="bf_smtp_server_input").input("smtp.new.com")
        at.number_input(key="bf_smtp_port_input").set_value(465)
        at.checkbox(key="bf_smtp_use_tls_input").set_value(False)
        _click(at, "bf_save_email_btn")
        assert _alert(at, "success", T("email_settings_saved"))
        stored = email_settings.get_email_settings()
        assert stored["smtp_server"] == "smtp.new.com" and stored["username"] == "u@example.com"
        assert stored["smtp_port"] == 465 and stored["use_tls"] is False

    def test_email_save_failure_shows_error(self, monkeypatch):
        monkeypatch.setattr(email_settings, "save_email_settings", lambda cfg: False)
        at = _open("subs")
        _click(at, "bf_save_email_btn")
        assert _alert(at, "error", T("save_failed"))

    def test_send_test_email_requires_all_fields(self, env, monkeypatch):
        calls = []
        monkeypatch.setattr(email_settings, "test_email_settings", lambda to: calls.append(to) or True)
        at = _open("subs")
        _click(at, "bf_send_test_email_btn")
        assert _alert(at, "warning", T("test_email_to"))  # 精确指出缺的是收件邮箱
        at.text_input(key="bf_test_email_to").input("me@example.com")
        _click(at, "bf_send_test_email_btn")
        assert _alert(at, "warning", T("smtp_server"))  # SMTP 字段仍为空
        assert calls == []

    def test_test_email_to_defaults_to_username_when_saved(self, env, monkeypatch):
        """浏览器自动填充邮箱只改外观不触发输入事件；服务端须有非空默认值兜底。"""
        email_settings.save_email_settings({
            "smtp_server": "smtp.163.com", "smtp_port": 465,
            "username": "owner@163.com", "password": "secret", "use_tls": True})
        calls = []
        monkeypatch.setattr(email_settings, "test_email_settings",
                            lambda to: calls.append(to) or True)
        at = _open("subs")
        assert at.text_input(key="bf_test_email_to").value == "owner@163.com"
        _click(at, "bf_send_test_email_btn")
        assert calls == ["owner@163.com"]
        assert _alert(at, "success", T("test_email_sent_ok"))

    @pytest.mark.parametrize("sent,kind,text_key", [
        (True, "success", "test_email_sent_ok"), (False, "error", "test_email_failed"),
    ])
    def test_send_test_email_saves_config_then_sends(self, env, monkeypatch, sent, kind, text_key):
        calls = []
        monkeypatch.setattr(email_settings, "test_email_settings",
                            lambda to: calls.append(to) or sent)
        at = _open("subs")
        at.text_input(key="bf_smtp_server_input").input("smtp.example.com")
        at.text_input(key="bf_smtp_username_input").input("u@example.com")
        at.text_input(key="bf_smtp_password_input").input("secret")
        at.text_input(key="bf_test_email_to").input("me@example.com")
        _click(at, "bf_send_test_email_btn")
        assert calls == ["me@example.com"]
        assert _alert(at, kind, T(text_key))
        assert email_settings.get_email_settings()["smtp_server"] == "smtp.example.com"

    def test_add_subscriber_requires_fields(self, env):
        at = _open("subs")
        _click(at, "bf_add_sub_btn")
        assert _alert(at, "warning", T("fill_fields"))
        at.text_input(key="bf_sub_name_input").input("张三")
        _click(at, "bf_add_sub_btn")
        assert _alert(at, "warning", T("fill_fields"))
        assert sub_store.get_all_subscribers() == []

    def test_add_subscriber_rejects_bad_email(self, env):
        at = _open("subs")
        at.text_input(key="bf_sub_name_input").input("张三")
        at.text_input(key="bf_sub_email_input").input("not-an-email")
        _click(at, "bf_add_sub_btn")
        assert _alert(at, "warning", T("invalid_email"))
        assert sub_store.get_all_subscribers() == []

    def test_add_subscriber_persists_defaults_and_hot_reloads_scheduler(self, env, sched):
        stub = sched(jobs=_jobs())
        at = _open("subs")
        at.text_input(key="bf_sub_name_input").input("张三")
        at.text_input(key="bf_sub_email_input").input("zhang@example.com")
        _click(at, "bf_add_sub_btn")
        subs = sub_store.get_all_subscribers()
        assert len(subs) == 1
        rec = subs[0]
        assert rec["name"] == "张三" and rec["email"] == "zhang@example.com"
        assert rec["channels"]["email"] == {"enabled": True, "address": "zhang@example.com"}
        assert rec["channels"]["wecom"]["enabled"] is False
        assert rec["channels"]["dingtalk"]["enabled"] is False
        assert rec["schedule"] == {"time": "08:00", "timezone": "Asia/Shanghai",
                                   "enabled": True, "days": WORKDAYS}
        assert rec["categories"] == DEFAULT_CAT_IDS
        assert stub.updates == [rec["id"]]
        assert "**张三**" in _text(at)
        assert _alert(at, "success", T("subscriber_added"))   # 提示撑过重绘

    def test_channel_checkboxes_reveal_webhook_inputs(self):
        at = _open("subs")
        assert not _has(at.text_input, "bf_wecom_webhook_input")
        assert not _has(at.text_input, "bf_dingtalk_webhook_input")
        at.checkbox(key="bf_wecom_enabled").set_value(True).run()
        assert _has(at.text_input, "bf_wecom_webhook_input")
        assert not _has(at.text_input, "bf_dingtalk_webhook_input")
        at.checkbox(key="bf_dingtalk_enabled").set_value(True).run()
        assert _has(at.text_input, "bf_dingtalk_webhook_input")
        assert _has(at.text_input, "bf_dingtalk_secret_input")

    def test_webhook_channels_are_persisted(self, env):
        at = _open("subs")
        at.text_input(key="bf_sub_name_input").input("张三")
        at.text_input(key="bf_sub_email_input").input("zhang@example.com")
        at.checkbox(key="bf_wecom_enabled").set_value(True)
        at.checkbox(key="bf_dingtalk_enabled").set_value(True)
        at.run()
        at.text_input(key="bf_wecom_webhook_input").input("https://qyapi.example.com/hook")
        at.text_input(key="bf_dingtalk_webhook_input").input("https://oapi.example.com/hook")
        at.text_input(key="bf_dingtalk_secret_input").input("sec")
        _click(at, "bf_add_sub_btn")
        channels = sub_store.get_all_subscribers()[0]["channels"]
        assert channels["wecom"] == {"enabled": True, "webhook": "https://qyapi.example.com/hook"}
        assert channels["dingtalk"] == {"enabled": True, "webhook": "https://oapi.example.com/hook",
                                        "secret": "sec"}

    def test_subscriber_list_search_by_name_and_email(self, env):
        env.seed_subscribers(
            _subscriber("张三", "zhang@example.com", sid="sub_a"),
            _subscriber("李四", "li@example.com", sid="sub_b"),
        )
        at = _open("subs")
        assert "**张三**" in _text(at) and "**李四**" in _text(at)
        at.text_input(key="bf_sub_search").input("李").run()
        assert "**李四**" in _text(at) and "**张三**" not in _text(at)
        at.text_input(key="bf_sub_search").input("ZHANG@").run()
        assert "**张三**" in _text(at) and "**李四**" not in _text(at)

    def test_subscriber_details_show_channels_schedule_and_categories(self, env):
        env.seed_subscribers(_subscriber(
            categories=[DEFAULT_CAT_IDS[4], DEFAULT_CAT_IDS[3]], enabled=False))
        at = _open("subs")
        text = _text(at)
        assert f"{T('push_channels')}: email" in text
        assert f"{T('schedule_settings')}: 08:00 (Asia/Shanghai)" in text
        cyber_name = WATCH_CATEGORIES["cyber_vuln"]["name"]
        assert f"{T('watch_categories')}: {cyber_name}, " in text
        assert "status-dot error" in text  # schedule.enabled=False → 红/灰点
        # 红点必须带文字 + 详情列出启用状态，避免「已停用」被误看成运行中
        assert f"{T('sub_sched_status')}: {T('sub_sched_disabled')}" in text
        assert "bf-sub-off" in text

    def test_subscriber_card_marks_enabled_status_in_details(self, env):
        env.seed_subscribers(_subscriber("张三", "zhang@example.com", sid="sub_on", enabled=True))
        text = _text(_open("subs"))
        assert f"{T('sub_sched_status')}: {T('sub_sched_enabled')}" in text
        assert "bf-sub-off" not in text

    @pytest.fixture
    def one_sub(self, env):
        env.seed_subscribers(_subscriber("张三", "zhang@example.com", sid="sub_a"))
        return "sub_a"

    def test_edit_subscriber_prefilled_and_saved(self, env, sched, one_sub):
        stub = sched(jobs=_jobs())
        at = _open("subs")
        _click(at, f"bf_edit_sub_{one_sub}")
        assert at.text_input(key=f"bf_edit_sub_name_{one_sub}").value == "张三"
        assert at.text_input(key=f"bf_edit_sub_email_{one_sub}").value == "zhang@example.com"
        assert at.time_input(key=f"bf_etime_{one_sub}").value.strftime("%H:%M") == "08:00"
        assert at.multiselect(key=f"bf_edays_{one_sub}").value == WORKDAYS
        assert at.toggle(key=f"bf_een_{one_sub}").value is True
        at.text_input(key=f"bf_edit_sub_name_{one_sub}").input("张三丰")
        at.time_input(key=f"bf_etime_{one_sub}").set_value(datetime(2026, 1, 1, 9, 30))
        at.checkbox(key=f"bf_edit_sub_cat_{one_sub}_{OTHER_CAT}").set_value(False)
        at.toggle(key=f"bf_een_{one_sub}").set_value(False)
        _submit(at, f"bf_save_sub_{one_sub}")
        rec = sub_store.get_subscriber(one_sub)
        assert rec["name"] == "张三丰"
        assert rec["schedule"] == {"time": "09:30", "timezone": "Asia/Shanghai",
                                   "days": WORKDAYS, "enabled": False}
        assert OTHER_CAT not in rec["categories"]
        assert len(rec["categories"]) == len(DEFAULT_CAT_IDS) - 1
        assert stub.updates == [one_sub]
        assert not _has(at.form_submit_button, f"bf_save_sub_{one_sub}")

    def test_edit_subscriber_email_change_persists_and_shows_success(self, env, sched, one_sub):
        """回归：改邮箱保存后必须写入 email 与 channels.email.address，卡片回显新值并给成功提示。

        旧实现用非表单 text_input + st.button，点击保存可能带着旧值提交；
        且保存成功无任何提示、卡片样式不变，用户无法分辨成功与失败。
        """
        stub = sched(jobs=_jobs())
        at = _open("subs")
        _click(at, f"bf_edit_sub_{one_sub}")
        at.text_input(key=f"bf_edit_sub_email_{one_sub}").input("new-address@example.com")
        _submit(at, f"bf_save_sub_{one_sub}")
        rec = sub_store.get_subscriber(one_sub)
        assert rec["email"] == "new-address@example.com"
        assert rec["channels"]["email"]["address"] == "new-address@example.com"
        assert "new-address@example.com" in _text(at)
        assert "zhang@example.com" not in _text(at)
        assert _alert(at, "success", T("subscriber_saved"))
        assert stub.updates == [one_sub]
        assert not _has(at.form_submit_button, f"bf_save_sub_{one_sub}")

    def test_edit_subscriber_unchecking_wecom_keeps_webhook(self, env, sched):
        """回归：取消勾选企业微信再保存不能把已存的 webhook 清空（钉钉同理）。"""
        sub = _subscriber("墨", "old@example.com", sid="sub_m")
        sub["channels"] = {
            "email": {"enabled": True, "address": "old@example.com"},
            "wecom": {"enabled": True, "webhook": "https://qyapi.example.com/hook"},
            "dingtalk": {"enabled": True, "webhook": "https://oapi.example.com/hook",
                         "secret": "SEC-RETAIN"},
        }
        env.seed_subscribers(sub)
        sched(jobs=_jobs())
        at = _open("subs")
        _click(at, "bf_edit_sub_sub_m")
        at.checkbox(key="bf_ech_wecom_sub_m").set_value(False)
        _submit(at, "bf_save_sub_sub_m")
        rec = sub_store.get_subscriber("sub_m")
        assert rec["channels"]["wecom"]["enabled"] is False
        assert rec["channels"]["wecom"]["webhook"] == "https://qyapi.example.com/hook"
        assert rec["channels"]["dingtalk"]["webhook"] == "https://oapi.example.com/hook"
        assert rec["channels"]["dingtalk"]["secret"] == "SEC-RETAIN"

    def test_edit_subscriber_with_empty_days_leaves_record_untouched(self, env, one_sub):
        at = _open("subs")
        _click(at, f"bf_edit_sub_{one_sub}")
        at.text_input(key=f"bf_edit_sub_name_{one_sub}").input("不该保存")
        at.multiselect(key=f"bf_edays_{one_sub}").set_value([])
        _submit(at, f"bf_save_sub_{one_sub}")
        assert sub_store.get_subscriber(one_sub)["name"] == "张三"
        assert _has(at.form_submit_button, f"bf_save_sub_{one_sub}")

    def test_edit_subscriber_with_empty_days_shows_feedback(self, env, one_sub):
        at = _open("subs")
        _click(at, f"bf_edit_sub_{one_sub}")
        at.multiselect(key=f"bf_edays_{one_sub}").set_value([])
        _submit(at, f"bf_save_sub_{one_sub}")
        assert _alert(at, "warning", T("fill_fields"))

    def test_edit_subscriber_with_blank_name_shows_feedback(self, env, one_sub):
        at = _open("subs")
        _click(at, f"bf_edit_sub_{one_sub}")
        at.text_input(key=f"bf_edit_sub_name_{one_sub}").input("   ")
        _submit(at, f"bf_save_sub_{one_sub}")
        assert _alert(at, "warning", T("fill_fields"))
        assert sub_store.get_subscriber(one_sub)["name"] == "张三"

    def test_edit_subscriber_rejects_invalid_email(self, env, one_sub):
        at = _open("subs")
        _click(at, f"bf_edit_sub_{one_sub}")
        at.text_input(key=f"bf_edit_sub_email_{one_sub}").input("not-an-email")
        _submit(at, f"bf_save_sub_{one_sub}")
        assert _alert(at, "warning", T("invalid_email"))
        assert sub_store.get_subscriber(one_sub)["email"] == "zhang@example.com"
        assert _has(at.form_submit_button, f"bf_save_sub_{one_sub}")   # 表单保留，继续修改

    def test_edit_subscriber_cancel(self, env, one_sub):
        at = _open("subs")
        _click(at, f"bf_edit_sub_{one_sub}")
        at.text_input(key=f"bf_edit_sub_name_{one_sub}").input("不该保存")
        _submit(at, f"bf_cancel_sub_{one_sub}")
        assert sub_store.get_subscriber(one_sub)["name"] == "张三"
        assert not _has(at.form_submit_button, f"bf_save_sub_{one_sub}")

    def test_manual_push_without_scheduler_warns(self, env, one_sub):
        at = _open("subs")
        _click(at, f"bf_push_{one_sub}")
        assert _alert(at, "warning", T("sched_off"))

    def test_manual_push_works_with_real_scheduler_surface(self, env, sched, one_sub):
        """与真实 AIBriefingScheduler 相同的方法面：有 trigger_now、无 _send_to_subscriber。

        推送在后台线程执行，所以界面上只承诺「已触发」，调度器调用最终一致。
        """
        stub = sched(jobs=_jobs())
        at = _open("subs")
        _click(at, f"bf_push_{one_sub}")
        assert _alert(at, "success", T("manual_push_triggered"))
        assert not _alert(at, "success", T("manual_push_success"))
        assert _wait_for(lambda: stub.triggers == [one_sub]), stub.triggers
        assert not at.exception

    def test_manual_push_start_failure_is_reported(self, env, sched, monkeypatch, one_sub):
        """后台线程都起不来时必须给出可见的失败提示，而不是静默。"""
        import intelnexus.ui.briefing_viewer as bv

        class _BrokenThread:
            def __init__(self, *args, **kwargs):
                pass

            def start(self):
                raise RuntimeError("can't start new thread")

        monkeypatch.setattr(bv, "threading", SimpleNamespace(Thread=_BrokenThread))
        sched(jobs=_jobs())
        at = _open("subs")
        _click(at, f"bf_push_{one_sub}")
        assert _alert(at, "error", T("manual_push_failed"))

    def test_delete_subscriber_two_step(self, env, sched, one_sub):
        stub = sched(jobs=_jobs())
        at = _open("subs")
        _click(at, f"delbtn_sub_{one_sub}")
        _click(at, f"delno_sub_{one_sub}")
        assert sub_store.get_subscriber(one_sub) is not None
        _click(at, f"delbtn_sub_{one_sub}")
        _click(at, f"delyes_sub_{one_sub}")
        assert sub_store.get_all_subscribers() == []
        assert stub.removals == [one_sub]
        assert T("no_subscribers") in _text(at)


# ===========================================================================
# ③ 关注点管理
# ===========================================================================

class TestWatchTab:

    def test_lists_builtin_categories_with_query_counts(self):
        at = _open("watch")
        for cid in DEFAULT_CAT_IDS:
            assert _has(at.toggle, f"bf_toggle_cat_{cid}")
            name = WATCH_CATEGORIES[cid]["name"]
            assert f"{len(WATCH_CATEGORIES[cid]['search_queries'])} 条查询" in _text(at)
            assert f"● **{name}**" in _text(at)
        assert not _has(at.button, "bf_restore_cat_cyber_vuln")

    def test_add_requires_all_fields(self, env):
        at = _open("watch")
        # 关注点 ID 由系统自动生成，表单里不应再有让用户填 ID 的输入框
        assert not _has(at.text_input, "bf_cat_new_id")
        _click(at, "bf_cat_add_btn")
        assert _alert(at, "warning", T("fill_fields"))
        at.text_input(key="bf_cat_new_name").input("云安全")
        _click(at, "bf_cat_add_btn")
        assert _alert(at, "warning", T("fill_fields"))
        assert env.read(env.watch) == {}

    def test_no_section_dropdown_in_category_forms(self):
        """板块归属改为内部只读派生：新增/编辑关注点表单都不再出现板块下拉。"""
        at = _open("watch")
        assert not _has(at.selectbox, "bf_cat_new_section")
        _click(at, "bf_edit_cat_cyber_vuln")
        assert not _has(at.selectbox, "bf_edit_cat_section_cyber_vuln")

    def test_add_success_persists_and_lists(self, env):
        at = _open("watch")
        at.text_input(key="bf_cat_new_name").input("云安全")
        at.text_area(key="bf_cat_new_queries").input("cloud security\n\n零信任  ")
        _click(at, "bf_cat_add_btn")
        stored = env.read(env.watch)
        assert list(stored) == ["custom"]   # 纯中文名称自动生成 custom，用户无需填 ID
        assert stored["custom"] == {
            "name": "云安全", "name_en": "云安全", "description": "", "icon": "info",
            "search_queries": ["cloud security", "零信任"],
            "enabled": True,
        }
        assert "● **云安全**" in _text(at)
        assert "2 条查询" in _text(at)

    def test_add_same_name_twice_generates_distinct_ids(self, env):
        at = _open("watch")
        at.text_input(key="bf_cat_new_name").input("云安全")
        at.text_area(key="bf_cat_new_queries").input("cloud")
        _click(at, "bf_cat_add_btn")
        _click(at, "bf_cat_add_btn")
        stored = env.read(env.watch)
        assert list(stored) == ["custom", "custom_2"]
        assert stored["custom"]["name"] == stored["custom_2"]["name"] == "云安全"

    def test_new_category_feeds_other_tabs(self, env):
        at = _open("watch")
        at.text_input(key="bf_cat_new_name").input("云安全")
        at.text_area(key="bf_cat_new_queries").input("cloud")
        _click(at, "bf_cat_add_btn")
        new_cid = next(iter(env.read(env.watch)))
        open_tab(at, "sources")
        _open_add(at)          # 添加表单在弹窗里：先打开添加弹窗
        at.checkbox(key="bf_source_purpose_briefing").set_value(True).run()
        assert "云安全" in at.selectbox(key="bf_source_category_selector").options
        open_tab(at, "subs")
        assert _has(at.checkbox, f"bf_cat_{new_cid}")

    def test_disabled_builtin_is_hidden_and_can_be_restored(self, env):
        """刷新后的稳态：已停用的内置关注点不出现，并在恢复区可一键恢复。"""
        env.watch.write_text(json.dumps({"cyber_vuln": {"enabled": False}}), "utf-8")
        at = _open("watch")
        assert not _has(at.toggle, "bf_toggle_cat_cyber_vuln")
        assert _has(at.button, "bf_restore_cat_cyber_vuln")
        _click(at, "bf_restore_cat_cyber_vuln")
        assert env.read(env.watch) == {}
        assert _has(at.toggle, "bf_toggle_cat_cyber_vuln")
        assert not _has(at.button, "bf_restore_cat_cyber_vuln")
        assert _alert(at, "success", T("watch_category_restored"))

    def test_toggle_off_keeps_page_alive_and_offers_restore(self, env):
        at = _open("watch")
        at.toggle(key="bf_toggle_cat_cyber_vuln").set_value(False).run()
        assert not at.exception, _exceptions(at)
        assert env.read(env.watch) == {"cyber_vuln": {"enabled": False}}
        assert _has(at.button, "bf_restore_cat_cyber_vuln")
        # 生成区已选概览同步收敛（曾显示「已选 6/5 个关注点」并整页中断）
        assert _has_expander(at, T("generate_summary").format(n=5, total=5))

    def test_disable_button_keeps_page_alive(self, env):
        at = _open("watch")
        _click(at, "bf_del_cat_cyber_vuln")
        assert not at.exception, _exceptions(at)
        assert env.read(env.watch) == {"cyber_vuln": {"enabled": False}}
        assert not _has(at.toggle, "bf_toggle_cat_cyber_vuln")
        assert _has(at.button, "bf_restore_cat_cyber_vuln")
        assert _alert(at, "success", T("watch_category_disabled"))

    def test_delete_custom_category_keeps_page_alive(self, env):
        cat_store.add_category("cloud_sec", {"name": "云安全", "search_queries": ["cloud"]})
        at = _open("watch")
        _click(at, "delbtn_cat_cloud_sec")
        _click(at, "delyes_cat_cloud_sec")
        assert not at.exception, _exceptions(at)
        assert env.read(env.watch) == {}
        assert not _has(at.button, "bf_edit_cat_cloud_sec")
        assert _alert(at, "success", T("watch_category_deleted"))
        assert _has_expander(at, T("generate_summary").format(n=6, total=6))

    def test_delete_custom_cancel_keeps_category(self, env):
        cat_store.add_category("cloud_sec", {"name": "云安全", "search_queries": ["cloud"]})
        at = _open("watch")
        _click(at, "delbtn_cat_cloud_sec")
        assert _has(at.button, "delyes_cat_cloud_sec") and _has(at.button, "delno_cat_cloud_sec")
        _click(at, "delno_cat_cloud_sec")
        assert "cloud_sec" in cat_store.get_all_categories()
        assert _has(at.button, "delbtn_cat_cloud_sec")

    def test_deleted_custom_category_stays_deleted_after_reload(self, env):
        """两步删除落盘可靠：当轮页面正常，刷新（新会话）后该关注点同样不存在。"""
        cat_store.add_category("cloud_sec", {"name": "云安全", "search_queries": ["cloud"]})
        at = _open("watch")
        _click(at, "delbtn_cat_cloud_sec")       # 进入确认态
        at.button(key="delyes_cat_cloud_sec").click().run()  # 确认删除
        assert "cloud_sec" not in cat_store.get_all_categories()
        assert env.read(env.watch) == {}
        at = open_tab(open_app(), "watch")       # 新会话 == 用户刷新
        assert "● **云安全**" not in _text(at)
        assert not _has(at.button, "bf_edit_cat_cloud_sec")

    def test_disable_builtin_after_editing_really_disables_it(self, env):
        at = _open("watch")
        _click(at, "bf_edit_cat_cyber_vuln")
        at.text_input(key="bf_edit_cat_name_cyber_vuln").input("漏洞情报")
        _click(at, "bf_save_cat_cyber_vuln")
        assert cat_store.get_category("cyber_vuln")["name"] == "漏洞情报"
        _click(at, "bf_del_cat_cyber_vuln")
        assert "cyber_vuln" not in cat_store.get_all_categories()
        assert _has(at.button, "bf_restore_cat_cyber_vuln")
        # 恢复后回到用户编辑后的状态，而不是被打回代码默认
        _click(at, "bf_restore_cat_cyber_vuln")
        assert cat_store.get_category("cyber_vuln")["name"] == "漏洞情报"

    def test_edit_builtin_saves_name_and_queries_keeping_other_fields(self, env):
        at = _open("watch")
        before = cat_store.get_category("cyber_vuln")
        _click(at, "bf_edit_cat_cyber_vuln")
        assert at.text_input(key="bf_edit_cat_name_cyber_vuln").value == before["name"]
        assert at.text_area(key="bf_edit_cat_queries_cyber_vuln").value == \
            "\n".join(before["search_queries"])
        at.text_input(key="bf_edit_cat_name_cyber_vuln").input("漏洞情报")
        at.text_area(key="bf_edit_cat_queries_cyber_vuln").input("cve\nexploit")
        _click(at, "bf_save_cat_cyber_vuln")
        after = cat_store.get_category("cyber_vuln")
        assert after["name"] == "漏洞情报" and after["search_queries"] == ["cve", "exploit"]
        assert "section" not in after  # 未编辑的默认字段保留
        assert "● **漏洞情报**" in _text(at)
        assert "2 条查询" in _text(at)

    def test_edit_with_empty_name_leaves_record_untouched(self, env):
        at = _open("watch")
        _click(at, "bf_edit_cat_cyber_vuln")
        at.text_input(key="bf_edit_cat_name_cyber_vuln").input("")
        at.text_area(key="bf_edit_cat_queries_cyber_vuln").input("新查询")
        _click(at, "bf_save_cat_cyber_vuln")
        assert cat_store.get_category("cyber_vuln") == WATCH_CATEGORIES["cyber_vuln"]
        assert _has(at.button, "bf_save_cat_cyber_vuln")

    def test_edit_with_whitespace_queries_leaves_record_untouched(self, env):
        at = _open("watch")
        _click(at, "bf_edit_cat_cyber_vuln")
        before = cat_store.get_category("cyber_vuln")["search_queries"]
        at.text_area(key="bf_edit_cat_queries_cyber_vuln").input("   \n\t\n")
        at.text_input(key="bf_edit_cat_name_cyber_vuln").input("新名字")
        _click(at, "bf_save_cat_cyber_vuln")
        assert cat_store.get_category("cyber_vuln")["search_queries"] == before
        assert cat_store.get_category("cyber_vuln")["name"] != "新名字"   # 整次保存被拦下
        assert _alert(at, "warning", T("fill_fields"))
        assert _has(at.button, "bf_save_cat_cyber_vuln")

    def test_edit_with_empty_name_shows_feedback(self, env):
        at = _open("watch")
        _click(at, "bf_edit_cat_cyber_vuln")
        at.text_input(key="bf_edit_cat_name_cyber_vuln").input("")
        _click(at, "bf_save_cat_cyber_vuln")
        assert _alert(at, "warning", T("fill_fields"))

    def test_edit_strips_name_and_blank_lines(self, env):
        at = _open("watch")
        _click(at, "bf_edit_cat_cyber_vuln")
        at.text_input(key="bf_edit_cat_name_cyber_vuln").input("  漏洞情报  ")
        at.text_area(key="bf_edit_cat_queries_cyber_vuln").input("cve\n\n  exploit  \n")
        _click(at, "bf_save_cat_cyber_vuln")
        after = cat_store.get_category("cyber_vuln")
        assert after["name"] == "漏洞情报"
        assert after["search_queries"] == ["cve", "exploit"]

    def test_edit_form_has_no_section_picker(self, env):
        at = _open("watch")
        _click(at, "bf_edit_cat_cyber_vuln")
        assert not _has(at.selectbox, "bf_edit_cat_section_cyber_vuln")
        at.text_input(key="bf_edit_cat_name_cyber_vuln").input("漏洞情报")
        _click(at, "bf_save_cat_cyber_vuln")
        after = cat_store.get_category("cyber_vuln")
        assert "section" not in after   # 不再写入用户可配的板块字段

    def test_edit_cancel(self, env):
        at = _open("watch")
        _click(at, "bf_edit_cat_cyber_vuln")
        at.text_input(key="bf_edit_cat_name_cyber_vuln").input("不该保存")
        _click(at, "bf_cancel_cat_cyber_vuln")
        assert cat_store.get_category("cyber_vuln") == WATCH_CATEGORIES["cyber_vuln"]
        assert not _has(at.button, "bf_save_cat_cyber_vuln")

    def test_search_filters_by_name_or_id(self, env):
        at = _open("watch")
        target = DEFAULT_CAT_IDS[0]
        at.text_input(key="bf_cat_search").input(WATCH_CATEGORIES[target]["name"]).run()
        assert _has(at.toggle, f"bf_toggle_cat_{target}")
        for cid in DEFAULT_CAT_IDS[1:]:
            assert not _has(at.toggle, f"bf_toggle_cat_{cid}")
        at.text_input(key="bf_cat_search").input(DEFAULT_CAT_IDS[1]).run()
        assert _has(at.toggle, f"bf_toggle_cat_{DEFAULT_CAT_IDS[1]}")
        assert not _has(at.toggle, f"bf_toggle_cat_{target}")

    def test_disabled_custom_category_can_be_restored_from_ui(self, env):
        cat_store.add_category("cloud_sec", {"name": "云安全", "search_queries": ["cloud"]})
        at = _open("watch")
        at.toggle(key="bf_toggle_cat_cloud_sec").set_value(False).run()
        assert not _has(at.toggle, "bf_toggle_cat_cloud_sec")
        assert _has(at.button, "bf_restore_cat_cloud_sec")
        assert _has_expander(at, T("restore_defaults"))
        assert "云安全" in _text(at)   # 恢复区显示名称而不是内部 ID
        _click(at, "bf_restore_cat_cloud_sec")
        assert _has(at.toggle, "bf_toggle_cat_cloud_sec")
        assert not _has(at.button, "bf_restore_cat_cloud_sec")
        # 恢复后可以正常再删除，自定义关注点不再成为界面上的「孤儿」
        _click(at, "delbtn_cat_cloud_sec")
        _click(at, "delyes_cat_cloud_sec")
        assert env.read(env.watch) == {}

    def test_add_category_with_whitespace_queries_is_rejected(self, env):
        at = _open("watch")
        at.text_input(key="bf_cat_new_name").input("云安全")
        at.text_area(key="bf_cat_new_queries").input("  \n\n")
        _click(at, "bf_cat_add_btn")
        assert _alert(at, "warning", T("fill_fields"))
        assert env.read(env.watch) == {}   # 渲染时 _ensure_file 会建出空文件；不得有新条目


# ===========================================================================
# ④ 数据分析
# ===========================================================================

def _push(days_ago=0, **channels):
    ts = (datetime.now() - timedelta(days=days_ago)).isoformat()
    return {"briefing_id": "b", "subscriber_id": "sub_x", "channels": channels,
            "timestamp": ts}


def _write_push(env, entries):
    (env.root / "push_log.json").write_text(json.dumps({"entries": entries}), "utf-8")


def _analytics(env):
    at = _open("analytics")
    assert not _has(at.button, "bf_add_source_btn")
    return at


class TestAnalyticsTab:

    def test_empty_state_messages_and_neutral_ratio(self, env):
        at = _analytics(env)
        text = _text(at)
        assert T("no_push_data") in text
        assert T("gen_trend_empty") in text
        assert text.count(T("no_feedback")) == 2  # 最受欢迎分类 + 最近反馈
        assert _metric(at, T("total_feedback")) == "0"
        assert _metric(at, T("up_ratio")) == "50%"
        assert _metric(at, T("active_participants")) == "0"
        assert _metric(at, T("thumbsup")) == "0"

    def test_period_radio_switch_changes_push_window(self, env):
        _write_push(env, [_push(days_ago=10, email=True)])
        at = _analytics(env)
        radio = at.radio(key="bf_analytics_days")
        day_label = T("analytics_period_days")
        assert radio.value == 7
        assert list(radio.options) == [day_label.format(n=7), day_label.format(n=30)]
        assert T("no_push_data") in _text(at)
        radio.set_value(30).run()
        assert _metric(at, "1/1") == "100%"
        assert T("no_push_data") not in _text(at)
        assert _alert(at, "success", T("no_channel_failures"))

    def test_feedback_metrics_match_store(self, env):
        feedback.save_briefing_feedback("a", "u1", "up", "s1")
        feedback.save_briefing_feedback("b", "u2", "down", "s1")
        feedback.save_briefing_feedback("c", "u3", "down", "s2")
        feedback.track_click("u1", "briefing", "s1")
        feedback.track_feedback("u2", "up", "search", "s2")
        feedback.track_click("u9", "search", "anonymous")  # anonymous 不计入参与人数
        at = _analytics(env)
        assert _metric(at, T("total_feedback")) == "1"  # 行为表里的反馈事件数（track_feedback）
        assert _metric(at, T("up_ratio")) == "33%"  # 1 赞 / 3 票
        assert _metric(at, T("active_participants")) == "2"
        assert _metric(at, T("thumbsup")) == "1"

    def test_push_success_rate_failures_and_recent_failure_expander(self, env):
        _write_push(env, [
            _push(email=True, wecom=True),
            _push(email=True, wecom=False),
            _push(email=False, wecom=False),
        ])
        at = _analytics(env)
        assert _metric(at, "2/3") == "67%"
        text = _text(at)
        # 渠道失败按「渠道 × 次数」计：全失败那条同样贡献 email 失败
        assert f"{T('channel_failures')}: wecom: 2 · email: 1" in text
        # 折叠区标题属于 expander 标签而非正文；失败明细是折叠区里的 caption
        assert T("recent_push_failures") in [e.label for e in at.expander]
        assert "sub_x" in text and "email, wecom" in text

    def test_top_categories_and_recent_feedback_render(self, env):
        sid = sub_store.add_subscriber("张三", "z@example.com", {}, {"enabled": False}, [])
        liked, disliked = DEFAULT_CAT_IDS[4], DEFAULT_CAT_IDS[3]
        feedback.save_briefing_feedback(liked, "https://x/1", "up", sid)
        feedback.save_briefing_feedback(disliked, "https://x/2", "down", "sub_unknown")
        at = _analytics(env)
        text = _text(at)
        assert WATCH_CATEGORIES[liked]["name"] in text
        assert WATCH_CATEGORIES[disliked]["name"] in text
        assert "[https://x/1...] - 张三" in text
        assert "[https://x/2...] - 匿名" in text

    def test_generation_trend_renders_todays_briefing(self, env):
        bh.get_briefing_history().save_briefing(markdown_content="# 简报", organization_name="o")
        at = _analytics(env)
        today = datetime.now().date().isoformat()
        assert any(c.value.startswith(f"`{today}` ") for c in at.caption)

    @pytest.mark.parametrize("days", [7, 30])
    def test_gen_trend_bars_window_boundary(self, days):
        today = datetime.now().date().isoformat()
        inside = (datetime.now() - timedelta(days=days - 1)).date().isoformat()
        outside = (datetime.now() - timedelta(days=days + 1)).date().isoformat()
        history = [{"created_at": f"{today}T08:00:00"}, {"created_at": f"{today}T09:00:00"},
                   {"created_at": f"{inside}T08:00:00"}, {"created_at": f"{outside}T08:00:00"},
                   {"created_at": ""}, {}]
        bars = _gen_trend_bars(history, days)
        assert bars == {inside: 1, today: 2}
        assert list(bars) == sorted(bars)  # 日期升序


# ===========================================================================
# ⑤ 源健康检查
# ===========================================================================

def _healthy(name, latency=200):
    entry = health.SourceHealth(source_name=name)
    entry.record_success(latency)
    return entry


def _degraded(name, failures=3):
    entry = health.SourceHealth(source_name=name)
    for _ in range(failures):
        entry.record_failure(f"{name} 超时")
    return entry


def _down(name, failures=6):
    return _degraded(name, failures)


def _stale(name, hours=30):
    entry = _degraded(name)
    old = (datetime.now() - timedelta(hours=hours)).isoformat()
    entry.last_attempt = old
    entry.last_success = old
    return entry


def _row_buttons(at):
    return sorted(b.key for b in at.button if b.key.startswith("hc_"))


class TestHealthTab:

    def test_empty_state_hint_and_zero_cards(self, env, active_health_names):
        at = _open("health")
        for label_key in ("health_card_healthy", "health_card_degraded",
                          "health_card_stale", "health_card_down"):
            assert _metric(at, T(label_key)) == "0"
        assert T("health_empty") in _text(at)
        # 无明细表：列头 caption 不出现（「数据源」是常用词，不能拿它做整页包含判断）
        header = f"**{T('health_col_source')}**"
        assert header not in [c.value for c in at.caption]
        assert _row_buttons(at) == ["hc_probe", "hc_reload"]

    def test_cards_and_row_order_follow_severity(self, env, active_health_names):
        env.seed_health(_healthy("Gamma"), _degraded("Beta"), _down("Alpha"),
                        _stale("Epsilon"), _healthy("Delta"))
        at = _open("health")
        assert _metric(at, T("health_card_down")) == "1"
        assert _metric(at, T("health_card_degraded")) == "1"
        assert _metric(at, T("health_card_stale")) == "1"
        assert _metric(at, T("health_card_healthy")) == "2"
        # 主面板的行以 **名字** 结尾；侧边栏紧凑版的行后面还跟着「 · 状态」，据此区分
        order = [m.value for m in at.markdown
                 if "status-dot" in m.value and m.value.rstrip().endswith("**")]
        names = [next(n for n in HEALTH_NAMES if n in row) for row in order]
        assert names == ["Alpha", "Beta", "Epsilon", "Delta", "Gamma"]

    def test_rows_show_rate_error_and_action_buttons_by_state(self, env, active_health_names):
        env.seed_health(_down("Alpha"), _degraded("Beta"), _healthy("Gamma", 320))
        at = _open("health")
        text = _text(at)
        assert T("health_last_error").format(err="Beta 超时") in text
        assert "100%" in text and "320ms" in text  # Gamma：成功率 100% · 平均延迟
        assert _row_buttons(at) == ["hc_clear_Beta", "hc_probe", "hc_reload", "hc_retry_Alpha"]

    def test_rate_shows_dash_without_samples(self, env, active_health_names):
        env.seed_health(health.SourceHealth(source_name="Gamma"))
        at = _open("health")
        rate_caption = [c.value for c in at.caption if c.value in ("—", "100%")]
        assert "—" in rate_caption and "100%" not in rate_caption

    def test_reload_purges_orphans_without_network(self, env, active_health_names, monkeypatch):
        env.seed_health(_healthy("Alpha"), _healthy("Orphan"))
        # 首帧的会话级清理已经把孤儿条目清掉
        at = _open("health")
        assert health.get_health("Orphan").success_count == 0  # 不存在 → 新建空条目
        assert health.get_health("Alpha").success_count == 1
        env.seed_health(_healthy("LateOrphan"))
        assert health.get_health("LateOrphan").success_count == 1

        def _no_probe(*args, **kwargs):
            raise AssertionError("「重新读取」不应发起联网探测")

        monkeypatch.setattr("intelnexus.core.search.probe.probe_registry", _no_probe)
        _click(at, "hc_reload")
        assert health.get_health("LateOrphan").success_count == 0
        assert "**Alpha**" in _text(at)
        assert "LateOrphan" not in _text(at)

    def test_retry_button_clears_cooldown_of_down_source(self, env, active_health_names):
        entry = _down("Alpha")
        entry.last_attempt = (datetime.now() - timedelta(minutes=5)).isoformat()
        env.seed_health(entry, _healthy("Beta"))
        at = _open("health")
        assert health.view_status(health.get_health("Alpha")) == "down"
        _click(at, "hc_retry_Alpha")
        assert health.get_health("Alpha").last_attempt is None
        assert not _has(at.button, "hc_retry_Alpha")

    def test_clear_flag_resets_degraded_source(self, env, active_health_names):
        env.seed_health(_degraded("Beta"), _healthy("Gamma"))
        at = _open("health")
        _click(at, "hc_clear_Beta")
        cleared = health.get_health("Beta")
        assert cleared.status == "healthy"
        assert cleared.fail_count == 0 and cleared.consecutive_failures == 0
        assert not _has(at.button, "hc_clear_Beta")
        assert _metric(at, T("health_card_healthy")) == "2"

    def _probe(self, monkeypatch, outcomes, enabled=True):
        names = sorted({o.source_name for o in outcomes})
        monkeypatch.setattr(hd, "_probe_registry", lambda: _StubRegistry(
            *[_StubSource(n, enabled=enabled) for n in names]))
        monkeypatch.setattr("intelnexus.core.search.probe.probe_registry",
                            lambda registry, on_result=None, **kw: list(outcomes))

    def test_online_probe_renders_summary_and_failing_rows(
            self, env, active_health_names, monkeypatch):
        outcomes = [
            ProbeOutcome("Alpha", "ok", 820, 5), ProbeOutcome("Beta", "empty", 0, 0),
            ProbeOutcome("Gamma", "ok", 300, 2), ProbeOutcome("Delta", "ok", 150, 9),
            ProbeOutcome("Epsilon", "fail", 0, 0, "HTTP 503"),
            ProbeOutcome("Zeta", "timeout", 0, 0, "超时"),
            ProbeOutcome("Eta", "skip_no_proxy"),
            ProbeOutcome("Theta", "skip_disabled"),
        ]
        self._probe(monkeypatch, outcomes)
        at = _open("health")
        _click(at, "hc_probe")
        results = at.session_state["hc_probe_results"]
        assert len(results) == 8 and at.session_state["hc_probe_ts"]
        expected = T("health_probe_last_summary").format(
            ts=at.session_state["hc_probe_ts"], ok=4, bad=2, total=8)
        assert expected in [c.value for c in at.caption]
        text = _text(at)
        assert "Epsilon" in text and "Zeta" in text and "HTTP 503" in text
        assert "Theta" not in text  # 非连通行不列
        # 重绘后仍在，直到下次检测覆盖
        at.radio(key="main_nav_radio").set_value(main_tabs.TAB_HOME).run()
        open_tab(at, "health")
        assert expected in [c.value for c in at.caption]

    def test_online_probe_caps_failing_rows_at_six_with_overflow(self, env, active_health_names, monkeypatch):
        names = [f"Bad{i}" for i in range(8)]
        self._probe(monkeypatch, [ProbeOutcome(n, "fail", 0, 0, "x") for n in names])
        at = _open("health")
        _click(at, "hc_probe")
        text = _text(at)
        assert "Bad5" in text
        assert "Bad6" not in text and "Bad7" not in text
        assert "+2" in [c.value for c in at.caption]

    def test_online_probe_without_enabled_sources_warns(self, env, active_health_names, monkeypatch):
        self._probe(monkeypatch, [], enabled=False)
        at = _open("health")
        _click(at, "hc_probe")
        assert _alert(at, "warning", T("health_probe_no_sources"))

    def test_online_probe_registry_failure_shows_error(self, env, active_health_names, monkeypatch):
        def _boom():
            raise RuntimeError("注册表炸了")

        monkeypatch.setattr(hd, "_probe_registry", _boom)
        at = _open("health")
        _click(at, "hc_probe")
        assert _alert(at, "error", T("health_probe_registry_failed").format(err="注册表炸了"))

    @pytest.mark.parametrize("with_health", [False, True],
                             ids=["empty-table", "with-rows"])
    def test_briefing_feeds_section_replaced_by_pointer_hint(
            self, env, active_health_names, with_health):
        """审计方案 2：「测试全部简报源」与数据源管理批量测试重复，健康页只留一行指引。"""
        env.seed_sources(_source("FeedOnly", RSS_URL))
        if with_health:
            env.seed_health(health.SourceHealth(source_name="Alpha", success_count=1))
        at = _open("health")
        assert not at.exception, _exceptions(at)
        assert not _has(at.button, "hc_briefing_test_all")
        assert T("health_briefing_go_to_sources") in _text(at)
        assert "**FeedOnly**" not in _text(at)      # 简报源不再在健康页逐行列出


# ===========================================================================
# 跨分区联动
# ===========================================================================

class TestCrossTab:

    def test_batch_test_result_shows_up_in_health_tab(self, env, active_health_names, monkeypatch):
        monkeypatch.setattr("intelnexus.core.search.registry.get_registry",
                            lambda **kwargs: _StubRegistry(_StubSource("Alpha")))
        # 桩：声明本次测试走了真实抓取路径（真实 test_source 只在结论与被动口径
        # 等价时置 exercised_search）
        monkeypatch.setattr(src_store, "test_source", lambda url, fetch_type="web_engine",
                            timeout=10: {
                                **_fail(url, message="连接失败，请检查 URL 或代理配置"),
                                "exercised_search": True})
        # 预置源探针也打桩：此前这里对 14 个预置源发起真实 HTTP 探测，单条用例
        # 耗时随网络在 20–60s 间波动，网络差时会撞上 AppTest 的脚本超时而偶发失败
        monkeypatch.setattr("intelnexus.core.search.adapters.probe_source",
                            lambda rec, timeout=8: {
                                **_ok(rec.get("name"), 1, "内置源可用"),
                                "exercised_search": False})
        env.seed_sources(_source("Alpha", RSS_URL))
        at = _open("sources")
        _click(at, "bf_src_batch_test")
        open_tab(at, "health")
        assert _metric(at, T("health_card_degraded")) == "1"
        assert "**Alpha**" in _text(at)
        assert _has(at.button, "hc_clear_Alpha")

    def test_disabled_builtin_category_disappears_everywhere(self, env):
        """直接预置停用态（绕开 W4 的当轮报错），验证关注点在各分区的联动。"""
        env.watch.write_text(json.dumps({"cyber_vuln": {"enabled": False}}), "utf-8")
        at = _open("watch")
        assert not _has(at.toggle, "bf_toggle_cat_cyber_vuln")
        open_tab(at, "sources")
        _open_add(at)          # 添加表单在弹窗里：先打开添加弹窗
        at.checkbox(key="bf_source_purpose_briefing").set_value(True).run()
        assert WATCH_CATEGORIES["cyber_vuln"]["name"] not in \
            at.selectbox(key="bf_source_category_selector").options
        open_tab(at, "subs")
        assert not _has(at.checkbox, "bf_cat_cyber_vuln")
