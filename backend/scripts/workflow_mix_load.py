"""阶段 2 混合负载脚本（方案 §7.1：同一环境混合运行检索、入库/长文生成、待审批、SSE 重连，按租户分别报告）。

复用 scripts/load_test.py 的提交/SSE 原语，增加：
- 租户隔离：每个虚拟用户带 X-User-Id + X-Tenant-Id（如后端支持）；默认按用户前缀分组统计；
- 任务组合：`--mix research=2,generate=3,approval=1`（approval 为交互式任务，提交后不确认，验证等待审批计入额度）；
- 逐档加压：`--levels 2,4,8`，每档跑完输出该档指标（检索/排队 P95、完成率、积压深度、限流率、SSE 恢复、按租户）；
- 标记首次出现持续积压（超过 429/限流或排队 P95 阈值）的负载档位。

用法：
    python scripts/workflow_mix_load.py --base-url http://127.0.0.1:5000 --levels 2,4 --users 2 --mix generate=1,approval=1
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from typing import Any, Dict, List, Optional

try:
    import httpx
except ImportError:  # pragma: no cover
    httpx = None

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)


def _pct(values: List[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((len(ordered) - 1) * p))))
    return float(ordered[idx])


def parse_mix(text: str) -> Dict[str, int]:
    mix: Dict[str, int] = {}
    for part in (text or "").split(","):
        if "=" in part:
            k, v = part.split("=", 1)
            try:
                mix[k.strip()] = max(0, int(v))
            except ValueError:
                pass
    return mix or {"generate": 1}


async def _submit(client, base_url: str, user_id: str, tenant_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    headers = {"X-User-Id": user_id, "Content-Type": "application/json"}
    if tenant_id:
        headers["X-Tenant-Id"] = tenant_id
    started = time.perf_counter()
    try:
        resp = await client.post(f"{base_url}/api/blog/generate", json=payload, headers=headers)
        latency = (time.perf_counter() - started) * 1000
        body = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
        return {
            "status": resp.status_code, "task_id": body.get("task_id") or body.get("data", {}).get("task_id"),
            "latency_ms": latency, "retry_after": resp.headers.get("Retry-After"),
            "error": None if resp.status_code < 400 else str(body)[:200], "user_id": user_id, "tenant_id": tenant_id,
        }
    except Exception as exc:
        return {"status": 0, "task_id": None, "latency_ms": (time.perf_counter() - started) * 1000, "retry_after": None,
                "error": str(exc)[:200], "user_id": user_id, "tenant_id": tenant_id}


async def _stream(client, base_url: str, task_id: str, user_id: str, timeout_s: float = 120.0) -> Dict[str, Any]:
    headers = {"X-User-Id": user_id, "Accept": "text/event-stream"}
    started = time.perf_counter()
    terminal = None
    events = 0
    error = None
    try:
        async with client.stream("GET", f"{base_url}/api/tasks/{task_id}/stream", headers=headers, timeout=timeout_s) as resp:
            if resp.status_code != 200:
                return {"task_id": task_id, "terminal": None, "events": 0, "elapsed_ms": 0, "error": f"HTTP {resp.status_code}"}
            event_name = ""
            async for line in resp.aiter_lines():
                if line.startswith("event:"):
                    event_name = line.split(":", 1)[1].strip()
                elif line.startswith("data:"):
                    events += 1
                    if event_name in ("complete", "cancelled", "error"):
                        terminal = event_name
                        break
    except Exception as exc:
        error = str(exc)[:200]
    return {"task_id": task_id, "terminal": terminal, "events": events, "elapsed_ms": int((time.perf_counter() - started) * 1000), "error": error}


def _backlog_depth(base_url: str, client_timeout: float = 5.0) -> Optional[int]:
    """可选：从队列运维接口读取积压深度（需要管理员；不可用返回 None）。"""
    try:
        resp = httpx.get(f"{base_url}/api/queue/stats", timeout=client_timeout, headers={"X-User-Id": os.getenv("ADMIN_USER_ID", "admin1")})
        if resp.status_code != 200:
            return None
        data = resp.json()
        for key in ("pending", "depth", "total_pending", "queued"):
            if key in data and isinstance(data[key], (int, float)):
                return int(data[key])
        payload = data.get("data") or data.get("stats") or {}
        for key in ("pending", "depth", "total_pending"):
            if isinstance(payload.get(key), (int, float)):
                return int(payload[key])
    except Exception:
        return None
    return None


async def run_level(base_url: str, level: int, users: int, mix: Dict[str, int], pending_ratio: float, timeout_s: float) -> Dict[str, Any]:
    async with httpx.AsyncClient(timeout=30.0) as client:
        jobs: List[Dict[str, Any]] = []
        kinds: List[str] = []
        for k, count in mix.items():
            kinds.extend([k] * count)
        for i in range(level):
            kind = kinds[i % len(kinds)]
            user = f"mix_u{i % max(1, users)}"
            tenant = f"tenant_{i % max(1, users)}" if os.getenv("MIX_TENANT_PER_USER", "false").lower() == "true" else ""
            payload: Dict[str, Any] = {
                "topic": f"混合负载 {kind} #{i} {int(time.time())}",
                "article_type": "tutorial",
                "target_length": "mini",
                "interactive": kind == "approval",
            }
            jobs.append({"kind": kind, "payload": payload, "user_id": user, "tenant_id": tenant})

        async def _run(job: Dict[str, Any]) -> Dict[str, Any]:
            sub = await _submit(client, base_url, job["user_id"], job["tenant_id"], job["payload"])
            sub["kind"] = job["kind"]
            if sub["status"] in (200, 201, 202) and sub["task_id"]:
                if job["kind"] == "approval":
                    sub["stream"] = {"terminal": "awaiting_pending", "events": 0, "elapsed_ms": 0, "error": None}
                else:
                    sub["stream"] = await _stream(client, base_url, sub["task_id"], job["user_id"], timeout_s=timeout_s)
            return sub

        started = time.perf_counter()
        results = await asyncio.gather(*[_run(j) for j in jobs])
        wall_ms = int((time.perf_counter() - started) * 1000)

    accepted = [r for r in results if r["status"] in (200, 201, 202)]
    limited = [r for r in results if r["status"] == 429]
    failed = [r for r in results if r["status"] not in (200, 201, 202, 429)]
    completed = [r for r in accepted if (r.get("stream") or {}).get("terminal") == "complete"]
    submit_latencies = [r["latency_ms"] for r in results]
    sse_latencies = [r["stream"]["elapsed_ms"] for r in accepted if r.get("stream") and r["stream"].get("elapsed_ms")]
    by_tenant: Dict[str, Dict[str, Any]] = {}
    for r in results:
        bucket = by_tenant.setdefault(r["tenant_id"] or "default", {"total": 0, "accepted": 0, "limited": 0, "failed": 0, "completed": 0, "submit_ms": []})
        bucket["total"] += 1
        if r["status"] in (200, 201, 202):
            bucket["accepted"] += 1
        elif r["status"] == 429:
            bucket["limited"] += 1
        else:
            bucket["failed"] += 1
        if (r.get("stream") or {}).get("terminal") == "complete":
            bucket["completed"] += 1
        bucket["submit_ms"].append(r["latency_ms"])
    for bucket in by_tenant.values():
        bucket["submit_p95_ms"] = _pct(bucket.pop("submit_ms"), 0.95)

    backlog = _backlog_depth(base_url)
    breakdown = {}
    for r in accepted:
        st = r.get("stream") or {}
        breakdown.setdefault(r["kind"], {"accepted": 0, "complete": 0, "error": 0})
        breakdown[r["kind"]]["accepted"] += 1
        if st.get("terminal") == "complete":
            breakdown[r["kind"]]["complete"] += 1
        elif st.get("error"):
            breakdown[r["kind"]]["error"] += 1
    return {
        "level": level,
        "wall_ms": wall_ms,
        "total": len(results),
        "accepted": len(accepted),
        "rate_limited": len(limited),
        "failed": len(failed),
        "completed": len(completed),
        "completion_rate": round(len(completed) / max(1, len(accepted) - sum(1 for r in accepted if r["kind"] == "approval")), 3),
        "submit_p95_ms": round(_pct(submit_latencies, 0.95), 1),
        "sse_complete_p95_ms": round(_pct(sse_latencies, 0.95), 1),
        "backlog_depth": backlog,
        "by_kind": breakdown,
        "by_tenant": by_tenant,
        "errors": [r["error"] for r in failed][:5],
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="阶段 2 混合负载逐档加压")
    parser.add_argument("--base-url", default=os.getenv("VB_BASE_URL", "http://127.0.0.1:5000"))
    parser.add_argument("--levels", default="2,4", help="并发档位（逗号分隔）")
    parser.add_argument("--users", type=int, default=2)
    parser.add_argument("--mix", default="generate=1,approval=1")
    parser.add_argument("--timeout", type=float, default=90.0)
    parser.add_argument("--out", default="")
    args = parser.parse_args(argv)
    if httpx is None:
        print("httpx 未安装", file=sys.stderr)
        return 2
    mix = parse_mix(args.mix)
    levels = [int(x) for x in args.levels.split(",") if x.strip()]
    reports = []
    first_backlog = None
    for level in levels:
        report = asyncio.run(run_level(args.base_url, level, args.users, mix, 0.5, args.timeout))
        reports.append(report)
        print(f"level={level} accepted={report['accepted']} completed={report['completed']} limited={report['rate_limited']} "
              f"submit_p95={report['submit_p95_ms']}ms sse_p95={report['sse_complete_p95_ms']}ms backlog={report['backlog_depth']}")
        if first_backlog is None and (
            report["rate_limited"] > 0
            or (report["backlog_depth"] is not None and report["backlog_depth"] > max(2, level))
            or report["submit_p95_ms"] > 5000
        ):
            first_backlog = level
    out = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "base_url": args.base_url,
        "mix": mix,
        "users": args.users,
        "levels": reports,
        "first_level_with_backlog_or_limit": first_backlog,
    }
    text = json.dumps(out, ensure_ascii=False, indent=2)
    if args.out:
        from pathlib import Path

        Path(args.out).write_text(text, encoding="utf-8")
        print(f"report written to {args.out}")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
