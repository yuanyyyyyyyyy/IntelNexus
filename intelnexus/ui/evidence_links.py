"""证据角标 ↔ 证据链面板联动（显示层）
====================================

报告存储文本中的角标始终是静态 ``<sup>[n]</sup>``（编号唯一权威见
``analysis.evidence_annotator.build_ref_index``）。本模块只做两件显示层的
事，不改动任何持久化文本、不注入任何脚本：

1. ``transform_badges``：渲染前把 ``<sup>[n]</sup>`` 转成页内锚点链接，
   指向证据链面板中该编号首次出现的 claim 条目（围栏代码块内不动）。
2. ``build_claim_entry_html``：面板条目 HTML，带 ``id="ev-claim-<i>"`` 锚点
   与 ``[n]`` 编号芯片（与报告角标同编号，双向可对）。

联动机制：点击锚点的默认 fragment 导航会被全局脚本（``core/ui/styles.py``
的 ``_EVIDENCE_ANCHOR_FIX_JS``，经 ``st.html(unsafe_allow_javascript=True)``
注入主文档）接管——先点 ``<summary>`` 让 React 自己展开证据面板，再滚动到
目标条目并设页内 hash；高亮由 ``.ev-claim:target`` 动画触发。原因是浏览器
原生展开 ``<details>`` 不在 React 展开状态里，内容可见却无法命中点击
（「查看原文」点了没反应，2027-01-01 修复）。脚本不可用时退回原生锚点跳转。
"""
import re

from intelnexus.analysis.evidence_annotator import build_ref_index
from intelnexus.ui.i18n import get_text
from intelnexus.ui.icons import icon

# 报告角标的唯一合法形态（由 annotate_report 注入，编号为纯数字）
_FOOTNOTE_RE = re.compile(r"<sup>\[(\d+)\]</sup>")


def transform_badges(report_text: str, evidence_data: dict) -> str:
    """显示层转换：``<sup>[n]</sup>`` → 指向证据链面板条目的锚点链接。

    - 编号不在索引内（理论上不该出现）保持原样，宁缺毋滥
    - `` ``` `` 围栏代码块内保持原样（防止改坏示例代码）
    """
    if not report_text or not evidence_data:
        return report_text
    refs = build_ref_index(evidence_data)
    if not refs:
        return report_text
    first_claim = {r["no"]: r["claim_indices"][0] for r in refs if r["claim_indices"]}
    if not first_claim:
        return report_text

    tooltip = get_text("evidence_ref_tooltip")

    def _repl(m: "re.Match") -> str:
        no = int(m.group(1))
        idx = first_claim.get(no)
        if idx is None:
            return m.group(0)
        return (f'<sup class="ev-ref"><a class="ev-ref-link" '
                f'href="#ev-claim-{idx}" title="{tooltip}">[{no}]</a></sup>')

    # 偶数段在围栏外（可转换），奇数段在 ``` 围栏内（保持原样）
    parts = report_text.split("```")
    for i in range(0, len(parts), 2):
        parts[i] = _FOOTNOTE_RE.sub(_repl, parts[i])
    return "```".join(parts)


def claim_ref_map(evidence_data: dict) -> dict:
    """claim 下标 → 角标编号（反向映射）。

    供证据链面板给被报告引用的 claim 打 ``[n]`` 编号芯片，与报告角标
    双向对应。未被角标引用的 claim 不在映射内。
    """
    mapping = {}
    for ref in build_ref_index(evidence_data):
        for idx in ref["claim_indices"]:
            mapping[idx] = ref["no"]
    return mapping


def _md_bold_to_html(escaped: str) -> str:
    """claim 文本内的 markdown 加粗转 <strong>。

    条目已改为 HTML 容器渲染，``**x**`` 若不转换会露出原始星号。
    """
    return re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", escaped)


def build_claim_entry_html(claim: dict, claim_idx: int, ref_no=None) -> str:
    """证据链面板单条 claim 条目 HTML。

    - ``id="ev-claim-{claim_idx}"`` 与 transform_badges 生成的锚点成对
    - ``ref_no`` 非空时渲染编号芯片（该 claim 被报告角标引用）
    - 外部 URL 复用 results._safe_md_url 安全口径；不合法降级为转义纯文本
    """
    # 延迟 import：results 渲染面板时反向引用本模块，模块级 import 成环
    from intelnexus.ui.results import _esc, _safe_md_url

    chip = f'<span class="ev-ref-chip">[{ref_no}]</span>' if ref_no else ""
    if claim.get("is_unsupported"):
        body = (f'{icon("error", "sm", "error")} '
                f'<em>{_md_bold_to_html(_esc(claim.get("text", "")[:80]))}...</em> '
                f'— <strong>{get_text("label_no_direct_evidence")}</strong>')
    else:
        best = claim["evidence"][0]
        safe_url = _safe_md_url(best.get("url", ""))
        if safe_url:
            link = (f'<a href="{_esc(safe_url)}" target="_blank" '
                    f'rel="noopener noreferrer">{get_text("link_view_original")}</a>')
        else:
            link = f'{_esc(best.get("url", ""))} ({get_text("link_view_original")})'
        body = (f'{icon("success", "sm", "sage")} '
                f'<em>{_md_bold_to_html(_esc(claim.get("text", "")[:80]))}...</em>'
                f'<br>→ {get_text("label_confidence")} {best["confidence"]:.2f} | {link}')
    return f'<div class="ev-claim" id="ev-claim-{claim_idx}">{chip}{body}</div>'
