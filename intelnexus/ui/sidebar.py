import streamlit as st
import base64
import json
import os
from datetime import timedelta
from intelnexus.core.logger import get_logger
from intelnexus.ui.i18n import get_text, localize_llm_test_error
from intelnexus.ui.icons import icon
from intelnexus.core.ui.helpers import (
    SEARCH_MODES, DEFAULT_TOR_PORT,
    check_tor_status, find_tor_port, is_tor_running, get_tor_port,
)
from intelnexus.core.llm.utils import is_vision_model
from intelnexus.core.llm.models import (
    add_custom_model, get_custom_model_names, remove_custom_model,
    get_custom_models, get_model_config, update_custom_model, test_model_connection,
    add_custom_provider, get_custom_providers, remove_custom_provider,
    get_custom_provider_names, get_provider_config, update_custom_provider,
    test_provider_connection,
)
from intelnexus.search_app.darkweb import is_available as darkweb_available

logger = get_logger(__name__)




def _render_search_mode():
    """搜索模式选择 + 暗网设置"""
    from intelnexus.ui.icons import icon as _icon
    from intelnexus.ui._caches import cached_tor_state
    # widget key 预置默认值：number_input 只给 key= 不给 value=，避免
    # 「default value but also had its value set via Session State API」政策警告刷屏
    # Tor 端口探测走缓存（ttl=15），避免每次切 Tab 重复探测
    _cached_tor_port, _cached_tor_running = cached_tor_state()
    # R8（2026-10-20）：不再用 session 预置端口（浏览器前端残留状态会盖掉它，
    # 且 widget 实例化后 session 不可改写）。端口输入框改用 value= 显式默认值，
    # 首次渲染即显示探测到的存活端口——见 _render_darkweb_settings。
    st.markdown(f'<div class="sb-section"><span class="sb-section__label">{_icon("investigate", "sm", "blue")} {get_text("sidebar_mode_label")}</span></div>', unsafe_allow_html=True)

    # 方案一（智能路由）：「智能」置顶为默认——按查询主题自动路由，
    # 手动 5 模式收进高级折叠区供精确控制；暗网仅在 Tor 存活时出现在手动列表。
    from intelnexus.core.search.modes import SMART_MODE_KEY, SMART_GENERAL_KEY

    # 手动列表只暴露用户可选的 5 模式；smart/smart_general 是路由内部值
    manual_modes = [m for m in SEARCH_MODES.keys() if m != SMART_GENERAL_KEY]
    # 可见性基于 Tor 真实连接状态（自动探测常见 SOCKS 端口），而非 ENABLE_DARKWEB 开关
    tor_running = _cached_tor_running
    if not tor_running:
        manual_modes.remove("darkweb")  # Tor 未运行时隐藏死选项

    top = st.radio(
        "mode_top",
        [SMART_MODE_KEY, "manual"],
        format_func=lambda x: get_text("mode_smart") if x == SMART_MODE_KEY else get_text("mode_manual"),
        label_visibility="collapsed",
        index=0,
    )

    search_mode = SMART_MODE_KEY
    tor_port_used = DEFAULT_TOR_PORT
    if top == "manual":
        with st.expander(get_text("mode_manual"), expanded=True):
            search_mode = st.radio(
                "mode",
                manual_modes,
                format_func=lambda x: get_text(SEARCH_MODES[x][0]),
                label_visibility="collapsed",
                index=0,
            )
            if search_mode == "darkweb":
                tor_port_used = _render_darkweb_settings()
                if not tor_running:
                    st.error(get_text("darkweb_tor_offline_hint"))
    elif not tor_running:
        st.caption(get_text("smart_hint_no_tor"))

    # R15b（2026-10-21）：暗网增强——开启后智能路由的检索也会并发查询暗网源
    # （Ahmia 为主，约 +3-5s）。实体名不带安全词的威胁监测场景（如「华盛顿酒店」）
    # 由此覆盖；默认关闭，不改变智能路由既有行为。手动暗网模式不受影响。
    st.checkbox(get_text("darkweb_boost"), key="darkweb_boost",
                help=get_text("darkweb_boost_hint"))
    if st.session_state.get("darkweb_boost") and not tor_running:
        st.caption(get_text("darkweb_boost_no_tor"))

    # R16b（2026-10-21）：暗网增强的隐含前置条件可视化——全部取自已算状态，
    # 零网络成本；逐源真实检索的深度验证走 数据源状态 → 联网检测（互补不重复）。
    if st.session_state.get("darkweb_boost"):
        try:
            from intelnexus.search_app import darkweb as _dw
            _gate_ok = bool(_dw.is_available())
        except Exception:
            _gate_ok = False
        _tor_chip = (f"✓ Tor 已运行:{_cached_tor_port}" if _cached_tor_running
                     else "✗ Tor 未运行（scripts/start_tor.bat）")
        _chips = [f"{'✓' if _gate_ok else '✗'} 暗网源开关", _tor_chip]
        _custom_n = len(st.session_state.get("custom_onion_sites", []) or [])
        if _custom_n:
            _chips.append(f"✓ 自定义源 {_custom_n} 个")
        st.caption("暗网前置条件：" + " · ".join(_chips) + " ｜ 深度验证：数据源状态 → 联网检测")
    return search_mode

def _render_darkweb_settings():
    """暗网模式设置面板（Tor 端口/高级选项/自定义 onion 源）。返回所选 Tor 端口。"""
    with st.expander(get_text('darkweb_settings'), expanded=True):
        # R8：默认值 = 探测到的存活端口 → .env TOR_PROXY_PORT → 9150
        from intelnexus.core.search_constants import get_tor_proxy_port
        _detected_port = find_tor_port()
        _default_port = int(_detected_port or get_tor_proxy_port() or DEFAULT_TOR_PORT)
        tor_port = st.number_input(
            get_text("tor_port"),
            min_value=1,
            max_value=65535,
            value=_default_port,
            key="tor_port_sel"
        )

        # R4b（2026-10-20）：精确端口判定 + 非侵入提示。is_tor_running 会探测
        # 任意候选端口，「端口填错也显示已运行」会误导。改按所选端口精确探测；
        # 无监听但 Tor 在其他常见端口存活时给出提示（widget 实例化后
        # session_state 不可写，此处不改值——检索侧已在 search_pipeline 提交
        # 参数时自动改用存活端口，见 search_pipeline 的 R4b 补丁）。
        tor_running = check_tor_status(int(tor_port))
        if not tor_running:
            _detected = find_tor_port()
            if _detected:
                st.info(get_text("tor_port_autoswitch").format(detected=_detected))
                tor_port = _detected
                tor_running = True
        if tor_running:
            st.markdown(f"<span class='status-dot active'></span>{get_text('tor_running')}", unsafe_allow_html=True)
        else:
            st.markdown(f"<span class='status-dot error'></span>{get_text('tor_not_running')}", unsafe_allow_html=True)

        col_tor1, col_tor2 = st.columns([1, 1])
        with col_tor1:
            if st.button(get_text("detect_tor"), key="detect_tor_btn"):
                # cached_tor_state TTL 已拉长到 600s：手动点「检测」必须主动失效，
                # 否则按钮只 rerun、读到的还是 10 分钟前的旧探测结果
                from intelnexus.ui._caches import cached_tor_state
                cached_tor_state.clear()
                st.rerun()

        advanced_mode = st.checkbox(
            get_text("advanced_mode"),
            value=st.session_state.get("advanced_mode", False),
            help=get_text("advanced_mode_desc"),
            key="advanced_mode"
        )

        if not tor_running and advanced_mode:
            st.warning(f"{get_text('tor_not_running')} - {get_text('default_mode')}")

        st.divider()
        st.markdown(f"**{get_text('custom_onion_sites')}**")

        if "custom_onion_sites" not in st.session_state:
            st.session_state.custom_onion_sites = []

        with st.container():
            st.markdown(f"**{get_text('add_site')}**")
            col_site1, col_site2 = st.columns(2)
            with col_site1:
                new_site_name = st.text_input(get_text("site_name"), key="new_site_name", placeholder="My Site")
                new_site_url = st.text_input(get_text("site_url"), key="new_site_url",
                                             placeholder="http://xxx.onion/search?q={query}")
            with col_site2:
                new_site_auth = st.checkbox(get_text("site_need_auth"), key="new_site_auth")
                new_site_user = ""
                new_site_pass = ""
                if new_site_auth:
                    new_site_user = st.text_input(get_text("breached_username"), key="new_site_user")
                    new_site_pass = st.text_input(get_text("breached_password"), type="password", key="new_site_pass")

            st.caption(get_text("custom_site_url_hint"))

            if st.button(get_text("add_site"), key="add_site_btn"):
                if new_site_name and new_site_url:
                    # 入库前 URL 安全校验（协议/目标地址）；校验器不可用时放行原流程（仅记日志）
                    try:
                        from intelnexus.core.security.url_guard import validate_external_url
                        url_ok, url_reason = validate_external_url(new_site_url)
                    except Exception as e:
                        logger.warning(f"URL 校验器不可用，放行原流程: {e}")
                        url_ok, url_reason = True, ""
                    if not url_ok:
                        st.error(get_text(f"sec_url_{url_reason}"))
                    else:
                        new_site = {"name": new_site_name, "url": new_site_url}
                        if new_site_auth and new_site_user and new_site_pass:
                            encoded_pass = base64.b64encode(new_site_pass.encode("utf-8")).decode("utf-8")
                            new_site["auth"] = {"type": "basic", "username": new_site_user, "password": encoded_pass}
                        st.session_state.custom_onion_sites.append(new_site)
                        try:
                            os.makedirs("data", exist_ok=True)
                            with open("data/custom_onion_sites.json", "w", encoding="utf-8") as f:
                                json.dump(st.session_state.custom_onion_sites, f, ensure_ascii=False, indent=2)
                        except Exception as e:
                            logger.error(f"{get_text('briefing_save_site_failed')}: {e}")
                        st.success(f"OK — {get_text('site_saved')}")
                        st.rerun()

        try:
            sites_file = "data/custom_onion_sites.json"
            if os.path.exists(sites_file):
                with open(sites_file, "r", encoding="utf-8") as f:
                    loaded_sites = json.load(f)
                    if loaded_sites and not st.session_state.custom_onion_sites:
                        st.session_state.custom_onion_sites = loaded_sites
        except Exception:
            pass

        if st.session_state.custom_onion_sites:
            st.markdown(f"**{get_text('added_sites')}**")
            for i, site in enumerate(st.session_state.custom_onion_sites):
                col_site, col_del = st.columns([4, 1])
                with col_site:
                    auth_info = " (auth)" if site.get("auth") else ""
                    st.markdown(f"- {site.get('name', 'Unknown')}{auth_info}")
                with col_del:
                    if st.button(get_text("delete"), key=f"del_site_{i}"):
                        st.session_state.custom_onion_sites.pop(i)
                        try:
                            with open("data/custom_onion_sites.json", "w", encoding="utf-8") as f:
                                json.dump(st.session_state.custom_onion_sites, f, ensure_ascii=False, indent=2)
                        except Exception:
                            pass
                        st.rerun()
        else:
            st.markdown(f"_{get_text('no_sites')}_")

    return int(st.session_state.get("tor_port_sel", DEFAULT_TOR_PORT))

def _render_source_health():
    """数据源健康状态面板（侧边栏紧凑入口）。

    数据推导与渲染统一在 ``ui.health_dashboard`` / ``ui.health_view``，本函数
    只做三件事：取快照、会话首帧清理僵尸条目、用带异常计数的标题开 expander。

    历史包袱（已解决）：旧实现在这里自己算一套明细（5 列挤压、无失败原因、
    不排序、按 JSON 插入序），与简报中心面板各算一套，口径与顺序都不一致。
    """
    try:
        from intelnexus.ui.health_dashboard import (
            compact_title, load_snapshot, purge_once, render_health_compact)
        snapshot = load_snapshot()
    except Exception as e:
        logger.warning(f"侧边栏健康面板不可用: {e}")
        return

    # 会话首帧一次性清理测试残留/已删源的僵尸条目（与简报中心面板共用旗标）
    purge_once(snapshot.active_names)

    with st.expander(compact_title(snapshot), expanded=False):
        render_health_compact(snapshot)


def _load_ui_settings_for_persist(ui_settings_file: str):
    """读取 ui_settings.json，返回 (settings, allow_persist)。

    读失败（文件被占用 / 锁竞争 / 内容损坏）返回 read_for_update 的 None，
    此时绝不能就地新建空 dict 让上层写回——那会把文件里其它字段一起抹掉
    （当前只有 last_model，但字段只会越加越多，先把洞堵上）。
    allow_persist=False 即「本次不得持久化」。

    独立成纯函数是为了能脱开 Streamlit 运行时做单测：_render_model_settings
    里的模型选项来自 cached_model_choices()，带 Ollama HTTP 探测，未运行时
    约 3s，任何 AppTest 脚本都会被它的执行时限耗死。
    """
    from intelnexus.core.settings.file_lock import read_for_update

    ui_settings = read_for_update(ui_settings_file)
    if ui_settings is None:
        logger.warning("读取 ui_settings.json 失败，跳过本次模型选择持久化")
        return {}, False
    if not isinstance(ui_settings, dict):
        return {}, True
    return ui_settings, True


def _render_model_settings():
    """模型选择（核心设置）"""
    from intelnexus.ui._caches import cached_model_choices
    # 单行带图标区块标题：与 sidebar_mode_label 同风格（英文 · 中文，i18n 单键）
    st.markdown(f'<div class="sb-section"><span class="sb-section__label">{icon("ai_model", "sm", "blue")} {get_text("sidebar_model_label")}</span></div>', unsafe_allow_html=True)

    # 模型选项含 Ollama HTTP 探测，走缓存（ttl=30）避免每次切 Tab 重探（Ollama 未运行时会卡约 3s）
    model_options = cached_model_choices()
    if not model_options:
        st.info(get_text("no_model_hint"))
        model = None
    else:
        # 加载上次选择的模型（持久化到 data/ui_settings.json）
        from intelnexus.config.paths import get_data_dir
        from intelnexus.core.settings.file_lock import safe_write_json
        ui_settings_file = os.path.join(get_data_dir(), "ui_settings.json")
        ui_settings, allow_persist = _load_ui_settings_for_persist(ui_settings_file)
        saved_model = ui_settings.get("last_model", "")
        
        # 计算默认索引：优先使用上次选择的模型，否则用第一个
        default_index = 0
        if saved_model and saved_model in model_options:
            default_index = model_options.index(saved_model)
        
        # 标题已含「AI模型」文案，折叠 selectbox 标签避免第二行重复（与参照区 radio 的 label_visibility 处理一致）
        model = st.selectbox(
            get_text("llm_model"),
            model_options,
            index=default_index,
            label_visibility="collapsed",
            key="model_selectbox",
        )
        
        # 保存选择（仅当模型变化时；读失败时跳过持久化，避免覆盖）
        if allow_persist and model != saved_model:
            ui_settings["last_model"] = model
            safe_write_json(ui_settings_file, ui_settings)
        
        if is_vision_model(model):
            st.warning(get_text("vision_model_warning").format(model=model))

    return model


def _render_advanced_settings():
    """高级设置（线程数 + 语言 + 自定义模型）"""
    with st.expander(get_text("sidebar_advanced_settings"), expanded=False):
        # 线程数
        threads = st.slider(get_text("threads"), 1, 16, 5, key="threads_slider")

        # 语言选择
        lang_options = {get_text("zh"): "zh", get_text("en"): "en"}
        selected_lang = st.selectbox(get_text("language"), list(lang_options.keys()),
                                      index=0 if st.session_state.lang == "zh" else 1,
                                      key="lang_selector")
        if lang_options.get(selected_lang) != st.session_state.lang:
            st.session_state.lang = lang_options[selected_lang]
            st.rerun()

        # 自定义模型
        _render_custom_models()

    return threads


def _render_custom_models():
    """自定义模型管理：添加 / 编辑 / 测试连接 / 删除"""
    from intelnexus.ui._caches import cached_model_choices
    st.markdown(f'<div class="sb-section"><span class="sb-section__label">{icon("layers", "sm", "blue")} {get_text("sidebar_custom_models_label")}</span></div>', unsafe_allow_html=True)

    MODEL_TYPES = [
        "OpenAI", "Azure OpenAI", "Anthropic", "Google", "Cohere",
        "Mistral", "DeepSeek", "Ollama",
        get_text("model_type_qwen"), get_text("model_type_zhipu"),
        get_text("model_type_baidu"), get_text("model_type_xunfei"),
        "Moonshot", "01.AI",
    ]

    DEFAULT_BASE_URLS = {
        "OpenAI": "https://api.openai.com/v1",
        "Azure OpenAI": "",
        "DeepSeek": "https://api.deepseek.com",
        "Anthropic": "https://api.anthropic.com",
        "Google": "https://generativelanguage.googleapis.com/v1beta",
        "Ollama": "http://127.0.0.1:11434",
        "Moonshot": "https://api.moonshot.cn/v1",
        get_text("model_type_qwen"): "https://dashscope.aliyuncs.com/compatible-mode/v1",
        get_text("model_type_zhipu"): "https://open.bigmodel.cn/api/paas/v4",
        get_text("model_type_baidu"): "https://aip.baidubce.com/rpc/2.0/ai_custom/v1/wenxinworkshop",
        get_text("model_type_xunfei"): "https://spark-api-open.xf-yun.com/v1",
        "01.AI": "https://api.01.ai/v1",
        "Cohere": "https://api.cohere.ai",
        "Mistral": "https://api.mistral.ai/v1",
    }

    MULTI_BASE_URLS = {
        "DeepSeek": [
            ("OpenAI 格式 (https://api.deepseek.com)", "https://api.deepseek.com"),
            ("Anthropic 格式 (https://api.deepseek.com/anthropic)", "https://api.deepseek.com/anthropic"),
        ],
        "Azure OpenAI": [
            ("自定义", ""),
        ],
    }

    # 动态添加自定义供应商到模型类型列表
    custom_providers = get_custom_providers()
    for provider in custom_providers:
        pname = provider["name"]
        if pname not in MODEL_TYPES:
            MODEL_TYPES.append(pname)
        if pname not in DEFAULT_BASE_URLS:
            DEFAULT_BASE_URLS[pname] = provider.get("base_url", "")

    # ---- 已有模型列表 ----
    # 列表标题已并入区块单行标题（sidebar_custom_models_label），不再单独渲染一行加粗文案；
    # 列表本体（紧凑间距容器 + 等宽等距按钮行）保持不变。
    custom_models = get_custom_models()
    if custom_models:
        # 外层容器统一小间距，压缩模型条目之间的垂直留白（替代侧边栏默认 1rem gap）；
        # key="cm_list" 使框架渲染 .st-key-cm_list 包装类，供 5c CSS 锚定条目分隔线（净化器无法剥离）
        with st.container(gap="small", key="cm_list"):
            for model in custom_models:
                mname = model["name"]
                mtype = model.get("type", "")
                editing_key = f"editing_{mname}"
                is_editing = st.session_state.get(editing_key, False)

                # 信息+按钮行整体包入容器归组；gap=8 保证名称行与按钮行之间恒定的 8px
                # 垂直间隔（gap=None 会因框架对 markdown 容器的 -1rem 补偿 margin 导致按钮行上移侵蚀文字）
                with st.container(gap=8):
                    # 模型信息
                    st.markdown(f"**{mname}** ` `{mtype}` `")

                    # 按钮行：等宽 columns + stretch 按钮，保证三按钮宽度一致、间隔严格相等（单层，不嵌套）
                    # 提示消息一律收集后在按钮行下方整行渲染：侧边栏里 1/2、1/3 宽的按钮列
                    # 会把「模型已存在」这类提示折成竖条（与网络代理/订阅者卡片同一口径）
                    _row_msg = None
                    _test_clicked = False
                    if is_editing:
                        btn_save, btn_cancel = st.columns(2, gap="small")
                        with btn_save:
                            if st.button(get_text("save_changes"), key=f"save_{mname}", type="primary", width="stretch"):
                                new_config = {
                                    "model_name": st.session_state.get(f"edit_model_id_{mname}", ""),
                                    "base_url": st.session_state.get(f"edit_base_url_{mname}", ""),
                                    "api_key": st.session_state.get(f"edit_api_key_{mname}", ""),
                                }
                                new_type = st.session_state.get(f"edit_type_{mname}", mtype)
                                new_display_name = st.session_state.get(f"edit_display_name_{mname}", "").strip()
                                if new_display_name and new_display_name != mname and new_display_name in get_custom_model_names():
                                    _row_msg = ("error", get_text("model_exists"))
                                elif update_custom_model(mname, new_type, new_config, new_name=new_display_name):
                                    st.success(get_text("model_update_success"))
                                    cached_model_choices.clear()  # 模型选项已变，刷新缓存
                                    st.session_state[editing_key] = False
                                    st.rerun()
                                else:
                                    _row_msg = ("error", get_text("error"))
                        with btn_cancel:
                            if st.button(get_text("cancel_edit"), key=f"cancel_{mname}", width="stretch"):
                                st.session_state[editing_key] = False
                                st.rerun()
                    else:
                        btn_edit, btn_test, btn_del = st.columns(3, gap="small")
                        with btn_edit:
                            if st.button(get_text("edit_model"), key=f"edit_{mname}", width="stretch"):
                                mconfig = get_model_config(mname)
                                cfg = mconfig.get("config", {}) if mconfig else {}
                                _norm_type = next((t for t in MODEL_TYPES if t.lower() == mtype.lower()), mtype)
                                st.session_state[f"edit_display_name_{mname}"] = mname
                                st.session_state[f"edit_type_{mname}"] = _norm_type
                                st.session_state[f"edit_model_id_{mname}"] = cfg.get("model_name", "")
                                st.session_state[f"edit_base_url_{mname}"] = cfg.get("base_url", "")
                                st.session_state[f"edit_api_key_{mname}"] = cfg.get("api_key", "")
                                st.session_state[editing_key] = True
                                st.rerun()
                        with btn_test:
                            if st.button(get_text("test_connection"), key=f"test_{mname}", width="stretch"):
                                _test_clicked = True
                        with btn_del:
                            if st.button(get_text("delete"), key=f"delete_{mname}", width="stretch"):
                                if remove_custom_model(mname):
                                    st.success(get_text("deleted"))
                                    cached_model_choices.clear()  # 模型选项已变，刷新缓存
                                    st.rerun()

                    # 连接测试与保存报错在按钮行下方整行显示（加载圈也不再挤在 1/3 窄列里）
                    if _test_clicked:
                        mconfig = get_model_config(mname)
                        if mconfig:
                            with st.spinner(get_text("testing_connection")):
                                ok, msg = test_model_connection(
                                    mconfig.get("type", ""),
                                    mconfig.get("config", {}),
                                )
                            if ok:
                                st.success(get_text("connection_success"))
                            else:
                                st.error(localize_llm_test_error(msg))
                    if _row_msg:
                        getattr(st, _row_msg[0])(_row_msg[1])

                # 编辑表单（展开在模型条目下方，同样归入容器保持条目分组一致）
                if is_editing:
                    with st.container(gap=None):
                        prev_type_key = f"_prev_edit_type_{mname}"
                        cur_edit_type = st.session_state.get(f"edit_type_{mname}", mtype)
                        if prev_type_key not in st.session_state:
                            st.session_state[prev_type_key] = cur_edit_type
                        elif cur_edit_type != st.session_state[prev_type_key]:
                            if cur_edit_type in MULTI_BASE_URLS:
                                st.session_state[f"edit_base_url_{mname}"] = MULTI_BASE_URLS[cur_edit_type][0][1]
                            elif cur_edit_type in DEFAULT_BASE_URLS:
                                st.session_state[f"edit_base_url_{mname}"] = DEFAULT_BASE_URLS[cur_edit_type]
                            st.session_state[prev_type_key] = cur_edit_type

                        st.text_input(
                            get_text("model_name"),
                            key=f"edit_display_name_{mname}",
                        )
                        edit_type = st.selectbox(
                            get_text("model_type"),
                            MODEL_TYPES,
                            key=f"edit_type_{mname}",
                        )
                        st.text_input(
                            get_text("model_id"),
                            key=f"edit_model_id_{mname}",
                        )

                        if edit_type in MULTI_BASE_URLS:
                            options = MULTI_BASE_URLS[edit_type]
                            labels = [opt[0] for opt in options]
                            cur_url = st.session_state.get(f"edit_base_url_{mname}", "")
                            cur_label = next((lbl for lbl, url in options if url == cur_url), labels[0])
                            sel_label = st.selectbox(
                                get_text("base_url"),
                                labels,
                                index=labels.index(cur_label) if cur_label in labels else 0,
                                key=f"edit_base_url_format_{mname}",
                            )
                            st.session_state[f"edit_base_url_{mname}"] = options[labels.index(sel_label)][1]
                        else:
                            st.text_input(
                                get_text("base_url"),
                                key=f"edit_base_url_{mname}",
                            )

                        st.text_input(
                            get_text("api_key"),
                            type="password",
                            key=f"edit_api_key_{mname}",
                        )

                        if st.button(get_text("test_connection"), key=f"test_edit_{mname}", width="stretch"):
                            test_config = {
                                "model_name": st.session_state.get(f"edit_model_id_{mname}", ""),
                                "base_url": st.session_state.get(f"edit_base_url_{mname}", ""),
                                "api_key": st.session_state.get(f"edit_api_key_{mname}", ""),
                            }
                            test_type = st.session_state.get(f"edit_type_{mname}", mtype)
                            with st.spinner(get_text("testing_connection")):
                                ok, msg = test_model_connection(test_type, test_config)
                                if ok:
                                    st.success(get_text("connection_success"))
                                else:
                                    st.error(localize_llm_test_error(msg))

                # 条目分隔线：标准 st.divider()，由 5c CSS 通过 .st-key-cm_list 容器锚定（4px 紧凑 margin）
                st.divider()

    # ---- 添加新模型（按钮折叠，不使用 expander 避免嵌套） ----
    show_add = st.session_state.get("show_add_model", False)
    if st.button(get_text("add_new_model"), key="toggle_add_model"):
        st.session_state["show_add_model"] = not show_add
        st.rerun()

    if show_add:
        custom_model_name = st.text_input(get_text("model_name"), key="custom_model_name")
        model_type = st.selectbox(
            get_text("model_type"),
            MODEL_TYPES,
            key="model_type_selector",
        )

        if model_type in MULTI_BASE_URLS:
            options = MULTI_BASE_URLS[model_type]
            labels = [opt[0] for opt in options]
            selected_label = st.selectbox(get_text("base_url"), labels, key="add_base_url_format")
            base_url = options[labels.index(selected_label)][1]
        else:
            default_url = DEFAULT_BASE_URLS.get(model_type, "")
            if model_type != st.session_state.get("_prev_add_model_type", ""):
                st.session_state["add_model_base_url"] = default_url
                st.session_state["_prev_add_model_type"] = model_type
            base_url = st.text_input(
                get_text("base_url"),
                key="add_model_base_url",
            )

        api_key = st.text_input(get_text("api_key"), type="password", key="add_model_api_key")
        model_id = st.text_input(get_text("model_id"), key="add_model_id")

        # 三个按钮横排按内容宽度排列；提示统一放到按钮行下方整行渲染
        _add_msg = None
        _test_clicked = False
        with st.container(horizontal=True, gap="small"):
            if st.button(get_text("add_model"), type="primary"):
                if custom_model_name and model_id and base_url:
                    config = {"model_name": model_id, "base_url": base_url, "api_key": api_key}
                    if add_custom_model(custom_model_name, model_type.lower(), config):
                        st.success(get_text("model_add_success"))
                        cached_model_choices.clear()  # 模型选项已变，刷新缓存
                        st.rerun()
                    else:
                        _add_msg = ("error", get_text("model_exists"))
                else:
                    _add_msg = ("error", get_text("fill_fields"))
            if st.button(get_text("cancel_add")):
                st.session_state["show_add_model"] = False
                st.rerun()
            if st.button(get_text("test_connection"), key="test_new_model"):
                _test_clicked = True

        if _add_msg:
            getattr(st, _add_msg[0])(_add_msg[1])
        if _test_clicked:
            if model_id and base_url:
                with st.spinner(get_text("testing_connection")):
                    config = {"model_name": model_id, "base_url": base_url, "api_key": api_key}
                    ok, msg = test_model_connection(model_type.lower(), config)
                if ok:
                    st.success(msg)
                else:
                    st.error(localize_llm_test_error(msg))
            else:
                st.error(get_text("fill_fields"))

    # ---- 自定义供应商 ----
    _render_custom_providers()


def _render_custom_providers():
    """自定义供应商管理：添加 / 编辑 / 删除"""
    st.markdown(f'<div class="sb-section"><span class="sb-section__label">{icon("plug", "sm", "blue")} {get_text("sidebar_custom_providers_label")}</span></div>', unsafe_allow_html=True)

    # ---- 已有供应商列表 ----
    # 列表标题已并入区块单行标题（sidebar_custom_providers_label），不再单独渲染一行加粗文案。
    custom_providers = get_custom_providers()
    if custom_providers:
        # 外层容器统一小间距，压缩供应商条目之间的垂直留白（与模型列表保持一致）；
        # key="cp_list" 使框架渲染 .st-key-cp_list 包装类，供 5c CSS 锚定条目分隔线（净化器无法剥离）
        with st.container(gap="small", key="cp_list"):
            for provider in custom_providers:
                pname = provider["name"]
                purl = provider.get("base_url", "")
                premark = provider.get("remark", "")
                editing_key = f"editing_provider_{pname}"
                is_editing = st.session_state.get(editing_key, False)

                # 信息+按钮行整体包入容器归组；gap=8 保证名称行与按钮行之间恒定的 8px 垂直间隔
                # （与模型列表一致；详见 _render_custom_models 内同类注释）
                with st.container(gap=8):
                    # 供应商信息
                    display_text = f"**{pname}**"
                    if premark:
                        display_text += f" *{premark}*"
                    display_text += f" `{purl}`"
                    st.markdown(display_text)

                    # 按钮行：等宽 columns + stretch 按钮，保证三按钮宽度一致、间隔严格相等
                    # 提示消息收集后在按钮行下方整行渲染（与模型列表同一口径）
                    _row_msg = None
                    _test_clicked = False
                    if is_editing:
                        btn_save, btn_cancel, btn_test = st.columns(3, gap="small")
                        with btn_save:
                            if st.button(get_text("save_changes"), key=f"save_provider_{pname}", type="primary", width="stretch"):
                                new_config = {
                                    "base_url": st.session_state.get(f"edit_provider_url_{pname}", ""),
                                    "remark": st.session_state.get(f"edit_provider_remark_{pname}", ""),
                                    "website": st.session_state.get(f"edit_provider_website_{pname}", ""),
                                    "api_key": st.session_state.get(f"edit_provider_api_key_{pname}", ""),
                                    "api_format": st.session_state.get(f"edit_provider_api_format_{pname}", "openai"),
                                    "auth_field": st.session_state.get(f"edit_provider_auth_field_{pname}", "Authorization"),
                                }
                                if update_custom_provider(pname, **new_config):
                                    st.success(get_text("provider_added"))
                                    st.session_state[editing_key] = False
                                    st.rerun()
                                else:
                                    _row_msg = ("error", get_text("error"))
                        with btn_cancel:
                            if st.button(get_text("cancel_edit"), key=f"cancel_provider_{pname}", width="stretch"):
                                st.session_state[editing_key] = False
                                st.rerun()
                        with btn_test:
                            if st.button(get_text("test_connection"), key=f"test_provider_{pname}", width="stretch"):
                                _test_clicked = True
                    else:
                        btn_edit, btn_del, btn_test = st.columns(3, gap="small")
                        with btn_edit:
                            if st.button(get_text("edit_provider"), key=f"edit_provider_{pname}", width="stretch"):
                                pconfig = get_provider_config(pname)
                                if pconfig:
                                    st.session_state[f"edit_provider_url_{pname}"] = pconfig.get("base_url", "")
                                    st.session_state[f"edit_provider_remark_{pname}"] = pconfig.get("remark", "")
                                    st.session_state[f"edit_provider_website_{pname}"] = pconfig.get("website", "")
                                    st.session_state[f"edit_provider_api_key_{pname}"] = pconfig.get("api_key", "")
                                    st.session_state[f"edit_provider_api_format_{pname}"] = pconfig.get("api_format", "openai")
                                    st.session_state[f"edit_provider_auth_field_{pname}"] = pconfig.get("auth_field", "Authorization")
                                st.session_state[editing_key] = True
                                st.rerun()
                        with btn_del:
                            if st.button(get_text("delete_provider"), key=f"delete_provider_{pname}", width="stretch"):
                                if remove_custom_provider(pname):
                                    st.success(get_text("provider_deleted"))
                                    st.rerun()
                        with btn_test:
                            if st.button(get_text("test_connection"), key=f"test_provider_list_{pname}", width="stretch"):
                                _test_clicked = True

                    # 连接测试与保存报错在按钮行下方整行显示
                    if _test_clicked:
                        if is_editing:
                            test_url = st.session_state.get(f"edit_provider_url_{pname}", "")
                            test_key = st.session_state.get(f"edit_provider_api_key_{pname}", "")
                            test_format = st.session_state.get(f"edit_provider_api_format_{pname}", "openai")
                        else:
                            pconfig = get_provider_config(pname)
                            test_url = pconfig.get("base_url", "") if pconfig else provider.get("base_url", "")
                            test_key = pconfig.get("api_key", "") if pconfig else ""
                            test_format = pconfig.get("api_format", "openai") if pconfig else provider.get("api_format", "openai")
                        with st.spinner(get_text("testing_connection")):
                            ok, msg = test_provider_connection(test_url, test_key, test_format)
                        if ok:
                            st.success(msg)
                        else:
                            st.error(msg)
                    if _row_msg:
                        getattr(st, _row_msg[0])(_row_msg[1])

                # 编辑表单（归入容器保持条目分组一致）
                if is_editing:
                    with st.container(gap=None):
                        row1_col1, row1_col2 = st.columns(2)
                        with row1_col1:
                            st.text_input(
                                get_text("provider_name"),
                                key=f"edit_provider_name_{pname}",
                                value=pname,
                                disabled=True,
                            )
                        with row1_col2:
                            st.text_input(
                                get_text("provider_remark"),
                                key=f"edit_provider_remark_{pname}",
                            )

                        st.text_input(
                            get_text("provider_website"),
                            key=f"edit_provider_website_{pname}",
                        )

                        st.text_input(
                            get_text("provider_api_key"),
                            type="password",
                            key=f"edit_provider_api_key_{pname}",
                        )

                        st.text_input(
                            get_text("base_url"),
                            key=f"edit_provider_url_{pname}",
                        )

                        with st.expander(get_text("provider_advanced_options"), expanded=False):
                            st.caption(get_text("provider_advanced_hint"))
                            api_format_options = ["openai", "anthropic", "custom"]
                            st.selectbox(
                                get_text("provider_api_format"),
                                api_format_options,
                                key=f"edit_provider_api_format_{pname}",
                            )
                            st.text_input(
                                get_text("provider_auth_field"),
                                key=f"edit_provider_auth_field_{pname}",
                            )

                # 条目分隔线：标准 st.divider()，由 5c CSS 通过 .st-key-cp_list 容器锚定（4px 紧凑 margin）
                st.divider()

    # ---- 添加新供应商（按钮折叠） ----
    show_add_provider = st.session_state.get("show_add_provider", False)
    if st.button(get_text("add_new_provider"), key="toggle_add_provider"):
        st.session_state["show_add_provider"] = not show_add_provider
        st.rerun()

    if show_add_provider:
        row1_col1, row1_col2 = st.columns(2)
        with row1_col1:
            provider_name = st.text_input(
                get_text("provider_name"),
                key="add_provider_name",
                placeholder=get_text("provider_name_placeholder"),
            )
        with row1_col2:
            provider_remark = st.text_input(
                get_text("provider_remark"),
                key="add_provider_remark",
                placeholder=get_text("provider_remark_placeholder"),
            )

        provider_website = st.text_input(
            get_text("provider_website"),
            key="add_provider_website",
            placeholder=get_text("provider_website_placeholder"),
        )

        provider_api_key = st.text_input(
            get_text("provider_api_key"),
            type="password",
            key="add_provider_api_key",
        )

        provider_url = st.text_input(
            get_text("base_url"),
            key="add_provider_url",
        )
        st.caption(get_text("provider_base_url_hint"))

        with st.expander(get_text("provider_advanced_options"), expanded=False):
            st.caption(get_text("provider_advanced_hint"))
            api_format_options = ["openai", "anthropic", "custom"]
            provider_api_format = st.selectbox(
                get_text("provider_api_format"),
                api_format_options,
                key="add_provider_api_format",
            )
            provider_auth_field = st.text_input(
                get_text("provider_auth_field"),
                key="add_provider_auth_field",
                value="Authorization",
            )

        # 三个按钮横排按内容宽度排列；提示统一放到按钮行下方整行渲染
        _add_msg = None
        _test_clicked = False
        with st.container(horizontal=True, gap="small"):
            if st.button(get_text("add_provider"), type="primary"):
                if provider_name:
                    if add_custom_provider(
                        name=provider_name,
                        base_url=provider_url,
                        remark=provider_remark,
                        website=provider_website,
                        api_key=provider_api_key,
                        api_format=provider_api_format,
                        auth_field=provider_auth_field,
                    ):
                        st.success(get_text("provider_added"))
                        st.rerun()
                    else:
                        _add_msg = ("error", get_text("provider_exists"))
                else:
                    _add_msg = ("error", get_text("fill_fields"))
            if st.button(get_text("cancel_add"), key="cancel_add_provider"):
                st.session_state["show_add_provider"] = False
                st.rerun()
            if st.button(get_text("test_connection"), key="test_new_provider"):
                _test_clicked = True

        if _add_msg:
            getattr(st, _add_msg[0])(_add_msg[1])
        if _test_clicked:
            with st.spinner(get_text("testing_connection")):
                ok, msg = test_provider_connection(provider_url, provider_api_key, provider_api_format)
            if ok:
                st.success(msg)
            else:
                st.error(msg)


def _render_proxy_settings():
    """网络代理设置：自动检测系统代理 + 手动覆盖 + 连接测试"""
    with st.expander(get_text("proxy_settings"), expanded=False):
        try:
            from intelnexus.config.proxy_settings import (
                get_proxy_settings, save_proxy_settings,
                test_proxy_connection, _normalize_proxy_url,
            )
            from intelnexus.ui._caches import cached_system_proxy
        except Exception as e:
            logger.warning(f"代理设置模块不可用: {e}")
            return

        current = get_proxy_settings()
        source_labels = {
            "manual": get_text("proxy_source_manual"),
            "system": get_text("proxy_source_system"),
            "env": get_text("proxy_source_env"),
            "none": get_text("proxy_source_none"),
        }
        source_label = source_labels.get(current["source"], current["source"])
        if current.get("active_source") == "backup":
            source_label = get_text("proxy_source_backup")
        current_url = current.get("proxy_url", "")

        # 当前状态展示
        if current_url:
            st.caption(f"{get_text('proxy_current_source')}: **{source_label}** — `{current_url}`")
        else:
            st.caption(f"{get_text('proxy_current_source')}: **{source_label}**")

        # 自动检测开关
        auto_detect = st.checkbox(
            get_text("proxy_auto_detect"),
            value=current.get("auto_detect", True),
            help=get_text("proxy_auto_detect_hint"),
            key="proxy_auto_detect_cb",
        )

        # 系统代理实时检测值（只读展示，走缓存 ttl=60 避免每次重探）
        sys_proxy = cached_system_proxy()
        if sys_proxy:
            st.markdown(
                f"<div class='stCaption'>{icon('search', size='sm', color='gray')} "
                f"{get_text('proxy_source_system')}: <code>{sys_proxy}</code></div>",
                unsafe_allow_html=True,
            )

        # 手动输入：主代理 + 备用代理（主端口不通自动切备）
        manual_url = st.text_input(
            get_text("proxy_manual_url"),
            value=current.get("manual_url", ""),
            placeholder=get_text("proxy_manual_placeholder"),
            key="proxy_manual_input",
        )
        st.caption(get_text("proxy_manual_hint"))

        backup_input = st.text_input(
            get_text("proxy_backup_url"),
            value=current.get("manual_backup_url", ""),
            placeholder=get_text("proxy_backup_placeholder"),
            key="proxy_backup_input",
        )
        st.caption(get_text("proxy_backup_hint"))

        # 操作按钮：横向容器按内容宽度排布（等宽三等分会把按钮拉开、把测试结果
        # 挤进 1/3 窄列折成竖条，已按此口径统一）
        _save_clicked = _test_clicked = _clear_clicked = False
        with st.container(horizontal=True, gap="small"):
            if st.button(get_text("proxy_save_btn"), key="proxy_save_btn"):
                _save_clicked = True
            if st.button(get_text("proxy_test_btn"), key="proxy_test_btn"):
                _test_clicked = True
            if st.button(get_text("proxy_clear_btn"), key="proxy_clear_btn"):
                _clear_clicked = True

        # 测试结果占满整行宽度，不再被按钮列挤成窄框
        if _save_clicked:
            save_proxy_settings({
                "proxy_url": manual_url.strip(),
                "proxy_url_backup": backup_input.strip(),
                "auto_detect": auto_detect,
            })
            st.success(get_text("proxy_saved"))
            st.rerun()
        if _test_clicked:
            targets = []
            primary_test = _normalize_proxy_url(manual_url.strip()) if manual_url.strip() else current.get("primary_url", "")
            if primary_test:
                targets.append((get_text("proxy_primary_label"), primary_test))
            backup_test = _normalize_proxy_url(backup_input.strip()) if backup_input.strip() else current.get("backup_url", "")
            if backup_test:
                targets.append((get_text("proxy_backup_label"), backup_test))
            if targets:
                with st.spinner(get_text("proxy_testing")):
                    results = [(label, *test_proxy_connection(url)) for label, url in targets]
                for label, ok, msg in results:
                    if ok:
                        st.success(f"{label} — {get_text('proxy_test_ok')}: {msg}")
                    else:
                        st.error(f"{label} — {get_text('proxy_test_fail')}: {msg}")
            else:
                st.warning(get_text("proxy_source_none"))
        if _clear_clicked:
            save_proxy_settings({
                "proxy_url": "", "proxy_url_backup": "", "auto_detect": auto_detect,
            })
            st.info(get_text("proxy_cleared"))
            st.rerun()


def _render_task_status_indicator():
    """侧边栏后台任务状态指示器。

    搜索或简报任务运行期间显示可见的进度信息，
    让用户知道后台有任务在运行（即使他们已切换到其他 Tab）。
    无任务时不渲染任何内容。

    注意：本函数只读当前快照、负责单次渲染；运行期的每秒刷新由
    ``_render_task_status_indicator_live`` 的 fragment 轮询驱动。
    """
    tasks = _collect_running_tasks()

    for task_id, state in tasks:
        phase = state.get("phase", "")
        message = state.get("message", "")
        progress = state.get("progress", 0.0)
        task_label = get_text(f"task_{task_id}_running")
        st.markdown(
            f'<div style="background:var(--bg-card, #f5f5f5);border-radius:6px;'
            f'padding:8px 12px;margin-bottom:8px;border-left:3px solid var(--accent-blue, #4a90d9);">'
            f'<div style="font-size:12px;color:var(--wb-text-secondary,#666);">{task_label}</div>'
            f'<div style="font-size:13px;font-weight:500;margin-top:2px;">{message}</div>'
            f'<div style="background:#e0e0e0;border-radius:3px;height:4px;margin-top:4px;">'
            f'<div style="background:var(--accent-blue, #4a90d9);height:100%;border-radius:3px;'
            f'width:{int(progress*100)}%;transition:width 0.3s;"></div></div></div>',
            unsafe_allow_html=True,
        )


def _collect_running_tasks():
    """读取 TaskRunner 快照，返回当前 running 的 (task_id, state) 列表。"""
    try:
        from intelnexus.core.task_runner import get_task_runner
        runner = get_task_runner()
    except ImportError:
        return []

    search_state = runner.get_snapshot("search")
    briefing_state = runner.get_snapshot("briefing")

    tasks = []
    if search_state["status"] == "running":
        tasks.append(("search", search_state))
    if briefing_state["status"] == "running":
        tasks.append(("briefing", briefing_state))
    return tasks


@st.fragment(run_every=timedelta(seconds=1))
def _render_task_status_indicator_live():
    """运行期每秒重绘侧边栏进度（与主区进度 fragment 同源同频）。

    仅在任务 running 时由 ``_render_task_status_indicator_mount`` 挂载；
    任务结束由主区/简报进度 fragment 的整页 rerun 卸载本 fragment。
    """
    _render_task_status_indicator()


def _render_task_status_indicator_mount():
    """决定是否挂载轮询 fragment。

    空闲时不挂载——避免空闲会话每秒空转一次 fragment rerun；
    任务一启动，search_pipeline 会整页 rerun 重新进入这里，届时挂载。
    """
    if not _collect_running_tasks():
        return
    _render_task_status_indicator_live()


def render_sidebar():
    """
    Sidebar: cold-gray workbench style.

    Structure:
      Brand → Task Status → Search Mode → Model → [Advanced Settings]

    简报业务（数据源/订阅者/生成）已收拢至简报 Tab，侧边栏仅保留全局设置。
    """
    with st.sidebar:
        # Brand
        st.markdown(f'<div class="sidebar-title">{get_text("title")}</div>', unsafe_allow_html=True)

        # 后台任务状态指示器（搜索/简报运行期间显示进度；运行期每秒刷新）
        _render_task_status_indicator_mount()

        # Core: Search Mode
        search_mode = _render_search_mode()

        # Source Health Panel
        _render_source_health()

        # Network proxy settings
        _render_proxy_settings()

        # Core: Model Settings
        model = _render_model_settings()

        # Advanced: Threads, Language, Custom Models
        threads = _render_advanced_settings()

        # 底部：使用帮助按钮（常驻，任何页面可点击打开帮助弹窗）
        st.divider()
        from intelnexus.ui.help_dialog import render_sidebar_help_button
        render_sidebar_help_button()

    return search_mode, model, threads
