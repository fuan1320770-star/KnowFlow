"""
并发压测脚本（阶段 D，§2.4 / 验收 1–2）。

场景：
1. 健康检查（/health 的 components.database / redis / mysql）；
2. N 路并发 `POST /api/blog/generate`（默认 mini 长度，X-User-Id 分片到 `--users` 个用户，避免触发每用户配额；
   或 `--users 1` 验证 429 + Retry-After）；
3. 每路任务各开一条 SSE 订阅 `/api/tasks/<task_id>/stream`，统计收到的事件数/终态/耗时；
4. 可选：`--kill-worker-pid` 不在此脚本内（由 compose 验证脚本处理）；
5. 输出 JSON 结果与关键断言（全部被接受或返回 429 且带 Retry-After、SSE 收到终态事件、无 5xx）。

用法：
    python scripts/load_test.py --base-url http://127.0.0.1:5000 --concurrency 10 --users 5
    python scripts/load_test.py --base-url http://127.0.0.1:5000 --concurrency 20 --users 1 --expect-quota 429
    python scripts/load_test.py --base-url http://127.0.0.1:5000 --concurrency 10 --no-wait  # 只提交不订阅
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import statistics
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

try:
    import httpx
except ImportError:  # pragma: no cover
    httpx = None

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)


@dataclass
class SubmitResult:
    index: int
    user_id: str
    status_code: int
    task_id: Optional[str] = None
    retry_after: Optional[str] = None
    latency_ms: float = 0.0
    error: Optional[str] = None


@dataclass
class StreamResult:
    task_id: str
    terminal: Optional[str] = None
    events: int = 0
    elapsed_ms: float = 0.0
    error: Optional[str] = None
    event_types: Dict[str, int] = field(default_factory=dict)


def _pct(values: List[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((len(ordered) - 1) * p))))
    return round(ordered[idx], 1)


def _parse_sse_lines(lines) -> Optional[tuple]:
    """从一段 SSE 文本块解析 (event, data)。"""
    event = "message"
    data = ""
    for line in lines:
        if line.startswith("event:"):
            event = line[6:].strip()
        elif line.startswith("data:"):
            data += line[5:].strip()
    if event != "message" or data:
        return event, data
    return None


async def check_health(client: "httpx.AsyncClient", base_url: str) -> Dict[str, Any]:
    resp = await client.get(f"{base_url}/health")
    try:
        payload = resp.json()
    except Exception:
        payload = {"raw": resp.text[:200]}
    return {"status_code": resp.status_code, "payload": payload}


async def submit_one(client: "httpx.AsyncClient", base_url: str, index: int, user_id: str, topic: str,
                     target_length: str) -> SubmitResult:
    started = time.perf_counter()
    headers = {"X-User-Id": user_id}
    body = {
        "topic": f"{topic} #{index}",
        "target_length": target_length,
        "article_type": "tutorial",
    }
    try:
        resp = await client.post(f"{base_url}/api/blog/generate", json=body, headers=headers, timeout=30.0)
        latency = (time.perf_counter() - started) * 1000
        data = {}
        try:
            data = resp.json()
        except Exception:
            pass
        return SubmitResult(
            index=index,
            user_id=user_id,
            status_code=resp.status_code,
            task_id=data.get("task_id"),
            retry_after=resp.headers.get("Retry-After"),
            latency_ms=round(latency, 1),
            error=None if resp.status_code in (200, 202, 429) else str(data.get("error") or resp.text[:200]),
        )
    except Exception as exc:
        return SubmitResult(index=index, user_id=user_id, status_code=0, error=f"{type(exc).__name__}: {exc}",
                            latency_ms=round((time.perf_counter() - started) * 1000, 1))


async def stream_one(client: "httpx.AsyncClient", base_url: str, task_id: str, user_id: str,
                     timeout: float) -> StreamResult:
    started = time.perf_counter()
    result = StreamResult(task_id=task_id)
    try:
        async with client.stream(
            "GET", f"{base_url}/api/tasks/{task_id}/stream",
            headers={"X-User-Id": user_id, "Accept": "text/event-stream"},
            timeout=httpx.Timeout(timeout, connect=10.0),
        ) as resp:
            if resp.status_code != 200:
                result.error = f"HTTP {resp.status_code}"
                return result
            buffer = ""
            async for chunk in resp.aiter_text():
                buffer += chunk
                while "\n\n" in buffer:
                    block, buffer = buffer.split("\n\n", 1)
                    parsed = _parse_sse_lines(block.splitlines())
                    if not parsed:
                        continue
                    event, data = parsed
                    if event == "heartbeat":
                        continue
                    result.events += 1
                    result.event_types[event] = result.event_types.get(event, 0) + 1
                    if event in ("complete", "cancelled"):
                        result.terminal = event
                        result.elapsed_ms = round((time.perf_counter() - started) * 1000, 1)
                        return result
                    if event == "error":
                        result.terminal = "error"
                        result.error = data[:200]
                        result.elapsed_ms = round((time.perf_counter() - started) * 1000, 1)
                        return result
                if time.perf_counter() - started > timeout:
                    break
        if result.terminal is None:
            result.error = "timeout waiting for terminal event"
    except Exception as exc:
        result.error = f"{type(exc).__name__}: {exc}"
    result.elapsed_ms = round((time.perf_counter() - started) * 1000, 1)
    return result


async def run_load(args) -> Dict[str, Any]:
    if httpx is None:
        raise RuntimeError("需要 httpx：pip install httpx")
    base_url = args.base_url.rstrip("/")
    limits = httpx.Limits(max_connections=max(32, args.concurrency * 2), max_keepalive_connections=32)
    headers_common = {}
    if args.api_token:
        headers_common["Authorization"] = f"Bearer {args.api_token}"

    async with httpx.AsyncClient(headers=headers_common, limits=limits) as client:
        health = await check_health(client, base_url)

        users = [f"load_user_{i}" for i in range(max(1, args.users))]
        started = time.perf_counter()
        submit_tasks = [
            asyncio.create_task(submit_one(client, base_url, i, users[i % len(users)], args.topic, args.target_length))
            for i in range(args.concurrency)
        ]
        submits = await asyncio.gather(*submit_tasks)
        submit_wall_ms = round((time.perf_counter() - started) * 1000, 1)

        accepted = [s for s in submits if s.status_code in (200, 202) and s.task_id]
        rejected = [s for s in submits if s.status_code == 429]
        others = [s for s in submits if s.status_code not in (200, 202, 429)]

        streams: List[StreamResult] = []
        if args.wait and accepted:
            stream_started = time.perf_counter()
            stream_tasks = [
                asyncio.create_task(stream_one(client, base_url, s.task_id, s.user_id, args.timeout))
                for s in accepted
            ]
            streams = await asyncio.gather(*stream_tasks)
            stream_wall_ms = round((time.perf_counter() - stream_started) * 1000, 1)
        else:
            stream_wall_ms = 0.0

    submit_latencies = [s.latency_ms for s in submits]
    completed = [s for s in streams if s.terminal == "complete"]
    terminal_errors = [s for s in streams if s.terminal in ("error", "cancelled")]
    timeouts = [s for s in streams if s.terminal is None]

    result: Dict[str, Any] = {
        "base_url": base_url,
        "concurrency": args.concurrency,
        "users": len(users),
        "target_length": args.target_length,
        "health": health,
        "submit": {
            "accepted": len(accepted),
            "quota_429": len(rejected),
            "other_status": len(others),
            "latency_ms": {
                "p50": _pct(submit_latencies, 0.5),
                "p95": _pct(submit_latencies, 0.95),
                "max": round(max(submit_latencies or [0.0]), 1),
                "mean": round(statistics.mean(submit_latencies), 1) if submit_latencies else 0.0,
            },
            "wall_ms": submit_wall_ms,
            "retry_after_samples": sorted({s.retry_after for s in rejected if s.retry_after}),
            "errors": [s.error for s in others][:5],
        },
        "stream": {
            "streamed": len(streams),
            "completed": len(completed),
            "terminal_error": len(terminal_errors),
            "timeout": len(timeouts),
            "wall_ms": stream_wall_ms,
            "events_total": sum(s.events for s in streams),
            "events_per_task": [s.events for s in streams],
            "elapsed_ms_mean": round(statistics.mean([s.elapsed_ms for s in streams]), 1) if streams else 0.0,
            "errors": [s.error for s in streams if s.error][:5],
        },
    }

    checks = []
    checks.append({"name": "health ok", "ok": health.get("status_code") == 200 and health["payload"].get("status") in ("ok", "degraded")})
    checks.append({"name": "no 5xx", "ok": len(others) == 0})
    if args.expect_quota is not None:
        checks.append({"name": f"quota 429 count >= {args.expect_quota}", "ok": len(rejected) >= args.expect_quota})
        checks.append({"name": "429 has Retry-After", "ok": all(s.retry_after for s in rejected)})
    else:
        checks.append({"name": "all accepted", "ok": len(accepted) == args.concurrency})
    if args.wait and accepted:
        checks.append({"name": "all streams completed", "ok": len(completed) == len(accepted) and len(timeouts) == 0})
        checks.append({"name": "each task received events", "ok": all(s.events >= 1 for s in streams)})
    result["checks"] = checks
    result["ok"] = all(c["ok"] for c in checks)
    return result


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="vibe-blog 并发压测")
    parser.add_argument("--base-url", default=os.getenv("VIBE_BLOG_BASE_URL", "http://127.0.0.1:5000"))
    parser.add_argument("--concurrency", type=int, default=10)
    parser.add_argument("--users", type=int, default=5, help="提交用户数（X-User-Id 轮转；1 = 单用户验证配额 429）")
    parser.add_argument("--target-length", default="mini")
    parser.add_argument("--topic", default="并发压测主题")
    parser.add_argument("--timeout", type=float, default=600.0, help="单条 SSE 等待终态超时（秒）")
    parser.add_argument("--no-wait", action="store_true", help="只提交，不订阅 SSE")
    parser.add_argument("--expect-quota", type=int, default=None, help="期望至少出现多少次 429（配额验证）")
    parser.add_argument("--api-token", default=os.getenv("VIBE_BLOG_TOKEN", ""))
    parser.add_argument("--output", default="", help="结果 JSON 写入路径")
    args = parser.parse_args(argv)

    result = asyncio.run(run_load(args))
    text = json.dumps(result, ensure_ascii=False, indent=2)
    print(text)
    if args.output:
        with open(args.output, "w", encoding="utf-8") as fh:
            fh.write(text)
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
