"""简报 Markdown 规范化
====================

LLM 产出的简报 markdown 有两类系统性排版问题：

1. 伪列表：条目行用 ``•`` / ``▸`` 等字符开头，不是合法 markdown 列表
   标记，渲染器把多个单换行分隔的条目合并成一个密集段落。
   ``normalize_bullets`` 在落盘前把它们转成标准 ``- `` 列表项。

2. 段内单换行：LLM 喜欢用单换行分隔短行（统计行、要点行），标准
   markdown 会把单换行当空格合并成一段。``hard_line_breaks`` 是
   显示层转换（不动持久化文本），给相邻的两个普通文本行之间加
   markdown 硬换行（行尾两空格），让每行独立成行。

两者都不碰标题/列表/表格/引用/代码围栏等结构行。
"""
import re

# 行首伪列表字符（LLM 常见的非标准列表标记）
_BULLET_CHARS = "•▸◦‣⁃·"

# 结构行：标题 / 无序有序列表 / 引用 / 表格 / 代码围栏 / 分隔线 / 图片
_STRUCT_LINE_RE = re.compile(r"^\s*(?:#{1,6}\s|[-*+]\s|\d+\.\s|>\s*|\||```|~~~|!\[)")
_HRULE_RE = re.compile(r"^\s*(?:-{3,}|\*{3,}|_{3,})\s*$")


def normalize_bullets(md: str) -> str:
    """把 ``•`` 等伪列表行转成标准 ``- `` 列表项（持久化前调用）。"""
    out = []
    for line in md.split("\n"):
        stripped = line.lstrip()
        first = stripped[:1]
        if first and first in _BULLET_CHARS:
            indent = line[: len(line) - len(stripped)]
            rest = stripped[1:].lstrip()
            line = f"{indent}- {rest}" if rest else indent + "-"
        out.append(line)
    return "\n".join(out)


def hard_line_breaks(md: str) -> str:
    """显示层：两个相邻普通文本行之间加硬换行（行尾两空格）。

    - 围栏代码块内不动（与 evidence_links.transform_badges 同款分段口径）
    - 结构行（标题/列表/表格/引用/分隔线）之间不加
    - 行尾已有两个空格的不重复加
    """
    parts = md.split("```")
    for i in range(0, len(parts), 2):
        lines = parts[i].split("\n")
        for j in range(len(lines) - 1):
            cur, nxt = lines[j], lines[j + 1]
            if (cur.strip() and nxt.strip()
                    and not _STRUCT_LINE_RE.match(cur)
                    and not _STRUCT_LINE_RE.match(nxt)
                    and not _HRULE_RE.match(cur)
                    and not _HRULE_RE.match(nxt)
                    and not cur.rstrip().endswith("  ")):
                lines[j] = cur.rstrip() + "  "
        parts[i] = "\n".join(lines)
    return "```".join(parts)
