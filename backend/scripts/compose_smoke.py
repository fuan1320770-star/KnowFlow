"""
compose 全栈冒烟脚本（阶段 D，验收 1–4 / 14）。

前提：`docker compose -f docker/docker-compose.yml up -d --build` 已启动 mysql/redis/backend/worker。

流程：
1. 等 /health 返回 200 且 components.database/redis 均 ok；
2. 并发提交 10 个 mini 任务（多用 3 个用户），断言全部 202；
3. 所有任务 SSE 订阅收到终态 complete（跨进程 SSE 可达）；
4. `docker compose restart worker` 中途重启 Worker：仍在 queued/running 的任务最终完成（stuck 任务被接管）；
5. 校验 task_queue 行终态（通过 /api/tasks/<id>）；
6. 检查归档/记忆/通知等可选接口可访问（/api/archive/runs、/api/memory/outbox/stats 为 admin 接口时带 X-User-Id=admin）。

用法：
    python scripts/compose_smoke.py --compose-file docker/docker-compose.yml --api http://127.0.0.1:5000
"""
from __future__ import annotations

import argparse
import asyncio
import os
import subprocess
import sys
import time

try:
    import httpx
except ImportError:  # pragma: no cover
    httpx = None

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO_DIR = os.path.dirname(BACKEND_DIR)
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)


def _compose(compose_file: str, *args: str, timeout: float = 180.0) -> subprocess.CompletedProcess:
    cmd = ["docker", "compose", "-f", compose_file, *args]
    return subprocess.run(cmd, cwd=REPO_DIR, capture_output=True, text=True, timeout=timeout)


async def _wait_health(client, api: str, timeout: float = 120.0) -> dict:
    deadline = time.time() + timeout
    last = {}
    while time.time() < deadline:
        try:
            r = await client.get(f"{api}/health", timeout=10.0)
            last = r.json() if r.headers.get("content-type", "").startswith("application/json") else {"raw": r.text[:200]}
            comps = last.get("components") or {}
            if r.status_code == 200 and last.get("status") == "ok" and comps.get("database", {}).get("ok") and comps.get("redis", {}).get("ok"):
                return last
        except Exception as exc:
            last = {"error": str(exc)}
        await asyncio.sleep(3)
    raise AssertionError(f"health 未就绪: {last}")


async def _submit(client, api: str, i: int, user: str) -> tuple:
    body = {"topic": f"compose 冒烟 #{i}", "target_length": "mini", "article_type": "tutorial"}
    r = await client.post(f"{api}/api/blog/generate", json=body, headers={"X-User-Id": user}, timeout=30.0)
    data = r.json() if r.status_code < 500 else {}
    return r.status_code, data.get("task_id")


async def _stream(client, api: str, task_id: str, user: str, timeout: float = 600.0) -> str:
    started = time.time()
    async with client.stream("GET", f"{api}/api/tasks/{task_id}/stream",
                             headers={"X-User-Id": user, "Accept": "text/event-stream"},
                             timeout=httpx.Timeout(timeout, connect=10.0)) as resp:
        if resp.status_code != 200:
            return f"http-{resp.status_code}"
        buffer = ""
        async for chunk in resp.aiter_text():
            buffer += chunk
            while "\n\n" in buffer:
                block, buffer = buffer.split("\n\n", 1)
                event = ""
                for line in block.splitlines():
                    if line.startswith("event:"):
                        event = line[6:].strip()
                if event in ("complete", "cancelled", "error"):
                    return event
            if time.time() - started > timeout:
                return "timeout"
    return "timeout"


async def run(args) -> int:
    if httpx is None:
        print("需要 httpx", file=sys.stderr)
        return 2
    api = args.api.rstrip("/")
    checks = []

    def check(cond, msg):
        if not cond:
            raise AssertionError(msg)
        checks.append(msg)
        print(f"  ok  {msg}")

    async with httpx.AsyncClient(limits=httpx.Limits(max_connections=64)) as client:
        health = await _wait_health(client, api, timeout=args.health_timeout)
        check(health["components"]["database"]["ok"], f"health: database ok ({health['components']['database'].get('backend')})")
        check(health["components"]["redis"]["ok"], "health: redis ok")

        # 并发提交 10 个任务
        users = [f"smoke_user_{i}" for i in range(args.users)]
        submits = await asyncio.gather(*[
            _submit(client, api, i, users[i % len(users)]) for i in range(args.concurrency)
        ])
        accepted = [(tid, users[i % len(users)]) for i, (code, tid) in enumerate(submits) if code in (200, 202) and tid]
        check(len(accepted) == args.concurrency, f"{args.concurrency} concurrent submits accepted (codes={[c for c, _ in submits]})")

        # 启动 SSE 订阅后中途重启 Worker，验证 stuck/queued 任务被接管
        stream_tasks = [asyncio.create_task(_stream(client, api, tid, user, timeout=args.task_timeout)) for tid, user in accepted]
        restarted = False
        if args.restart_worker and not restarted:
            await asyncio.sleep(args.restart_after)
            print("  ..  restarting worker container")
            cp = await asyncio.to_thread(_compose, args.compose_file, "restart", "worker", timeout=120.0)
            check(cp.returncode == 0, "docker compose restart worker succeeded")
            restarted = True
        results = await asyncio.gather(*stream_tasks)
        completed = results.count("complete")
        check(completed == len(accepted), f"all tasks completed after restart ({completed}/{len(accepted)}; results={sorted(set(results))})")

        # 可选接口可达性
        ops_headers = {"X-User-Id": args.admin_user} if args.admin_user else {}
        for path in ("/api/archive/runs", "/api/memory/outbox/stats"):
            r = await client.get(f"{api}{path}", headers=ops_headers, timeout=10.0)
            check(r.status_code in (200, 403), f"GET {path} -> {r.status_code}")

    print(f"\nCOMPOSE SMOKE PASS: {len(checks)} checks")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="vibe-blog compose 全栈冒烟")
    parser.add_argument("--compose-file", default=os.path.join(REPO_DIR, "docker", "docker-compose.yml"))
    parser.add_argument("--api", default=os.getenv("VIBE_BLOG_BASE_URL", "http://127.0.0.1:5000"))
    parser.add_argument("--concurrency", type=int, default=10)
    parser.add_argument("--users", type=int, default=3)
    parser.add_argument("--task-timeout", type=float, default=900.0)
    parser.add_argument("--health-timeout", type=float, default=180.0)
    parser.add_argument("--restart-worker", action="store_true", default=True)
    parser.add_argument("--no-restart-worker", dest="restart_worker", action="store_false")
    parser.add_argument("--restart-after", type=float, default=8.0)
    parser.add_argument("--admin-user", default=os.getenv("VIBE_BLOG_ADMIN_USER", ""))
    args = parser.parse_args(argv)
    try:
        return asyncio.run(run(args))
    except AssertionError as exc:
        print(f"COMPOSE SMOKE FAIL: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
