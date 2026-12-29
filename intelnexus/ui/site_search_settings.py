"""站内检索服务配置块（数据源编辑表单内嵌用）。

站内检索后端（博查 / Brave / Google CSE 等）的唯一配置入口就在「需要它的数据源」
的编辑框里（小红书预置源、用户自建的站内检索域名源）。凭证声明来自
``core/search/sitesearch/providers/*.py`` 的 ``PROVIDER`` spec，本模块不认识
任何一家厂商：下拉选项、输入框、状态、申请说明、错误文案全部按声明渲染。

凭证仍存在 ``data/search_settings.json`` 一份（多个站内源共用同一后端），
但界面不再单开「搜索服务设置」面板。
"""
import html

import streamlit as st

from intelnexus.core.logger import get_logger
from intelnexus.ui.i18n import get_text

logger = get_logger(__name__)


def _site_search_field_keys(provider: str) -> tuple:
    """该站内检索后端的凭证字段名（从 spec 推导；未知后端返回空元组）。"""
    try:
        from intelnexus.core.search.sitesearch import provider_fields
        return tuple(f.key for f in provider_fields(provider))
    except Exception:
        return ()


def _mask_secret(value: str) -> str:
    """掩码密钥：只留首尾各 4 位（长度 ≤12 一律 ``****``，避免等于明文）。"""
    v = (value or "").strip()
    if not v:
        return ""
    if len(v) <= 12:
        return "****"
    return f"{v[:4]}****{v[-4:]}"


def _site_search_masked(cfg: dict, provider: str) -> str:
    """返回该 Provider 已保存凭证的掩码串；未配置返回空串。"""
    vals = [str(cfg.get(f, "") or "").strip()
            for f in _site_search_field_keys(provider)]
    vals = [v for v in vals if v]
    return " / ".join(_mask_secret(v) for v in vals) if vals else ""


def _site_scoped_source_labels(lang: str = "zh"):
    """依赖「站内检索后端」的源展示名（由 SourceSpec.requires_provider 推导）。"""
    try:
        from intelnexus.core.search.spec import source_specs
        return [s.label.resolve(lang) for s in source_specs()
                if s.requires_provider == "site_search"]
    except Exception as e:
        logger.warning(f"读取站内源声明失败: {e}")
        return []


def _site_sites_text(lang: str = "zh") -> str:
    """站内源名称串（「、」/「, 」连接）；无源时回落到泛化词。"""
    names = _site_scoped_source_labels(lang)
    if not names:
        return get_text("site_search_sites_generic")
    return (", " if lang == "en" else "、").join(names)


def _site_search_card_title(lang: str = "zh") -> str:
    """站内检索服务标题：站点名动态拼接，无源时用泛化标题。"""
    if not _site_scoped_source_labels(lang):
        return get_text("site_search_card_title_plain")
    return get_text("site_search_card_title").format(sources=_site_sites_text(lang))


def _site_search_error_reason(provider_id: str, kind: str, lang: str = "zh") -> str:
    """把自检失败的 kind 翻译成可读原因：后端专属 error_hints → 通用词条 → 兜底。"""
    try:
        from intelnexus.core.search.sitesearch import provider_spec
        spec = provider_spec(provider_id) if provider_id else None
        if spec is not None:
            for _k, _text in spec.error_hints:
                if _k == kind and _text.zh:
                    return _text.resolve(lang)
    except Exception as e:
        logger.warning(f"读取后端错误提示失败: {e}")
    if kind == "unconfigured":
        try:
            from intelnexus.core.search.sitesearch import provider_label, provider_specs
            return get_text("site_search_err_unconfigured").format(
                names=" / ".join(provider_label(s.id, lang) for s in provider_specs()))
        except Exception as e:
            logger.warning(f"拼接未配置后端名失败: {e}")
    key = f"site_search_err_{kind}"
    text = get_text(key)
    return get_text("site_search_err_error") if text == key else text


def _site_scoped_sources():
    """返回依赖「站内检索后端」的源实例列表（取不到时返回空列表，不阻塞 UI）。"""
    try:
        from intelnexus.ui._caches import cached_registry
        from intelnexus.config.search_settings import get_news_api_key
        from intelnexus.core.search.sources.site_scoped_source import SiteScopedSource
        reg = cached_registry(news_api_key=get_news_api_key())
        return [s for s in reg.all_sources() if isinstance(s, SiteScopedSource)]
    except Exception as e:
        logger.warning(f"获取站内源失败: {e}")
        return []


def _site_scoped_source_names():
    """依赖站内检索后端的源名列表。"""
    return [s.name for s in _site_scoped_sources()]


def _site_scoped_probe_domain():
    """自检目标域名：用站内源自己的域名，而不是通用占位域。"""
    for src in _site_scoped_sources():
        for dom in (getattr(src, "domains", ()) or ()):
            if dom:
                return dom
    return ""


def _invalidate_health_caches():
    """健康状态已变更：失效 UI 缓存，否则面板仍显示旧状态。"""
    try:
        from intelnexus.ui._caches import cached_all_health
        from intelnexus.ui.status_metrics import invalidate_status_metrics
        cached_all_health.clear()
        invalidate_status_metrics()
    except Exception as e:
        logger.warning(f"失效健康缓存失败: {e}")


def _reset_site_scoped_health():
    """重置站内源的健康状态（保存凭证后调用）。"""
    try:
        from intelnexus.core.search.health import reset_health_for
        names = _site_scoped_source_names()
        if names and reset_health_for(names):
            _invalidate_health_caches()
            logger.info(f"已重置站内源健康状态: {names}")
    except Exception as e:
        logger.warning(f"重置站内源健康状态失败: {e}")


def _run_site_search_trial(query: str) -> dict:
    """端到端试搜：真跑一次站内检索，回答「能不能取到站内内容」。"""
    out: dict = {"query": query, "rows": [], "error": "", "raw": 0, "kept": 0}
    try:
        from intelnexus.ui._caches import cached_registry
        from intelnexus.config.search_settings import get_news_api_key
        from intelnexus.core.search.sources.site_scoped_source import SiteScopedSource
        reg = cached_registry(news_api_key=get_news_api_key())
        scoped = [s for s in reg.all_sources() if isinstance(s, SiteScopedSource)]
        if not scoped:
            out["error"] = get_text("site_search_trial_no_source").format(
                sites=_site_sites_text(st.session_state.get("lang", "zh")))
            return out
        raw = 0
        for src in scoped:
            out["rows"].extend(list(src.search(query) or []))
            stats = getattr(src, "last_filter_stats", None) or {}
            raw += int(stats.get("raw") or 0)
        out["raw"] = raw
        out["kept"] = len(out["rows"])
    except Exception as e:
        logger.warning(f"站内试搜失败: {e}")
        # 异常文本可能带出 query 中的凭证（Google CSE 的 Key 走 query）
        from intelnexus.core.search.sitesearch.base import redact_secrets
        out["error"] = redact_secrets(f"{type(e).__name__}: {e}")
    return out


def render_site_search_config(prefix: str, probe_domain: str = "") -> None:
    """渲染站内检索服务配置块（保存/清除/测试/试搜）。

    ``prefix``：widget/session_state 键前缀，每个数据源编辑框传各自唯一的
    前缀（如 ``bf_ss_<source_id>``），避免多处同时渲染时键冲突。
    ``probe_domain``：自检目标域名（编排层知道当前源域名时传入）。
    """
    lang = st.session_state.get("lang", "zh")
    try:
        from intelnexus.config.search_settings import (
            get_site_search_config, save_search_settings)
        from intelnexus.core.search.sitesearch import (
            probe_site_search, provider_label, provider_missing_fields,
            provider_specs, provider_state, reset_site_search_backend,
            resolve_provider)
        from intelnexus.core.search.spec import AUTO_PROVIDER
        from intelnexus.core.search.sitesearch.base import redact_secrets

        specs = provider_specs()
        sec_cfg = get_site_search_config()
    except Exception as e:
        logger.warning(f"站内检索后端配置不可用: {e}")
        return

    st.markdown(f"**{_site_search_card_title(lang)}**")
    st.caption(get_text("site_search_shared_hint"))

    # 下拉：自动 + 各 spec；options 用后端 id（format_func 显示名字）
    ids = [AUTO_PROVIDER] + [s.id for s in specs]
    auto_label = (get_text("site_search_provider_auto").format(
        provider=specs[0].label.resolve(lang)) if specs
        else get_text("site_search_provider_auto_any"))

    def _provider_choice_label(_pid: str) -> str:
        if _pid == AUTO_PROVIDER:
            return auto_label
        return provider_label(_pid, lang)

    cur = sec_cfg.get("site_search_provider", AUTO_PROVIDER)
    idx = ids.index(cur) if cur in ids else 0
    sel_id = st.selectbox(
        get_text("site_search_provider"), ids, index=idx,
        format_func=_provider_choice_label,
        key=f"{prefix}_provider_select")

    if sel_id == AUTO_PROVIDER:
        active_id = resolve_provider(sec_cfg)
        lines = []
        for s in specs:
            st_val = provider_state(s, sec_cfg)
            if st_val == "configured":
                st_text = get_text("site_search_state_configured")
            elif st_val == "partial":
                st_text = get_text("site_search_state_partial").format(
                    n=len(provider_missing_fields(s, sec_cfg)))
            else:
                st_text = get_text("site_search_state_unset")
            mark = (get_text("site_search_state_active_mark")
                    if s.id == active_id else "")
            sep = ": " if lang == "en" else "："
            lines.append(f"{s.label.resolve(lang)}{sep}{st_text}{mark}")
        if lines:
            st.caption("  \n".join(lines))
        visible = []
        if not any(provider_state(s, sec_cfg) == "configured"
                   for s in specs) and specs:
            st.caption(get_text("site_search_no_backend_hint"))
            partial_spec = next(
                (s for s in specs if provider_state(s, sec_cfg) == "partial"), None)
            visible = [partial_spec or specs[0]]
    else:
        visible = [s for s in specs if s.id == sel_id]

    field_values = {}
    for spec in visible:
        st_val = provider_state(spec, sec_cfg)
        if st_val == "configured":
            st.caption(get_text("site_search_cfg_configured").format(
                masked=_site_search_masked(sec_cfg, spec.id)))
        elif st_val == "partial":
            missing_keys = set(provider_missing_fields(spec, sec_cfg))
            missing_names = [f.label.resolve(lang) for f in spec.fields
                             if f.key in missing_keys]
            sep = ", " if lang == "en" else "、"
            st.caption(get_text("site_search_cfg_partial").format(
                missing=sep.join(missing_names)))
        else:
            st.caption(get_text("site_search_cfg_unset"))
        if spec.badge.zh:
            st.caption(spec.badge.resolve(lang))
        for f in spec.fields:
            field_values[f.key] = st.text_input(
                f.label.resolve(lang), value="",
                type="password" if f.secret else "default",
                key=f"{prefix}_field_{f.key}",
                placeholder=(f.placeholder.resolve(lang)
                             or get_text("site_search_key_placeholder")))
        if spec.apply_hint.zh:
            with st.expander(get_text("site_search_how_to"), expanded=False):
                st.caption(spec.apply_hint.resolve(lang))
                if spec.note.zh:
                    st.caption(spec.note.resolve(lang))

    sec_save = sec_clear = False
    has_creds = any(sec_cfg.get(f.key) for s in specs for f in s.fields)
    with st.container(horizontal=True, gap="small"):
        if st.button(get_text("save_changes"), key=f"{prefix}_save_btn"):
            sec_save = True
        if has_creds and st.button(get_text("site_search_clear"),
                                   key=f"{prefix}_clear_btn"):
            sec_clear = True

    def _after_credentials_changed(touched_ids):
        from intelnexus.core.search.sitesearch import provider_spec
        hooks = [provider_spec(pid).on_change for pid in touched_ids
                 if provider_spec(pid) and provider_spec(pid).on_change]
        if hooks:
            for h in hooks:
                h()
        else:
            reset_site_search_backend()
        _reset_site_scoped_health()
        for k in (f"{prefix}_probe_result", f"{prefix}_trial_result"):
            st.session_state.pop(k, None)
        from intelnexus.ui._caches import cached_registry
        cached_registry.clear()

    if sec_save:
        updates = {"site_search_provider": sel_id}
        for fk, fv in field_values.items():
            if fv.strip():
                updates[fk] = fv.strip()
        if save_search_settings(updates):
            _after_credentials_changed([sel_id] + [s.id for s in visible])
            st.success(get_text("site_search_saved"))
            st.rerun()
        else:
            st.error(get_text("site_search_save_failed"))
    if sec_clear:
        st.session_state[f"{prefix}_confirm_clear"] = True
        st.rerun()
    if st.session_state.get(f"{prefix}_confirm_clear"):
        st.warning(get_text("site_search_confirm_clear"))
        with st.container(horizontal=True, gap="small"):
            if st.button(get_text("confirm_clear"), key=f"{prefix}_clear_yes_btn"):
                clear_updates = {f.key: "" for s in specs for f in s.fields}
                if save_search_settings(clear_updates):
                    st.session_state.pop(f"{prefix}_confirm_clear", None)
                    _after_credentials_changed([s.id for s in specs])
                    st.success(get_text("site_search_cleared"))
                    st.rerun()
                st.error(get_text("site_search_save_failed"))
            if st.button(get_text("cancel"), key=f"{prefix}_clear_no_btn"):
                st.session_state.pop(f"{prefix}_confirm_clear", None)
                st.rerun()

    st.caption(get_text("site_search_test_cost_hint"))
    if st.button(get_text("site_search_test"), key=f"{prefix}_test_btn",
                 use_container_width=True):
        with st.spinner(get_text("site_search_testing")):
            try:
                probe_cfg = dict(sec_cfg)
                probe_cfg["site_search_provider"] = sel_id
                for fk, fv in field_values.items():
                    if fv.strip():
                        probe_cfg[fk] = fv.strip()
                res = probe_site_search(
                    probe_cfg, domain=probe_domain or _site_scoped_probe_domain())
            except Exception as e:
                res = {"provider": "", "configured": False, "ok": False,
                       "kind": "error", "latency_ms": 0.0,
                       "message": f"{type(e).__name__}: {e}"}
        st.session_state[f"{prefix}_probe_result"] = res
        st.session_state.pop(f"{prefix}_trial_result", None)
        try:
            from intelnexus.core.search.health import record_probe_result
            for n in _site_scoped_source_names():
                record_probe_result(n, bool(res.get("ok")),
                                    float(res.get("latency_ms") or 0),
                                    res.get("message") or None)
            _invalidate_health_caches()
        except Exception as e:
            logger.warning(f"写入自检探测结果失败: {e}")
        st.rerun()

    probe = st.session_state.get(f"{prefix}_probe_result")
    if probe:
        if probe.get("ok"):
            st.success(get_text("site_search_test_ok").format(
                provider=provider_label(probe.get("provider", ""), lang),
                latency=probe.get("latency_ms", 0)))
        else:
            kind = str(probe.get("kind") or "error")
            reason = _site_search_error_reason(
                str(probe.get("provider") or ""), kind, lang)
            st.error(get_text("site_search_test_failed").format(reason=reason))
            if probe.get("message") and kind != "unconfigured":
                st.caption(str(probe["message"]))

    if probe and probe.get("ok"):
        trial_q = st.text_input(
            get_text("site_search_trial_query"), value="",
            key=f"{prefix}_trial_input",
            placeholder=get_text("site_search_trial_placeholder"))
        if st.button(get_text("site_search_trial_btn"),
                     key=f"{prefix}_trial_btn", use_container_width=True):
            with st.spinner(get_text("site_search_testing")):
                st.session_state[f"{prefix}_trial_result"] = _run_site_search_trial(
                    trial_q.strip() or get_text("site_search_trial_default_query"))
        trial = st.session_state.get(f"{prefix}_trial_result")
        if trial:
            if trial.get("error"):
                st.error(get_text("site_search_trial_failed").format(
                    message=html.escape(redact_secrets(str(trial["error"]))[:200])))
            elif trial.get("rows"):
                st.success(get_text("site_search_trial_ok").format(
                    n=len(trial["rows"])))
                st.caption(get_text("site_search_trial_stats").format(
                    raw=trial.get("raw", 0), kept=trial.get("kept", 0)))
                for r in trial["rows"][:5]:
                    st.text(f"- {str(r.get('title') or '')[:60]}"
                            f" — {str(r.get('url') or '')[:80]}")
            elif int(trial.get("raw") or 0) > 0:
                st.warning(get_text("site_search_trial_filtered_all").format(
                    raw=trial.get("raw", 0), sites=_site_sites_text(lang)))
            else:
                st.warning(get_text("site_search_trial_zero").format(
                    sites=_site_sites_text(lang)))
