"""内部接口（TS -> Python，服务间 HMAC 鉴权）：兼容 Activity 执行、进度事件接收、终态回写。

对外公开接口（/api/...）在既有路由；本蓝图只暴露 `/internal/workflow/...`，要求
`X-VB-Service: workflow-ts` 的 HMAC 签名（`services.workflow_engine.identity.verify_request`）。
"""
from __future__ import annotations

import logging

from flask import Blueprint, jsonify, request

from services.workflow_engine import compat
from services.workflow_engine import research as research_node
from services.workflow_engine import review as review_node
from services.workflow_engine.events import get_projector
from services.workflow_engine.identity import verify_request
from services.workflow_engine.llm_gateway import LlmGateway, map_error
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


def _error_status(result: dict) -> int:
    """错误契约 -> HTTP 状态码。"""
    err = result.get("error") if isinstance(result, dict) else None
    if isinstance(err, dict) and err.get("http_status"):
        return int(err["http_status"])
    return 200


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
        tenant_id=str(data.get("tenant_id") or ""),
        user_id=str(data.get("user_id") or ""),
    )
    return jsonify(result), _error_status(result)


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
        tenant_id=str(data.get("tenant_id") or ""),
        user_id=str(data.get("user_id") or ""),
    )
    return jsonify(result), _error_status(result)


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
        tenant_id=str(data.get("tenant_id") or ""),
    )
    return jsonify(result), _error_status(result)


# ── 阶段 2：剩余生成节点（调研 / 审校 / LLM 网关 / 审计与成本）──


@internal_workflow_bp.post("/compat/research")
def compat_research():
    """调研节点：检索词 → 权限受限 RAG 引用 → 摘要蒸馏（步骤幂等）。"""
    denied = _verify_or_401()
    if denied is not None:
        return denied
    data = _json_body()
    task_id = str(data.get("task_id") or "")
    if not task_id:
        return jsonify({"success": False, "error": "task_id is required"}), 400
    result = research_node.research(
        task_id=task_id,
        topic=str(data.get("topic") or ""),
        article_type=str(data.get("article_type") or "tutorial"),
        target_audience=str(data.get("target_audience") or "intermediate"),
        tenant_id=str(data.get("tenant_id") or ""),
        user_id=str(data.get("user_id") or ""),
        workspace_id=str(data.get("workspace_id") or ""),
        top_k=int(data.get("top_k") or 4),
    )
    return jsonify(result), _error_status(result)


@internal_workflow_bp.post("/compat/review")
def compat_review():
    """审校节点：客观指标 + LLM 复核（降级/解析失败时确定性兜底）。"""
    denied = _verify_or_401()
    if denied is not None:
        return denied
    data = _json_body()
    task_id = str(data.get("task_id") or "")
    if not task_id:
        return jsonify({"success": False, "error": "task_id is required"}), 400
    outline = data.get("outline") if isinstance(data.get("outline"), dict) else {}
    citations = data.get("citations") if isinstance(data.get("citations"), list) else []
    result = review_node.review(
        task_id=task_id,
        markdown=str(data.get("markdown") or ""),
        outline=outline,
        citations=citations,
        target_word_count=int(data.get("target_word_count") or 0),
        tenant_id=str(data.get("tenant_id") or ""),
        user_id=str(data.get("user_id") or ""),
        workspace_id=str(data.get("workspace_id") or ""),
    )
    return jsonify(result), _error_status(result)


@internal_workflow_bp.post("/compat/llm")
def compat_llm():
    """TS 侧模型调用统一入口（经 Python LlmGateway：ModelGuard 网关 + 审计 + 成本观测）。"""
    denied = _verify_or_401()
    if denied is not None:
        return denied
    data = _json_body()
    task_id = str(data.get("task_id") or "")
    purpose = str(data.get("purpose") or "")
    messages = data.get("messages")
    if not task_id or not purpose or not isinstance(messages, list) or not messages:
        return jsonify({"success": False, "error": "task_id, purpose and messages are required"}), 400
    ok, err_code, mapping = compat.check_task_tenant(task_id, str(data.get("tenant_id") or ""), str(data.get("user_id") or ""))
    if not ok:
        compat.record_audit(task_id, f"llm:{purpose}", status="denied", error=err_code or "")
        return jsonify(map_error(err_code or "permission_denied", "task tenant/owner mismatch")), 403
    gateway = LlmGateway(store=WorkflowStore())
    out = gateway.call(
        task_id,
        purpose=purpose,
        messages=[{"role": str(m.get("role") or "user"), "content": str(m.get("content") or "")} for m in messages if isinstance(m, dict)],
        json_mode=bool(data.get("json_mode")),
        temperature=float(data.get("temperature") if data.get("temperature") is not None else 0.7),
        model=str(data.get("model") or ""),
        timeout_s=float(data.get("timeout_s") or 120.0),
        tenant_id=str(data.get("tenant_id") or ""),
        workspace_id=str(data.get("workspace_id") or ""),
        owner_id=str(data.get("user_id") or ""),
    )
    return jsonify(out), 200


@internal_workflow_bp.post("/audit/node")
def workflow_audit_node():
    """TS 主链路节点审计上报（原子步骤：TS 侧完成的模型/工具步骤调用记录）。"""
    denied = _verify_or_401()
    if denied is not None:
        return denied
    data = _json_body()
    task_id = str(data.get("task_id") or "")
    node = str(data.get("node") or "")
    if not task_id or not node:
        return jsonify({"success": False, "error": "task_id and node are required"}), 400
    ok, err_code, mapping = compat.check_task_tenant(task_id, str(data.get("tenant_id") or ""), str(data.get("user_id") or ""))
    if not ok:
        return jsonify(map_error(err_code or "permission_denied", "task tenant/owner mismatch")), 403
    store = WorkflowStore()
    audit_id = store.record_node_audit(
        task_id, node,
        logical_step_id=str(data.get("logical_step_id") or node),
        engine=str(data.get("engine") or "ts"),
        status=str(data.get("status") or "ok"),
        attempts=int(data.get("attempts") or 1),
        duration_ms=int(data.get("duration_ms") or 0),
        tool=str(data.get("tool") or ""),
        tool_version=str(data.get("tool_version") or ""),
        args_hash=str(data.get("args_hash") or ""),
        degraded=bool(data.get("degraded")),
        error=str(data.get("error") or ""),
        payload=data.get("payload") if isinstance(data.get("payload"), dict) else {},
        tenant_id=(mapping or {}).get("tenant_id") or "",
        workspace_id=(mapping or {}).get("workspace_id") or "",
    )
    return jsonify({"success": True, "id": audit_id}), 202


@internal_workflow_bp.get("/audit/<task_id>")
def workflow_audit(task_id: str):
    """任务审计与成本汇总（模型调用、节点调用、成本；内部鉴权）。"""
    denied = _verify_or_401()
    if denied is not None:
        return denied
    store = WorkflowStore()
    return jsonify({
        "success": True,
        "task_id": task_id,
        "cost": store.cost_summary(task_id),
        "llm_calls": store.list_llm_calls(task_id),
        "node_audit": store.list_node_audit(task_id),
    }), 200


# ── 阶段 4：企业审核流（TS Workflow 的 Activity 回调）──


@internal_workflow_bp.post("/enterprise/retrieve")
def enterprise_retrieve():
    denied = _verify_or_401()
    if denied is not None:
        return denied
    from services import enterprise_runtime

    data = _json_body()
    run_id = str(data.get("run_id") or "")
    if not run_id:
        return jsonify({"success": False, "error": "run_id is required"}), 400
    result = enterprise_runtime.retrieve_for_run(
        run_id,
        tenant_id=str(data.get("tenant_id") or ""),
        topic=str(data.get("topic") or ""),
        department=str(data.get("department") or ""),
    )
    return jsonify(result), _error_status(result)


@internal_workflow_bp.post("/enterprise/draft")
def enterprise_draft():
    denied = _verify_or_401()
    if denied is not None:
        return denied
    from services import enterprise_runtime

    data = _json_body()
    run_id = str(data.get("run_id") or "")
    if not run_id:
        return jsonify({"success": False, "error": "run_id is required"}), 400
    citations = data.get("citations") if isinstance(data.get("citations"), list) else None
    result = enterprise_runtime.draft_for_run(
        run_id,
        tenant_id=str(data.get("tenant_id") or ""),
        topic=str(data.get("topic") or ""),
        evidence=str(data.get("evidence") or ""),
        round_no=int(data.get("round") or 0),
        feedback=str(data.get("feedback") or ""),
        citations=citations,
    )
    return jsonify(result), _error_status(result)


@internal_workflow_bp.post("/enterprise/quality-check")
def enterprise_quality_check():
    denied = _verify_or_401()
    if denied is not None:
        return denied
    from services import enterprise_runtime

    data = _json_body()
    run_id = str(data.get("run_id") or "")
    if not run_id:
        return jsonify({"success": False, "error": "run_id is required"}), 400
    citations = data.get("citations") if isinstance(data.get("citations"), list) else None
    result = enterprise_runtime.quality_check_for_run(
        run_id,
        tenant_id=str(data.get("tenant_id") or ""),
        draft=str(data.get("draft") or ""),
        citations=citations,
        round_no=int(data.get("round") or 0),
        revision_round=int(data.get("revision_round") or 0),
    )
    return jsonify(result), _error_status(result)


@internal_workflow_bp.post("/enterprise/awaiting")
def enterprise_awaiting():
    denied = _verify_or_401()
    if denied is not None:
        return denied
    from services import enterprise_runtime

    data = _json_body()
    run_id = str(data.get("run_id") or "")
    if not run_id:
        return jsonify({"success": False, "error": "run_id is required"}), 400
    citations = data.get("citations") if isinstance(data.get("citations"), list) else None
    result = enterprise_runtime.record_awaiting(
        run_id,
        tenant_id=str(data.get("tenant_id") or ""),
        round_no=int(data.get("round") or 0),
        revision_round=int(data.get("revision_round") or 0),
        draft=str(data.get("draft") or ""),
        citations=citations,
    )
    return jsonify(result), _error_status(result)


@internal_workflow_bp.post("/enterprise/decision")
def enterprise_decision():
    denied = _verify_or_401()
    if denied is not None:
        return denied
    from services import enterprise_runtime

    data = _json_body()
    run_id = str(data.get("run_id") or "")
    if not run_id:
        return jsonify({"success": False, "error": "run_id is required"}), 400
    result = enterprise_runtime.apply_decision(
        run_id,
        tenant_id=str(data.get("tenant_id") or ""),
        round_no=int(data.get("round") or 0),
        action=str(data.get("action") or ""),
        comment=str(data.get("comment") or ""),
        actor=str(data.get("actor") or ""),
        request_id=str(data.get("request_id") or ""),
    )
    return jsonify(result), _error_status(result)


@internal_workflow_bp.post("/enterprise/begin-revision")
def enterprise_begin_revision():
    denied = _verify_or_401()
    if denied is not None:
        return denied
    from services import enterprise_runtime

    data = _json_body()
    run_id = str(data.get("run_id") or "")
    if not run_id:
        return jsonify({"success": False, "error": "run_id is required"}), 400
    result = enterprise_runtime.begin_revision(
        run_id,
        tenant_id=str(data.get("tenant_id") or ""),
        revision_round=int(data.get("revision_round") or 0),
        comment=str(data.get("comment") or ""),
    )
    return jsonify(result), _error_status(result)


@internal_workflow_bp.post("/enterprise/fail")
def enterprise_fail():
    denied = _verify_or_401()
    if denied is not None:
        return denied
    from services import enterprise_runtime

    data = _json_body()
    run_id = str(data.get("run_id") or "")
    if not run_id:
        return jsonify({"success": False, "error": "run_id is required"}), 400
    citations = data.get("citations") if isinstance(data.get("citations"), list) else None
    result = enterprise_runtime.fail_run(
        run_id,
        tenant_id=str(data.get("tenant_id") or ""),
        error=str(data.get("error") or ""),
        detail=str(data.get("detail") or ""),
        draft=str(data.get("draft") or ""),
        citations=citations,
    )
    return jsonify(result), _error_status(result)


@internal_workflow_bp.post("/enterprise/cancel")
def enterprise_cancel():
    denied = _verify_or_401()
    if denied is not None:
        return denied
    from services import enterprise_runtime

    data = _json_body()
    run_id = str(data.get("run_id") or "")
    if not run_id:
        return jsonify({"success": False, "error": "run_id is required"}), 400
    result = enterprise_runtime.cancel_run(
        run_id,
        tenant_id=str(data.get("tenant_id") or ""),
        actor=str(data.get("actor") or "workflow"),
        detail=str(data.get("detail") or ""),
    )
    return jsonify(result), _error_status(result)


# ── 阶段 4：Stagehand 发布（账号解析 / 显式确认 / 执行 / 回执对账 / 终态回写）──


@internal_workflow_bp.post("/publish/account/resolve")
def publish_account_resolve():
    denied = _verify_or_401()
    if denied is not None:
        return denied
    from services import publish_job_service as pjs

    data = _json_body()
    result = pjs.resolve_publish_account(
        platform=str(data.get("platform") or ""),
        tenant_id=str(data.get("tenant_id") or "default"),
        workspace_id=str(data.get("workspace_id") or ""),
        user_id=str(data.get("user_id") or ""),
        account_id=str(data.get("account_id") or ""),
        job_id=str(data.get("job_id") or ""),
    )
    return jsonify(result), 200


@internal_workflow_bp.post("/publish/confirm")
def publish_confirm():
    denied = _verify_or_401()
    if denied is not None:
        return denied
    from services import publish_job_service as pjs

    data = _json_body()
    job_id = str(data.get("job_id") or "")
    request_id = str(data.get("request_id") or "")
    action = str(data.get("action") or "")
    if not job_id or not request_id or action not in ("approve", "reject"):
        return jsonify({"success": False, "error": "job_id, request_id and approve/reject action are required"}), 400
    service = pjs.PublishJobService()
    job = service.get_job(job_id)
    if not job:
        return jsonify({"recorded": False, "error": "publish job not found"}), 404
    tenant_id = str(data.get("tenant_id") or "")
    if tenant_id and str(job.get("tenant_id") or "default") != tenant_id:
        return jsonify({"recorded": False, "error": "tenant mismatch"}), 403
    try:
        inserted, updated = service.record_confirmation(
            job_id,
            round_no=int(data.get("round") or 0),
            request_id=request_id,
            action=action,
            actor=str(data.get("actor") or ""),
            comment=str(data.get("comment") or ""),
            platform=str(data.get("platform") or job.get("platform") or ""),
            account_ref=str(data.get("account_ref") or job.get("account_ref") or ""),
        )
    except KeyError:
        return jsonify({"recorded": False, "error": "publish job not found"}), 404
    except ValueError as exc:
        return jsonify({"recorded": False, "error": str(exc)}), 400
    return jsonify({"recorded": True, "duplicate": not inserted, "job_status": (updated or {}).get("status")}), 202


@internal_workflow_bp.post("/publish/execute")
def publish_execute():
    denied = _verify_or_401()
    if denied is not None:
        return denied
    from services import publish_job_service as pjs

    data = _json_body()
    result = pjs.execute_publish(dict(data))
    return jsonify(result), 200


@internal_workflow_bp.post("/publish/reconcile")
def publish_reconcile():
    denied = _verify_or_401()
    if denied is not None:
        return denied
    from services import publish_job_service as pjs

    data = _json_body()
    result = pjs.reconcile_publish(dict(data))
    return jsonify(result), 200


@internal_workflow_bp.post("/publish/outcome")
def publish_outcome():
    denied = _verify_or_401()
    if denied is not None:
        return denied
    from services import publish_job_service as pjs

    data = _json_body()
    result = pjs.record_outcome(dict(data))
    return jsonify(result), 200
