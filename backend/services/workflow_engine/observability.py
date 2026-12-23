"""工作流引擎健康检查与阶段 2 观测指标（端到端监控：任务 ID 串联 Python / Temporal / 模型 / SSE）。

- `workflow_components()`：供 /health 聚合的组件探活（Temporal 不可达不阻断 API，标记 degraded）；
- `metrics_snapshot()`：对账与运行指标的即时快照（积压、待审批、终态同步延迟、事件补发、审批补投）；
- `task_trace(task_id)`：按任务 ID 聚合映射 / 结算 / 审批 / 事件 / 模型审计 / 节点审计 / 成本，
  用于从失败任务定位到对应组件（§7.3 监控）。
"""
from __future__ import annotations

import logging
import os
import time
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)


def workflow_enabled() -> bool:
    try:
        from .config import get_config

        return get_config().default_engine == "temporal"
    except Exception:
        return False


def ts_service_health(timeout: float = 2.0) -> Dict[str, Any]:
    """TS 控制面健康检查（公开 /internal/workflows/health，无需 HMAC）。"""
    from .config import get_config

    cfg = get_config()
    url = f"{cfg.ts_url}/internal/workflows/health"
    started = time.monotonic()
    try:
        import httpx

        resp = httpx.get(url, timeout=timeout)
        ok = resp.status_code == 200
        return {
            "ok": ok,
            "url": url,
            "status_code": resp.status_code,
            "latency_ms": int((time.monotonic() - started) * 1000),
            "schema_version": (resp.json() or {}).get("schema_version") if ok else None,
        }
    except Exception as exc:
        return {"ok": False, "url": url, "error": str(exc)[:200], "latency_ms": int((time.monotonic() - started) * 1000)}


def workflow_components() -> Dict[str, Any]:
    """供 /health 的 components.workflow_* 字段使用；未启用 Temporal 链路时不探活（skipped）。"""
    from .config import get_config

    cfg = get_config()
    components: Dict[str, Any] = {
        "workflow_engine": {"ok": True, "engine": cfg.default_engine, "enabled": cfg.default_engine == "temporal"},
    }
    if cfg.default_engine != "temporal":
        components["workflow_ts"] = {"ok": True, "skipped": True}
        return components
    ts = ts_service_health()
    components["workflow_ts"] = {"ok": ts.get("ok", False), **{k: v for k, v in ts.items() if k != "ok"}}
    # Temporal 服务端本身由 TS 控制面间接验证（TS 健康代表能连上 Temporal 的部署暂按总开关判定）
    return components


def _health_check_enabled() -> bool:
    return os.getenv("WORKFLOW_HEALTH_ENABLED", "true").lower() not in ("0", "false", "off")


def metrics_snapshot(store=None) -> Dict[str, Any]:
    """阶段 2 观测指标快照（写清数据来源，可直接用于告警阈值/压测报告）。"""
    from .store import WorkflowStore

    store = store or WorkflowStore()
    out: Dict[str, Any] = {"generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"), "workflow_enabled": workflow_enabled()}
    try:
        with store._scope() as conn:
            # 任务映射状态分布
            rows = conn.execute("SELECT status, COUNT(*) AS c FROM workflow_task_map GROUP BY status").fetchall()
            out["task_map_by_status"] = {str(r["status"]): int(r["c"]) for r in rows}
            # 待审批任务数（等待审批计入未完成额度）
            row = conn.execute("SELECT COUNT(*) AS c FROM workflow_task_map WHERE pending_approval_round > 0").fetchone()
            out["awaiting_approval"] = int(row["c"]) if row else 0
            # 待投递事件（补发积压）
            row = conn.execute("SELECT COUNT(*) AS c FROM workflow_pending_events WHERE status = 'pending'").fetchone()
            out["pending_events"] = int(row["c"]) if row else 0
            row = conn.execute("SELECT COALESCE(SUM(attempts), 0) AS a FROM workflow_pending_events WHERE status = 'pending'").fetchone()
            out["pending_event_attempts"] = int(row["a"]) if row else 0
            # 审批请求：未确认投递（需补投 Signal）与总数
            row = conn.execute("SELECT COUNT(*) AS c FROM workflow_approval_requests WHERE delivered = 0").fetchone()
            out["undelivered_approvals"] = int(row["c"]) if row else 0
            row = conn.execute("SELECT COUNT(*) AS c FROM workflow_approval_requests").fetchone()
            out["approval_requests"] = int(row["c"]) if row else 0
            # 终态结算：按状态计数 + 未完成配额结算
            rows = conn.execute("SELECT status, COUNT(*) AS c FROM workflow_terminal_settlements GROUP BY status").fetchall()
            out["settlements_by_status"] = {str(r["status"]): int(r["c"]) for r in rows}
            row = conn.execute("SELECT COUNT(*) AS c FROM workflow_terminal_settlements WHERE quota_settled = 0").fetchone()
            out["unsettled_quota"] = int(row["c"]) if row else 0
            # 终态同步延迟（settled_at - 映射 last_sync_at / workflow created_at）
            rows = conn.execute(
                "SELECT task_id, settled_at FROM workflow_terminal_settlements ORDER BY settled_at DESC LIMIT 200"
            ).fetchall()
            settled_ids = [r["task_id"] for r in rows]
            delayed = []
            for tid in settled_ids:
                m = conn.execute("SELECT created_at FROM workflow_task_map WHERE task_id = ?", (tid,)).fetchone()
                s = conn.execute("SELECT settled_at FROM workflow_terminal_settlements WHERE task_id = ?", (tid,)).fetchone()
                if m and s and m["created_at"] and s["settled_at"]:
                    try:
                        from datetime import datetime

                        t0 = datetime.fromisoformat(str(m["created_at"]).replace(" ", "T"))
                        t1 = datetime.fromisoformat(str(s["settled_at"]).replace(" ", "T"))
                        delayed.append(max(0.0, (t1 - t0).total_seconds()))
                    except Exception:
                        pass
            out["terminal_sync_seconds_avg"] = round(sum(delayed) / len(delayed), 3) if delayed else 0.0
            out["terminal_sync_seconds_max"] = round(max(delayed), 3) if delayed else 0.0
            out["terminal_sync_samples"] = len(delayed)
            # LLM 成本/降级统计
            rows = conn.execute(
                "SELECT COUNT(*) AS calls, COALESCE(SUM(total_tokens), 0) AS tokens, COALESCE(SUM(cost_usd), 0) AS cost, "
                "COALESCE(SUM(degraded), 0) AS degraded FROM workflow_llm_calls"
            ).fetchone()
            out["llm"] = {
                "calls": int(rows["calls"]) if rows else 0,
                "tokens": int(rows["tokens"]) if rows else 0,
                "cost_usd": round(float(rows["cost"] or 0.0), 6) if rows else 0.0,
                "degraded": int(rows["degraded"]) if rows else 0,
            }
            # 节点审计状态分布
            rows = conn.execute("SELECT status, COUNT(*) AS c FROM workflow_node_audit GROUP BY status").fetchall()
            out["node_audit_by_status"] = {str(r["status"]): int(r["c"]) for r in rows}
    except Exception as exc:
        out["error"] = str(exc)[:300]
    return out


def task_trace(task_id: str, store=None) -> Dict[str, Any]:
    """按任务 ID 聚合全链路信息（映射、结算、审批、事件、模型调用、节点审计、成本）用于故障定位。"""
    from .store import WorkflowStore

    store = store or WorkflowStore()
    trace: Dict[str, Any] = {"task_id": task_id}
    try:
        trace["map"] = store.get_map(task_id)
    except Exception:
        trace["map"] = None
    try:
        trace["settlement"] = store.get_settlement(task_id)
    except Exception:
        trace["settlement"] = None
    try:
        with store._scope() as conn:
            approvals = conn.execute(
                "SELECT * FROM workflow_approval_requests WHERE task_id = ? ORDER BY created_at ASC", (task_id,)
            ).fetchall()
        trace["approvals"] = [dict(r) for r in approvals]
    except Exception:
        trace["approvals"] = []
    try:
        trace["events"] = [
            {k: v for k, v in e.items() if k != "payload"} | {"payload_keys": sorted((e.get("payload") or {}).keys())}
            for e in store.task_events(task_id)
        ]
    except Exception:
        trace["events"] = []
    try:
        trace["llm_calls"] = store.list_llm_calls(task_id)
    except Exception:
        trace["llm_calls"] = []
    try:
        trace["node_audit"] = store.list_node_audit(task_id)
    except Exception:
        trace["node_audit"] = []
    try:
        trace["cost"] = store.cost_summary(task_id)
    except Exception:
        trace["cost"] = {}
    return trace
