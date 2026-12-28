"""config.knowledge_base 存储层单测：持久化纪律 + 去重 / 标签 / 分页取数。

持久化纪律（2026-12-27 审计）：知识库是手写笔记的唯一副本，读-改-写路径必须
能区分「读取失败」与「库本来就是空的」，写入必须原子，且失败必须让调用方知道。
本文件用真实的截断文件 / 写失败故障注入锁定这三条；mock 掉 read_for_update 的
参数化防抹除表在 ``test_no_empty_wipe.py``（知识库的 4 个读-改-写入口已登记）。
"""
import json
import threading

import pytest

from intelnexus.config import knowledge_base as kb
from intelnexus.core.settings import file_lock


@pytest.fixture
def kb_file(tmp_path, monkeypatch):
    """把知识库存储指向临时文件，绝不碰真实 data/。"""
    f = tmp_path / "knowledge_base.json"
    monkeypatch.setattr(kb, "KB_FILE", str(f))
    return f


def _read(f):
    return json.loads(f.read_text(encoding="utf-8"))


def _seed(f, items, tags=None):
    """直接落盘一份既有数据，返回原始字节（用于断言「未被改写」）。"""
    payload = {"items": items, "tags": tags if tags is not None else []}
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return f.read_bytes()


_SEED_ITEM = {"id": "kb_seed", "type": "note", "title": "既有笔记", "url": "",
              "content": "内容", "tags": ["旧标签"], "metadata": {}}


def _get(item_id):
    """按 id 取单个条目（原 config.get_item 已作为死代码删除）。"""
    return next((i for i in kb.get_items(limit=None) if i.get("id") == item_id), None)


# ---------------------------------------------------------------------------
# 空库 / 往返
# ---------------------------------------------------------------------------


class TestEmptyAndRoundtrip:
    def test_missing_file_is_legit_empty(self, kb_file):
        assert kb.get_items() == []
        assert kb.get_tags() == []
        assert kb.get_stats()["total"] == 0

    def test_first_add_creates_file_and_roundtrips_unicode(self, kb_file):
        item_id = kb.add_item("note", "勒索软件情报：Jasmin Ransomware",
                              content="SQL 注入认证绕过（EDB-52091）", tags=["漏洞"])
        assert item_id and item_id.startswith("kb_")
        assert kb_file.exists()
        items = kb.get_items()
        assert len(items) == 1
        assert items[0]["title"] == "勒索软件情报：Jasmin Ransomware"
        assert items[0]["content"] == "SQL 注入认证绕过（EDB-52091）"
        assert items[0]["tags"] == ["漏洞"]
        assert items[0]["type"] == "note"

    def test_newest_first(self, kb_file):
        kb.add_item("note", "旧", content="c")
        kb.add_item("note", "新", content="c")
        assert [i["title"] for i in kb.get_items()] == ["新", "旧"]

    def test_lookup_item_by_id_via_get_items(self, kb_file):
        item_id = kb.add_item("note", "标题", content="c")
        assert _get(item_id)["title"] == "标题"
        assert _get("kb_nope") is None


# ---------------------------------------------------------------------------
# 防抹除：真实损坏文件 → 拒绝写入且文件字节不变
# ---------------------------------------------------------------------------

_RMW_CALLS = [
    ("add_item", lambda: kb.add_item("note", "新", content="c"), None),
    ("update_item", lambda: kb.update_item("kb_seed", {"title": "改名"}), False),
    ("remove_item", lambda: kb.remove_item("kb_seed"), False),
    ("remove_tag", lambda: kb.remove_tag("旧标签"), False),
]


class TestCorruptionNeverWipes:
    @pytest.mark.parametrize("name,call,expected", _RMW_CALLS, ids=[c[0] for c in _RMW_CALLS])
    def test_truncated_file_aborts_write(self, kb_file, name, call, expected):
        """写到一半的残缺文件：下一次写入必须拒绝，而不是把整库抹成只剩新条目。"""
        kb_file.write_text('{"items": [{"id": "kb_seed", "ti', encoding="utf-8")
        original = kb_file.read_bytes()

        assert call() == expected, f"{name}: 损坏文件下应返回 {expected!r}"
        assert kb_file.read_bytes() == original, f"{name}: 损坏文件被改写了"

    @pytest.mark.parametrize("name,call,expected", _RMW_CALLS, ids=[c[0] for c in _RMW_CALLS])
    def test_empty_file_aborts_write(self, kb_file, name, call, expected):
        kb_file.write_text("", encoding="utf-8")
        original = kb_file.read_bytes()
        assert call() == expected
        assert kb_file.read_bytes() == original

    def test_non_object_payload_aborts_write(self, kb_file):
        """合法 JSON 但结构不是对象（被外部工具改坏）同样按损坏处理。"""
        for payload in ("[]", '"oops"', "123"):
            kb_file.write_text(payload, encoding="utf-8")
            original = kb_file.read_bytes()
            assert kb.add_item("note", "新", content="c") is None, payload
            assert kb_file.read_bytes() == original, payload
            # 只读路径按空库展示，不抛异常
            assert kb.get_items() == []
            assert kb.get_stats()["total"] == 0

    def test_read_only_paths_degrade_to_empty(self, kb_file):
        kb_file.write_text("{not json", encoding="utf-8")
        assert kb.get_items() == []
        assert kb.get_tags() == []
        assert _get("x") is None
        assert kb.get_stats()["total"] == 0


# ---------------------------------------------------------------------------
# 写失败可感知：函数返回失败，磁盘上的旧数据原样保留
# ---------------------------------------------------------------------------


class TestWriteFailureIsObservable:
    def test_failed_save_reports_failure(self, kb_file, monkeypatch):
        _seed(kb_file, [_SEED_ITEM])
        original = kb_file.read_bytes()
        monkeypatch.setattr(kb, "safe_write_json", lambda path, data: False)

        assert kb.add_item("note", "新", content="c") is None
        assert kb.update_item("kb_seed", {"title": "改名"}) is False
        assert kb.remove_item("kb_seed") is False
        assert kb.remove_tag("旧标签") is False
        assert kb_file.read_bytes() == original

    def test_partial_dump_failure_leaves_file_intact(self, kb_file, monkeypatch):
        """写到第 N 块时磁盘满：旧文件必须完好，且不残留临时文件。"""
        _seed(kb_file, [_SEED_ITEM])
        original = kb_file.read_bytes()

        def flaky_dump(data, fp, **kwargs):
            fp.write('{"items": [')
            raise OSError("No space left on device")

        monkeypatch.setattr(file_lock.json, "dump", flaky_dump)
        assert kb.add_item("note", "新", content="c") is None
        assert kb_file.read_bytes() == original
        leftovers = [p.name for p in kb_file.parent.iterdir() if p.name != kb_file.name]
        assert leftovers == [], f"残留临时文件: {leftovers}"


# ---------------------------------------------------------------------------
# 并发：多会话线程同时收藏，一条都不能丢
# ---------------------------------------------------------------------------


class TestConcurrentWriters:
    def test_concurrent_adds_are_all_persisted(self, kb_file):
        threads_n, per_thread = 8, 5
        start = threading.Barrier(threads_n)

        def worker(t):
            start.wait(timeout=30)
            for i in range(per_thread):
                assert kb.add_item("note", f"t{t}-{i}", content="c") is not None

        threads = [threading.Thread(target=worker, args=(t,)) for t in range(threads_n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)

        titles = [i["title"] for i in _read(kb_file)["items"]]
        expected = {f"t{t}-{i}" for t in range(threads_n) for i in range(per_thread)}
        assert len(titles) == threads_n * per_thread
        assert set(titles) == expected


# ---------------------------------------------------------------------------
# 去重
# ---------------------------------------------------------------------------


class TestDedup:
    def test_same_url_and_type_returns_existing_without_writing(self, kb_file):
        first = kb.add_item("search_result", "t", url="https://a.com/x")
        original = kb_file.read_bytes()
        assert kb.add_item("search_result", "另一个标题", url="https://a.com/x") == first
        assert kb_file.read_bytes() == original, "命中去重不应写盘"
        assert kb.get_stats()["total"] == 1

    @pytest.mark.parametrize("variant", [
        "HTTP://A.com/x",            # 协议与主机大小写
        "http://a.com/x",            # http / https 视为同一页面
        "https://a.com:443/x",       # 默认端口
        "http://a.com:80/x",
        "https://a.com/x/",          # 路径尾斜杠
        "https://a.com/x?utm_source=rss&utm_medium=feed",   # 跟踪参数
        "https://a.com/x#section",   # 页内锚点
        "  https://a.com/x  ",       # 首尾空白
    ])
    def test_tracking_noise_collapses(self, kb_file, variant):
        first = kb.add_item("search_result", "t", url="https://a.com/x")
        assert kb.add_item("search_result", "t", url=variant) == first, variant

    def test_param_order_and_empty_path_slash(self, kb_file):
        a = kb.add_item("search_result", "t", url="https://a.com/p?a=1&b=2")
        assert kb.add_item("search_result", "t", url="https://a.com/p?b=2&a=1") == a
        b = kb.add_item("search_result", "t", url="https://a.com/")
        assert kb.add_item("search_result", "t", url="https://a.com") == b

    def test_meaningful_params_still_distinguish(self, kb_file):
        kb.add_item("search_result", "t", url="https://a.com/p?id=1")
        kb.add_item("search_result", "t", url="https://a.com/p?id=2")
        assert kb.get_stats()["total"] == 2

    def test_different_types_are_not_merged(self, kb_file):
        """结果页与简报页各自按类型判断「已收藏」，跨类型合并会让按钮失灵。"""
        kb.add_item("search_result", "t", url="https://a.com/x")
        kb.add_item("briefing_entry", "t", url="https://a.com/x")
        assert kb.get_stats()["total"] == 2

    def test_notes_without_url_never_dedup(self, kb_file):
        a = kb.add_item("note", "同题", content="c")
        b = kb.add_item("note", "同题", content="c")
        assert a != b

    def test_blank_url_does_not_match_other_blank_urls(self, kb_file):
        """纯空白 URL 规整后是空串，不能因此把所有无 URL 的同类条目判成重复。"""
        kb.add_item("search_result", "t1", url="   ")
        second = kb.add_item("search_result", "t2", url=" ")
        assert second is not None
        assert kb.get_stats()["total"] == 2

    def test_non_http_urls_dedup_by_exact_string(self, kb_file):
        """非 http(s) 地址（mailing list 的 mailto: 等）没有可规整的主机，按原串比较，且不抛异常。"""
        a = kb.add_item("search_result", "t", url="mailto:a@b.c")
        assert kb.add_item("search_result", "t", url="mailto:a@b.c") == a
        assert kb.add_item("search_result", "t", url="ftp://host/%zz") is not None


# ---------------------------------------------------------------------------
# 标签：始终是「条目上实际使用的标签」的并集
# ---------------------------------------------------------------------------


class TestTags:
    def test_tags_follow_items(self, kb_file):
        i1 = kb.add_item("note", "t1", content="c", tags=["A", "B"])
        i2 = kb.add_item("note", "t2", content="c", tags=["B"])
        assert kb.get_tags() == ["A", "B"]

        # 给条目加标签 → 自动出现在标签表（旧实现不会同步，筛选器永远找不到）
        assert kb.update_item(i2, {"tags": ["B", "C"]})
        assert kb.get_tags() == ["A", "B", "C"]

        # 删条目 → 只被它使用的标签随之消失（旧实现留下孤儿标签）
        assert kb.remove_item(i1)
        assert kb.get_tags() == ["B", "C"]
        assert _read(kb_file)["tags"] == ["B", "C"]

    def test_standalone_tags_in_file_are_dropped_on_next_save(self, kb_file):
        _seed(kb_file, [_SEED_ITEM], tags=["旧标签", "孤儿标签"])
        assert kb.get_tags() == ["旧标签"]
        kb.add_item("note", "新", content="c")
        assert _read(kb_file)["tags"] == ["旧标签"]

    def test_remove_tag_strips_it_from_every_item(self, kb_file):
        i1 = kb.add_item("note", "t1", content="c", tags=["A", "B"])
        i2 = kb.add_item("note", "t2", content="c", tags=["B"])
        assert kb.remove_tag("B") is True
        assert _get(i1)["tags"] == ["A"]
        assert _get(i2)["tags"] == []
        assert kb.get_tags() == ["A"]

    def test_remove_unknown_tag_is_noop_without_writing(self, kb_file):
        kb.add_item("note", "t1", content="c", tags=["A"])
        original = kb_file.read_bytes()
        assert kb.remove_tag("不存在") is False
        assert kb_file.read_bytes() == original

    def test_tag_input_is_normalized(self, kb_file):
        item_id = kb.add_item("note", "t", content="c",
                              tags=["  AI ", "", "漏洞", "AI", None, "  "])
        assert _get(item_id)["tags"] == ["AI", "漏洞"]
        assert kb.get_tags() == ["AI", "漏洞"]

    def test_stats_count_tags(self, kb_file):
        kb.add_item("note", "t1", content="c", tags=["A"])
        kb.add_item("note", "t2", content="c", tags=["A", "B"])
        assert kb.get_stats()["total_tags"] == 2


# ---------------------------------------------------------------------------
# 取数：筛选 / limit
# ---------------------------------------------------------------------------


class TestQueries:
    def test_filters(self, kb_file):
        a = kb.add_item("search_result", "a", url="https://a.com", tags=["X"])
        kb.add_item("briefing_entry", "b", url="https://b.com")
        kb.add_item("note", "c", content="c", tags=["X"])
        assert [i["id"] for i in kb.get_items(item_type="search_result")] == [a]
        assert {i["title"] for i in kb.get_items(tag="X")} == {"a", "c"}
        assert kb.get_items(url="https://b.com")[0]["title"] == "b"
        assert kb.get_items(item_type="search_result", tag="X")[0]["id"] == a

    def test_limit_none_returns_everything(self, kb_file):
        """UI 分页依赖「取全量再切片」；旧实现默认 limit=50 把第 51 条起藏掉了。"""
        for i in range(60):
            kb.add_item("note", f"n{i}", content="c")
        assert len(kb.get_items()) == 50            # 默认值保持兼容
        assert len(kb.get_items(limit=None)) == 60
        assert len(kb.get_items(limit=7)) == 7

    def test_update_missing_item_is_noop_without_writing(self, kb_file):
        kb.add_item("note", "t", content="c")
        original = kb_file.read_bytes()
        assert kb.update_item("kb_nope", {"title": "x"}) is False
        assert kb_file.read_bytes() == original

    def test_update_touches_updated_at(self, kb_file):
        item_id = kb.add_item("note", "t", content="c")
        before = _get(item_id)["updated_at"]
        assert kb.update_item(item_id, {"title": "t2"})
        assert _get(item_id)["updated_at"] >= before
        assert _get(item_id)["title"] == "t2"

    def test_stats(self, kb_file):
        kb.add_item("search_result", "a", url="https://a.com", category="ai")
        kb.add_item("briefing_entry", "b", url="https://b.com", category="ai")
        kb.add_item("note", "c", content="c")
        stats = kb.get_stats()
        assert stats["total"] == 3
        assert stats["by_type"] == {"briefing_entry": 1, "search_result": 1, "note": 1}
        # 分类口径保持既有行为：未填分类的条目归入空串键
        assert stats["by_category"] == {"ai": 2, "": 1}
