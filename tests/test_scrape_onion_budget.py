"""暗网抓取成本上限 + 抓取阶段进度回调的回归测试。

背景（2027-01-02 实测）：一次开启暗网增强的搜索里，前 20 条有 17 条是 .onion，
抓取阶段因每条 45s 超时 + 3 次重试被拖了 17 分钟，且几乎全部降级为标题；
与此同时抓取阶段进度只在开头报一次 30%，界面上看起来像卡死。

本文件锁定三件事：
1. .onion 抓取有硬上限（单页超时 15s、每次批量最多真正发 Tor 请求 3 页）；
2. 抓取阶段进度回调按「完成页数/总页数」推进，且回调异常（取消信号）不会被吞；
3. onion 预算按批次重置，不会把上一次搜索用掉的名额带到下一次。
"""

import pytest

from intelnexus.core.search import scraper as scraper_mod


class _FakeResp:
    status_code = 200
    encoding = "utf-8"
    text = "<html><body><p>" + ("暗网正文内容 " * 30) + "</p></body></html>"

    def __init__(self, url="http://example.com/page"):
        self.url = url


class _FakeTorSession:
    def __init__(self):
        self.calls = []
        self.timeouts = []

    def get(self, url, headers=None, timeout=None):
        self.calls.append(url)
        self.timeouts.append(timeout)
        return _FakeResp(url)


def _onion_item(i):
    return {"title": f"Leak {i}", "url": f"http://onion{i}.onion/page", "link": f"http://onion{i}.onion/page"}


def test_onion_scrape_capped_by_budget(monkeypatch):
    """超过 ONION_MAX_PAGES 的 .onion 直接降级为标题，不再发 Tor 请求。"""
    fake = _FakeTorSession()
    monkeypatch.setattr(scraper_mod, "get_shared_tor_session", lambda: fake)
    monkeypatch.setattr(scraper_mod, "get_cached_entry", lambda url: None)
    monkeypatch.setattr(scraper_mod, "set_cached", lambda *a, **k: None)

    items = [_onion_item(i) for i in range(8)]
    out = scraper_mod.scrape_multiple(items, max_workers=4)

    assert len(fake.calls) == scraper_mod.ONION_MAX_PAGES
    # 全部条目都有产出（失败的走标题降级），不会缺键
    assert len(out) == len(items)


def test_onion_timeout_is_short(monkeypatch):
    """单页 onion 抓取超时必须收紧到 ONION_TIMEOUT（不再用 45s）。"""
    fake = _FakeTorSession()
    monkeypatch.setattr(scraper_mod, "get_shared_tor_session", lambda: fake)
    monkeypatch.setattr(scraper_mod, "get_cached_entry", lambda url: None)
    monkeypatch.setattr(scraper_mod, "set_cached", lambda *a, **k: None)

    scraper_mod._reset_onion_budget()
    scraper_mod.scrape_single(_onion_item(0))

    assert fake.timeouts == [scraper_mod.ONION_TIMEOUT]
    assert scraper_mod.ONION_TIMEOUT <= 15


def test_onion_budget_resets_per_batch(monkeypatch):
    """预算按批次重置：连续两次批量抓取各自都能用满 ONION_MAX_PAGES 名额。"""
    fake = _FakeTorSession()
    monkeypatch.setattr(scraper_mod, "get_shared_tor_session", lambda: fake)
    monkeypatch.setattr(scraper_mod, "get_cached_entry", lambda url: None)
    monkeypatch.setattr(scraper_mod, "set_cached", lambda *a, **k: None)

    items = [_onion_item(i) for i in range(6)]
    scraper_mod.scrape_multiple(items, max_workers=3)
    first = len(fake.calls)
    scraper_mod.scrape_multiple(items, max_workers=3)
    second = len(fake.calls) - first

    assert first == scraper_mod.ONION_MAX_PAGES
    assert second == scraper_mod.ONION_MAX_PAGES


def test_scrape_multiple_reports_progress(monkeypatch):
    """on_progress 每完成一页调用一次，done 从 1 递增到 total。"""
    calls = []

    def fake_scrape(url_data):
        return url_data["url"], "x" * 200

    monkeypatch.setattr(scraper_mod, "scrape_single", fake_scrape)
    monkeypatch.setattr(scraper_mod, "set_cached", lambda *a, **k: None)

    items = [{"title": f"T{i}", "url": f"https://e{i}.com/a"} for i in range(5)]
    scraper_mod.scrape_multiple(items, max_workers=2,
                                on_progress=lambda d, t: calls.append((d, t)))

    assert len(calls) == 5
    assert [c[0] for c in calls] == [1, 2, 3, 4, 5]
    assert all(c[1] == 5 for c in calls)


def test_scrape_multiple_progress_exception_propagates(monkeypatch):
    """回调抛出的异常（取消信号的 TaskCancelled）必须向外传播，不能被单页兜底吞掉。"""
    class _Cancel(Exception):
        pass

    def fake_scrape(url_data):
        return url_data["url"], "x" * 200

    def boom(done, total):
        raise _Cancel()

    monkeypatch.setattr(scraper_mod, "scrape_single", fake_scrape)
    monkeypatch.setattr(scraper_mod, "set_cached", lambda *a, **k: None)

    items = [{"title": f"T{i}", "url": f"https://e{i}.com/a"} for i in range(3)]
    with pytest.raises(_Cancel):
        scraper_mod.scrape_multiple(items, max_workers=2, on_progress=boom)


def test_non_onion_scrape_uses_normal_timeout(monkeypatch):
    """普通网页抓取不受 onion 超时收紧影响（仍是 15s 常规通道）。"""
    class _FakeHttp:
        def __init__(self):
            self.timeouts = []

        def get(self, url, headers=None, timeout=None):
            self.timeouts.append(timeout)
            return _FakeResp()

    fake = _FakeHttp()
    monkeypatch.setattr(scraper_mod, "get_session", lambda proxies=None: fake)
    monkeypatch.setattr(scraper_mod, "get_cached_entry", lambda url: None)

    scraper_mod._reset_onion_budget()
    scraper_mod.scrape_single({"title": "T", "url": "http://example.com/a"})

    assert fake.timeouts == [15]
