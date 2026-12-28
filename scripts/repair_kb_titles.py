"""修复知识库里被 HTML 转义的标题与来源
====================================
2026-12-27 之前，简报查看器把 ``html.escape`` 过的**展示态**标题 / 来源原样存进
``data/knowledge_base.json``（如 ``Don&#x27;t Trust Your Agents``）：知识库页再
转义一次显示成 ``&amp;#x27;``，还会污染检索文本、LLM 上下文和转 Topic 后的搜索词。

入库路径已改为存原始文本（``intelnexus/ui/briefing_viewer._save_entry_to_kb``），
本脚本一次性清洗既有数据：对每个条目的 title / source 做一次 ``html.unescape``，
仅有变化的字段才改写。

- 默认 **dry-run**，只打印将要修改的字段；加 ``--apply`` 才落盘。
- 落盘前先备份到 ``knowledge_base.json.bak-<时间戳>``；写入走原子写。
- 文件损坏 / 被占用时直接退出，不做任何修改。

用法::

    .venv\\Scripts\\python.exe scripts\\repair_kb_titles.py            # 预览
    .venv\\Scripts\\python.exe scripts\\repair_kb_titles.py --apply    # 执行
"""
import argparse
import html
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from intelnexus.core.settings.file_lock import read_for_update, safe_write_json  # noqa: E402

# 入库时被转义过的字段
FIELDS = ("title", "source")


def repair_items(items: list) -> list:
    """找出需要反转义的字段，返回 ``[(下标, 字段, 旧值, 新值), ...]``（不修改入参）。"""
    changes = []
    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        for field in FIELDS:
            old = item.get(field)
            if not isinstance(old, str) or not old:
                continue
            new = html.unescape(old)
            if new != old:
                changes.append((idx, field, old, new))
    return changes


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="修复知识库里被 HTML 转义的标题 / 来源")
    parser.add_argument("--apply", action="store_true",
                        help="真正写盘（默认只预览）")
    parser.add_argument("--file", default=None,
                        help="知识库文件路径（默认取应用的数据目录 data/knowledge_base.json）")
    args = parser.parse_args(argv)

    path = args.file
    if path is None:
        from intelnexus.config import knowledge_base as kb
        path = kb.KB_FILE
    if not Path(path).exists():
        print(f"文件不存在，无需修复: {path}")
        return 0

    data = read_for_update(path)
    items = data.get("items") if isinstance(data, dict) else None
    if data is None or not isinstance(items, list):
        print(f"无法读取 {path}（损坏、被占用或结构异常），未做任何修改")
        return 2

    changes = repair_items(items)
    if not changes:
        print(f"无需修复（共 {len(items)} 条）: {path}")
        return 0

    for idx, field, old, new in changes:
        print(f"  #{idx} {field}: {old!r}  ->  {new!r}")

    if not args.apply:
        print(f"预览模式：共 {len(changes)} 个字段待修复，加 --apply 执行")
        return 0

    backup = Path(f"{path}.bak-{time.strftime('%Y%m%d-%H%M%S')}")
    shutil.copy2(path, backup)
    for idx, field, _old, new in changes:
        items[idx][field] = new
    if not safe_write_json(str(path), data):
        print(f"写盘失败，原文件未变；备份: {backup}")
        return 1
    print(f"已修复 {len(changes)} 个字段；原文件备份: {backup}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
