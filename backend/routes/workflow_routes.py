"""Enterprise workflow platform API（阶段 4：企业审核流可迁至 TS Temporal 编排，保留 python 回落）。

- 创建运行：按 `ENTERPRISE_WORKFLOW_ENGINE`（或请求显式 `engine`）选择引擎；temporal 时由 TS 服务启动
  企业审核流 Workflow（稳定 workflow_id，run_id 幂等；启动结果未知时先按 run 查询再重试），并立即返回 queued；
  python 时沿用既有后台执行器（LangGraph 回落路径）。
- 审批：temporal 运行走 TS 审批 Signal（round + request_id 去重，旧轮次拒绝）；python 运行沿用本地状态机。
- 取消：temporal 运行请求 TS 取消并核对状态；python 运行沿用本地状态机。
- 权限与归属：与既有口径一致（X-User-Id/X-Department/X-Roles + 创建者/部门/管理员可见性）。
"""
from flask import Blueprint, jsonify, request

from services import enterprise_workflow
from services import enterprise_runtime

workflow_bp = Blueprint("enterprise_workflow", __name__, url_prefix="/api/workflows")


def _principal() -> dict:
    payload = request.get_json(silent=True) or {}
    roles = [item.strip() for item in request.headers.get("X-Roles", "").split(",") if item.strip()]
    return {
        "id": request.headers.get("X-User-Id") or payload.get("actor") or "anonymous",
        "department": request.headers.get("X-Department", ""),
        "roles": roles,
    }


def _is_temporal_run(run: dict) -> bool:
    return (run or {}).get("engine") == enterprise_runtime.ENGINE_TEMPORAL and bool((run or {}).get("workflow_id"))


def _ts_client():
    from services.workflow_engine.client import WorkflowTsClient

    return WorkflowTsClient()


def _start_temporal_run(client, run: dict, principal: dict) -> tuple[bool, str]:
    """交给 TS 启动企业审核流 Workflow；启动结果未知时先查询再重试（稳定 workflow_id 幂等）。"""
    from services.workflow_engine.client import WorkflowClientError

    payload = {
        "run_id": run["id"],
        "workflow_id": run["workflow_id"],
        "tenant_id": run.get("tenant_id") or "default",
        "workspace_id": run.get("workspace_id") or "",
        "user_id": run.get("created_by") or principal.get("id") or "anonymous",
        "template_id": run["template_id"],
        "name": run.get("name") or "",
        "input": run.get("input") or {},
        "approval_timeout_seconds": enterprise_runtime.approval_timeout_seconds(),
        "max_rounds": enterprise_runtime.max_revision_rounds(),
    }
    try:
        client.start_enterprise_workflow(payload)
        return True, ""
    except WorkflowClientError as exc:
        try:
            existing = client.describe_enterprise_workflow(run["workflow_id"])
            if existing and existing.get("workflow"):
                return True, ""
        except WorkflowClientError:
            pass
        try:
            client.start_enterprise_workflow(payload)
            return True, ""
        except WorkflowClientError as exc2:
            return False, str(exc2 or exc)[:300]


@workflow_bp.get("/templates")
def list_templates():
    return jsonify({"success": True, "templates": enterprise_workflow.workflow_store.list_templates()})


@workflow_bp.post("/runs")
def create_run():
    payload = request.get_json(silent=True) or {}
    template_id = payload.get("template_id")
    if not template_id:
        return jsonify({"success": False, "error": "template_id is required"}), 400
    principal = _principal()
    engine = enterprise_runtime.resolve_enterprise_engine(payload)
    try:
        run = enterprise_workflow.workflow_store.create_run(
            template_id=template_id,
            name=payload.get("name", ""),
            input_data=payload.get("input", {}),
            created_by=principal["id"],
            tenant_id=str(payload.get("tenant_id") or "default"),
            workspace_id=str(payload.get("workspace_id") or ""),
            engine=engine,
        )
    except ValueError as exc:
        return jsonify({"success": False, "error": str(exc)}), 400
    if engine == enterprise_runtime.ENGINE_TEMPORAL and run.get("status") == "queued":
        ok, err = _start_temporal_run(_ts_client(), run, principal)
        if ok:
            run = enterprise_workflow.workflow_store.get_run(run["id"], {"id": "system", "roles": ["admin"]}) or run
            run = enterprise_workflow.workflow_store.update_execution(run["id"], status="running", current_step="intake")
        else:
            run = enterprise_workflow.workflow_store.update_execution(run["id"], status="handoff_failed", current_step="failed")
            run["handoff_error"] = err
    elif run.get("status") == "queued":
        try:
            from services.enterprise_workflow_executor import dispatch_workflow
            dispatch_workflow(run["id"])
        except Exception:
            # The run remains durable and can be retried by an operator/worker.
            pass
    return jsonify({"success": True, "run": run}), 201


@workflow_bp.get("/runs")
def list_runs():
    return jsonify({"success": True, "runs": enterprise_workflow.workflow_store.list_runs(_principal())})


@workflow_bp.get("/runs/<run_id>")
def get_run(run_id: str):
    run = enterprise_workflow.workflow_store.get_run(run_id, _principal())
    if not run:
        return jsonify({"success": False, "error": "workflow run not found"}), 404
    return jsonify({"success": True, "run": run})


@workflow_bp.post("/runs/<run_id>/approval")
def review_run(run_id: str):
    payload = request.get_json(silent=True) or {}
    principal = _principal()
    run = enterprise_workflow.workflow_store.get_run(run_id, principal)
    if not run:
        return jsonify({"success": False, "error": "workflow run not found"}), 404
    action = str(payload.get("action") or "")
    if action not in ("approve", "revise", "reject"):
        return jsonify({"success": False, "error": "action must be approve, revise, or reject"}), 400
    request_id = str(payload.get("request_id") or request.headers.get("X-Request-Id") or f"req-{run_id}-{run.get('pending_approval_round') or 0}")
    if _is_temporal_run(run):
        status, body = _submit_temporal_approval(run, action, payload.get("comment", ""), principal, request_id)
        return jsonify(body), status
    try:
        updated = enterprise_workflow.workflow_store.approve(
            run_id=run_id,
            action=action,
            comment=payload.get("comment", ""),
            actor=principal["id"],
        )
    except KeyError as exc:
        return jsonify({"success": False, "error": str(exc).strip("'")}), 404
    except ValueError as exc:
        return jsonify({"success": False, "error": str(exc)}), 400
    return jsonify({"success": True, "run": updated})


def _submit_temporal_approval(run: dict, action: str, comment: str, principal: dict, request_id: str):
    from services.workflow_engine.client import WorkflowClientError

    run_id = run["id"]
    pending_round = int(run.get("pending_approval_round") or 0)
    approval = run.get("approval") or {}
    if approval.get("request_id") and str(approval.get("request_id")) == request_id:
        return 200, {"success": True, "duplicate": True, "delivered": True, "run": run, "message": "审批请求已处理（幂等）"}
    if run.get("status") in ("completed", "rejected", "cancelled", "failed"):
        return 400, {"success": False, "error": f"workflow run 已处于终态: {run.get('status')}"}
    if run.get("status") != "pending_review" or pending_round <= 0:
        return 400, {"success": False, "error": "workflow run is not awaiting review"}
    round_no = int(pending_round)
    payload = {
        "run_id": run_id,
        "round": round_no,
        "request_id": request_id,
        "action": action,
        "comment": comment or "",
        "actor": principal.get("id") or "",
    }
    try:
        _ts_client().signal_enterprise_approval(run["workflow_id"], payload)
    except WorkflowClientError as exc:
        if exc.status_code == 404:
            return 404, {"success": False, "error": "workflow not found"}
        return 503, {"success": False, "error": "审批请求已记录，但工作流服务暂不可用，请稍后重试", "retryable": True, "request_id": request_id}
    # 立即本地回写（TS 回调 apply_decision 也会幂等写回；这里让响应返回最新运行状态）
    try:
        applied = enterprise_runtime.apply_decision(
            run_id,
            tenant_id=str(run.get("tenant_id") or ""),
            round_no=round_no,
            action=action,
            comment=comment or "",
            actor=principal.get("id") or "",
            request_id=request_id,
        )
    except Exception:
        applied = {"status": ""}
    latest = enterprise_workflow.workflow_store.get_run(run_id, {"id": "system", "roles": ["admin"]}) or run
    return 202, {"success": True, "duplicate": False, "delivered": True, "round": round_no, "request_id": request_id, "run": latest, "applied": applied.get("status")}


@workflow_bp.post("/runs/<run_id>/cancel")
def cancel_run(run_id: str):
    principal = _principal()
    admin = {"id": "system", "roles": ["admin"]}
    run = enterprise_workflow.workflow_store.get_run(run_id, principal)
    if not run:
        return jsonify({"success": False, "error": "workflow run not found"}), 404
    if run.get("status") in ("completed", "rejected", "cancelled"):
        return jsonify({"success": False, "error": "workflow run cannot be cancelled"}), 400
    if _is_temporal_run(run):
        from services.workflow_engine.client import WorkflowClientError

        try:
            _ts_client().cancel_enterprise_workflow(run["workflow_id"], {"run_id": run_id, "request_id": f"cancel-{run_id}"})
        except WorkflowClientError as exc:
            if exc.status_code != 404:
                return jsonify({"success": False, "error": "取消请求暂不可达，稍后重试", "retryable": True}), 503
    try:
        result = enterprise_runtime.cancel_run(run_id, tenant_id=str(run.get("tenant_id") or ""), actor=principal["id"], detail="用户取消")
    except KeyError as exc:
        return jsonify({"success": False, "error": str(exc).strip("'")}), 404
    except ValueError as exc:
        return jsonify({"success": False, "error": str(exc)}), 400
    latest = result.get("run") or enterprise_workflow.workflow_store.get_run(run_id, admin)
    return jsonify({"success": True, "run": latest})
