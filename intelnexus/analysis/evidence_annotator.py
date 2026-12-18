"""
证据角标注入器
==============
将 EvidenceTracer 的 claim -> evidence 映射注入到报告正文：
- 在 claim 所在句子末尾追加 <sup>[n]</sup> 角标（永不插入 URL/链接内部）
- 文末「证据参考」按唯一 URL 聚合去重，标注每源被引用次数

仅对 confidence >= 0.5 且有证据支撑的 claim 注入角标。

build_ref_index 是角标编号的唯一权威：注入器与 UI 证据链联动
（ui/evidence_links.py，显示层锚点跳转）共用同一编号口径。
"""
import re
from urllib.parse import urlparse

from intelnexus.core.logger import get_logger

logger = get_logger(__name__)

_MIN_CONFIDENCE = 0.5
_MAX_ANCHOR_TEXT = 60


def _is_inside_url(text: str, pos: int) -> bool:
    """判断 text[pos] 是否处于 markdown 链接或裸 URL 内部。"""
    # 向前找最近的 ( 和 ) —— 处于未闭合的 (…) 内即视为在链接里
    return text.rfind("(", 0, pos) > text.rfind(")", 0, pos)


# 句末正则：`.` 夹在数字中间（如 19.8%、v2.0）不算句末，
# 防止角标插进数字中间把「19.8%」撕成「19.[33]8%」（2026-12-18 修复）
_SENTENCE_END_RE = re.compile(r"[。！？!?]|\.(?!\d)")


def _find_sentence_end(text: str, start: int) -> int:
    """从 start 向后找句末插入点（句末标点之后、换行之前）。

    关键约束：插入点必须落在换行之前。若本行无句末标点，以换行为句末、
    角标接到本行行尾——一旦越过换行落到下一行行首，会撕裂 markdown
    列表/段落结构（``<sup>[1]</sup>- 列表项`` 不再是列表项，多个短行
    还会被渲染器合并成一个密集段落）。
    """
    m = _SENTENCE_END_RE.search(text, start)
    nl = text.find("\n", start)
    if m and (nl < 0 or m.end() <= nl):
        end = m.end()
        # 连续结尾标点（如 ”。 或 ！）一并吞掉（集合无换行，不会跨行）
        while end < len(text) and text[end] in "」』\"'.！？。":
            end += 1
        return end
    # 句末即换行（本行无句末标点）或直到文末：插入点回到换行之前
    if nl >= 0:
        return nl
    return len(text)


def build_ref_index(evidence_data) -> list:
    """角标编号唯一权威：生成「编号 -> 源」索引，annotate_report 与 UI 共用。

    从 evidence_data["claims"] 按 annotate_report 同一过滤口径
    （有证据支撑、confidence >= _MIN_CONFIDENCE、文本非空）筛出被标注的
    claim，按 URL 首次出现顺序编号（同 URL 共享一个编号）。

    Returns:
        list[dict]，每项：
          no            1 起始编号（与报告内 <sup>[n]</sup> 一致）
          url / source / conf   该编号对应源
          count         该编号被引用的 claim 数
          claim_indices 该编号覆盖的 claim 在 claims 中的下标
                        （供 UI 把角标锚到证据链面板对应条目）
    """
    claims = (evidence_data or {}).get("claims", [])
    ref_by_url = {}
    ordered = []
    for idx, claim in enumerate(claims):
        if claim.get("is_unsupported"):
            continue
        if claim.get("confidence", 0) < _MIN_CONFIDENCE:
            continue
        if not claim.get("text"):
            continue
        _ev = claim.get("evidence")
        if isinstance(_ev, dict):
            best_evidence = _ev  # 兼容单证据对象形态
        elif isinstance(_ev, list) and _ev:
            best_evidence = _ev[0]
        else:
            continue
        if not best_evidence:
            continue
        url = best_evidence.get("url", "")
        entry = ref_by_url.get(url)
        if entry is None:
            entry = {
                "no": len(ordered) + 1,
                "url": url,
                "source": _extract_source_name(url),
                "conf": best_evidence.get("confidence", 0),
                "count": 0,
                "claim_indices": [],
            }
            ref_by_url[url] = entry
            ordered.append(entry)
        entry["count"] += 1
        entry["claim_indices"].append(idx)
    return ordered


def annotate_report(report: str, evidence_data: dict) -> str:
    if not report or not evidence_data:
        return report

    claims = evidence_data.get("claims", [])
    if not claims:
        return report

    annotated_claims = []
    for claim in claims:
        if claim.get("is_unsupported"):
            continue
        conf = claim.get("confidence", 0)
        if conf < _MIN_CONFIDENCE:
            continue
        text = claim.get("text", "")
        if not text:
            continue
        _ev = claim.get("evidence")
        if isinstance(_ev, dict):
            best_evidence = _ev  # 兼容单证据对象形态
        elif isinstance(_ev, list) and _ev:
            best_evidence = _ev[0]
        else:
            continue
        if not best_evidence:
            continue
        annotated_claims.append({
            "text": text,
            "evidence": best_evidence,
            "section": claim.get("section", ""),
        })

    # 编号统一取自 build_ref_index（唯一权威），与证据链面板/导出口径同源
    refs = build_ref_index(evidence_data)
    if not refs:
        return report
    ref_by_url = {r["url"]: r for r in refs}

    annotated = report

    for ac in annotated_claims:
        entry = ref_by_url.get(ac["evidence"].get("url", ""))
        if entry is None:
            continue
        footnote = f"<sup>[{entry['no']}]</sup>"

        # 找 anchor 首次出现；角标插到所在句子的末尾（而非 anchor 尾部），
        # 并拒绝注入 URL/链接内部
        anchor = ac["text"][:_MAX_ANCHOR_TEXT]
        pos = annotated.find(anchor) if anchor in annotated else -1
        # 表格行内不注入角标：句尾插入会把 <sup> 推到下一管道行行首，
        # 撕裂 markdown 表格结构（导出 PDF/Word 时整表错乱）
        if pos >= 0:
            line_start = annotated.rfind("\n", 0, pos) + 1
            if annotated[line_start:pos].lstrip().startswith("|") or "|" in annotated[pos:annotated.find("\n", pos)]:
                logger.debug("anchor inside table row, skipped: %s", anchor[:40])
                continue
        if pos >= 0 and not _is_inside_url(annotated, pos):
            insert_at = _find_sentence_end(annotated, pos + len(anchor))
            annotated = annotated[:insert_at] + footnote + annotated[insert_at:]
        elif pos < 0:
            logger.debug("anchor not found in report: %s", anchor[:40])
        # pos 在 URL 内部时放弃本条角标（宁缺毋滥）

    if refs:
        lines = []
        for e in refs:
            count_note = f"（引用 {e['count']} 次）" if e["count"] > 1 else ""
            lines.append(
                f"[{e['no']}] **{e['source']}**{count_note} · "
                f"置信度 {e['conf']:.0%} · [查看原文]({e['url']})"
            )
        ref_section = "\n\n---\n## 证据参考\n\n" + "\n".join(lines)
        annotated = annotated.rstrip() + ref_section

    return annotated


def _extract_source_name(url: str) -> str:
    if not url:
        return "未知来源"
    try:
        netloc = urlparse(url).netloc
        parts = netloc.replace("www.", "").split(".")
        # Yahoo 重定向链还原为真实来源名不可行时至少给出主域名首段
        return parts[0].capitalize() if parts else netloc
    except Exception:
        return url[:30]
