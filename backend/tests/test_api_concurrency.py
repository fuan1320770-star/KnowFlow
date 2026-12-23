"""
阶段 C：API 并发化测试。

1. `utils/async_runtime.py`：常驻事件循环复用、并发调用、超时/异常传播、
   在已有事件循环线程内调用时的报错、shutdown 后可重启；
2. `utils/rate_limiter.py`：`RATE_LIMIT_BACKEND=redis` 走令牌桶（注入 fake bucket 验证接线与
   失败快速失败语义），默认 local 模式行为不变；
3. `/health`：SQLite/Redis 未启用时不探活 Redis，strict 模式下不可用返回 503。
"""
import asyncio
import os
import threading
import time

import pytest

from utils import async_runtime
from utils.rate_limiter import (
    GlobalRateLimiter,
    RateLimiterBackendError,
    is_redis_rate_limit_enabled,
)


@pytest.fixture(autouse=True)
def _clean_runtime():
    yield
    async_runtime.shutdown_runtime(wait=True, timeout=2.0)


class TestAsyncRuntime:
    def test_run_coroutine_sync_returns_result(self):
        async def coro():
            await asyncio.sleep(0.01)
            return 42

        assert async_runtime.run_coroutine_sync(coro()) == 42

    def test_reuses_same_loop(self):
        async def get_loop():
            return asyncio.get_running_loop()

        loop1 = async_runtime.run_coroutine_sync(get_loop())
        loop2 = async_runtime.run_coroutine_sync(get_loop())
        assert loop1 is loop2
        assert async_runtime.is_runtime_running()

    def test_concurrent_threads_share_loop(self):
        async def work(i):
            await asyncio.sleep(0.02)
            return i * 2

        results = {}
        errors = []

        def worker(i):
            try:
                results[i] = async_runtime.run_coroutine_sync(work(i))
            except Exception as exc:  # pragma: no cover - 失败时用于断言
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5)

        assert not errors
        assert results == {i: i * 2 for i in range(8)}

    def test_timeout_raises(self):
        async def slow():
            await asyncio.sleep(2)
            return "late"

        with pytest.raises(Exception):
            async_runtime.run_coroutine_sync(slow(), timeout=0.05)

    def test_exception_propagates(self):
        async def boom():
            raise ValueError("boom")

        with pytest.raises(ValueError, match="boom"):
            async_runtime.run_coroutine_sync(boom(), timeout=2)

    def test_inside_running_loop_raises(self):
        async def outer():
            async def inner():
                return 1

            with pytest.raises(RuntimeError):
                async_runtime.run_coroutine_sync(inner())
            return "ok"

        assert asyncio.run(outer()) == "ok"

    def test_shutdown_then_restart(self):
        async def get_loop():
            return asyncio.get_running_loop()

        loop1 = async_runtime.run_coroutine_sync(get_loop())
        async_runtime.shutdown_runtime(wait=True, timeout=2.0)
        assert not async_runtime.is_runtime_running()
        loop2 = async_runtime.run_coroutine_sync(get_loop())
        assert loop2 is not loop1

    def test_submit_coroutine_future(self):
        async def work():
            await asyncio.sleep(0.01)
            return "done"

        fut = async_runtime.submit_coroutine(work())
        assert fut.result(timeout=2) == "done"


class _FakeBucket:
    """模拟 RedisTokenBucket：按 burst 发放令牌，支持模拟故障。"""

    instances = []
    fail = False
    allow_count = 10

    def __init__(self, domain, rate, burst=1, client=None, ttl_ms=0):
        self.domain = domain
        self.rate = rate
        self.burst = burst
        self.max_wait_seconds = 30.0
        self._remaining = _FakeBucket.allow_count
        _FakeBucket.instances.append(self)

    def acquire(self, max_wait_seconds=30.0, sleep_seconds=0.05):
        if _FakeBucket.fail:
            raise ConnectionError("redis down")
        if self._remaining <= 0:
            return False
        self._remaining -= 1
        return True

    async def acquire_async(self, max_wait_seconds=30.0, sleep_seconds=0.05):
        return self.acquire(max_wait_seconds, sleep_seconds)


@pytest.fixture
def redis_rate_limit(monkeypatch):
    _FakeBucket.instances = []
    _FakeBucket.fail = False
    _FakeBucket.allow_count = 10
    monkeypatch.setenv("RATE_LIMIT_BACKEND", "redis")
    import services.queue_redis as queue_redis

    monkeypatch.setattr(queue_redis, "RedisTokenBucket", _FakeBucket)
    GlobalRateLimiter._reset_singleton()
    yield _FakeBucket
    GlobalRateLimiter._reset_singleton()


class TestRateLimiterRedis:
    def test_backend_switch(self, monkeypatch):
        monkeypatch.delenv("RATE_LIMIT_BACKEND", raising=False)
        assert not is_redis_rate_limit_enabled()
        monkeypatch.setenv("RATE_LIMIT_BACKEND", "redis")
        assert is_redis_rate_limit_enabled()

    def test_local_mode_does_not_touch_redis(self, monkeypatch):
        _FakeBucket.instances = []
        monkeypatch.setenv("RATE_LIMIT_BACKEND", "local")
        import services.queue_redis as queue_redis

        monkeypatch.setattr(queue_redis, "RedisTokenBucket", _FakeBucket)
        GlobalRateLimiter._reset_singleton()
        try:
            limiter = GlobalRateLimiter()
            limiter.configure("unit_local", 0.001)
            limiter.wait_sync("unit_local")
            assert _FakeBucket.instances == []
        finally:
            GlobalRateLimiter._reset_singleton()

    def test_redis_mode_uses_bucket_and_rate(self, redis_rate_limit):
        limiter = GlobalRateLimiter()
        limiter.configure("unit_search", 0.5)
        limiter.wait_sync("unit_search")
        assert len(redis_rate_limit.instances) == 1
        bucket = redis_rate_limit.instances[0]
        assert bucket.domain == "unit_search"
        assert bucket.rate == pytest.approx(2.0)

    def test_redis_mode_reuses_bucket(self, redis_rate_limit):
        limiter = GlobalRateLimiter()
        limiter.configure("unit_reuse", 0.25)
        limiter.wait_sync("unit_reuse")
        limiter.wait_sync("unit_reuse")
        assert len(redis_rate_limit.instances) == 1

    def test_redis_mode_wait_async(self, redis_rate_limit):
        limiter = GlobalRateLimiter()
        limiter.configure("unit_async", 1.0)
        asyncio.run(limiter.wait_async("unit_async"))
        assert len(redis_rate_limit.instances) == 1

    def test_redis_down_raises_fast(self, redis_rate_limit):
        redis_rate_limit.fail = True
        limiter = GlobalRateLimiter()
        limiter.configure("unit_down", 0.5)
        with pytest.raises(RateLimiterBackendError):
            limiter.wait_sync("unit_down")

    def test_bucket_exhausted_raises(self, redis_rate_limit):
        redis_rate_limit.allow_count = 0
        limiter = GlobalRateLimiter()
        limiter.configure("unit_exhaust", 0.5)
        with pytest.raises(RateLimiterBackendError):
            limiter.wait_sync("unit_exhaust")

    def test_metrics_report_backend(self, monkeypatch):
        monkeypatch.setenv("RATE_LIMIT_BACKEND", "local")
        GlobalRateLimiter._reset_singleton()
        try:
            metrics = GlobalRateLimiter().get_metrics()
            assert metrics["backend"] == "local"
            assert "llm" in metrics
        finally:
            GlobalRateLimiter._reset_singleton()


class TestTokenBucketLua:
    """真实 Redis 才有 Lua EVAL；用 fake client 验证 try_acquire 的调用参数与返回值解析。"""

    def test_try_acquire_eval_args(self):
        from services.queue_redis import RedisTokenBucket

        calls = {}

        class FakeClient:
            def eval(self, script, numkeys, *args):
                calls["script"] = script
                calls["numkeys"] = numkeys
                calls["args"] = args
                return 1

        bucket = RedisTokenBucket("llm", rate=2.0, burst=3, client=FakeClient())
        assert bucket.try_acquire() is True
        assert calls["numkeys"] == 1
        assert calls["args"][0] == "vb:rl:llm"
        assert calls["args"][1] == 2.0
        assert calls["args"][2] == 3.0
        assert isinstance(calls["args"][3], int)

    def test_acquire_retries_then_times_out(self):
        from services.queue_redis import RedisTokenBucket

        class DenyClient:
            def __init__(self):
                self.calls = 0

            def eval(self, script, numkeys, *args):
                self.calls += 1
                return 0

        client = DenyClient()
        bucket = RedisTokenBucket("llm", rate=1.0, client=client)
        started = time.monotonic()
        assert bucket.acquire(max_wait_seconds=0.05, sleep_seconds=0.01) is False
        assert client.calls >= 2
        assert time.monotonic() - started >= 0.04


class TestHealthEndpoint:
    def test_health_payload_sqlite_local(self, monkeypatch):
        from api import build_health_payload

        monkeypatch.setenv("DB_BACKEND", "sqlite")
        monkeypatch.setenv("QUEUE_BACKEND", "local")
        monkeypatch.setenv("RATE_LIMIT_BACKEND", "local")
        monkeypatch.setenv("HEALTH_STRICT", "false")
        payload, status = build_health_payload()
        assert status == 200
        assert payload["status"] == "ok"
        assert payload["components"]["database"]["ok"] is True
        assert payload["redis"].get("skipped") is True

    def test_health_strict_returns_503_when_db_down(self, monkeypatch):
        import api
        from services.db import connection as db_connection

        monkeypatch.setenv("HEALTH_STRICT", "true")
        monkeypatch.setenv("QUEUE_BACKEND", "local")
        monkeypatch.setattr(db_connection, "ping", lambda *a, **k: False)
        payload, status = api.build_health_payload()
        assert status == 503
        assert payload["status"] == "degraded"

    def test_health_redis_down_strict(self, monkeypatch):
        import api
        from services.db import connection as db_connection
        import services.redis_client as redis_client

        monkeypatch.setenv("HEALTH_STRICT", "true")
        monkeypatch.setenv("QUEUE_BACKEND", "redis")
        monkeypatch.setattr(db_connection, "ping", lambda *a, **k: True)
        monkeypatch.setattr(redis_client, "ping", lambda *a, **k: False)
        payload, status = api.build_health_payload()
        assert status == 503
        assert payload["redis"]["ok"] is False

    def test_health_redis_down_non_strict_200(self, monkeypatch):
        import api
        from services.db import connection as db_connection
        import services.redis_client as redis_client

        monkeypatch.setenv("HEALTH_STRICT", "false")
        monkeypatch.setenv("QUEUE_BACKEND", "redis")
        monkeypatch.setattr(db_connection, "ping", lambda *a, **k: True)
        monkeypatch.setattr(redis_client, "ping", lambda *a, **k: False)
        payload, status = api.build_health_payload()
        assert status == 200
        assert payload["status"] == "degraded"
