"""Knowledge source Connector management API with multi-user tenant/owner isolation."""
import os
from flask import Blueprint, current_app, jsonify, request

from services.connectors import connector_registry

connector_bp = Blueprint("connectors", __name__, url_prefix="/api/connectors")


def _connector_principal() -> dict:
    auth_user = None
    try:
        from services.auth.context import current_user_context
        auth_user = current_user_context()
    except Exception:
        auth_user = None

    header_user_id = (request.headers.get("X-User-Id") or "").strip()
    if header_user_id:
        owner_id = header_user_id
    elif auth_user and getattr(auth_user, "authenticated", False) and auth_user.user_id:
        owner_id = auth_user.user_id
    else:
        owner_id = "anonymous"

    header_tenant_id = (request.headers.get("X-Tenant-Id") or "").strip()
    if header_tenant_id:
        tenant_id = header_tenant_id
    elif auth_user and getattr(auth_user, "workspace_id", None):
        tenant_id = auth_user.workspace_id
    else:
        tenant_id = "default"

    raw_roles = [v.strip() for v in request.headers.get("X-Role-Ids", "").split(",") if v.strip()]
    is_admin = bool(
        (auth_user and getattr(auth_user, "is_admin", False))
        or "admin" in raw_roles
    )
    return {
        "tenant_id": tenant_id,
        "owner_id": owner_id,
        "is_admin": is_admin,
    }


def _can_access_owned_record(record: dict, principal: dict) -> bool:
    if not record:
        return False
    if principal.get("is_admin"):
        return True
    owner_id = principal.get("owner_id", "anonymous")
    if owner_id == "anonymous":
        return True
    rec_tenant = record.get("tenant_id") or "default"
    if rec_tenant != principal.get("tenant_id", "default"):
        return False
    rec_owner = record.get("owner_id") or "anonymous"
    return rec_owner == owner_id


@connector_bp.get("")
def list_connectors():
    from services.database_service import get_db_service
    principal = _connector_principal()
    records = get_db_service().list_sync_records(
        tenant_id=principal["tenant_id"],
        owner_id=principal["owner_id"],
        is_admin=principal["is_admin"],
    )
    return jsonify({"success": True, "connectors": connector_registry.list_connectors(), "sync_records": records})


@connector_bp.post("/<connector_id>/sync")
def sync_connector(connector_id: str):
    payload = request.get_json(silent=True) or {}
    principal = _connector_principal()
    payload.setdefault("tenant_id", principal["tenant_id"])
    payload.setdefault("owner_id", principal["owner_id"])
    if payload.pop('async', False):
        from services.connector_sync_job_service import get_connector_sync_job_service
        job = get_connector_sync_job_service().submit(connector_id, payload, current_app._get_current_object())
        return jsonify({"success": True, "job": job}), 202
    try:
        result = connector_registry.sync(connector_id, payload, current_app._get_current_object())
    except NotImplementedError as exc:
        return jsonify({"success": False, "error": str(exc), "status": "needs_setup"}), 501
    except RuntimeError as exc:
        return jsonify({"success": False, "error": str(exc), "status": "needs_setup"}), 503
    except ValueError as exc:
        return jsonify({"success": False, "error": str(exc)}), 400
    return jsonify({"success": True, "result": result}), 202


@connector_bp.get('/jobs')
def list_sync_jobs():
    from services.database_service import get_db_service
    principal = _connector_principal()
    jobs = get_db_service().list_sync_jobs(
        tenant_id=principal["tenant_id"],
        owner_id=principal["owner_id"],
        is_admin=principal["is_admin"],
    )
    return jsonify({"success": True, "jobs": jobs})


@connector_bp.get('/schedules')
def list_sync_schedules():
    from services.database_service import get_db_service
    principal = _connector_principal()
    schedules = get_db_service().list_sync_schedules(
        tenant_id=principal["tenant_id"],
        owner_id=principal["owner_id"],
        is_admin=principal["is_admin"],
    )
    return jsonify({"success": True, "schedules": schedules})


@connector_bp.get('/dead-letters')
def list_sync_dead_letters():
    from services.database_service import get_db_service
    principal = _connector_principal()
    dead_letters = get_db_service().list_sync_dead_letters(
        tenant_id=principal["tenant_id"],
        owner_id=principal["owner_id"],
        is_admin=principal["is_admin"],
    )
    return jsonify({"success": True, "dead_letters": dead_letters})


@connector_bp.post('/<connector_id>/schedules')
def create_sync_schedule(connector_id: str):
    from services.database_service import get_db_service
    payload = request.get_json(silent=True) or {}
    principal = _connector_principal()
    payload.setdefault("tenant_id", principal["tenant_id"])
    payload.setdefault("owner_id", principal["owner_id"])
    interval_seconds = payload.pop('interval_seconds', 300)
    if connector_id not in {item['id'] for item in connector_registry.list_connectors()}:
        return jsonify({'success': False, 'error': 'unknown connector'}), 404
    schedule = get_db_service().create_sync_schedule(
        connector_id,
        payload,
        interval_seconds,
        tenant_id=principal["tenant_id"],
        owner_id=principal["owner_id"],
    )
    return jsonify({'success': True, 'schedule': schedule}), 201


@connector_bp.post('/schedules/<schedule_id>/<action>')
def update_sync_schedule(schedule_id: str, action: str):
    from services.database_service import get_db_service
    if action not in {'pause', 'resume'}:
        return jsonify({'success': False, 'error': 'action must be pause or resume'}), 400
    db = get_db_service()
    schedule = db.get_sync_schedule(schedule_id)
    if not schedule:
        return jsonify({'success': False, 'error': 'schedule not found'}), 404
    if not _can_access_owned_record(schedule, _connector_principal()):
        return jsonify({'success': False, 'error': 'forbidden'}), 403
    db.set_sync_schedule_enabled(schedule_id, action == 'resume')
    return jsonify({'success': True, 'schedule': db.get_sync_schedule(schedule_id)})


@connector_bp.get('/jobs/<job_id>')
def get_sync_job(job_id: str):
    from services.database_service import get_db_service
    job = get_db_service().get_sync_job(job_id)
    if not job:
        return jsonify({"success": False, "error": "job not found"}), 404
    if not _can_access_owned_record(job, _connector_principal()):
        return jsonify({"success": False, "error": "forbidden"}), 403
    return jsonify({"success": True, "job": job})


@connector_bp.post('/jobs/<job_id>/retry')
def retry_sync_job(job_id: str):
    from services.database_service import get_db_service
    from services.connector_sync_job_service import get_connector_sync_job_service
    existing = get_db_service().get_sync_job(job_id)
    if not existing:
        return jsonify({"success": False, "error": "job not found or running"}), 409
    if not _can_access_owned_record(existing, _connector_principal()):
        return jsonify({"success": False, "error": "forbidden"}), 403
    job = get_connector_sync_job_service().retry(job_id, current_app._get_current_object())
    if not job:
        return jsonify({"success": False, "error": "job not found or running"}), 409
    return jsonify({"success": True, "job": job}), 202


@connector_bp.post('/feishu/webhook')
def feishu_webhook():
    """Queue a revision-aware Feishu sync from an external document-change event."""
    expected_token = current_app.config.get('FEISHU_CONNECTOR_WEBHOOK_TOKEN') or os.getenv('FEISHU_CONNECTOR_WEBHOOK_TOKEN', '')
    if expected_token and request.headers.get('X-Feishu-Connector-Token') != expected_token:
        return jsonify({'success': False, 'error': 'invalid webhook token'}), 401
    body = request.get_json(silent=True) or {}
    document_ids = body.get('document_ids') or body.get('document_id') or body.get('docx_token')
    if not document_ids:
        return jsonify({'success': False, 'error': 'document_id or document_ids is required'}), 400
    from services.connector_sync_job_service import get_connector_sync_job_service
    principal = _connector_principal()
    payload = {
        'document_ids': document_ids if isinstance(document_ids, list) else [document_ids],
        'trigger': 'webhook',
        'tenant_id': body.get('tenant_id') or principal['tenant_id'],
        'owner_id': body.get('owner_id') or principal['owner_id'],
    }
    job = get_connector_sync_job_service().submit('feishu_docs', payload, current_app._get_current_object())
    return jsonify({'success': True, 'job': job}), 202
