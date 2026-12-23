"""内部接口（TS -> Python，服务间 HMAC 鉴权）：兼容 Activity 执行、进度事件接收、终态回写。

对外公开接口（/api/...）在既有路由；本蓝图只暴露 `/internal/workflow/...`，要求
`X-VB-Service: workflow-ts` 的 HMAC 签名（`services.workflow_engine.identity.verify_request`）。
"""
from __future__ import annotations

import logging

from flask import Blueprint, jsonify, request

from services.workflow_engine import compat
from services.workflow_engine.events import get_projector
from services.workflow_engine.identity import verify_request
from services.workflow_engine.store import WorkflowStore
from services.workflow_engine.terminal import TerminalHandler

logger = logging.getLogger(__name__)

internal_workflow_bp = Blueprint("internal_workflow", __name__, url_prefix="/internal/workflow")


def _verify_or_401():
    body = request.get_data() or b""
    path = request.path
    if not verify_request(request.method, path, body, dict(request.headers)):
        return jsonify({"success": False, "error": "internal auth failed"}), 401
    return None


def _json_body():
    return request.get_json(silent=True) or {}


@internal_workflow_bp.post("/events")
def receive_event():
    denied = _verify_or_401()
    if denied is not None:
        return denied
    data = _json_body()
    task_id = str(data.get("task_id") or "")
    if not task_id:
        return jsonify({"success": False, "error": "task_id is required"}), 400
    result = get_projector().receive(task_id, data)
    return jsonify({"success": True, **result}), 202


@internal_workflow_bp.post("/terminal")
def receive_terminal():
    denied = _verify_or_401()
    if denied is not None:
        return denied
    data = _json_body()
    task_id = str(data.get("task_id") or "")
    status = str(data.get("status") or "")
    if not task_id or status not in ("completed", "failed", "cancelled"):
        return jsonify({"success": False, "error": "task_id and valid status are required"}), 400
    store = WorkflowStore()
    outcome = TerminalHandler(store=store).settle(
        task_id,
        status,
        result_ref=data.get("result_ref") or None,
        result_payload=data.get("result_payload") or None,
        error=str(data.get("error") or ""),
        detail=str(data.get("detail") or ""),
        output_word_count=data.get("output_word_count"),
        stage=("done" if status == "completed" else status),
        source="internal",
    )
    return jsonify({"success": True, **outcome}), 200


@internal_workflow_bp.post("/rag/retrieve")
def rag_retrieve():
    denied = _verify_or_401()
    if denied is not None:
        return denied
    data = _json_body()
    task_id = str(data.get("task_id") or "")
    if not task_id:
        return jsonify({"success": False, "error": "task_id is required"}), 400
    result = compat.rag_retrieve(
        task_id=task_id,
        tenant_id=str(data.get("tenant_id") or "default"),
        user_id=str(data.get("user_id") or ""),
        query=str(data.get("query") or ""),
        top_k=int(data.get("top_k") or 6),
        workspace_id=str(data.get("workspace_id") or ""),
    )
    return jsonify(result), 200


@internal_workflow_bp.post("/compat/plan-outline")
def compat_plan_outline():
    denied = _verify_or_401()
    if denied is not None:
        return denied
    data = _json_body()
    task_id = str(data.get("task_id") or "")
    if not task_id:
        return jsonify({"success": False, "error": "task_id is required"}), 400
    result = compat.plan_outline(
        task_id=task_id,
        topic=str(data.get("topic") or ""),
        article_type=str(data.get("article_type") or "tutorial"),
        target_length=str(data.get("target_length") or "medium"),
    )
    return jsonify(result), 200


@internal_workflow_bp.post("/compat/write-section")
def compat_write_section():
    denied = _verify_or_401()
    if denied is not None:
        return denied
    data = _json_body()
    task_id = str(data.get("task_id") or "")
    if not task_id:
        return jsonify({"success": False, "error": "task_id is required"}), 400
    result = compat.write_section(
        task_id=task_id,
        section_id=str(data.get("section_id") or "s1"),
        title=str(data.get("title") or ""),
        outline=str(data.get("outline") or ""),
        citations=str(data.get("citations") or ""),
        topic=str(data.get("topic") or ""),
        article_type=str(data.get("article_type") or "tutorial"),
    )
    return jsonify(result), 200


@internal_workflow_bp.post("/compat/assemble")
def compat_assemble():
    denied = _verify_or_401()
    if denied is not None:
        return denied
    data = _json_body()
    task_id = str(data.get("task_id") or "")
    if not task_id:
        return jsonify({"success": False, "error": "task_id is required"}), 400
    result = compat.assemble(
        task_id=task_id,
        result=dict(data.get("result") or {}),
        user_id=str(data.get("user_id") or ""),
        topic=str(data.get("topic") or ""),
    )
    return jsonify(result), 200
