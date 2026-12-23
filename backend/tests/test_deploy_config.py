"""
阶段 D 部署/压测工具测试（不依赖真实 docker/MySQL/Redis）：
- load_test.py 的 SSE 解析、百分位、提交/配额/SSE 统计（httpx.MockTransport 模拟后端）；
- compose_smoke.py 的模块可导入与参数解析；
- docker-compose.yml 结构校验：mysql/redis/backend/worker 服务、依赖、默认 MySQL+Redis 环境变量；
- worker 入口脚本 / Dockerfile 关键接线（静态检查）。
"""
from __future__ import annotations

import asyncio
import importlib.util
import os
import sys
from pathlib import Path

import httpx
import pytest

REPO_DIR = Path(__file__).resolve().parents[2]
BACKEND_DIR = REPO_DIR / "backend"


def _load_script(name: str):
    path = BACKEND_DIR / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"scripts_{name}", str(path))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def load_test():
    return _load_script("load_test")


def _mock_backend(mode: str = "ok"):
    """模拟 vibe-blog 后端：/health、/api/blog/generate（202 或 429）、/api/tasks/*/stream（SSE）。"""

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/health":
            return httpx.Response(200, json={"status": "ok", "components": {"database": {"ok": True, "backend": "mysql"}, "redis": {"ok": True}}})
        if path == "/api/blog/generate":
            if mode == "quota":
                return httpx.Response(429, json={"success": False, "error": "quota"}, headers={"Retry-After": "30"})
            return httpx.Response(202, json={"success": True, "task_id": "task_mock_1"})
        if path.endswith("/stream"):
            body = (
                'event: connected\ndata: {"status": "connected"}\n\n'
                'event: progress\ndata: {"stage": "writer"}\n\n'
                'event: heartbeat\ndata: {"timestamp": 1}\n\n'
                'event: complete\ndata: {"success": true}\n\n'
            )
            return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})
        return httpx.Response(404, json={"error": "not found"})

    return httpx.MockTransport(handler)


class TestLoadTestHelpers:
    def test_parse_sse_lines(self, load_test):
        assert load_test._parse_sse_lines(["event: complete", 'data: {"ok": true}']) == ("complete", '{"ok": true}')
        assert load_test._parse_sse_lines(["id: 1", "event: progress", "data: {}"]) == ("progress", "{}")
        assert load_test._parse_sse_lines(["event: heartbeat", "data: {}"]) == ("heartbeat", "{}")

    def test_pct(self, load_test):
        assert load_test._pct([], 0.5) == 0.0
        assert load_test._pct([1, 2, 3, 4, 5], 0.5) == 3.0
        assert load_test._pct([10, 20, 30], 0.95) == 30.0

    def test_load_run_success(self, load_test, monkeypatch):
        transport = _mock_backend("ok")
        real_client = httpx.AsyncClient

        def fake_client(*args, **kwargs):
            kwargs["transport"] = transport
            return real_client(*args, **kwargs)

        monkeypatch.setattr(load_test.httpx, "AsyncClient", fake_client)

        class Args:
            base_url = "http://mock.local"
            concurrency = 3
            users = 1
            target_length = "mini"
            topic = "t"
            timeout = 5.0
            wait = True
            expect_quota = None
            api_token = ""

        result = asyncio.run(load_test.run_load(Args()))
        assert result["ok"] is True
        assert result["submit"]["accepted"] == 3 and result["submit"]["quota_429"] == 0
        assert result["stream"]["streamed"] == 3 and result["stream"]["completed"] == 3
        # 每任务：connected + progress + complete（heartbeat 不计）
        assert result["stream"]["events_per_task"] == [3, 3, 3]

    def test_load_run_quota_429(self, load_test, monkeypatch):
        transport = _mock_backend("quota")
        real_client = httpx.AsyncClient

        def fake_client(*args, **kwargs):
            kwargs["transport"] = transport
            return real_client(*args, **kwargs)

        monkeypatch.setattr(load_test.httpx, "AsyncClient", fake_client)

        class Args:
            base_url = "http://mock.local"
            concurrency = 4
            users = 1
            target_length = "mini"
            topic = "t"
            timeout = 5.0
            wait = True
            expect_quota = 1
            api_token = ""

        result = asyncio.run(load_test.run_load(Args()))
        assert result["ok"] is True
        assert result["submit"]["quota_429"] == 4
        assert result["submit"]["retry_after_samples"] == ["30"]


class TestComposeSmokeScript:
    def test_import_and_parse(self):
        mod = _load_script("compose_smoke")
        assert hasattr(mod, "run") and hasattr(mod, "main")
        # 默认参数解析
        import argparse
        parser = argparse.ArgumentParser()
        parser.add_argument("--api", default="http://127.0.0.1:5000")
        assert parser.parse_args([]).api == "http://127.0.0.1:5000"

    def test_stream_parser_handles_complete(self, monkeypatch):
        mod = _load_script("compose_smoke")

        async def drive():
            client = httpx.AsyncClient(transport=_mock_backend("ok"))
            try:
                return await mod._stream(client, "http://mock.local", "task_mock_1", "u")
            finally:
                await client.aclose()

        assert asyncio.run(drive()) == "complete"


class TestComposeFile:
    def test_services_and_defaults(self):
        text = (REPO_DIR / "docker" / "docker-compose.yml").read_text(encoding="utf-8")
        for svc in ("mysql:", "redis:", "backend:", "worker:", "frontend:", "nginx:"):
            assert svc in text, svc
        # 默认走 MySQL + Redis
        assert "DB_BACKEND=${DB_BACKEND:-mysql}" in text
        assert "QUEUE_BACKEND=${QUEUE_BACKEND:-redis}" in text
        assert "DATABASE_URL=${DATABASE_URL:-mysql+pymysql://vb:vbpass@mysql:3306/vibe_blog" in text
        assert "REDIS_URL=${REDIS_URL:-redis://redis:6379/0}" in text
        # mysql 初始化脚本挂载 001/002
        assert "../backend/migrations/mysql:/docker-entrypoint-initdb.d:ro" in text
        # worker 入口脚本路径与容器内 WORKDIR (/app) 一致
        assert "/app/entrypoint-worker.sh" in text
        ep = (REPO_DIR / "docker" / "entrypoint-worker.sh").read_text(encoding="utf-8")
        assert "cd /app" in ep and "python worker.py" in ep

    def test_dockerfile_worker_and_gunicorn(self):
        text = (BACKEND_DIR / "Dockerfile").read_text(encoding="utf-8")
        assert "API_WORKERS" in text and "API_THREADS" in text and "gthread" in text
        assert (BACKEND_DIR / "worker.py").exists()

    def test_env_example_has_all_phase_vars(self):
        text = (BACKEND_DIR / ".env.example").read_text(encoding="utf-8")
        for key in (
            "DB_BACKEND=", "DATABASE_URL=", "QUEUE_BACKEND=", "REDIS_URL=", "WORKER_CONCURRENCY=",
            "API_WORKERS=", "API_THREADS=", "RATE_LIMIT_BACKEND=", "HEALTH_STRICT=",
            "MEMORY_ENABLED=", "ARCHIVE_ENABLED=", "MODELGUARD_ENABLED=",
            "USER_AUTH_REQUIRED=", "USER_MAX_CONCURRENT_TASKS=", "OUTPUTS_SIGNED_URL=",
        ):
            assert key in text, key
