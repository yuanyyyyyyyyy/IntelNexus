"""
订阅用户配置管理模块
==================
管理AI简报的订阅用户信息和推送配置
"""

import os
from typing import Dict, List, Optional
from pathlib import Path
from datetime import datetime

from intelnexus.core.logger import get_logger
from intelnexus.core.settings.file_lock import (
    read_for_update, safe_read_json, safe_write_json,
)

logger = get_logger(__name__)


from intelnexus.config.paths import get_data_dir

SUBSCRIPTIONS_FILE = os.path.join(get_data_dir(), "subscriptions.json")


def _ensure_subscriptions_file():
    """确保订阅配置文件存在"""
    Path(get_data_dir()).mkdir(parents=True, exist_ok=True)

    if not os.path.exists(SUBSCRIPTIONS_FILE):
        initial_data = {"subscribers": []}
        safe_write_json(SUBSCRIPTIONS_FILE, initial_data)


def get_all_subscribers() -> List[Dict]:
    """获取所有订阅用户"""
    _ensure_subscriptions_file()
    data = safe_read_json(SUBSCRIPTIONS_FILE)
    return data.get("subscribers", [])


def get_primary_email(subscriber: Dict) -> str:
    """订阅者邮箱的唯一读取入口（卡片展示、搜索、发信都用它）。

    历史数据里邮箱存了两份：顶层 ``email`` 与 ``channels.email.address``。
    发信原来优先读渠道地址、界面却显示顶层字段，两者一旦漂移就会出现
    「界面显示的地址」和「邮件实际发往的地址」不一致。统一按
    「渠道地址优先、缺失回退顶层字段」取值，避免多处各自解读。
    """
    sub = subscriber or {}
    ch = (sub.get("channels") or {}).get("email") or {}
    addr = ch.get("address") if isinstance(ch, dict) else ""
    return (addr or sub.get("email") or "").strip()


def get_subscriber(subscriber_id: str) -> Optional[Dict]:
    """获取单个订阅用户"""
    subscribers = get_all_subscribers()
    for sub in subscribers:
        if sub["id"] == subscriber_id:
            return sub
    return None


def add_subscriber(
    name: str,
    email: str,
    channels: Dict,
    schedule: Dict,
    categories: List[str]
) -> Optional[str]:
    """
    添加订阅用户

    Args:
        name: 用户名称
        email: 邮箱地址
        channels: 推送渠道配置
        schedule: 定时配置
        categories: 关注类别列表

    Returns:
        Optional[str]: 成功返回新订阅者 id（"sub_..."），失败返回 None
    """
    _ensure_subscriptions_file()

    if not name or not email:
        return None

    data = read_for_update(SUBSCRIPTIONS_FILE)
    if data is None:
        # 读失败时新建空表会把已有订阅者全部抹掉——订阅者是 PII，
        # 且用户不会收到任何「少了 N 个订阅者」的提示
        logger.warning("读取 subscriptions.json 失败，放弃新增订阅者（防止已有订阅者被覆盖）")
        return None
    if not data:
        data = {"subscribers": []}

    subscriber_id = f"sub_{datetime.now().strftime('%Y%m%d%H%M%S%f')}"
    new_subscriber = {
        "id": subscriber_id,
        "name": name,
        "email": email,
        "channels": channels,
        "schedule": schedule,
        "categories": categories,
        "created_at": datetime.now().isoformat(),
        "last_sent": None,
        # 反馈相关字段（第二阶段新增）
        "feedback_log": [],
        "engagement_score": 0.0,
        "preferred_sources": [],
        "preferred_categories": {},
    }

    data.setdefault("subscribers", []).append(new_subscriber)

    if not safe_write_json(SUBSCRIPTIONS_FILE, data):
        return None
    return subscriber_id


def remove_subscriber(subscriber_id: str) -> bool:
    """
    删除订阅用户

    Args:
        subscriber_id: 用户ID

    Returns:
        bool: 是否删除成功
    """
    _ensure_subscriptions_file()

    # 同上：读失败（None）时放弃删除，不能把空表写回去抹掉全部订阅者
    data = read_for_update(SUBSCRIPTIONS_FILE)
    if not data:
        return False

    original_len = len(data.get("subscribers", []))
    data["subscribers"] = [s for s in data.get("subscribers", []) if s["id"] != subscriber_id]

    if len(data["subscribers"]) == original_len:
        return False

    return safe_write_json(SUBSCRIPTIONS_FILE, data)


def update_subscriber(subscriber_id: str, updates: Dict) -> bool:
    """
    更新订阅用户

    Args:
        subscriber_id: 用户ID
        updates: 要更新的字段

    Returns:
        bool: 是否更新成功
    """
    _ensure_subscriptions_file()

    # 读-改-写：用 read_for_update 而不是 safe_read_json。后者读失败返回 {}，
    # 「找不到订阅者」与「文件被占用/损坏」不可区分；且读锁在读取后即释放，
    # 后台 update_last_sent 与本函数并发时会各自拿旧快照整体写回、互相覆盖
    # （表现为刚保存的邮箱被旧值冲回）。返回 None 时一律放弃写入，把
    # 「静默丢数据」降级为「本次保存失败」。
    data = read_for_update(SUBSCRIPTIONS_FILE)
    if data is None:
        logger.warning("读取 subscriptions.json 失败，放弃更新订阅者（防止覆盖已有数据）")
        return False
    if not data:
        return False

    found = False
    for sub in data.get("subscribers", []):
        if sub["id"] == subscriber_id:
            sub.update(updates)
            found = True
            break

    if not found:
        return False

    return safe_write_json(SUBSCRIPTIONS_FILE, data)


def update_last_sent(subscriber_id: str) -> bool:
    """
    更新订阅用户的最后发送时间

    Args:
        subscriber_id: 用户ID

    Returns:
        bool: 是否更新成功
    """
    return update_subscriber(subscriber_id, {"last_sent": datetime.now().isoformat()})


def get_active_subscribers() -> List[Dict]:
    """获取所有已启用定时推送的订阅用户"""
    subscribers = get_all_subscribers()
    return [s for s in subscribers if s.get("schedule", {}).get("enabled", False)]


def get_subscribers_by_category(category: str) -> List[Dict]:
    """获取关注特定类别的订阅用户"""
    subscribers = get_all_subscribers()
    return [s for s in subscribers if category in s.get("categories", [])]
