"""网页列表 CSS 选择器解析与自动探测（用户自助「网页列表数据源」共用）。

只做两件事，无网络请求：
  - ``extract_css_items``：按「列表项选择器 + 相对字段选择器」从 HTML 抽出条目；
  - ``detect_list_candidates``：在静态 HTML 里猜「重复列表结构」，给出候选选择器。

放在 ``core`` 顶层而不是 ``core.search`` 下，是为了让 ``config/sources.py``
（探活 / 预览）与 ``core/search/sources/user_source.py``（检索）都能廉价钱导入，
不触发搜索包的重型初始化。
"""
from typing import Dict, List

from bs4 import BeautifulSoup
from urllib.parse import urljoin

#: 导航/页脚/侧栏等噪声 class 关键词：自动探测时跳过这些容器
_NOISE_WORDS = (
    "nav", "menu", "footer", "header", "sidebar", "breadcrumb", "pagination",
    "pager", "toolbar", "share", "social", "banner", "copyright", "friendlink",
    "tags", "tag-list", "ad-", "-ad",
)
_SKIP_PARENT_TAGS = {"nav", "header", "footer", "script", "style", "noscript", "template"}
_MIN_TITLE_LEN = 4


def _clean_text(text: str) -> str:
    return " ".join(str(text or "").split())


def _is_usable_href(href) -> bool:
    if isinstance(href, list):
        href = href[0] if href else ""
    value = str(href or "").strip()
    if not value or value.startswith("#"):
        return False
    low = value.lower()
    return not low.startswith("javascript:") and not low.startswith("mailto:")


def _first_anchor(node):
    """条目内的主链接：条目自身是 <a> 取自身，否则取第一个带 href 的 <a>。"""
    if node.name == "a" and _is_usable_href(node.get("href")):
        return node
    a = node.find("a", href=True)
    if a is not None and _is_usable_href(a.get("href")):
        return a
    return None


def extract_css_items(html_text: str, base_url: str = "", *, item: str,
                      title: str = "", link: str = "", summary: str = "",
                      date: str = "", max_items: int = 20) -> List[Dict]:
    """按 CSS 选择器从 HTML 抽取列表条目。

    Args:
        html_text: 页面 HTML 文本。
        base_url: 页面 URL，用于把相对链接补全为绝对地址。
        item: 列表项选择器（必填）。
        title: 标题选择器（相对条目；留空取链接文本，再退回条目文本）。
        link: 链接选择器（相对条目；留空按 ``_first_anchor`` 规则取）。
        summary: 摘要选择器（可选）。
        date: 时间选择器（可选）。
        max_items: 最多返回条数。

    Returns:
        ``[{"title", "url", "description", "published_at"}]``；选择器非法或
        页面无法解析时返回空列表。
    """
    sel_item = str(item or "").strip()
    if not sel_item or not str(html_text or "").strip():
        return []
    try:
        soup = BeautifulSoup(html_text, "html.parser")
    except Exception:
        return []
    try:
        nodes = soup.select(sel_item)
    except Exception:
        return []

    def _select_one(node, selector: str):
        sel = str(selector or "").strip()
        if not sel:
            return None
        try:
            return node.select_one(sel)
        except Exception:
            return None

    limit = max(1, int(max_items or 20))
    results: List[Dict] = []
    for node in nodes:
        link_sel = str(link or "").strip()
        if link_sel:
            a = _select_one(node, link_sel)
            href = a.get("href") if a is not None else None
        else:
            a = _first_anchor(node)
            href = a.get("href") if a is not None else None
        if not _is_usable_href(href):
            continue
        url = urljoin(base_url or "", str(href).strip())

        title_el = _select_one(node, title) if title else None
        if title_el is not None:
            title_text = _clean_text(title_el.get_text(" ", strip=True))
        else:
            title_text = _clean_text(a.get_text(" ", strip=True)) if a is not None else ""
        if not title_text:
            title_text = _clean_text(node.get_text(" ", strip=True))
        if not title_text:
            title_text = url

        summary_el = _select_one(node, summary) if summary else None
        date_el = _select_one(node, date) if date else None
        results.append({
            "title": title_text[:200],
            "url": url,
            "description": _clean_text(summary_el.get_text(" ", strip=True))[:300]
            if summary_el is not None else "",
            "published_at": _clean_text(date_el.get_text(" ", strip=True))
            if date_el is not None else "",
        })
        if len(results) >= limit:
            break
    return results


def _tag_selector(tag) -> str:
    """给标签生成朴素 CSS 选择器（标签名 + 首个 class）。"""
    classes = [c for c in (tag.get("class") or []) if c and len(str(c)) <= 40]
    if classes:
        return f"{tag.name}.{classes[0]}"
    return tag.name


def _is_noise_container(tag) -> bool:
    tokens = " ".join(str(c) for c in (tag.get("class") or [])).lower()
    if not tokens:
        return False
    return any(word in tokens for word in _NOISE_WORDS)


def _item_title_link(node):
    """条目自身 + 主链接（含标题文本），不满足「可用条目」返回 None。"""
    a = _first_anchor(node)
    if a is None:
        return None
    href = str(a.get("href") or "").strip()
    title = _clean_text(a.get_text(" ", strip=True))
    if len(title) < _MIN_TITLE_LEN:
        title = _clean_text(node.get_text(" ", strip=True))
    if len(title) < _MIN_TITLE_LEN:
        return None
    return a, href, title


def detect_list_candidates(html_text: str, base_url: str = "",
                           limit: int = 3) -> List[Dict]:
    """在页面里探测「重复列表结构」，返回候选选择器（按可信度降序）。

    启发式：某个父节点下出现 ≥3 个「同标签 + 同 class」子节点、且每个子节点
    都含一条带文本的有效链接。跳过导航/页脚/侧栏等噪声容器。

    Returns:
        ``[{"selector", "title_selector", "link_selector", "count",
        "samples": [{"title", "url"}]}]``
    """
    if not str(html_text or "").strip():
        return []
    try:
        soup = BeautifulSoup(html_text, "html.parser")
    except Exception:
        return []
    for bad in soup(["script", "style", "noscript", "template"]):
        bad.decompose()

    scored: List[Dict] = []
    seen = set()
    for parent in soup.find_all(True):
        if parent.name in _SKIP_PARENT_TAGS or _is_noise_container(parent):
            continue
        if any(anc.name in _SKIP_PARENT_TAGS for anc in parent.parents):
            continue
        groups: Dict[tuple, list] = {}
        for child in parent.find_all(True, recursive=False):
            groups.setdefault((child.name, tuple(child.get("class") or [])), []).append(child)
        for (child_name, child_classes), children in groups.items():
            if child_name in ("br", "hr", "img", "input", "meta", "link"):
                continue
            if len(children) < 3:
                continue
            if any(word in " ".join(child_classes).lower() for word in _NOISE_WORDS):
                continue
            if sum(1 for c in children if _item_title_link(c)) < 3:
                continue
            selector = _tag_selector(children[0])
            if selector in seen:
                continue
            seen.add(selector)
            try:
                matched = soup.select(selector)
            except Exception:
                continue
            picks = []
            for m in matched:
                picked = _item_title_link(m)
                if picked:
                    a, href, title = picked
                    picks.append((href, title, a))
            if len(picks) < 3:
                continue
            # 条目里链接自身的 class 决定相对选择器；条目本身就是 <a> 时留空
            if children[0].name == "a":
                title_sel = link_sel = ""
            else:
                sample_a = picks[0][2]
                link_sel = _tag_selector(sample_a)
                title_sel = link_sel
            avg_len = sum(len(p[1]) for p in picks) / len(picks)
            score = len(picks) * 3 + min(avg_len, 60.0) / 10.0
            samples = [{"title": p[1][:120],
                        "url": urljoin(base_url or "", p[0])}
                       for p in picks[:3]]
            scored.append({
                "selector": selector,
                "title_selector": title_sel,
                "link_selector": link_sel,
                "count": len(picks),
                "samples": samples,
                "_score": score,
            })

    scored.sort(key=lambda c: (-c["_score"], -c["count"]))
    # 同一选择器族（如 li.item 与 div.item 命中同一批节点）各留最高分
    out: List[Dict] = []
    for cand in scored:
        if len(out) >= max(1, int(limit or 3)):
            break
        cand.pop("_score", None)
        out.append(cand)
    return out
