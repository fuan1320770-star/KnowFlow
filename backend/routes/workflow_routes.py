"""Enterprise workflow platform API."""
from flask import Blueprint, jsonify, request

from services import enterprise_workflow

workflow_bp = Blueprint("enterprise_workflow", __name__, url_prefix="/api/workflows")


def _principal() -> dict:
    payload = request.get_json(silent=True) or {}
    roles = [item.strip() for item in request.headers.get("X-Roles", "").split(",") if item.strip()]
    return {
        "id": request.headers.get("X-User-Id") or payload.get("actor") or "anonymous",
        "department": request.headers.get("X-Department", ""),
        "roles": roles,
    }


@workflow_bp.get("/templates")
def list_templates():
    return jsonify({"success": True, "templates": enterprise_workflow.workflow_store.list_templates()})


@workflow_bp.post("/runs")
def create_run():
    payload = request.get_json(silent=True) or {}
    template_id = payload.get("template_id")
    if not template_id:
        return jsonify({"success": False, "error": "template_id is required"}), 400
    try:
        run = enterprise_workflow.workflow_store.create_run(
            template_id=template_id,
            name=payload.get("name", ""),
            input_data=payload.get("input", {}),
            created_by=_principal()["id"],
        )
    except ValueError as exc:
        return jsonify({"success": False, "error": str(exc)}), 400
    if run.get("status") == "queued":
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
    if not enterprise_workflow.workflow_store.get_run(run_id, principal):
        return jsonify({"success": False, "error": "workflow run not found"}), 404
    try:
        run = enterprise_workflow.workflow_store.approve(
            run_id=run_id,
            action=payload.get("action", ""),
            comment=payload.get("comment", ""),
            actor=principal["id"],
        )
    except KeyError as exc:
        return jsonify({"success": False, "error": str(exc).strip("'")}), 404
    except ValueError as exc:
        return jsonify({"success": False, "error": str(exc)}), 400
    return jsonify({"success": True, "run": run})


@workflow_bp.post("/runs/<run_id>/cancel")
def cancel_run(run_id: str):
    principal = _principal()
    if not enterprise_workflow.workflow_store.get_run(run_id, principal):
        return jsonify({"success": False, "error": "workflow run not found"}), 404
    try:
        run = enterprise_workflow.workflow_store.cancel(run_id, principal["id"])
    except KeyError as exc:
        return jsonify({"success": False, "error": str(exc).strip("'")}), 404
    except ValueError as exc:
        return jsonify({"success": False, "error": str(exc)}), 400
    return jsonify({"success": True, "run": run})
