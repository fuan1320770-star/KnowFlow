"""运营侧 API（阶段 3 P1，方案 §7 阶段 3）：运营查询、失败定位、取消、受控重试、灰度状态、告警、回滚核验。

鉴权：要求管理员（USER_OPS_ADMIN_ONLY 默认 true；未携带身份信息的本地开发请求按现有队列运维口径放行）。
"""
from __future__ import annotations

import logging
import os

from flask import Blueprint, jsonify, request

logger = logging.getLogger(__name__)

ops_bp = Blueprint("ops", __name__, url_prefix="/api/ops")


def _guard():
    """运营视图要求 admin；兼容本地无鉴权（未携带 X-User-Id/Authorization）放行。"""
    if os.getenv("USER_OPS_ADMIN_ONLY", "true").lower() == "false":
        return None
    try:
        from services.auth.context import current_user_context

        has_identity = bool(request.headers.get("X-User-Id") or request.headers.get("Authorization"))
        if not has_identity:
            return None
        user = current_user_context()
        if getattr(user, "is_admin", False):
            return None
        return jsonify({"success": False, "error": "需要管理员权限"}), 403
    except Exception:
        return None


def _actor():
    try:
        from services.auth.context import current_user_context

        user = current_user_context()
        return {
            "actor": user.user_id,
            "tenant_id": str(getattr(user, "tenant_id", None) or ""),
            "is_admin": bool(getattr(user, "is_admin", False)),
        }
    except Exception:
        return {"actor": "", "tenant_id": "", "is_admin": False}


@ops_bp.get("/tasks")
def list_tasks():
    guard = _guard()
    if guard is not None:
        return guard
    from services.workflow_engine.ops import list_tasks as _list

    try:
        result = _list(
            tenant_id=request.args.get("tenant_id", ""),
            workspace_id=request.args.get("workspace_id", ""),
            status=request.args.get("status", ""),
            engine=request.args.get("engine", ""),
            keyword=request.args.get("keyword", ""),
            page=int(request.args.get("page", 1)),
            page_size=int(request.args.get("page_size", 20)),
        )
        return jsonify({"success": True, **result})
    except Exception as exc:
        logger.warning("运营查询失败: %s", exc, exc_info=True)
        return jsonify({"success": False, "error": str(exc)}), 500


@ops_bp.get("/tasks/<task_id>/diagnose")
def diagnose_task(task_id: str):
    guard = _guard()
    if guard is not None:
        return guard
    from services.workflow_engine.ops import diagnose

    result = diagnose(task_id)
    return jsonify({"success": True, **result})


@ops_bp.post("/tasks/<task_id>/cancel")
def cancel_task(task_id: str):
    guard = _guard()
    if guard is not None:
        return guard
    from services.workflow_engine.ops import cancel_task as _cancel

    ctx = _actor()
    status, body = _cancel(task_id, actor=ctx["actor"], tenant_id=ctx["tenant_id"], is_admin=True)
    return jsonify(body), status


@ops_bp.post("/tasks/<task_id>/retry")
def retry_task(task_id: str):
    guard = _guard()
    if guard is not None:
        return guard
    from services.workflow_engine.ops import schedule_retry

    body = request.get_json(silent=True) or {}
    ctx = _actor()
    status, payload = schedule_retry(
        task_id,
        actor=ctx["actor"],
        tenant_id=ctx["tenant_id"],
        is_admin=True,
        engine=body.get("engine"),
    )
    return jsonify(payload), status


@ops_bp.get("/rollout")
def rollout_status():
    guard = _guard()
    if guard is not None:
        return guard
    from services.workflow_engine.rollout import describe_rollout
    from services.workflow_engine.store import WorkflowStore

    decisions = WorkflowStore().list_rollout_decisions(tenant_id=request.args.get("tenant_id") or None, limit=50)
    return jsonify({"success": True, "rollout": describe_rollout(), "recent_decisions": decisions})


@ops_bp.get("/alerts")
def alerts():
    guard = _guard()
    if guard is not None:
        return guard
    from services.workflow_engine.ops import evaluate_alerts

    return jsonify({"success": True, **evaluate_alerts()})


@ops_bp.get("/rollback/verify")
def rollback_verify():
    guard = _guard()
    if guard is not None:
        return guard
    from services.workflow_engine.ops import verify_rollback

    return jsonify({"success": True, **verify_rollback(request.args.get("task_id", ""))})
