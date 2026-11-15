"""搜索历史列表分页纯函数测试（R17「卡墙」残余治理）。"""
from intelnexus.ui.search_history import paginate_entries


def _entries(n):
    return [{"id": f"e{i}", "query": f"q{i}"} for i in range(n)]


class TestPaginateEntries:
    def test_single_page_no_pager(self):
        items, total, page = paginate_entries(_entries(5))
        assert len(items) == 5 and total == 1 and page == 1

    def test_multi_page_slicing(self):
        items, total, page = paginate_entries(_entries(30), 2)
        assert total == 3
        assert page == 2
        assert [e["id"] for e in items] == [f"e{i}" for i in range(12, 24)]

    def test_last_page_partial(self):
        items, total, page = paginate_entries(_entries(25), 3)
        assert total == 3 and page == 3
        assert len(items) == 1 and items[0]["id"] == "e24"

    def test_page_overflow_clamped(self):
        _, total, page = paginate_entries(_entries(15), 99)
        assert total == 2 and page == 2

    def test_page_underflow_clamped(self):
        _, _, page = paginate_entries(_entries(15), 0)
        assert page == 1
        _, _, page = paginate_entries(_entries(15), -3)
        assert page == 1

    def test_empty_entries(self):
        items, total, page = paginate_entries([])
        assert items == [] and total == 1 and page == 1

    def test_custom_page_size(self):
        items, total, _ = paginate_entries(_entries(10), 1, per_page=3)
        assert len(items) == 3 and total == 4

    def test_does_not_mutate_input(self):
        src = _entries(4)
        paginate_entries(src, 1, per_page=2)
        assert len(src) == 4
