"""知识库收藏入库的文本保真：存原始标题 / 来源，以及既有数据的反转义修复。

背景（2026-12-27 审计）：简报查看器把 html.escape 过的展示态标题原样存进知识库，
真实数据里出现 ``Don&#x27;t Trust Your Agents``；知识库页再转义一次显示成
``&amp;#x27;``，并污染检索文本、LLM 上下文和转 Topic 后的搜索词。
"""
import importlib.util
import json
from pathlib import Path

import pytest

from intelnexus.config import knowledge_base as kb

REPAIR_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "repair_kb_titles.py"


def _get(item_id):
    """按 id 取单个条目（原 config.get_item 已作为死代码删除）。"""
    return next((i for i in kb.get_items(limit=None) if i.get("id") == item_id), None)


@pytest.fixture
def kb_file(tmp_path, monkeypatch):
    f = tmp_path / "knowledge_base.json"
    monkeypatch.setattr(kb, "KB_FILE", str(f))
    return f


def _load_repair_script():
    spec = importlib.util.spec_from_file_location("repair_kb_titles", REPAIR_SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestSaveEntryStoresRawText:
    def test_title_and_source_are_not_html_escaped(self, kb_file):
        from intelnexus.ui.briefing_viewer import _save_entry_to_kb

        entry = {
            "title": "(展示态，被忽略)", "source": "AT&T Research",
            "url": "https://a.example/x", "description": "摘要",
            "category": "ai_gov_usage", "credibility_score": 0.7,
        }
        item_id = _save_entry_to_kb(entry, "Don't <b>trust</b> your agents", briefing_id="b.md")

        item = _get(item_id)
        # 存的是原始文本：页面上怎么转义是页面的事
        assert item["title"] == "Don't <b>trust</b> your agents"
        assert item["source"] == "AT&T Research"
        assert item["category"] == "ai_gov_usage"
        assert item["metadata"] == {"briefing_id": "b.md", "credibility_score": 0.7}

    def test_failed_write_returns_none(self, kb_file, monkeypatch):
        from intelnexus.ui.briefing_viewer import _save_entry_to_kb

        monkeypatch.setattr(kb, "read_for_update", lambda p: None)
        assert _save_entry_to_kb({"url": "https://a.example/x"}, "标题") is None
        assert not kb_file.exists()


class TestRepairScript:
    def test_finds_escaped_fields_without_mutating_input(self):
        rep = _load_repair_script()
        items = [
            {"id": "a", "title": "Don&#x27;t Trust Your Agents", "source": "HackerNews"},
            {"id": "b", "title": "AT&amp;T 收购", "source": "X &lt;Y&gt;"},
            {"id": "c", "title": "本来就是原始文本", "source": "Reuters"},
            {"id": "d", "title": "", "source": None},
            "junk",
        ]
        snapshot = json.dumps(items, ensure_ascii=False)
        changes = rep.repair_items(items)
        assert [(c[0], c[1], c[3]) for c in changes] == [
            (0, "title", "Don't Trust Your Agents"),
            (1, "title", "AT&T 收购"),
            (1, "source", "X <Y>"),
        ]
        assert json.dumps(items, ensure_ascii=False) == snapshot, "repair_items 不得修改入参"

    def test_dry_run_default_does_not_touch_file(self, kb_file):
        rep = _load_repair_script()
        kb_file.write_text(json.dumps(
            {"items": [{"id": "a", "title": "Don&#x27;t", "source": "S"}], "tags": []}),
            encoding="utf-8")
        original = kb_file.read_bytes()

        assert rep.main([]) == 0
        assert kb_file.read_bytes() == original

    def test_apply_unescapes_and_keeps_backup(self, kb_file):
        rep = _load_repair_script()
        kb_file.write_text(json.dumps(
            {"items": [{"id": "a", "title": "Don&#x27;t", "source": "S", "tags": []}],
             "tags": []}, ensure_ascii=False), encoding="utf-8")
        original = kb_file.read_bytes()

        assert rep.main(["--apply"]) == 0
        assert _get("a")["title"] == "Don't"
        backups = [p for p in kb_file.parent.iterdir() if p.name.startswith(kb_file.name + ".bak-")]
        assert len(backups) == 1
        assert backups[0].read_bytes() == original

    def test_corrupt_file_is_left_alone(self, kb_file):
        rep = _load_repair_script()
        kb_file.write_text('{"items": [{"ti', encoding="utf-8")
        original = kb_file.read_bytes()

        assert rep.main(["--apply"]) == 2
        assert kb_file.read_bytes() == original

    def test_clean_file_reports_nothing_to_do(self, kb_file):
        rep = _load_repair_script()
        kb_file.write_text(json.dumps({"items": [{"id": "a", "title": "干净", "source": "S"}], "tags": []},
                                      ensure_ascii=False), encoding="utf-8")
        assert rep.main(["--apply"]) == 0
