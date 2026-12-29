"""数据源统一存储 v2（sources.json）回归测试。

覆盖：
  - v1 两段格式 → v2 统一 sources 数组的迁移（字段/用途保留、备份旧文件）；
  - 预置源播种（沿用旧 source_toggles 决定初始 enabled）、删除不复活、恢复默认；
  - 预置记录可改名/启停/删除，用途仍受能力矩阵约束；
  - 旧 ENABLE_* 开关与预置记录 enabled 的双向同步桥；
  - 注册表从统一记录构建（自建源与预置源同一路径）。
"""
import json

import pytest

from intelnexus.config import search_settings as ss
from intelnexus.config import sources as src
from intelnexus.core.search.registry import SearchSourceRegistry


@pytest.fixture
def store_file(tmp_path, monkeypatch):
    path = tmp_path / "sources.json"
    monkeypatch.setattr(src, "SOURCES_FILE", str(path))
    monkeypatch.setattr(ss, "SEARCH_SETTINGS_FILE", str(tmp_path / "search_settings.json"))
    return path


def _preset(records, pid):
    return next(r for r in records if r["id"] == pid)


class TestMigrationV1ToV2:

    def test_v1_buckets_migrate_and_backup(self, store_file):
        v1 = {
            "subscription_sources": [{
                "id": "src_sub", "name": "订阅RSS", "url": "https://example.com/a.xml",
                "type": "rss", "category": "cyber_vuln", "enabled": True,
                "fetch_type": "rss",
            }],
            "custom_sources": [{
                "id": "src_web", "name": "模板", "url": "https://example.com/s?q={query}",
                "type": "web", "category": "custom", "enabled": False,
                "fetch_type": "web_engine", "purposes": ["search"],
                "requires_proxy": False,
            }],
        }
        store_file.write_text(json.dumps(v1, ensure_ascii=False), encoding="utf-8")

        records = src.list_source_records()
        by_id = {r["id"]: r for r in records}
        # 预置源 + 两条自建源都在
        assert "preset_web" in by_id
        assert "preset_nvd" in by_id
        sub = by_id["src_sub"]
        assert sub["origin"] == "user"
        assert sub["purposes"] == ["briefing"]
        assert sub["fetch_type"] == "rss" and sub["type"] == "rss"
        assert sub["enabled"] is True
        web = by_id["src_web"]
        assert web["origin"] == "user" and web["type"] == "web_engine"
        assert web["enabled"] is False
        assert web["requires_proxy"] is False

        # 磁盘落成 v2 且备份旧文件
        disk = json.loads(store_file.read_text(encoding="utf-8"))
        assert disk["version"] == 2
        assert all("origin" in r for r in disk["sources"])
        bak = store_file.with_suffix(".json.v1.bak")
        assert bak.exists()
        assert json.loads(bak.read_text(encoding="utf-8")) == v1

        # 旧两段视图（仅自建源）仍可用
        legacy = src.get_all_sources()
        assert [s["id"] for s in legacy["subscription_sources"]] == ["src_sub"]
        assert [s["id"] for s in legacy["custom_sources"]] == ["src_web"]

    def test_migration_seeds_preset_enabled_from_legacy_toggles(self, store_file, monkeypatch):
        toggles = dict(ss.get_source_toggles())
        toggles["ENABLE_NVD"] = True
        toggles["ENABLE_CNVD"] = False
        toggles["ENABLE_DARKWEB"] = True
        monkeypatch.setattr(ss, "get_source_toggles", lambda: dict(toggles))
        store_file.write_text(json.dumps({"subscription_sources": [], "custom_sources": []}),
                              encoding="utf-8")

        recs = src.list_source_records()
        assert _preset(recs, "preset_nvd")["enabled"] is True
        assert _preset(recs, "preset_cnvd")["enabled"] is False
        assert _preset(recs, "preset_darkweb")["enabled"] is True
        # 无 ENABLE_* 历史的源默认常开
        assert _preset(recs, "preset_web")["enabled"] is True
        assert _preset(recs, "preset_news")["enabled"] is True


class TestPresetLifecycle:

    def test_delete_preset_stays_deleted_and_restore_brings_it_back(self, store_file):
        recs = src.list_source_records()
        qianxin = _preset(recs, "preset_qianxin")
        assert src.remove_source("preset_qianxin") is True
        assert all(r["id"] != "preset_qianxin" for r in src.list_source_records())

        # 重新读取（模拟重启）也不复活
        state = src.get_store_state()
        assert "preset_qianxin" in state["presets_deleted"]
        assert all(r["id"] != "preset_qianxin" for r in state["sources"])

        # 恢复默认：缺失的预置回来，已被修改的其他预置不被覆盖
        assert src.update_source("preset_nvd", {"name": "NVD 改名"}) is True
        restored = src.restore_presets()
        assert restored == 1
        recs2 = src.list_source_records()
        assert any(r["id"] == "preset_qianxin" for r in recs2)
        assert _preset(recs2, "preset_qianxin")["enabled"] is True  # 无开关历史默认开
        assert _preset(recs2, "preset_nvd")["name"] == "NVD 改名"
        assert "preset_qianxin" not in src.get_store_state()["presets_deleted"]

    def test_restore_is_idempotent_when_nothing_missing(self, store_file):
        src.list_source_records()
        assert src.restore_presets() == 0

    def test_preset_can_be_renamed_disabled_and_purposes_guarded(self, store_file):
        assert src.update_source("preset_secrss", {"name": "安全内参"}) is True
        rec = _preset(src.list_source_records(), "preset_secrss")
        assert rec["name"] == "安全内参"

        # 预置适配器只支持 search：改用途为 briefing 被能力矩阵拒绝
        assert src.update_source("preset_secrss", {"purposes": ["briefing"]}) is False
        assert _preset(src.list_source_records(), "preset_secrss")["purposes"] == ["search"]

        # 启停与测试结果都能写
        assert src.toggle_source("preset_secrss", False) is True
        assert _preset(src.list_source_records(), "preset_secrss")["enabled"] is False
        assert src.record_test_result("preset_secrss", True, 123.0, "ok") is True
        lt = _preset(src.list_source_records(), "preset_secrss")["last_test"]
        assert lt["success"] is True

    def test_legacy_toggle_syncs_into_preset_record(self, store_file, monkeypatch):
        src.list_source_records()  # 先播种
        monkeypatch.setattr(ss, "apply_source_toggles", lambda toggles: None)
        assert src.sync_preset_toggles({"ENABLE_NVD": True}) is True
        assert _preset(src.list_source_records(), "preset_nvd")["enabled"] is True
        assert src.sync_preset_toggles({"ENABLE_NVD": False}) is True
        assert _preset(src.list_source_records(), "preset_nvd")["enabled"] is False

    def test_preset_toggle_updates_legacy_search_settings(self, store_file, monkeypatch):
        src.list_source_records()
        applied = []
        monkeypatch.setattr(ss, "apply_source_toggles", lambda toggles: applied.append(dict(toggles)))
        assert src.toggle_source("preset_xiaohongshu", True) is True
        stored = json.loads(
            (store_file.parent / "search_settings.json").read_text(encoding="utf-8"))
        assert stored["source_toggles"].get("ENABLE_XIAOHONGSHU") is True
        assert applied and applied[0].get("ENABLE_XIAOHONGSHU") is True


class TestRegistryFromRecords:

    def test_registry_contains_preset_and_user_records(self, store_file):
        from intelnexus.config import sources as sources_cfg
        src.add_source("rss", "我的源", "https://example.com/feed.xml", "cyber_vuln",
                       purposes=["search"])
        reg = SearchSourceRegistry(news_api_key=None)
        names = {s.name for s in reg.all_sources()}
        assert "Web" in names and "SecRSS" in names
        assert "我的源" in names
        user = next(s for s in reg._user_sources if s.name == "我的源")
        assert getattr(user, "fetch_type", "") == "rss" if hasattr(user, "fetch_type") else True

    def test_reading_store_does_not_touch_real_data_dir(self):
        # 隔离校验：测试数据目录必须是临时目录（防回归：迁移写盘污染仓库 data/）
        from intelnexus.config.paths import get_data_dir
        assert "intelnexus-test-data-" in get_data_dir()
