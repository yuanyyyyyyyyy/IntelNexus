"""Tests for custom model CRUD: update_custom_model rename behavior."""

import pytest


@pytest.fixture
def models_file(tmp_path, monkeypatch):
    """Redirect CUSTOM_MODELS_FILE to a temp location and seed two models."""
    import intelnexus.core.llm.models as models

    target = tmp_path / "custom_models.json"
    monkeypatch.setattr(models, "CUSTOM_MODELS_FILE", str(target))
    # base_url 安全校验含 DNS 解析，离线测试环境直接放行
    monkeypatch.setattr(models, "_base_url_guard_ok", lambda url: True)
    models._ensure_custom_models_file()
    assert models.add_custom_model("m-a", "openai", {
        "model_name": "gpt-a", "base_url": "https://a.example.com", "api_key": "sk-a",
    })
    assert models.add_custom_model("m-b", "openai", {
        "model_name": "gpt-b", "base_url": "https://b.example.com", "api_key": "sk-b",
    })
    return models


class TestUpdateCustomModelRename:
    def test_rename_success(self, models_file):
        models = models_file
        assert models.update_custom_model("m-a", "openai", {
            "model_name": "gpt-a2", "base_url": "https://a.example.com", "api_key": "sk-a",
        }, new_name="m-renamed")
        names = models.get_custom_model_names()
        assert names == ["m-renamed", "m-b"]
        cfg = models.get_model_config("m-renamed")
        assert cfg["config"]["model_name"] == "gpt-a2"

    def test_rename_to_existing_name_rejected(self, models_file):
        models = models_file
        assert not models.update_custom_model("m-a", "openai", {
            "model_name": "gpt-a", "base_url": "https://a.example.com", "api_key": "sk-a",
        }, new_name="m-b")
        # 原条目不被破坏
        assert models.get_custom_model_names() == ["m-a", "m-b"]

    def test_empty_new_name_keeps_name(self, models_file):
        models = models_file
        assert models.update_custom_model("m-a", "openai", {
            "model_name": "gpt-a", "base_url": "https://a.example.com", "api_key": "sk-a",
        }, new_name="   ")
        assert models.get_custom_model_names() == ["m-a", "m-b"]

    def test_same_name_no_op_rename(self, models_file):
        models = models_file
        assert models.update_custom_model("m-a", "openai", {
            "model_name": "gpt-a", "base_url": "https://a.example.com", "api_key": "sk-a",
        }, new_name="m-a")
        assert models.get_custom_model_names() == ["m-a", "m-b"]

    def test_update_missing_model_fails(self, models_file):
        models = models_file
        assert not models.update_custom_model("no-such", "openai", {
            "model_name": "x", "base_url": "https://x.example.com", "api_key": "sk-x",
        }, new_name="whatever")


class _FakeResponse:
    def __init__(self, status_code, text=""):
        self.status_code = status_code
        self.text = text


class TestProviderTestModelResolution:
    def test_prefers_configured_model_for_same_base_url(self, models_file):
        models = models_file
        name, from_cfg = models._resolve_provider_test_model(
            "HTTPS://A.EXAMPLE.COM/", "openai")
        assert name == "gpt-a"
        assert from_cfg is True

    def test_falls_back_to_generic_model(self, models_file):
        models = models_file
        name, from_cfg = models._resolve_provider_test_model(
            "https://unknown.example.com", "openai")
        assert name == "qwen-turbo"
        assert from_cfg is False

    def test_anthropic_fallback(self, models_file):
        models = models_file
        name, from_cfg = models._resolve_provider_test_model(
            "https://unknown.example.com", "anthropic")
        assert name == "claude-3-haiku-20240307"
        assert from_cfg is False

    def test_404_model_not_found_is_not_reported_as_missing_address(self, models_file, monkeypatch):
        models = models_file
        calls = []

        def fake_post(url, **kwargs):
            calls.append((url, kwargs["json"]["model"]))
            if url.endswith("/chat/completions"):
                return _FakeResponse(404, '{"error":{"message":"Model not exist.",'
                                          '"code":"model_not_found"}}')
            return _FakeResponse(404, "")

        monkeypatch.setattr("intelnexus.core.net.http_post", fake_post)
        ok, msg = models.test_provider_connection(
            "https://a.example.com/v1", "sk-a", "openai")
        assert ok is False
        assert "模型不存在" in msg and "地址不存在" not in msg
        assert "gpt-a" in msg
        # 模型名取自已配置模型，且探测到模型不存在即停止，不再继续换 URL
        assert calls[-1][1] == "gpt-a"

    def test_404_without_model_error_still_reports_address(self, models_file, monkeypatch):
        models = models_file
        monkeypatch.setattr("intelnexus.core.net.http_post",
                            lambda url, **kw: _FakeResponse(404, ""))
        ok, msg = models.test_provider_connection(
            "https://a.example.com/v1", "sk-a", "openai")
        assert ok is False
        assert "地址不存在" in msg

    def test_explicit_model_name_overrides_config(self, models_file, monkeypatch):
        models = models_file
        seen = {}

        def fake_post(url, **kwargs):
            seen["model"] = kwargs["json"]["model"]
            return _FakeResponse(200, '{"ok":true}')

        monkeypatch.setattr("intelnexus.core.net.http_post", fake_post)
        ok, _ = models.test_provider_connection(
            "https://a.example.com/v1", "sk-a", "openai", model_name="custom-x")
        assert ok is True
        assert seen["model"] == "custom-x"
