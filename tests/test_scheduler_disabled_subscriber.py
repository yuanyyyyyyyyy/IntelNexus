"""定时任务注册的启用态门禁（2026-12-28 审计回归）。

缺陷：编辑订阅者把「启用」关掉后，热更新走 update_subscriber_schedule →
_add_subscriber_job，原实现无条件 add_job，停用订阅者仍保留 cron 任务，
顶部横幅也继续显示绿色「有任务」。
"""

from types import SimpleNamespace

import pytest

from intelnexus.briefing.scheduler import AIBriefingScheduler
from intelnexus.config import subscriptions


class _FakeAPS:
    def __init__(self):
        self.jobs = {}
        self.add_calls = []

    def get_job(self, job_id):
        return self.jobs.get(job_id)

    def add_job(self, func=None, trigger=None, args=None, id=None, **kwargs):
        self.add_calls.append(id)
        self.jobs[id] = SimpleNamespace(id=id, func=func, trigger=trigger, args=args)

    def remove_job(self, job_id):
        if job_id not in self.jobs:
            raise KeyError(job_id)
        del self.jobs[job_id]


def _scheduler():
    obj = object.__new__(AIBriefingScheduler)
    obj.scheduler = _FakeAPS()
    return obj


def _sub(enabled, sid="sub_x", name="墨"):
    return {
        "id": sid,
        "name": name,
        "schedule": {"enabled": enabled, "time": "08:00",
                     "timezone": "Asia/Shanghai", "days": ["mon", "sun"]},
    }


def test_disabled_subscriber_gets_no_job():
    sched = _scheduler()
    sched._add_subscriber_job(_sub(False))
    assert sched.scheduler.jobs == {}
    assert sched.scheduler.add_calls == []


def test_disabling_subscriber_removes_existing_job():
    sched = _scheduler()
    sched._add_subscriber_job(_sub(True))
    job_id = "briefing_sub_x"
    assert job_id in sched.scheduler.jobs

    sched._add_subscriber_job(_sub(False))
    assert job_id not in sched.scheduler.jobs
    assert sched.scheduler.add_calls == [job_id]  # 仅首次启用时添加过


def test_enabled_subscriber_adds_job_with_configured_time():
    sched = _scheduler()
    sched._add_subscriber_job(_sub(True))
    job = sched.scheduler.jobs["briefing_sub_x"]
    assert job.args == ["sub_x"]
    assert "hour='8'" in str(job.trigger) and "minute='0'" in str(job.trigger)


def test_hot_reload_disable_path_removes_job(monkeypatch):
    """复现原缺陷路径：update_subscriber_schedule 读到 enabled=False 必须移除任务。"""
    sched = _scheduler()
    sched.scheduler.jobs["briefing_sub_x"] = SimpleNamespace(id="briefing_sub_x")
    monkeypatch.setattr(subscriptions, "get_subscriber", lambda sid: _sub(False))

    sched.update_subscriber_schedule("sub_x")
    assert "briefing_sub_x" not in sched.scheduler.jobs


def test_hot_reload_enable_path_adds_job(monkeypatch):
    sched = _scheduler()
    monkeypatch.setattr(subscriptions, "get_subscriber", lambda sid: _sub(True))

    sched.update_subscriber_schedule("sub_x")
    assert "briefing_sub_x" in sched.scheduler.jobs


def test_load_all_schedules_ignores_disabled(monkeypatch):
    sched = _scheduler()
    monkeypatch.setattr(
        "intelnexus.briefing.scheduler.get_active_subscribers", lambda: [])
    sched._load_all_schedules()
    assert sched.scheduler.jobs == {}
