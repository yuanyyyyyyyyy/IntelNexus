"""修复历史简报 md 中证据角标的错位注入
======================================

2026-12-18 前的 annotate_report 把 <sup>[N]</sup> 插到换行之后，导致：
1. 角标落到下一行行首：``<sup>[8]</sup>• 卡巴斯基…``（撕裂列表/段落）
2. 角标独占一行
3. 角标插进数字中间：``19.<sup>[33]</sup>8%``（破坏 19.8%）

本脚本按行修复 data/briefings/briefing_*.md：
- Pass A：数字中间的角标移到本行行尾
- Pass B：行首角标移到上一非空行行尾（即原插入意图所在句末）
- Pass C：伪列表 ``•`` 行转标准 ``- `` 列表项

修复前每个文件备份到 _badge_repair_backup/。
"""
import re
import shutil
import sys
from pathlib import Path

BRIEF_DIR = Path(__file__).resolve().parent.parent / "data" / "briefings"
BACKUP_DIR = BRIEF_DIR / "_badge_repair_backup"

_BADGE = r"(?:<sup>\[\d+\]</sup>)+"
_LINE_START_BADGE_RE = re.compile(rf"^({_BADGE})(\s*)(.*)$")
_MID_NUMBER_RE = re.compile(rf"(?<=[0-9])\.({_BADGE})(?=[0-9])")
# 追加行尾角标会破坏结构的行：表格行 / 代码围栏 / 分隔线
# （标题、列表项行尾追加 <sup> 是合法内联内容，不排除）
_APPEND_UNSAFE_RE = re.compile(r"^\s*(?:\||```|~~~)")
_HRULE_RE = re.compile(r"^\s*(?:-{3,}|\*{3,}|_{3,})\s*$")

sys.path.insert(0, str(BRIEF_DIR.parent.parent))
from intelnexus.briefing.md_normalize import normalize_bullets  # noqa: E402


def repair_text(text: str) -> tuple[str, int, int]:
    lines = text.split("\n")
    moved_start = 0  # 行首角标修复数
    moved_mid = 0    # 数字中间角标修复数

    # ---- Pass A：数字中间的角标 → 本行行尾 ----
    for i, line in enumerate(lines):
        badges = _MID_NUMBER_RE.findall(line)
        if badges:
            line = _MID_NUMBER_RE.sub(".", line)
            line = line.rstrip() + "".join(badges)
            lines[i] = line
            moved_mid += len(badges)

    # ---- Pass B：行首角标 → 上一非空行行尾 ----
    for i, line in enumerate(lines):
        m = _LINE_START_BADGE_RE.match(line)
        if not m:
            continue
        badges, gap, rest = m.group(1), m.group(2), m.group(3)
        if not rest.strip():
            # 整行只有角标：行体为空，直接清空行，角标移上一非空行
            lines[i] = ""
        else:
            lines[i] = gap + rest
        # 找上一非空行
        j = i - 1
        while j >= 0 and not lines[j].strip():
            j -= 1
        if j >= 0 and not _APPEND_UNSAFE_RE.match(lines[j]) and not _HRULE_RE.match(lines[j]):
            lines[j] = lines[j].rstrip() + badges
        elif rest.strip():
            # 上一行是结构行（标题/表格/列表）：角标留在本行行尾
            lines[i] = lines[i].rstrip() + badges
        # 上一行不存在且行体为空：角标丢弃（无归属，宁缺毋滥）
        moved_start += 1

    out = normalize_bullets("\n".join(lines))
    return out, moved_start, moved_mid


def main():
    BACKUP_DIR.mkdir(exist_ok=True)
    md_files = sorted(BRIEF_DIR.glob("briefing_*.md"))
    touched = 0
    for f in md_files:
        text = f.read_text(encoding="utf-8")
        if "<sup>" not in text and "•" not in text and "▸" not in text:
            continue
        new_text, n_start, n_mid = repair_text(text)
        if new_text == text:
            continue
        shutil.copy2(f, BACKUP_DIR / f.name)
        f.write_text(new_text, encoding="utf-8")
        touched += 1
        print(f"[fixed] {f.name}: 行首角标 {n_start} 处, 数字中间角标 {n_mid} 处")
    print(f"\n完成：修复 {touched} 个文件，备份在 {BACKUP_DIR}")


if __name__ == "__main__":
    main()
