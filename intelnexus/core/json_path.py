"""轻量 JSON 路径解析（用户自助「JSON 接口数据源」共用）。

只做两件事，无第三方依赖：
  - ``resolve_json_path``：按点号路径从嵌套 dict/list 里取值，支持
    ``data.items``、``data.items[0].title``、``author.name``；取不到返回 None。
  - ``extract_json_items``：从响应体里取出「结果数组」；路径留空要求响应
    本身是数组，路径指向非数组返回 None（调用方据此给出明确报错）。

放在 ``core`` 顶层而不是 ``core.search`` 下，是为了让 ``config/sources.py``
（探活）与 ``core/search/sources/user_source.py``（检索）都能廉价钱导入，
不触发搜索包的重型初始化。
"""
import re
from typing import Any, List, Optional

_SEGMENT_RE = re.compile(r"^([^\[\]]*)((?:\[\d+\])*)$")
_INDEX_RE = re.compile(r"\[(\d+)\]")


def resolve_json_path(data: Any, path: Any) -> Any:
    """按点号路径取值；路径为空 / ``$`` 返回 data 本身；取不到返回 None。"""
    if not isinstance(path, str):
        return None
    p = path.strip()
    if p == "$":
        p = ""
    elif p.startswith("$."):
        p = p[2:]
    if not p:
        return data
    cur = data
    for seg in p.split("."):
        if not seg:
            continue
        m = _SEGMENT_RE.match(seg)
        if not m:
            return None
        name, idxs = m.group(1), m.group(2)
        if name:
            if not isinstance(cur, dict):
                return None
            cur = cur.get(name)
        for im in _INDEX_RE.finditer(idxs):
            i = int(im.group(1))
            if not isinstance(cur, list) or i >= len(cur):
                return None
            cur = cur[i]
        if cur is None:
            return None
    return cur


def extract_json_items(payload: Any, items_path: Any = "") -> Optional[List]:
    """从响应体提取结果数组；不是数组时返回 None。"""
    raw = "" if items_path is None else str(items_path).strip()
    if raw in ("", "$"):
        return payload if isinstance(payload, list) else None
    items = resolve_json_path(payload, raw)
    return items if isinstance(items, list) else None
