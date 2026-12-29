"""知识库页（ui/knowledge_base）交互回归：分页 + 两段式删除确认。

用 Streamlit AppTest 驱动真实渲染函数；存储指向临时文件，绝不碰真实 data/。

背景（2026-12-27 审计）：
- 列表走 ``get_items()`` 的默认 ``limit=50``，统计卡片却显示真实总数——第 51 条起
  既看不到也删不掉；
- 「删除」点一下就直接落盘，手写笔记误点即永久丢失。
"""
import pytest
from streamlit.testing.v1 import AppTest

from intelnexus.config import knowledge_base as kb
from intelnexus.ui import knowledge_base as kb_ui


@pytest.fixture
def kb_file(tmp_path, monkeypatch):
    f = tmp_path / "knowledge_base.json"
    monkeypatch.setattr(kb, "KB_FILE", str(f))
    return f


def _render():
    import streamlit as st  # noqa: F401  (AppTest 脚本需要 streamlit 运行时)
    from intelnexus.ui.knowledge_base import render_knowledge_base
    render_knowledge_base()


def _run(timeout: int = 60) -> AppTest:
    at = AppTest.from_function(_render, default_timeout=timeout)
    at.run()
    assert not at.exception, at.exception
    return at


def _seed(n: int, type_="note", **kw):
    for i in range(n):
        kb.add_item(type_, f"条目{i:02d}", content=f"内容{i:02d}", **kw)


def _get(item_id):
    """按 id 取单个条目（原 config.get_item 已作为死代码删除）。"""
    return next((i for i in kb.get_items(limit=None) if i.get("id") == item_id), None)


def _visible(at, prefix="条目", n=100):
    """当前页可见的条目标题，按渲染顺序。"""
    names = [f"{prefix}{i:02d}" for i in range(n)]
    out = []
    for m in at.markdown:
        for name in names:
            if name in m.value and name not in out:
                out.append(name)
    return out


def _click(at, key):
    btn = [b for b in at.button if b.key == key]
    assert btn, f"未找到按钮 {key}；现有: {[b.key for b in at.button][:40]}"
    btn[0].click().run()
    assert not at.exception, at.exception


def _cards(at) -> int:
    """当前页渲染的条目卡片数（每张卡片恰好一个「删除」按钮 kb_del_<id>）。"""
    return len([b for b in at.button if b.key and b.key.startswith("kb_del_")])


# ---------------------------------------------------------------------------
# 分页
# ---------------------------------------------------------------------------


class TestPagination:
    def test_first_page_is_capped_and_newest_first(self, kb_file):
        _seed(15)
        at = _run()
        visible = _visible(at)
        assert len(visible) == kb_ui.KB_PAGE_SIZE
        assert visible[0] == "条目14", "最新的条目应排在最前"
        assert "条目08" not in visible, "超出单页容量的条目不应出现在第 1 页"
        assert any("共 15 条 · 第 1 / 3 页" in c.value for c in at.caption), \
            "列表上方应有筛选后的计数行"

    def test_next_page_shows_the_rest(self, kb_file):
        _seed(15)
        at = _run()
        nxt = [b for b in at.button if b.key and b.key.endswith("_next")]
        assert nxt, "超过一页时应渲染分页条"
        nxt[0].click().run()
        assert not at.exception, at.exception
        assert _visible(at) == ["条目08", "条目07", "条目06", "条目05", "条目04", "条目03"]
        assert "条目14" not in _visible(at)
        # 再翻一页到最后一页（3 条）
        [b for b in at.button if b.key and b.key.endswith("_next")][0].click().run()
        assert _visible(at) == ["条目02", "条目01", "条目00"]

    def test_every_item_is_reachable_beyond_the_old_limit_of_50(self, kb_file):
        """回归：旧实现第 51 条起永远不可见；现在逐页翻到底全部可见、可删。"""
        _seed(53)
        at = _run()
        last_page = -(-53 // kb_ui.KB_PAGE_SIZE)          # ceil → 9
        page_btn = [b for b in at.button if b.key and b.key.endswith(f"_p{last_page}")]
        assert page_btn, "应能直接跳到最后一页"
        page_btn[0].click().run()
        assert not at.exception, at.exception
        assert "条目00" in _visible(at)
        oldest = kb.get_items()[-1]
        assert any(b.key == f"kb_del_{oldest['id']}" for b in at.button), "最早（第 53 条）的条目应可删除"

    def test_single_page_renders_no_pager_but_shows_count(self, kb_file):
        """单页时不渲染分页条，但必须常驻「共 N 条」计数（否则看起来像没做分页）。"""
        _seed(3)
        at = _run()
        assert len(_visible(at)) == 3
        assert not [b for b in at.button if b.key and ("_next" in b.key or "_prev" in b.key)]
        assert any("共 3 条" in c.value for c in at.caption)

    def test_filter_change_resets_to_first_page(self, kb_file):
        """筛选条件变化回到第 1 页（与数据源管理页一致）。"""
        _seed(15)
        kb.add_item("search_result", "结果A", url="https://a.example/x")   # 共 16 条
        at = _run()
        # 翻到第 2 页（结果A 最新在第 1 页，第 2 页是 条目09..条目04）
        [b for b in at.button if b.key and b.key.endswith("_next")][0].click().run()
        assert _visible(at) == ["条目09", "条目08", "条目07", "条目06", "条目05", "条目04"]
        # 切换类型筛选 → 结果只有 1 条、单页
        sb = [s for s in at.selectbox if s.key == "kb_type_filter"][0]
        sb.set_value("search_result").run()
        assert not at.exception, at.exception
        assert any("结果A" in m.value for m in at.markdown)
        assert any("共 1 条" in c.value for c in at.caption)
        # 切回「全部」→ 回到第 1 页，而不是停在上次的第 2 页
        sb = [s for s in at.selectbox if s.key == "kb_type_filter"][0]
        sb.set_value("all").run()
        # 结果A 仍是最新一条占第 1 页首个位置，其后是 条目14..条目10
        assert _visible(at) == ["条目14", "条目13", "条目12", "条目11", "条目10"]
        assert at.session_state["kb_list_page"] == 1

    def test_pager_renders_below_the_list(self, kb_file):
        """分页条在卡片列表之后：卡片较高，看完最后一页不用滚回顶部翻页。"""
        _seed(15)
        at = _run()
        md = [m.value for m in at.markdown]
        card_idx = max(i for i, v in enumerate(md) if "bf-entry-row" in v)
        pager_idx = next(i for i, v in enumerate(md) if "第 1 / 3 页" in v)
        assert pager_idx > card_idx

    def test_many_pages_render_windowed_page_numbers(self, kb_file):
        """9 页时页码窗口为 1, 2, …, 9，不再渲染 9 个页码按钮。"""
        _seed(53)
        at = _run()
        page_btns = sorted(b.key for b in at.button
                           if b.key and b.key.startswith("kb_list_p")
                           and b.key.rsplit("_p", 1)[-1].isdigit())
        assert page_btns == ["kb_list_p1", "kb_list_p2", "kb_list_p9"]
        assert any("…" in m.value for m in at.markdown)

    def test_empty_states(self, kb_file):
        assert any("知识库为空" in a.value for a in _run().info)
        _seed(2)
        kb.add_item("note", "带标签", content="c", tags=["X"])
        at = _run()
        sb = [s for s in at.selectbox if s.key == "kb_tag_filter"][0]
        sb.set_value("X").run()
        assert not at.exception, at.exception
        assert any("带标签" in m.value for m in at.markdown)
        sb = [s for s in at.selectbox if s.key == "kb_tag_filter"][0]
        sb.set_value("__all__").run()
        ty = [s for s in at.selectbox if s.key == "kb_type_filter"][0]
        ty.set_value("briefing_entry").run()
        assert not at.exception, at.exception
        assert any("没有符合条件" in a.value for a in at.info), "筛选无结果不应误报「知识库为空」"


# ---------------------------------------------------------------------------
# 关键词搜索 + 排序（P2-1，2026-12-29）
# ---------------------------------------------------------------------------


class TestSearchAndSort:
    def test_filter_items_matches_title_content_source_case_insensitive(self):
        items = [
            {"title": "RAG Pipeline", "content": "向量检索", "source": "Bing"},
            {"title": "笔记", "content": "提到 RAG 的正文", "source": ""},
            {"title": "别的", "content": "无关", "source": "rag daily"},
            {"title": "无关条目", "content": "x", "source": ""},
        ]
        out = kb.filter_items(items, query="rag")
        assert len(out) == 3, "标题 / 内容 / 来源三处都应命中，且大小写不敏感"
        assert kb.filter_items(items, query="  ") == items, "纯空白关键词不过滤"

    def test_sort_items_by_created_at(self):
        items = [
            {"title": "旧", "created_at": "2026-01-01T00:00:00"},
            {"title": "新", "created_at": "2026-12-01T00:00:00"},
            {"title": "缺时间", "created_at": ""},
        ]
        assert [i["title"] for i in kb.sort_items(items, "newest")] == ["新", "旧", "缺时间"]
        assert [i["title"] for i in kb.sort_items(items, "oldest")] == ["缺时间", "旧", "新"]
        assert [i["title"] for i in kb.sort_items(items, "bogus")] == ["旧", "新", "缺时间"], \
            "未知取值保持原顺序"

    def test_search_filters_list_and_resets_page(self, kb_file):
        _seed(15)
        kb.add_item("note", "关键词目标", content="内容x")   # 共 16 条
        at = _run()
        # 先翻到第 2 页，再输入搜索词 → 应回第 1 页且只显示命中条目
        [b for b in at.button if b.key and b.key.endswith("_next")][0].click().run()
        _set(at, at.text_input, "kb_search_query_input", "关键词目标")
        at.run()
        assert not at.exception, at.exception
        assert any("关键词目标" in m.value for m in at.markdown), "搜索应只显示命中条目"
        assert not any("条目14" in m.value and "bf-entry-title" in m.value for m in at.markdown), \
            "未命中的条目不应再渲染"
        assert any("共 1 条" in c.value for c in at.caption)
        assert at.session_state["kb_list_page"] == 1

    def test_search_no_hit_shows_empty_filter_state(self, kb_file):
        _seed(2)
        at = _run()
        _set(at, at.text_input, "kb_search_query_input", "不存在的词")
        at.run()
        assert any("没有符合条件" in a.value for a in at.info)

    def test_sort_oldest_reverses_list(self, kb_file):
        _seed(3)
        at = _run()
        assert _visible(at) == ["条目02", "条目01", "条目00"], "默认最新在前"
        _set(at, at.selectbox, "kb_sort_order", "oldest")
        at.run()
        assert not at.exception, at.exception
        assert _visible(at) == ["条目00", "条目01", "条目02"], "最早优先应反转列表"


# ---------------------------------------------------------------------------
# 删除确认
# ---------------------------------------------------------------------------


class TestDeleteConfirmation:
    def test_first_click_only_enters_confirmation(self, kb_file):
        _seed(3)
        at = _run()
        item_id = kb.get_items()[0]["id"]
        _click(at, f"kb_del_{item_id}")
        assert kb.get_stats()["total"] == 3, "第一次点击只进入确认态，不应删除"
        assert any("确认删除" in w.value for w in at.warning)
        _click(at, f"kb_delyes_{item_id}")
        assert kb.get_stats()["total"] == 2
        assert _get(item_id) is None

    def test_cancel_keeps_item_and_leaves_confirmation(self, kb_file):
        _seed(3)
        at = _run()
        item_id = kb.get_items()[0]["id"]
        _click(at, f"kb_del_{item_id}")
        _click(at, f"kb_delno_{item_id}")
        assert kb.get_stats()["total"] == 3
        assert not [b for b in at.button if b.key == f"kb_delyes_{item_id}"], "取消后应退出确认态"

    def test_note_gets_stronger_warning(self, kb_file):
        _seed(1, "note")
        kb.add_item("search_result", "网页", url="https://a.example/x")
        at = _run()
        note_id = [i for i in kb.get_items() if i["type"] == "note"][0]["id"]
        _click(at, f"kb_del_{note_id}")
        assert any("无法找回" in w.value for w in at.warning)

    def test_failed_delete_shows_error_and_keeps_item(self, kb_file, monkeypatch):
        _seed(2)
        monkeypatch.setattr(kb, "safe_write_json", lambda path, data: False)
        at = _run()
        item_id = kb.get_items()[0]["id"]
        _click(at, f"kb_del_{item_id}")
        _click(at, f"kb_delyes_{item_id}")
        assert any("保存失败" in e.value for e in at.error)
        assert _get(item_id) is not None

    def test_deleting_last_item_on_last_page_does_not_break(self, kb_file):
        _seed(13)   # 6 条/页 → 第 3 页只有 1 条
        at = _run()
        [b for b in at.button if b.key and b.key.endswith("_next")][0].click().run()
        [b for b in at.button if b.key and b.key.endswith("_next")][0].click().run()
        last = kb.get_items()[-1]
        assert any("条目00" in m.value for m in at.markdown)
        _click(at, f"kb_del_{last['id']}")
        _click(at, f"kb_delyes_{last['id']}")
        assert kb.get_stats()["total"] == 12
        assert len(_visible(at)) == kb_ui.KB_PAGE_SIZE, "页码越界应自动钳制回最后一页"
        assert at.session_state["kb_list_page"] == 2, "钳制后的页码应写回 session_state"


# ---------------------------------------------------------------------------
# 标签：条目级编辑 / 笔记表单直挂 / 删除标签
# ---------------------------------------------------------------------------


def _set(at, collection, key, value):
    widget = [w for w in collection if w.key == key]
    assert widget, f"未找到控件 {key}；现有: {[w.key for w in collection][:40]}"
    widget[0].set_value(value)


class TestTagEditing:
    def test_tag_an_existing_item(self, kb_file):
        """收藏进来的搜索结果 / 简报条目也能打标签（旧实现标签只在新建笔记时能设）。"""
        kb.add_item("note", "笔记B", content="c", tags=["已有"])
        target = kb.add_item("search_result", "网页A", url="https://a.example/x", content="c")
        at = _run()

        _set(at, at.multiselect, f"kb_tags_{target}", ["已有", "AI 安全, 漏洞；AI 安全"])
        at.run()
        _click(at, f"kb_save_tags_{target}")

        assert _get(target)["tags"] == ["已有", "AI 安全", "漏洞"]
        assert kb.get_tags() == ["已有", "AI 安全", "漏洞"], "新标签应立刻出现在筛选器里"
        assert not [t for t in at.text_input if t.key.startswith("kb_new_tag_")], \
            "应只有一个多选框，不再有独立的新标签输入框"

    def test_saving_twice_keeps_newly_added_tag(self, kb_file):
        """回归：旧实现里新标签不进多选框，第二次点保存就被清掉。"""
        kb.add_item("note", "笔记B", content="c", tags=["已有"])
        target = kb.add_item("search_result", "网页A", url="https://a.example/x", content="c")
        at = _run()

        _set(at, at.multiselect, f"kb_tags_{target}", ["已有", "新标签"])
        at.run()
        _click(at, f"kb_save_tags_{target}")
        assert _get(target)["tags"] == ["已有", "新标签"]

        _click(at, f"kb_save_tags_{target}")
        assert _get(target)["tags"] == ["已有", "新标签"]

    def test_empty_tag_pool_uses_chinese_placeholder(self, kb_file):
        target = kb.add_item("search_result", "网页A", url="https://a.example/x", content="c")
        at = _run()
        ms = [w for w in at.multiselect if w.key == f"kb_tags_{target}"][0]
        assert ms.placeholder == "选择已有标签，或直接输入新标签后按回车"

    def test_hint_shown_when_no_existing_tag_left_to_pick(self, kb_file):
        """回归（用户反馈）：已有标签全被选中时下拉只剩「No results」，看着像点了没反应；
        这时要有一行引导告诉用户可以直接键入新标签。"""
        kb.add_item("search_result", "网页A", url="https://a.example/x", content="c", tags=["agent"])
        at = _run()
        assert any("键入新标签" in c.value for c in at.caption), "无可选标签时应给出输入新标签的提示"

    def test_no_hint_when_unselected_tags_remain(self, kb_file):
        kb.add_item("note", "笔记B", content="c", tags=["agent"])
        kb.add_item("search_result", "网页A", url="https://a.example/x", content="c", tags=["其他"])
        at = _run()
        assert not any("键入新标签" in c.value for c in at.caption)

    def test_failed_save_keeps_tags_and_shows_error(self, kb_file, monkeypatch):
        target = kb.add_item("note", "n", content="c", tags=["旧"])
        monkeypatch.setattr(kb, "safe_write_json", lambda path, data: False)
        at = _run()
        _set(at, at.multiselect, f"kb_tags_{target}", [])
        at.run()
        _click(at, f"kb_save_tags_{target}")
        assert any("保存失败" in e.value for e in at.error)
        assert _get(target)["tags"] == ["旧"]

    def test_note_form_attaches_tags_directly(self, kb_file):
        """新标签直接挂到这篇笔记上（旧流程只写全局标签表，还得再勾选一次）。"""
        kb.add_item("note", "旧笔记", content="c", tags=["已有"])
        at = _run()
        _click(at, "kb_add_note_btn")
        _set(at, at.text_input, "note_title", "新笔记")
        _set(at, at.text_area, "note_content", "正文")
        _set(at, at.multiselect, "note_tags", ["已有", "AI, 漏洞、AI"])
        at.run()
        _click(at, "kb_note_submit")

        item = kb.get_items()[0]
        assert (item["title"], item["content"], item["type"]) == ("新笔记", "正文", "note")
        assert item["tags"] == ["已有", "AI", "漏洞"]
        assert kb.get_tags() == ["已有", "AI", "漏洞"]
        # 表单关闭、输入清空：再次打开是空白表单
        assert not [t for t in at.text_input if t.key == "note_title"]
        _click(at, "kb_add_note_btn")
        assert [t for t in at.text_input if t.key == "note_title"][0].value == ""
        assert [t for t in at.text_area if t.key == "note_content"][0].value == ""
        assert [m for m in at.multiselect if m.key == "note_tags"][0].value == []

    def test_note_form_requires_title_and_content(self, kb_file):
        at = _run()
        _click(at, "kb_add_note_btn")
        _click(at, "kb_note_submit")
        assert any("请填写标题和内容" in w.value for w in at.warning)
        assert kb.get_stats()["total"] == 0

    def test_note_form_failed_save_keeps_form_open(self, kb_file, monkeypatch):
        monkeypatch.setattr(kb, "read_for_update", lambda p: None)
        at = _run()
        _click(at, "kb_add_note_btn")
        _set(at, at.text_input, "note_title", "标题")
        _set(at, at.text_area, "note_content", "正文")
        at.run()
        _click(at, "kb_note_submit")
        assert any("保存失败" in e.value for e in at.error)
        assert [t for t in at.text_input if t.key == "note_title"][0].value == "标题", "写盘失败不应丢掉用户输入"


class TestDeleteTag:
    def _seed(self):
        a = kb.add_item("note", "n1", content="c", tags=["X", "Y"])
        kb.add_item("search_result", "s1", url="https://a.example/x", tags=["X"])
        kb.add_item("note", "n2", content="c", tags=["Y"])
        return a

    def test_removes_tag_from_every_item(self, kb_file):
        a = self._seed()
        at = _run()
        _set(at, at.selectbox, "kb_tag_filter", "X")
        at.run()
        assert _cards(at) == 2, "标签筛选生效"
        assert any("2" in c.value for c in at.caption), "应提示该标签被多少条条目使用"

        _click(at, "kb_tag_del")
        assert "X" in _get(a)["tags"], "第一次点击只进入确认态"

        _click(at, "kb_tag_delyes")
        assert all("X" not in (i.get("tags") or []) for i in kb.get_items())
        assert kb.get_tags() == ["Y"]
        assert _cards(at) == 3, "删除后筛选回到「全部」，列表照常渲染"
        assert [s for s in at.selectbox if s.key == "kb_tag_filter"][0].value == "__all__"

    def test_cancel_keeps_tag(self, kb_file):
        a = self._seed()
        at = _run()
        _set(at, at.selectbox, "kb_tag_filter", "X")
        at.run()
        _click(at, "kb_tag_del")
        _click(at, "kb_tag_delno")
        assert "X" in _get(a)["tags"]
        assert not [b for b in at.button if b.key == "kb_tag_delyes"], "取消后应退出确认态"

    def test_stale_tag_filter_falls_back_to_all(self, kb_file):
        """选中的标签在页面之外消失（最后一条使用它的条目被改掉）不应让页面崩。"""
        item_id = kb.add_item("note", "n", content="c", tags=["X"])
        at = _run()
        _set(at, at.selectbox, "kb_tag_filter", "X")
        at.run()
        assert _cards(at) == 1

        kb.update_item(item_id, {"tags": []})
        at.run()
        assert not at.exception, at.exception
        assert _cards(at) == 1
        assert [s for s in at.selectbox if s.key == "kb_tag_filter"][0].value == "__all__"


# ---------------------------------------------------------------------------
# 收藏内容可读 + 死链兜底（2026-12-28：原站域名下线后「查看」打不开，收藏变空壳）
# ---------------------------------------------------------------------------


class TestLocalContentAndArchive:
    def test_long_content_renders_expandable_local_copy(self, kb_file):
        """长内容给「展开本地内容」：原站死了也能在知识库页读到已存正文。"""
        long_text = "这是一段收藏下来的长正文。" * 20   # 260 字 > 预览截断 150
        kb.add_item("briefing_entry", "长内容条目", url="https://dead.example/x", content=long_text)
        at = _run()
        labels = [e.label or "" for e in at.get("expander")]
        assert any("展开本地内容" in l for l in labels), f"应渲染本地内容折叠区；现有: {labels}"
        assert any(t.value == long_text for t in at.text), "折叠区内应是完整正文（纯文本）"

    def test_short_content_stays_caption_only(self, kb_file):
        """短内容仍走一行 caption，不额外堆折叠区。"""
        kb.add_item("note", "短笔记", content="很短的内容")
        at = _run()
        assert any("很短的内容" in c.value for c in at.caption)
        labels = [e.label or "" for e in at.get("expander")]
        assert not any("展开本地内容" in l for l in labels)

    def test_url_item_gets_view_and_archive_links(self, kb_file):
        """URL 条目并排两个入口：原文 + Wayback 存档（死链时的兜底）。"""
        url = "https://dead.example/nsed-v0-5-0/"
        kb.add_item("search_result", "有链条目", url=url, content="c")
        at = _run()
        urls = [b.proto.url for b in at.get("link_button")]
        assert urls == [url, f"https://web.archive.org/web/2026/{url}"]

    def test_note_without_url_has_no_link_buttons(self, kb_file):
        kb.add_item("note", "纯笔记", content="c")
        at = _run()
        assert not at.get("link_button")
