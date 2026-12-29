"""站内检索凭证配置块 UI 回归（Streamlit AppTest）。

凭证入口不再位于侧边栏「搜索服务设置」面板，而是嵌在依赖站内检索的
数据源编辑框里（``ui/site_search_settings.render_site_search_config``，
由数据源管理页调用）。本文件锁定：
- 自动摘要逐家一行显示状态，Google 只填 Key → 「部分配置（还差 1 项）」；
- 下拉用后端 id 选项 + format_func 显示干净名称（不含策略词）；
- 标题/提示由声明动态拼接（不再写死站点名/厂商名）；
- 错误 kind 未知时兜底通用文案，不裸露 ``site_search_err_xxx`` 键名；
- 侧边栏已无全局服务设置面板，且侧栏渲染流程不再调用它。
"""
import inspect
import json

from streamlit.testing.v1 import AppTest

import intelnexus.config.search_settings as settings
from intelnexus.ui import sidebar
from intelnexus.ui import site_search_settings as sss

_RENDER_SCRIPT = """
import intelnexus.ui.site_search_settings as sss
sss.render_site_search_config("t")
"""


def _run_panel(monkeypatch, tmp_path, stored=None):
    cfg_path = tmp_path / "search_settings.json"
    cfg_path.write_text(json.dumps(stored or {}), encoding="utf-8")
    monkeypatch.setattr(settings, "SEARCH_SETTINGS_FILE", str(cfg_path))
    for env in ("NEWS_API_KEY", "BOCHA_API_KEY", "BRAVE_API_KEY",
                "GOOGLE_CSE_API_KEY", "GOOGLE_CSE_ID", "SITE_SEARCH_PROVIDER"):
        monkeypatch.delenv(env, raising=False)
    at = AppTest.from_string(_RENDER_SCRIPT, default_timeout=60).run()
    assert not at.exception, [e.value for e in at.exception]
    return at


def _all_text(at) -> str:
    parts = [c.value for c in at.caption]
    parts += [m.value for m in at.markdown]
    parts += [e.value for e in at.error]
    return "\n".join(parts)


def test_sidebar_has_no_global_service_panel():
    """全局「搜索服务设置」面板已整体移除：侧栏不再暴露入口与调用。"""
    assert not hasattr(sidebar, "_render_search_service_settings")
    assert not hasattr(sidebar, "_render_service_card")
    src = inspect.getsource(sidebar.render_sidebar)
    assert "search_service" not in src
    # 凭证块的渲染实现独立成模块，供数据源编辑框内嵌调用
    assert callable(sss.render_site_search_config)


def test_panel_renders_with_no_config(monkeypatch, tmp_path):
    at = _run_panel(monkeypatch, tmp_path, {})
    text = _all_text(at)

    # 站内检索：无任何配置时展开优先级最高一家（博查）的输入框
    assert "博查 API Key" in [t.label for t in at.text_input]
    assert "博查 Bocha：未配置" in text
    assert "站内检索服务（" in text  # 站点名由源声明动态拼
    # 说明凭证为多源共用
    assert "共用" in text


def test_panel_marks_google_key_only_as_partial(monkeypatch, tmp_path):
    """H5 回归：只填 Key 未填 CX 必须判「部分配置」并展开输入框。"""
    at = _run_panel(monkeypatch, tmp_path,
                    {"google_cse_api_key": "AIzaTestKey1234567890"})
    text = _all_text(at)

    assert "部分配置（还差 1 项）" in text
    assert "部分配置：还差 搜索引擎 ID（CX）" in text
    labels = [t.label for t in at.text_input]
    assert "Google CSE API Key" in labels
    assert "搜索引擎 ID（CX）" in labels
    # 掩码只露首尾，明文绝不回显
    assert "AIzaTestKey1234567890" not in text


def test_selectbox_uses_ids_and_clean_labels(monkeypatch, tmp_path):
    at = _run_panel(monkeypatch, tmp_path, {})
    box = at.selectbox[0]
    # 控件值仍是后端 id（"auto"），显示文案由 format_func 生成
    assert box.value == "auto"
    options = list(box.options)
    assert options[0] == "自动（优先 博查 Bocha）"
    assert "博查 Bocha" in options
    assert not any("推荐" in o or "国内直连" in o or "存量" in o for o in options)


def test_error_reason_prefers_provider_hint_and_falls_back():
    """后端专属 error_hints 优先；未知 kind 兜底，不裸露 key 名。"""
    hint = sss._site_search_error_reason("bocha", "quota", "zh")
    assert "余额" in hint
    fallback = sss._site_search_error_reason("bocha", "totally_unknown", "zh")
    assert fallback != "site_search_err_totally_unknown"
    assert fallback == "请求失败"
    generic = sss._site_search_error_reason("", "auth", "zh")
    assert "凭证无效" in generic


def test_card_title_is_built_from_source_specs(monkeypatch):
    """标题由 requires_provider=site_search 的源声明推导，而非写死站点名。"""
    monkeypatch.setattr(sss, "_site_scoped_source_labels", lambda lang="zh": [])
    assert sss._site_search_card_title("zh") == "站内检索服务"
    monkeypatch.setattr(sss, "_site_scoped_source_labels",
                        lambda lang="zh": ["微博"])
    assert "微博" in sss._site_search_card_title("zh")
