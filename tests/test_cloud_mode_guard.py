"""云端模式（INTELNEXUS_CLOUD_MODE=true）下模型/供应商 base_url 的 SSRF 加固单测。

背景：本地部署为支持 Ollama（http://127.0.0.1:11434）放行回环/私网地址；
公网/云环境下这等于把「云元数据端点 / 内网探测」的 SSRF 面开放给任意访客
（可配合自定义 Provider 的自定义 header 伪造元数据 token）。云端模式下一律
严格校验，且校验器异常时 fail-close。

测试用字面 IP，不依赖 DNS（离线 CI 也可跑）。
"""

import pytest


METADATA_URL = "http://169.254.169.254/latest/meta-data/"  # 云元数据端点
LOOPBACK_URL = "http://127.0.0.1:11434"                    # Ollama 默认端点
PRIVATE_URL = "http://192.168.1.10:8080"                   # RFC1918 私网
PUBLIC_URL = "http://8.8.8.8/v1"                           # 字面公网 IP，免 DNS


@pytest.fixture
def guard():
    from intelnexus.core.llm.models import _base_url_guard_ok
    return _base_url_guard_ok


class TestCloudModeStrictValidation:
    def test_cloud_mode_blocks_metadata_endpoint(self, guard, monkeypatch):
        monkeypatch.setenv("INTELNEXUS_CLOUD_MODE", "true")
        assert guard(METADATA_URL) is False

    def test_cloud_mode_blocks_loopback(self, guard, monkeypatch):
        monkeypatch.setenv("INTELNEXUS_CLOUD_MODE", "true")
        assert guard(LOOPBACK_URL) is False

    def test_cloud_mode_blocks_private_network(self, guard, monkeypatch):
        monkeypatch.setenv("INTELNEXUS_CLOUD_MODE", "true")
        assert guard(PRIVATE_URL) is False

    def test_cloud_mode_allows_public_ip(self, guard, monkeypatch):
        monkeypatch.setenv("INTELNEXUS_CLOUD_MODE", "true")
        assert guard(PUBLIC_URL) is True

    def test_cloud_mode_fail_close_on_validator_error(self, guard, monkeypatch):
        monkeypatch.setenv("INTELNEXUS_CLOUD_MODE", "true")
        import intelnexus.core.security.url_guard as url_guard
        monkeypatch.setattr(
            url_guard, "validate_external_url",
            lambda *a, **k: (_ for _ in ()).throw(RuntimeError("validator exploded")),
        )
        assert guard(PUBLIC_URL) is False

    def test_cloud_mode_empty_url_deferred_to_caller(self, guard, monkeypatch):
        # 空值交由上层必填校验处理，两种模式一致放行
        monkeypatch.setenv("INTELNEXUS_CLOUD_MODE", "true")
        assert guard("") is True
        assert guard(None) is True


class TestLocalModeUnchanged:
    """本地模式（默认）行为零变化：Ollama/局域网端点不受影响。"""

    def test_unset_env_allows_loopback(self, guard, monkeypatch):
        monkeypatch.delenv("INTELNEXUS_CLOUD_MODE", raising=False)
        assert guard(LOOPBACK_URL) is True

    def test_explicit_false_allows_private(self, guard, monkeypatch):
        monkeypatch.setenv("INTELNEXUS_CLOUD_MODE", "false")
        assert guard(PRIVATE_URL) is True

    def test_local_mode_allows_metadata_url(self, guard, monkeypatch):
        # 本地模式维持旧口径（allow_local=True）；元数据风险由云端模式封堵
        monkeypatch.delenv("INTELNEXUS_CLOUD_MODE", raising=False)
        assert guard(METADATA_URL) is True

    def test_public_ip_allowed_in_local_mode(self, guard, monkeypatch):
        monkeypatch.delenv("INTELNEXUS_CLOUD_MODE", raising=False)
        assert guard(PUBLIC_URL) is True

    def test_local_mode_still_fail_open_on_validator_error(self, guard, monkeypatch):
        # 本地模式保持旧的放行口径（仅记日志），不阻塞正常功能
        monkeypatch.delenv("INTELNEXUS_CLOUD_MODE", raising=False)
        import intelnexus.core.security.url_guard as url_guard
        monkeypatch.setattr(
            url_guard, "validate_external_url",
            lambda *a, **k: (_ for _ in ()).throw(RuntimeError("validator exploded")),
        )
        assert guard(PUBLIC_URL) is True
