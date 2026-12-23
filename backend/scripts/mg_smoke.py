"""
ModelGuard 插件端到端冒烟脚本（阶段 F，§2.11 验收 12）。

对一个正在运行的 ModelGuard 实例，模拟 vibe-blog 插件启用（gateway 模式）后一个
任务 `vb_<task_id>` 的完整链路：
  1. 通过网关 /v1/chat/completions 发一次模型请求（带 X-ModelGuard-Session 等头）；
  2. ToolGate CHECK + 执行回执上报；
  3. 审计事件 agent.task_completed；
  4. GET /api/audit/sessions/vb_<task_id> 断言 traces / tool_decisions / tool_executions / events 可见。

用法：
    python scripts/mg_smoke.py --base-url http://127.0.0.1:8000 --key-file backend/data/gateway_key.txt
    MODELGUARD_BASE_URL=http://127.0.0.1:8000 MODELGUARD_API_KEY=mg_xxx python scripts/mg_smoke.py

需要 redis / 真实服务时可配 `REDIS_URL`；本脚本只用 HTTP，不依赖 Redis/MySQL。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import uuid
import urllib.error
import urllib.request

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)


def _get(url: str, key: str, timeout: float = 10.0):
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {key}"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def _post(url: str, payload: dict, key: str, timeout: float = 30.0, extra_headers=None):
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {key}"}
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        raise RuntimeError(f"HTTP {exc.code} {url}: {body[:300]}") from exc


def run(base_url: str, api_key: str, model: str = "mock-orion-large", task_id: str = None) -> int:
    from integrations.modelguard import ModelGuardConfig, ModelGuardPlugin, reset_task_context, session_id_for, set_task_context

    base_url = base_url.rstrip("/")
    task_id = task_id or f"smoke_{uuid.uuid4().hex[:8]}"
    session_id = session_id_for(task_id)
    cfg = ModelGuardConfig(
        enabled=True,
        mode="gateway",
        base_url=base_url,
        api_key=api_key,
        tool_gate_mode="observe",
        audit_events=True,
        timeout_seconds=10.0,
        fail_open=False,
    )
    plugin = ModelGuardPlugin(cfg)
    checks = []

    def check(cond, msg):
        if not cond:
            raise AssertionError(msg)
        checks.append(msg)
        print(f"  ok  {msg}")

    tokens = set_task_context(task_id, "smoke-user")
    try:
        # 1) 网关模型调用（使用插件构建的带动态 header 钩子的 httpx client）
        client = plugin.build_http_client(timeout=60.0)
        resp = client.post(
            f"{cfg.gateway_base_url}/chat/completions",
            headers=cfg.auth_headers(),
            json={"model": model, "messages": [{"role": "user", "content": "hello smoke"}]},
        )
        check(resp.status_code == 200, f"gateway chat returns 200 (session={session_id})")
        trace_id = resp.headers.get("x-modelguard-trace-id", "")
        check(trace_id.startswith("trc_"), "response carries X-ModelGuard-Trace-Id")

        # 2) ToolGate check（observe）+ executions 回执
        decision = plugin.before_tool_call(
            "search:zhipu", {"query": "smoke", "max_results": 3}, node="researcher", task_id=task_id, step="researcher.search",
        )
        check(decision.decision_id is not None, f"tool-gate check returns decision_id ({decision.decision})")
        receipt = plugin.after_tool_call(
            "search:zhipu", {"query": "smoke", "max_results": 3},
            result={"results": [{"url": "https://example.com"}]}, status="succeeded",
            task_id=task_id, node="researcher", step="researcher.search", decision=decision,
            latency_ms=12,
        )
        check(receipt is not None, "tool-gate execution receipt accepted")

        # 3) 审计事件
        ev = plugin.emit_event(
            task_id, "agent.task_completed", {"topic": "smoke", "word_count": 123, "duration_ms": 45},
            status="ok",
        )
        check(ev is not None and ev.get("ingested") == 1, "audit event ingested")
    finally:
        reset_task_context(tokens)
        plugin.close()

    # 4) 会话可见性断言
    status, session = _get(f"{base_url}/api/audit/sessions/{session_id}", api_key)
    check(status == 200, f"GET /api/audit/sessions/{session_id} returns 200")
    traces = session.get("traces") or []
    check(len(traces) >= 1, f"session has {len(traces)} gateway trace(s)")
    check(all(t.get("source") == "gateway" for t in traces), "all traces have source=gateway")
    check(all(t.get("session_id") == session_id for t in traces), "all traces carry session_id")
    decisions = session.get("tool_decisions") or []
    check(len(decisions) >= 1, f"session has {len(decisions)} tool decision(s)")
    check(decisions[0].get("session_id") == session_id, "tool decision carries session_id")
    executions = session.get("tool_executions") or []
    check(len(executions) >= 1, f"session has {len(executions)} tool execution(s)")
    events = session.get("events") or []
    types = {e.get("type") for e in events}
    check("agent.task_completed" in types, "session has agent.task_completed audit event")
    print(f"\nSMOKE PASS: session={session_id} traces={len(traces)} decisions={len(decisions)} "
          f"executions={len(executions)} events={len(events)} checks={len(checks)}")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="ModelGuard 插件冒烟")
    parser.add_argument("--base-url", default=os.getenv("MODELGUARD_BASE_URL", "http://127.0.0.1:8000"))
    parser.add_argument("--key-file", default=os.getenv("MODELGUARD_KEY_FILE", ""))
    parser.add_argument("--api-key", default=os.getenv("MODELGUARD_API_KEY", ""))
    parser.add_argument("--model", default=os.getenv("MODELGUARD_SMOKE_MODEL", "mock-orion-large"))
    parser.add_argument("--task-id", default=None)
    args = parser.parse_args(argv)

    key = args.api_key
    if not key and args.key_file and os.path.exists(args.key_file):
        with open(args.key_file, encoding="utf-8") as fh:
            key = fh.read().strip()
    if not key:
        print("缺少 ModelGuard API key：用 --key-file 或 --api-key / MODELGUARD_API_KEY", file=sys.stderr)
        return 2
    try:
        return run(args.base_url, key, model=args.model, task_id=args.task_id)
    except Exception as exc:
        print(f"SMOKE FAIL: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
