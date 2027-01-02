"""
关注点（WATCH_CATEGORIES）配置读写
=================================
默认关注点由 ai_briefing.config 提供（代码常量），用户可在
data/watch_categories.json 中覆盖或追加。本模块做 thin-wrapper：
优先读用户覆盖文件，回退到代码默认。

迁移说明：原 WATCH_CATEGORIES 写死在 ai_briefing/config.py，
现改为「代码默认 + 用户文件覆盖」的混合模式，满足"关注点可配置化"。
"""

import os
import re
from typing import Dict, List, Optional

from intelnexus.core.logger import get_logger
from intelnexus.core.settings.file_lock import (
    read_for_update, safe_read_json, safe_write_json,
)

logger = get_logger(__name__)


# 用户覆盖文件位于主项目 data 目录（主项目与子项目共享同一 data 卷）
from intelnexus.config.paths import get_data_dir

WATCH_CATEGORIES_FILE = os.path.join(get_data_dir(), "watch_categories.json")


def _default_categories() -> Dict:
    """从代码常量读取默认关注点（避免循环导入：延迟导入）。"""
    from intelnexus.briefing.config import WATCH_CATEGORIES
    return WATCH_CATEGORIES


def _ensure_file():
    """确保覆盖文件存在（初始为空 {}，表示完全回退默认）。"""
    if not os.path.exists(WATCH_CATEGORIES_FILE):
        try:
            safe_write_json(WATCH_CATEGORIES_FILE, {})
        except Exception as e:
            logger.warning(f"创建 watch_categories.json 失败: {e}")


def get_all_categories() -> Dict:
    """合并用户覆盖文件与代码默认，返回完整关注点字典。

    规则：
      - 用户在文件中删除某个默认类目（显式置 null/enabled=false）则不出现
      - 用户新增类目追加
      - 用户修改已有类目字段则覆盖
    """
    defaults = _default_categories()
    _ensure_file()
    overrides = safe_read_json(WATCH_CATEGORIES_FILE) or {}

    merged = {}
    for cid, cfg in defaults.items():
        if cid in overrides:
            ov = overrides[cid]
            # 用户显式禁用（enabled=false 或整个值为 null）则跳过
            if ov is None or (isinstance(ov, dict) and ov.get("enabled", True) is False):
                continue
            # 深合并：默认字段 + 用户覆盖字段
            merged[cid] = {**cfg, **ov}
        else:
            merged[cid] = cfg

    # 用户新增的、不在默认里的类目
    for cid, cfg in overrides.items():
        if cid not in defaults and isinstance(cfg, dict) and cfg.get("enabled", True) is not False:
            merged[cid] = cfg

    return merged


def get_category_ids() -> List[str]:
    """返回所有（合并后）关注点 ID 列表。"""
    return list(get_all_categories().keys())


def get_category(cid: str) -> Dict:
    """根据 ID 获取单个关注点配置（不存在返回 None）。"""
    return get_all_categories().get(cid)


def _load_overrides() -> Optional[Dict]:
    """读-改-写路径的用户覆盖表读取。

    返回 None 表示读取失败（被占用 / 损坏 / 无法加锁）。此时绝不能写回——
    否则用户配置会被抹成只剩本次修改的一条。只读路径（get_all_categories 等）
    请继续用 ``safe_read_json(...) or {}``。
    """
    data = read_for_update(WATCH_CATEGORIES_FILE)
    if data is None:
        return None
    return data if isinstance(data, dict) else {}


def _norm_query(text) -> str:
    """规范化文本用于匹配：去首尾空白 + casefold；非字符串按空串处理。"""
    return text.strip().casefold() if isinstance(text, str) else ""


def find_category_by_query(query: str) -> Optional[str]:
    """按查询文本精确匹配已有/默认关注点，返回其 id；无匹配返回 None。

    规则与旧 topics.store.find_by_query 一致：规范化（strip + casefold）后整串
    相等，名称 / search_queries / 中英文关键词任一命中即算；不做子串包含，
    避免短查询（如 "AI"）误命中长名称、或更长标题反被漏判成重复。
    """
    q = _norm_query(query)
    if not q:
        return None
    for cid, cfg in get_all_categories().items():
        if not isinstance(cfg, dict):
            continue
        if q == _norm_query(cfg.get("name")):
            return cid
        if q in {_norm_query(x) for x in (cfg.get("search_queries") or [])}:
            return cid
        if q in {_norm_query(k) for k in (cfg.get("keywords_zh") or [])}:
            return cid
        if q in {_norm_query(k) for k in (cfg.get("keywords_en") or [])}:
            return cid
    return None


def generate_category_id(name: str) -> str:
    """按关注点名称生成一个未占用的内部 ID（只作主键，不在界面展示）。

    规则：名称里的 ASCII 字母数字转成小写下划线 slug，加 ``custom_`` 前缀
    （避免与内置 ID 相撞）；纯中文等没有 ASCII 字符的名称回退为 ``custom``。
    已被占用的前缀（内置默认含停用的、用户覆盖文件里的）则追加 ``_2``、``_3``…
    """
    existing = set(_default_categories()) | set(safe_read_json(WATCH_CATEGORIES_FILE) or {})
    slug = re.sub(r"[^a-z0-9]+", "_", (name or "").lower()).strip("_")
    base = f"custom_{slug}" if slug else "custom"
    candidate = base
    seq = 2
    while candidate in existing:
        candidate = f"{base}_{seq}"
        seq += 1
    return candidate


def add_category(cid: str, cfg: Dict) -> bool:
    """新增或覆盖一个关注点。cfg 至少需要 name / search_queries 字段。"""
    if not cid or not isinstance(cfg, dict):
        return False
    _ensure_file()
    overrides = _load_overrides()
    if overrides is None:
        logger.warning("读取 watch_categories.json 失败，放弃新增关注点（防止覆盖）")
        return False
    cfg = dict(cfg)
    cfg["enabled"] = cfg.get("enabled", True)
    overrides[cid] = cfg
    return safe_write_json(WATCH_CATEGORIES_FILE, overrides)


def update_category(cid: str, cfg: Dict) -> bool:
    """更新已有关注点（字段级合并）。"""
    if not cid:
        return False
    _ensure_file()
    overrides = _load_overrides()
    if overrides is None:
        logger.warning("读取 watch_categories.json 失败，放弃更新关注点（防止覆盖）")
        return False
    existing = overrides.get(cid, {})
    if not isinstance(existing, dict):
        existing = {}
    existing.update(cfg)
    overrides[cid] = existing
    return safe_write_json(WATCH_CATEGORIES_FILE, overrides)


def remove_category(cid: str) -> bool:
    """移除关注点：内置类目置为禁用（保留用户的其它编辑），自定义类目彻底删除。"""
    _ensure_file()
    overrides = _load_overrides()
    if overrides is None:
        logger.warning("读取 watch_categories.json 失败，放弃移除关注点（防止覆盖）")
        return False
    if cid in _default_categories():
        # 内置类目无法物理删除，只能标记为禁用。不能因为「覆盖里已有这个 id」
        # 就删覆盖：被编辑过的内置类目删掉覆盖后会以默认配置重新出现，且是启用状态。
        override = overrides.get(cid)
        override = dict(override) if isinstance(override, dict) else {}
        override["enabled"] = False
        overrides[cid] = override
    elif cid in overrides:
        del overrides[cid]
    else:
        return False
    return safe_write_json(WATCH_CATEGORIES_FILE, overrides)


def get_disabled_default_ids() -> List[str]:
    """列出被禁用的默认关注点 ID。

    判定标准：ID 在代码默认 WATCH_CATEGORIES 中，且用户覆盖文件里
    enabled 显式为 False。
    """
    _ensure_file()
    defaults = _default_categories()
    overrides = safe_read_json(WATCH_CATEGORIES_FILE) or {}
    disabled = []
    for cid in defaults:
        ov = overrides.get(cid)
        if isinstance(ov, dict) and ov.get("enabled", True) is False:
            disabled.append(cid)
    return disabled


def get_disabled_category_ids() -> List[str]:
    """列出所有被停用、因而在列表中隐藏的关注点 ID（内置 + 自定义），供 UI 提供「恢复」入口。

    判定标准与 get_all_categories 的隐藏规则一致：覆盖文件里 enabled 显式为 False。
    顺序：内置关注点按代码默认顺序在前，自定义关注点按文件顺序在后。
    """
    overrides = safe_read_json(WATCH_CATEGORIES_FILE) or {}
    disabled = {
        cid for cid, ov in overrides.items()
        if isinstance(ov, dict) and ov.get("enabled", True) is False
    }
    ordered = [cid for cid in _default_categories() if cid in disabled]
    ordered += [cid for cid in overrides if cid in disabled and cid not in ordered]
    return ordered


def get_disabled_categories() -> List[Dict]:
    """列出被停用的关注点（含 id 与名称），供恢复入口显示名称而不是内部 ID。"""
    _ensure_file()
    defaults = _default_categories()
    overrides = safe_read_json(WATCH_CATEGORIES_FILE) or {}
    result = []
    for cid in get_disabled_category_ids():
        ov = overrides.get(cid)
        ov = ov if isinstance(ov, dict) else {}
        cfg = defaults.get(cid) or {}
        result.append({"id": cid, "name": ov.get("name") or cfg.get("name") or cid})
    return result


def restore_category(cid: str) -> bool:
    """恢复一个被停用的关注点（内置或自定义）：去掉禁用标记，其余用户编辑保留。

    内置关注点若除禁用标记外没有其它编辑，则整条覆盖移除、回到代码默认。
    未被停用（或不存在）的 id 无可恢复，返回 False。
    """
    _ensure_file()
    overrides = _load_overrides()
    if overrides is None:
        logger.warning("读取 watch_categories.json 失败，放弃恢复关注点（防止覆盖）")
        return False
    override = overrides.get(cid)
    if not isinstance(override, dict) or override.get("enabled", True) is not False:
        return False
    if cid in _default_categories():
        override.pop("enabled", None)
        if override:
            overrides[cid] = override
        else:
            del overrides[cid]
    else:
        override["enabled"] = True
        overrides[cid] = override
    return safe_write_json(WATCH_CATEGORIES_FILE, overrides)


def restore_default(cid: str) -> bool:
    """恢复一个被禁用的内置关注点（自定义关注点请用 restore_category）。"""
    if cid not in _default_categories():
        return False
    return restore_category(cid)
