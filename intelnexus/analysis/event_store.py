"""
Event Store Module
==================
事件存储与增量变化检测。

每次搜索完成后，将事件快照存入本地 JSON 文件。
后续搜索同一主题时，自动对比历史快照，检测身份状态/热度/风险/新发现的变化。

数据模型（data/event_store.json）：
{
  "events": {
    "<topic_key>": {
      "topic": "原始查询主题",
      "first_seen": "YYYY-MM-DD",
      "last_seen": "YYYY-MM-DD",
      "search_count": N,
      "snapshots": [
        {
          "timestamp": "ISO格式时间戳",
          "identity_status": "unknown|suspected|confirmed|disputed",
          "heat_level": 0-100,
          "risk_level": "低|中|高",
          "key_findings": ["发现1", "发现2"],
          "source_count": N,
          "result_count": N,
          "stance": [
            {"kind": "subject", "status": "ok", "sample_n": N,
             "pct": {"support": 33, ...}, "counts": {"support": 4, ...}},
            {"kind": "threat", "status": "ok", "sample_n": N,
             "pct": {"attack_service": 40, ...}, "counts": {...}}
          ]
        }
      ]
    }
  }
}

stance 字段可选（旧快照没有），由 ``analysis.stance.summarize_stance_snapshot``
生成，是一个「口径列表」：主体/威胁单一查询一条，混合查询两条；只在有效样本
达到阈值、确实产出百分比时写入。兼容早期单口径 dict 写法。跨轮对比按 kind
各自向前找「最近一次同 kind 且 status=ok」的快照，样本不足/不可用的记录不参与。
威胁口径额外带 ``taxonomy_version``（主题码本版本），版本不同或旧快照没有版本
号时不做跨轮对比，避免把两套词表的百分比错配相减。
"""

import json
import os
import re
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from intelnexus.analysis.stance import QUERY_KIND_THREAT
from intelnexus.core.logger import get_logger

logger = get_logger(__name__)

# 事件存储文件路径
_DATA_DIR = Path(__file__).resolve().parent.parent.parent / "data"
_STORE_PATH = _DATA_DIR / "event_store.json"
_store_lock = threading.Lock()

#: 与 analysis.risk_level.LEVEL_INSUFFICIENT 同值。此处刻意不 import ——
#: event_store 是纯存储层，不希望被风险计算模块的依赖牵连；改由
#: tests/test_risk_level.py 断言两边取值一致。
_INSUFFICIENT_LEVEL = "证据不足"


def _normalize_topic(topic: str) -> str:
    """将查询主题归一化为存储键（小写、去空格、去标点）。

    确保 "Ox Alpha"、"ox alpha"、"OX-ALPHA" 映射到同一事件。
    """
    cleaned = topic.lower().strip()
    cleaned = re.sub(r'[\s\-_]+', '', cleaned)
    cleaned = re.sub(r'[^\w\u4e00-\u9fff]', '', cleaned)
    return cleaned


def _load_store() -> Dict[str, Any]:
    """加载事件存储（线程安全）。"""
    if not _STORE_PATH.exists():
        return {"events": {}}
    try:
        with open(_STORE_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError) as e:
        logger.warning(f"事件存储加载失败，使用空存储: {e}")
        return {"events": {}}


def _save_store(store: Dict[str, Any]) -> None:
    """保存事件存储（线程安全）。"""
    _DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp_path = _STORE_PATH.with_suffix(".json.tmp")
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(store, f, ensure_ascii=False, indent=2)
        tmp_path.replace(_STORE_PATH)
    except OSError as e:
        logger.error(f"事件存储保存失败: {e}")


def _normalize_stance_lenses(raw: Any) -> List[Dict[str, Any]]:
    """把快照里的 stance 统一成口径列表（兼容早期单口径 dict 写法）。"""
    if isinstance(raw, dict):
        return [raw] if raw else []
    if isinstance(raw, list):
        return [x for x in raw if isinstance(x, dict)]
    return []


def _compute_stance_change(
    snapshots: List[Dict[str, Any]], new_snapshot: Dict[str, Any]
) -> Optional[List[Dict[str, Any]]]:
    """逐个口径对比最近一次有效舆情分布快照与本次快照。

    - 每个口径（kind）各自向前找「同 kind 且 status=ok」的最近快照比较；
      中间样本不足/不可用/缺该口径的快照跳过。
    - 某个口径没有可比较的历史时跳过该口径；全部无法比较返回 None。
    - 返回差值的列表（单一口径一条，混合口径最多两条），渲染在
      report_builder 层完成。
    """
    new_lenses = _normalize_stance_lenses(new_snapshot.get("stance"))
    if not new_lenses:
        return None

    results: List[Dict[str, Any]] = []
    for nl in new_lenses:
        if nl.get("status") != "ok":
            continue
        kind = str(nl.get("kind") or "")
        new_pct = nl.get("pct")
        if not isinstance(new_pct, dict) or not new_pct:
            continue

        prev_snap: Optional[Dict[str, Any]] = None
        prev_stance: Optional[Dict[str, Any]] = None
        for snap in reversed(snapshots):
            for pl in _normalize_stance_lenses(snap.get("stance")):
                if pl.get("status") == "ok" and str(pl.get("kind") or "") == kind:
                    prev_snap, prev_stance = snap, pl
                    break
            if prev_stance is not None:
                break
        if prev_stance is None or prev_snap is None:
            continue

        if kind == QUERY_KIND_THREAT:
            new_ver = str(nl.get("taxonomy_version") or "")
            prev_ver = str(prev_stance.get("taxonomy_version") or "")
            # 码本版本不同（或旧快照没有版本号）不做跨轮对比：
            # 避免把两套词表的百分比相减（键含义不同、缺项被当 0）
            if not new_ver or new_ver != prev_ver:
                continue

        prev_pct = prev_stance.get("pct")
        if not isinstance(prev_pct, dict):
            continue
        keys = [k for k in prev_pct if k in new_pct]
        if not keys:
            continue

        try:
            delta = {k: int(new_pct[k]) - int(prev_pct[k]) for k in keys}
            from_pct = {k: int(prev_pct[k]) for k in keys}
            to_pct = {k: int(new_pct[k]) for k in keys}
            from_n = int(prev_stance.get("sample_n") or 0)
            to_n = int(nl.get("sample_n") or 0)
        except (TypeError, ValueError):
            continue

        prev_ts = str(prev_snap.get("timestamp") or "")
        days_between = 0
        try:
            days_between = max(0, (datetime.now() - datetime.fromisoformat(prev_ts)).days)
        except (TypeError, ValueError):
            pass

        results.append({
            "kind": kind,
            "from_timestamp": prev_ts,
            "from_sample_n": from_n,
            "to_sample_n": to_n,
            "from_pct": from_pct,
            "to_pct": to_pct,
            "delta": delta,
            "days_between": days_between,
        })
    return results or None


class EventStore:
    """事件存储与增量变化检测。

    Usage:
        store = EventStore()
        store.save_snapshot("Ox Alpha", snapshot_data)
        changes = store.detect_changes("Ox Alpha", new_snapshot_data)
    """

    def __init__(self):
        self._store = _load_store()

    def reload(self):
        """重新加载存储（用于多进程/手动刷新场景）。"""
        self._store = _load_store()

    def save_snapshot(self, topic: str, snapshot: Dict[str, Any]) -> None:
        """为指定主题保存一个事件快照。

        Args:
            topic: 用户查询主题（如 "Ox Alpha"）
            snapshot: 快照数据，包含:
                - identity_status: str ("unknown"|"suspected"|"confirmed"|"disputed")
                - heat_level: int (0-100)
                - risk_level: str ("低"|"中"|"高")
                - key_findings: List[str]
                - source_count: int
                - result_count: int
        """
        with _store_lock:
            key = _normalize_topic(topic)
            events = self._store.setdefault("events", {})

            if key not in events:
                events[key] = {
                    "topic": topic,
                    "topic_key": key,
                    "first_seen": datetime.now().strftime("%Y-%m-%d"),
                    "last_seen": datetime.now().strftime("%Y-%m-%d"),
                    "search_count": 0,
                    "snapshots": [],
                }

            event = events[key]
            event["last_seen"] = datetime.now().strftime("%Y-%m-%d")
            event["search_count"] = len(event["snapshots"]) + 1

            # 添加时间戳
            snapshot_with_ts = {
                "timestamp": datetime.now().isoformat(timespec="seconds"),
                **snapshot,
            }
            event["snapshots"].append(snapshot_with_ts)

            # 限制快照数量（保留最近 20 次）
            if len(event["snapshots"]) > 20:
                event["snapshots"] = event["snapshots"][-20:]

            _save_store(self._store)
            logger.info(
                f"事件快照已保存: {topic} (key={key}, "
                f"snapshot #{event['search_count']})"
            )

    def get_event(self, topic: str) -> Optional[Dict[str, Any]]:
        """获取指定主题的事件记录（不含最新快照，用于对比）。"""
        key = _normalize_topic(topic)
        return self._store.get("events", {}).get(key)

    def get_latest_snapshot(self, topic: str) -> Optional[Dict[str, Any]]:
        """获取指定主题的最新快照。"""
        event = self.get_event(topic)
        if not event or not event.get("snapshots"):
            return None
        return event["snapshots"][-1]

    def detect_changes(
        self, topic: str, new_snapshot: Dict[str, Any]
    ) -> Optional[Dict[str, Any]]:
        """对比最新快照与新数据，检测变化。

        Returns:
            None: 无历史记录
            dict: {
                "has_history": True,
                "identity_change": "unknown → suspected" | None,
                "heat_change": "+35" | "-10" | None,
                "risk_change": "低 → 中" | None,
                "new_findings": ["新发现1", ...],
                "stance_change": [
                    {"kind": "subject",
                     "from_timestamp": "...", "from_pct": {...}, "to_pct": {...},
                     "delta": {...}, "days_between": N},
                    {"kind": "threat", ...}  # 仅混合口径可能出现第二条
                ] | None,
                "search_count": N,
                "days_since_last": N,
            }
        """
        latest = self.get_latest_snapshot(topic)
        if latest is None:
            return None

        changes = {
            "has_history": True,
            "identity_change": None,
            "heat_change": None,
            "risk_change": None,
            "new_findings": [],
            "search_count": self.get_event(topic).get("search_count", 0),
            "days_since_last": 0,
            "stance_change": None,
        }

        # 身份状态变化
        old_status = latest.get("identity_status", "unknown")
        new_status = new_snapshot.get("identity_status", "unknown")
        if old_status != new_status:
            changes["identity_change"] = f"{old_status} → {new_status}"

        # 热度变化
        old_heat = latest.get("heat_level", 0)
        new_heat = new_snapshot.get("heat_level", 0)
        heat_diff = new_heat - old_heat
        if abs(heat_diff) >= 5:  # 变化超过 5 才报告
            sign = "+" if heat_diff > 0 else ""
            changes["heat_change"] = f"{sign}{heat_diff}"

        # 风险等级变化。
        # 「证据不足」与「低/中/高」不同量纲：一方无证据可定级时，
        # old→new 表达的是「证据到位了」而非「风险升高了」，
        # 记为风险升降会被误读，因此改记到 risk_evidence_change。
        old_risk = latest.get("risk_level", "低")
        new_risk = new_snapshot.get("risk_level", "低")
        if old_risk != new_risk:
            if _INSUFFICIENT_LEVEL in (old_risk, new_risk):
                changes["risk_evidence_change"] = f"{old_risk} → {new_risk}"
            else:
                changes["risk_change"] = f"{old_risk} → {new_risk}"

        # 新发现（在旧快照中不存在的发现）
        old_findings = set(latest.get("key_findings", []))
        new_findings = new_snapshot.get("key_findings", [])
        changes["new_findings"] = [
            f for f in new_findings if f not in old_findings
        ]

        # 距上次搜索天数
        try:
            last_ts = datetime.fromisoformat(latest["timestamp"])
            changes["days_since_last"] = (
                datetime.now() - last_ts
            ).days
        except (KeyError, ValueError):
            pass

        # 舆情分布变化（与最近一次有效 stance 快照比较，样本不足的不参与）
        event = self.get_event(topic) or {}
        changes["stance_change"] = _compute_stance_change(
            event.get("snapshots", []) or [], new_snapshot)

        return changes

    def find_related_events(self, topic: str, max_results: int = 5) -> List[Dict[str, Any]]:
        """查找与当前主题相关的其他事件（基于关键词重叠）。

        Args:
            topic: 当前查询主题
            max_results: 最多返回数量

        Returns:
            相关事件列表，按搜索次数降序
        """
        key = _normalize_topic(topic)
        topic_words = set(re.findall(r'[\w\u4e00-\u9fff]+', topic.lower()))

        related = []
        for event_key, event in self._store.get("events", {}).items():
            if event_key == key:
                continue
            event_words = set(
                re.findall(r'[\w\u4e00-\u9fff]+', event.get("topic", "").lower())
            )
            overlap = topic_words & event_words
            if overlap:
                related.append({
                    "topic": event.get("topic", ""),
                    "topic_key": event_key,
                    "search_count": event.get("search_count", 0),
                    "last_seen": event.get("last_seen", ""),
                    "overlap_keywords": list(overlap),
                })

        related.sort(key=lambda x: x["search_count"], reverse=True)
        return related[:max_results]

    def get_all_events_summary(self) -> List[Dict[str, Any]]:
        """获取所有事件的摘要列表（用于事件库浏览）。"""
        events = self._store.get("events", {})
        summary = []
        for key, event in events.items():
            snapshots = event.get("snapshots", [])
            latest = snapshots[-1] if snapshots else {}
            summary.append({
                "topic": event.get("topic", ""),
                "topic_key": key,
                "first_seen": event.get("first_seen", ""),
                "last_seen": event.get("last_seen", ""),
                "search_count": event.get("search_count", 0),
                "identity_status": latest.get("identity_status", "unknown"),
                "heat_level": latest.get("heat_level", 0),
                "risk_level": latest.get("risk_level", "低"),
            })
        summary.sort(key=lambda x: x["last_seen"], reverse=True)
        return summary


# 模块级单例
_shared_store = None
_store_init_lock = threading.Lock()


def get_event_store() -> EventStore:
    """获取进程内复用的 EventStore 单例。"""
    global _shared_store
    if _shared_store is None:
        with _store_init_lock:
            if _shared_store is None:
                _shared_store = EventStore()
    return _shared_store
