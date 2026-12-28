"""语义模型内存策略测试（2026-12-28：首载自锁修复 + 可选空闲卸载）。

背景：答辩演示要「随时搜索都很快」，所以**默认保持启动预热、不自动卸载**；
低内存模式需显式设 EMBED_IDLE_UNLOAD_SECONDS（阈值秒数）。
"""

import threading
import time

from intelnexus import analysis


class TestIdleUnload:
    def _arm(self, monkeypatch, model="MODEL", last_use=0.0):
        monkeypatch.setattr(analysis, "_shared_model", model)
        monkeypatch.setattr(analysis, "_last_model_use", last_use)

    def test_default_disabled_for_demo(self, monkeypatch):
        """默认阈值 0 = 不自动卸载，避免演示中途搜索要重载模型。"""
        monkeypatch.delenv("EMBED_IDLE_UNLOAD_SECONDS", raising=False)
        self._arm(monkeypatch, last_use=0.0)
        assert analysis.unload_sentence_model_if_idle(
            now=time.monotonic() + 99999) is False
        assert analysis._shared_model == "MODEL"

    def test_unloads_when_idle_past_threshold(self, monkeypatch):
        now = time.monotonic()
        self._arm(monkeypatch, last_use=now - 700)
        assert analysis.unload_sentence_model_if_idle(now=now, idle_seconds=600) is True
        assert analysis._shared_model is None

    def test_keeps_model_when_recently_used(self, monkeypatch):
        now = time.monotonic()
        self._arm(monkeypatch, last_use=now - 10)
        assert analysis.unload_sentence_model_if_idle(now=now, idle_seconds=600) is False
        assert analysis._shared_model == "MODEL"

    def test_disabled_when_zero(self, monkeypatch):
        self._arm(monkeypatch, last_use=0.0)
        assert analysis.unload_sentence_model_if_idle(
            now=time.monotonic() + 99999, idle_seconds=0) is False
        assert analysis._shared_model == "MODEL"

    def test_noop_when_not_loaded(self, monkeypatch):
        self._arm(monkeypatch, model=None)
        assert analysis.unload_sentence_model_if_idle(
            now=time.monotonic(), idle_seconds=1) is False

    def test_skips_while_loading(self, monkeypatch):
        self._arm(monkeypatch, last_use=0.0)
        lock = threading.Lock()
        lock.acquire()
        try:
            monkeypatch.setattr(analysis, "_model_load_lock", lock)
            assert analysis.unload_sentence_model_if_idle(
                now=time.monotonic(), idle_seconds=1) is False
            assert analysis._shared_model == "MODEL"
        finally:
            lock.release()

    def test_env_threshold(self, monkeypatch):
        monkeypatch.delenv("EMBED_IDLE_UNLOAD_SECONDS", raising=False)
        assert (analysis._model_idle_unload_seconds()
                == analysis._MODEL_IDLE_UNLOAD_DEFAULT)
        monkeypatch.setenv("EMBED_IDLE_UNLOAD_SECONDS", "60")
        assert analysis._model_idle_unload_seconds() == 60.0
        monkeypatch.setenv("EMBED_IDLE_UNLOAD_SECONDS", "0")
        assert analysis._model_idle_unload_seconds() == 0.0
        monkeypatch.setenv("EMBED_IDLE_UNLOAD_SECONDS", "abc")
        assert (analysis._model_idle_unload_seconds()
                == analysis._MODEL_IDLE_UNLOAD_DEFAULT)


class TestLoadNoSelfDeadlock:
    def test_first_load_returns_model_quickly(self, monkeypatch):
        """回归：子线程不再重入调用方持有的 _model_load_lock（此前首次必卡 60s→None）。"""
        monkeypatch.setattr(analysis, "_shared_model", None)
        monkeypatch.setattr(analysis, "_last_model_use", 0.0)
        monkeypatch.setattr(analysis, "_ensure_idle_watchdog", lambda: None)
        fake = object()
        monkeypatch.setattr(analysis, "_build_sentence_model", lambda: fake)

        t0 = time.monotonic()
        m = analysis.load_sentence_model()
        elapsed = time.monotonic() - t0

        assert m is fake
        assert analysis._shared_model is fake
        assert elapsed < 10.0, f"首次加载被锁卡住 {elapsed:.1f}s"
        assert analysis._last_model_use > 0

    def test_timeout_degrades_without_blocking_long(self, monkeypatch):
        monkeypatch.setattr(analysis, "_shared_model", None)
        monkeypatch.setattr(analysis, "_ensure_idle_watchdog", lambda: None)
        monkeypatch.setattr(analysis, "_MODEL_LOAD_TIMEOUT", 0.2)
        release = threading.Event()

        def slow_build():
            release.wait(2)

        monkeypatch.setattr(analysis, "_build_sentence_model", slow_build)
        t0 = time.monotonic()
        try:
            m = analysis.load_sentence_model()
        finally:
            release.set()
        assert m is None
        assert time.monotonic() - t0 < 1.5


class TestAsyncWarmup:
    def test_returns_immediately_and_loads_in_background(self, monkeypatch):
        started = threading.Event()
        finished = threading.Event()

        def slow_warm():
            started.set()
            finished.wait(3)

        monkeypatch.setattr(analysis, "_shared_model", None)
        monkeypatch.setattr(analysis, "sentence_transformer_disabled", lambda: False)
        monkeypatch.setattr(analysis, "warm_up_models", slow_warm)

        t0 = time.monotonic()
        analysis.warm_up_models_async()
        assert time.monotonic() - t0 < 0.5
        assert started.wait(2), "后台加载线程未启动"
        finished.set()

    def test_noop_when_disabled(self, monkeypatch):
        called = []
        monkeypatch.setattr(analysis, "_shared_model", None)
        monkeypatch.setattr(analysis, "sentence_transformer_disabled", lambda: True)
        monkeypatch.setattr(analysis, "warm_up_models", lambda: called.append(1))
        analysis.warm_up_models_async()
        time.sleep(0.1)
        assert called == []

    def test_noop_when_already_loaded(self, monkeypatch):
        called = []
        monkeypatch.setattr(analysis, "_shared_model", object())
        monkeypatch.setattr(analysis, "sentence_transformer_disabled", lambda: False)
        monkeypatch.setattr(analysis, "warm_up_models", lambda: called.append(1))
        analysis.warm_up_models_async()
        time.sleep(0.1)
        assert called == []
