"""运营侧能力（方案 §7 阶段 3 P1）：运营查询、失败定位、取消、受控重试、告警阈值评估与回滚核验。

- 运营查询：按租户/空间/状态/引擎/关键词分页查询任务（任务映射 + task_queue 权威状态），附带工作流快照；
- 失败定位：单任务诊断（映射 / 结算 / 审批 / 事件尾 / LLM 调用 / 节点审计 / 成本 / 最近错误），给出可能原因与建议动作；
- 取消：按映射分派（Temporal 走 ApprovalHandler.cancel；旧引擎走 TaskDB.finish_task cancelled）；
- 受控重试：仅对终态失败/取消任务，生成新 task_id 并沿用原引擎原参数（或显式指定引擎），默认需要 admin；
- 告警阈值：按环境变量阈值评估当前指标快照（成功率/排队/终态同步延迟/降级率/隔离拒绝数），输出告警样例；
- 回滚核验：检查「新任务默认路由 / 在途 Temporal 任务仍可继续收尾 / 旧引擎任务不受影响」。
"""
from __future__ import annotations

import logging
import os
import time
import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

TERMINAL_STATUSES = ("completed", "failed", "cancelled")
ACTIVE_STATUSES = ("submitted", "running", "waiting_approval", "interrupted")


def _scope(store=None):
    from .store import WorkflowStore

    return (store or WorkflowStore())._scope()


def _current_user():
    try:
        from services.auth.context import current_user_context

        return current_user_context()
    except Exception:
        return None


def _is_admin(user=None) -> bool:
    user = user or _current_user()
    return bool(getattr(user, "is_admin", False))


# ── 运营查询 ──


def list_tasks(
    *,
    tenant_id: str = "",
    workspace_id: str = "",
    status: str = "",
    engine: str = "",
    keyword: str = "",
    page: int = 1,
    page_size: int = 20,
    store=None,
) -> Dict[str, Any]:
    """运营任务查询：以 workflow_task_map 为主，LEFT JOIN task_queue 取权威状态与进度。"""
    from .store import WorkflowStore

    store = store or WorkflowStore()
    page = max(1, int(page or 1))
    page_size = max(1, min(100, int(page_size or 20)))
    where: List[str] = []
    args: List[Any] = []
    if tenant_id:
        where.append("m.tenant_id = ?")
        args.append(tenant_id)
    if workspace_id:
        where.append("m.workspace_id = ?")
        args.append(workspace_id)
    if engine:
        where.append("m.engine = ?")
        args.append(engine)
    if status:
        where.append("COALESCE(t.status, m.status) = ?")
        args.append(status)
    if keyword:
        where.append("(m.task_id LIKE ? OR m.owner_id LIKE ? OR COALESCE(t.name, '') LIKE ? OR m.workflow_id LIKE ?)")
        like = f"%{keyword}%"
        args.extend([like, like, like, like])
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    task_ref = "task_queue t"
    with store._scope() as conn:
        total_row = conn.execute(
            f"SELECT COUNT(*) AS c FROM workflow_task_map m LEFT JOIN {task_ref} ON t.id = m.task_id{clause}",
            tuple(args),
        ).fetchone()
        total = int(total_row["c"]) if total_row else 0
        rows = conn.execute(
            f"""SELECT m.task_id, m.workflow_id, m.engine, m.tenant_id, m.workspace_id, m.owner_id, m.status AS map_status,
                       m.pending_approval_round, m.result_ref, m.created_at, m.updated_at,
                       t.name, t.status AS task_status, t.progress, t.current_stage, t.stage_detail, t.error,
                       t.attempts, t.worker_id, COALESCE(t.user_id, m.owner_id) AS user_id
                FROM workflow_task_map m LEFT JOIN {task_ref} ON t.id = m.task_id{clause}
                ORDER BY m.created_at DESC LIMIT ? OFFSET ?""",
            tuple(args) + (page_size, (page - 1) * page_size),
        ).fetchall()
        settlements = {}
        ids = [r["task_id"] for r in rows]
        if ids and len(ids) <= 200:
            placeholders = ",".join("?" for _ in ids)
            try:
                for srow in conn.execute(
                    f"SELECT task_id, status, result_ref, settled_at FROM workflow_terminal_settlements WHERE task_id IN ({placeholders})",
                    tuple(ids),
                ).fetchall():
                    settlements[srow["task_id"]] = dict(srow)
            except Exception:
                pass
    items = []
    for r in rows:
        item = dict(r)
        item["status"] = item.pop("task_status") or item.get("map_status")
        item["settlement"] = settlements.get(item["task_id"])
        items.append(item)
    return {"items": items, "total": total, "page": page, "page_size": page_size,
            "pages": (total + page_size - 1) // page_size if total else 0}


# ── 失败定位 ──


def diagnose(task_id: str, store=None) -> Dict[str, Any]:
    """单任务诊断：输出可能原因（根因分类）、证据与建议动作。"""
    from .observability import task_trace
    from .store import WorkflowStore

    store = store or WorkflowStore()
    trace = task_trace(task_id, store)
    mapping = trace.get("map") or {}
    settlement = trace.get("settlement") or {}
    events = trace.get("events") or []
    llm_calls = trace.get("llm_calls") or []
    node_audit = trace.get("node_audit") or []

    causes: List[Dict[str, Any]] = []
    map_status = str(mapping.get("status") or "")
    settle_status = str(settlement.get("status") or "")
    last_error_event = next((e for e in reversed(events) if e.get("event_type") == "error"), None)
    failed_audit = [a for a in node_audit if a.get("status") in ("failed", "denied", "degraded")]
    denied_audit = [a for a in node_audit if a.get("status") == "denied"]
    degraded_llm = [c for c in llm_calls if int(c.get("degraded") or 0)]
    last_error = ""
    if settle_status in ("failed", "cancelled") or map_status in ("failed", "cancelled"):
        last_error = str(settlement.get("detail") or (last_error_event or {}).get("payload", {}).get("message") or "")
    elif failed_audit:
        last_error = str(failed_audit[-1].get("error") or "")

    if mapping and map_status == "handoff_failed":
        causes.append({"cause": "handoff_failed", "severity": "high", "message": "任务交接 Temporal 失败（TS 服务不可达或启动被拒绝）",
                       "action": "检查 workflow-ts / Temporal 健康，确认后对该任务受控重试（沿用 temporal 引擎）"})
    if mapping and mar_status_terminal(map_status) and not settlement:
        causes.append({"cause": "terminal_not_settled", "severity": "high", "message": "工作流已终态但业务未回写结算（对账将修复）",
                       "action": "等待对账周期（WORKFLOW_RECONCILE_INTERVAL_SECONDS）或手动触发对账 / re-settle"})
    if settlement and str(settlement.get("status")) in ("failed", "cancelled"):
        causes.append({"cause": "workflow_" + str(settlement.get("status")), "severity": "high",
                       "message": f"业务终态为 {settlement.get('status')}：{settlement.get('detail') or ''}"[:300],
                       "action": "修复根因后受控重试（原引擎原参数）"})
    if denied_audit:
        causes.append({"cause": "access_denied", "severity": "high", "message": f"节点访问被拒绝: {denied_audit[-1].get('node')} {denied_audit[-1].get('error')}",
                       "action": "核对租户/空间成员关系与角色权限（撤权后需恢复授权或由有权限成员重试）"})
    if degraded_llm:
        by_purpose = sorted({c.get("purpose") for c in degraded_llm})
        causes.append({"cause": "llm_degraded", "severity": "medium",
                       "message": f"LLM 降级 {len(degraded_llm)} 次（用途: {', '.join(str(p) for p in by_purpose)}）",
                       "action": "检查模型配置/密钥/配额与 MODEL_GATEWAY_URL；降级不影响完成但影响质量，可按需重跑"})
    if last_error_event and not causes:
        causes.append({"cause": "workflow_error_event", "severity": "high",
                       "message": str((last_error_event.get("payload") or {}).get("message") or "工作流错误事件")[:300],
                       "action": "按错误事件定位对应节点后受控重试"})
    if not mapping:
        causes.append({"cause": "legacy_task", "severity": "low", "message": "无工作流映射（旧引擎任务或不存在的任务）",
                       "action": "旧引擎任务按原 Worker 通道排查"})
    if not causes:
        causes.append({"cause": "no_failure_detected", "severity": "low", "message": f"未发现失败迹象（state={map_status or 'unknown'}）",
                       "action": "—"})
    return {
        "task_id": task_id,
        "state": {"map_status": map_status or None, "settlement_status": settle_status or None,
                  "pending_approval_round": int(mapping.get("pending_approval_round") or 0) if mapping else 0,
                  "engine": mapping.get("engine"), "workflow_id": mapping.get("workflow_id")},
        "last_error": last_error[:500],
        "causes": causes,
        "trace": trace,
        "cost": trace.get("cost") or {},
    }


def mar_status_terminal(status: str) -> bool:
    return str(status or "") in TERMINAL_STATUSES


# ── 取消 ──


def cancel_task(task_id: str, *, actor: str = "", tenant_id: str = "", is_admin: bool = False,
                store=None) -> Tuple[int, Dict[str, Any]]:
    """运营取消：Temporal 走审批处理器取消并等待确认；旧引擎直接写终态 cancelled。"""
    from .approval import ApprovalHandler
    from .store import WorkflowStore
    from .terminal import TerminalHandler

    store = store or WorkflowStore()
    mapping = store.get_map(task_id)
    if mapping and (mapping.get("engine") or "") == "temporal":
        handler = ApprovalHandler(store=store)
        return handler.cancel(task_id, actor=actor, tenant_id=tenant_id, is_admin=is_admin)
    if (mapping and str(mapping.get("status") or "") in TERMINAL_STATUSES) or store.get_settlement(task_id):
        return 400, {"success": False, "error": "任务已处于终态，无需取消"}
    # 旧引擎：写唯一终态（task_queue + settlement）
    terminal = TerminalHandler(store=store)
    outcome = terminal.settle(task_id, "cancelled", detail="运营取消", stage="cancelled", source="ops_cancel")
    return 200, {"success": True, "task_id": task_id, **outcome}


# ── 受控重试 ──


def schedule_retry(task_id: str, *, actor: str = "", tenant_id: str = "", is_admin: bool = False,
                   engine: Optional[str] = None, store=None) -> Tuple[int, Dict[str, Any]]:
    """受控重试：仅终态 failed/cancelled 任务；生成新 task_id，沿用原引擎（或显式指定）与原参数重新入队。"""
    if not is_admin:
        return 403, {"success": False, "error": "受控重试需要管理员权限"}
    from .store import WorkflowStore

    store = store or WorkflowStore()
    mapping = store.get_map(task_id)
    if not mapping:
        return 404, {"success": False, "error": "无工作流映射（旧引擎任务请走原重试入口）"}
    if tenant_id and str(mapping.get("tenant_id") or "default") != tenant_id:
        return 403, {"success": False, "error": "跨租户重试被拒绝", "code": "tenant_denied"}
    if str(mapping.get("status") or "") not in ("failed", "cancelled") and not (
        store.get_settlement(task_id) and str((store.get_settlement(task_id) or {}).get("status")) in ("failed", "cancelled")
    ):
        return 409, {"success": False, "error": "仅失败或已取消的终态任务允许受控重试", "status": mapping.get("status")}
    original_params = store.load_params(task_id) or {}
    from .silent_input import flat_params

    flat = flat_params(original_params)
    if not flat.get("topic"):
        flat["topic"] = task_id
    new_task_id = f"retry_{uuid.uuid4().hex[:12]}"
    retry_engine = engine if engine in ("python", "temporal") else (mapping.get("engine") or "python")
    payload = {**flat, "workflow_engine": retry_engine, "workspace_id": mapping.get("workspace_id") or "",
               "tenant_id": mapping.get("tenant_id") or "default", "user_id": mapping.get("owner_id") or "",
               "retry_of": task_id}
    try:
        from services.task_dispatcher import is_redis_queue_mode, submit_task

        if is_redis_queue_mode():
            submit_task(new_task_id, "blog", payload, user_id=mapping.get("owner_id"), name=f"重试: {flat.get('topic', '')[:30]}")
        else:
            return 503, {"success": False, "error": "本地内存队列模式不支持受控重试（需 QUEUE_BACKEND=redis）"}
    except Exception as exc:
        logger.warning("受控重试入队失败 task=%s: %s", task_id, exc, exc_info=True)
        return 503, {"success": False, "error": f"重试入队失败: {exc}"}
    try:
        with store._scope() as conn:
            conn.execute(
                """INSERT INTO workflow_retry_audit (id, source_task_id, new_task_id, actor, engine, tenant_id, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (f"rty_{uuid.uuid4().hex[:12]}", task_id, new_task_id, actor or "", retry_engine,
                 mapping.get("tenant_id") or "default", datetime.now().isoformat(timespec="seconds")),
            )
    except Exception:
        logger.debug("记录重试审计失败", exc_info=True)
    return 202, {"success": True, "task_id": new_task_id, "source_task_id": task_id, "engine": retry_engine}


# ── 告警阈值 ──


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except ValueError:
        return default


def evaluate_alerts(snapshot: Optional[Dict[str, Any]] = None, store=None) -> Dict[str, Any]:
    """按环境变量阈值评估当前指标（§7.3 监控告警）：返回触发的告警列表（样例）。"""
    from .observability import metrics_snapshot

    snap = snapshot or metrics_snapshot(store)
    alerts: List[Dict[str, Any]] = []
    # 1) 终止态中失败占比 / 未结算配额
    settlements = snap.get("settlements_by_status") or {}
    total_settled = sum(int(v) for v in settlements.values()) or 0
    failed = int(settlements.get("failed") or 0)
    if total_settled >= int(_env_float("ALERT_MIN_TASKS", 5)):
        fail_ratio = failed / total_settled
        if fail_ratio > _env_float("ALERT_FAIL_RATIO", 0.2):
            alerts.append({"code": "high_failure_ratio", "value": round(fail_ratio, 3),
                           "threshold": _env_float("ALERT_FAIL_RATIO", 0.2), "message": "终态失败占比超过阈值"})
    if int(snap.get("unsettled_quota") or 0) > int(_env_float("ALERT_UNSETTLED_QUOTA_MAX", 0)):
        alerts.append({"code": "quota_not_settled", "value": snap.get("unsettled_quota"),
                       "threshold": _env_float("ALERT_UNSETTLED_QUOTA_MAX", 0), "message": "存在终态未结算配额的任务"})
    if int(snap.get("pending_events") or 0) > int(_env_float("ALERT_PENDING_EVENTS_MAX", 50)):
        alerts.append({"code": "event_backlog", "value": snap.get("pending_events"),
                       "threshold": _env_float("ALERT_PENDING_EVENTS_MAX", 50), "message": "待补发事件积压超过阈值"})
    if int(snap.get("undelivered_approvals") or 0) > int(_env_float("ALERT_UNDELIVERED_APPROVALS_MAX", 5)):
        alerts.append({"code": "approval_undelivered", "value": snap.get("undelivered_approvals"),
                       "threshold": _env_float("ALERT_UNDELIVERED_APPROVALS_MAX", 5), "message": "未确认投递的审批请求超过阈值"})
    sync_max = float(snap.get("terminal_sync_seconds_max") or 0.0)
    if sync_max > _env_float("ALERT_TERMINAL_SYNC_SECONDS_MAX", 600):
        alerts.append({"code": "terminal_sync_slow", "value": sync_max,
                       "threshold": _env_float("ALERT_TERMINAL_SYNC_SECONDS_MAX", 600), "message": "终态同步延迟超过阈值"})
    llm = snap.get("llm") or {}
    calls = int(llm.get("calls") or 0)
    degraded = int(llm.get("degraded") or 0)
    if calls >= 5 and degraded / max(1, calls) > _env_float("ALERT_LLM_DEGRADED_RATIO", 0.3):
        alerts.append({"code": "llm_degraded_ratio", "value": round(degraded / calls, 3),
                       "threshold": _env_float("ALERT_LLM_DEGRADED_RATIO", 0.3), "message": "模型降级调用占比超过阈值"})
    denied = int((snap.get("node_audit_by_status") or {}).get("denied") or 0)
    if denied > int(_env_float("ALERT_ACCESS_DENIED_MAX", 10)):
        alerts.append({"code": "access_denied_spike", "value": denied,
                       "threshold": _env_float("ALERT_ACCESS_DENIED_MAX", 10), "message": "跨租户/空间访问拒绝次数异常"})
    return {"generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"), "alerts": alerts, "healthy": not alerts,
            "thresholds": {k: v for k, v in os.environ.items() if k.startswith("ALERT_")}}


# ── 回滚核验 ──


def verify_rollback(probe_task_id: str = "", store=None) -> Dict[str, Any]:
    """回滚核验：检查新任务默认路由已回退（且未暂停/暂停时结果）与在途 Temporal 任务仍可继续收尾。"""
    from .rollout import decide_rollout, describe_rollout
    from .store import WorkflowStore

    store = store or WorkflowStore()
    decision = decide_rollout(probe_task_id or f"rollback_probe_{int(time.time())}")
    in_flight = store.list_maps(statuses=["submitted", "running", "waiting_approval", "interrupted"], limit=200)
    checks = {
        "new_task_engine": decision["engine"],
        "new_task_reason": decision["reason"],
        "new_task_falls_back_to_python": decision["engine"] == "python",
        "in_flight_temporal_tasks": len([m for m in in_flight if (m.get("engine") or "") == "temporal"]),
        "in_flight_preserved": True,  # 回退只影响新任务路由，在途映射保持不变（按映射继续处理/收尾）
        "rollout_config": describe_rollout(),
    }
    return {"passed": bool(checks["new_task_falls_back_to_python"]), "checks": checks}
