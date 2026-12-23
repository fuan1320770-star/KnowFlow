"""Knowledge source Connector management API."""
from flask import Blueprint, current_app, jsonify, request

from services.connectors import connector_registry

connector_bp = Blueprint("connectors", __name__, url_prefix="/api/connectors")


@connector_bp.get("")
def list_connectors():
    from services.database_service import get_db_service
    records = get_db_service().list_sync_records()
    return jsonify({"success": True, "connectors": connector_registry.list_connectors(), "sync_records": records})


@connector_bp.post("/<connector_id>/sync")
def sync_connector(connector_id: str):
    payload = request.get_json(silent=True) or {}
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
    return jsonify({"success": True, "jobs": get_db_service().list_sync_jobs()})


@connector_bp.get('/schedules')
def list_sync_schedules():
    from services.database_service import get_db_service
    return jsonify({"success": True, "schedules": get_db_service().list_sync_schedules()})


@connector_bp.get('/dead-letters')
def list_sync_dead_letters():
    from services.database_service import get_db_service
    return jsonify({"success": True, "dead_letters": get_db_service().list_sync_dead_letters()})


@connector_bp.post('/<connector_id>/schedules')
def create_sync_schedule(connector_id: str):
    from services.database_service import get_db_service
    payload = request.get_json(silent=True) or {}
    interval_seconds = payload.pop('interval_seconds', 300)
    if connector_id not in {item['id'] for item in connector_registry.list_connectors()}:
        return jsonify({'success': False, 'error': 'unknown connector'}), 404
    schedule = get_db_service().create_sync_schedule(connector_id, payload, interval_seconds)
    return jsonify({'success': True, 'schedule': schedule}), 201


@connector_bp.post('/schedules/<schedule_id>/<action>')
def update_sync_schedule(schedule_id: str, action: str):
    from services.database_service import get_db_service
    if action not in {'pause', 'resume'}:
        return jsonify({'success': False, 'error': 'action must be pause or resume'}), 400
    changed = get_db_service().set_sync_schedule_enabled(schedule_id, action == 'resume')
    if not changed:
        return jsonify({'success': False, 'error': 'schedule not found'}), 404
    return jsonify({'success': True, 'schedule': get_db_service().get_sync_schedule(schedule_id)})


@connector_bp.get('/jobs/<job_id>')
def get_sync_job(job_id: str):
    from services.database_service import get_db_service
    job = get_db_service().get_sync_job(job_id)
    if not job:
        return jsonify({"success": False, "error": "job not found"}), 404
    return jsonify({"success": True, "job": job})


@connector_bp.post('/jobs/<job_id>/retry')
def retry_sync_job(job_id: str):
    from services.connector_sync_job_service import get_connector_sync_job_service
    job = get_connector_sync_job_service().retry(job_id, current_app._get_current_object())
    if not job:
        return jsonify({"success": False, "error": "job not found or running"}), 409
    return jsonify({"success": True, "job": job}), 202


@connector_bp.post('/feishu/webhook')
def feishu_webhook():
    """Queue a revision-aware Feishu sync from an external document-change event."""
    expected_token = current_app.config.get('FEISHU_CONNECTOR_WEBHOOK_TOKEN') or __import__('os').getenv('FEISHU_CONNECTOR_WEBHOOK_TOKEN', '')
    if expected_token and request.headers.get('X-Feishu-Connector-Token') != expected_token:
        return jsonify({'success': False, 'error': 'invalid webhook token'}), 401
    body = request.get_json(silent=True) or {}
    document_ids = body.get('document_ids') or body.get('document_id') or body.get('docx_token')
    if not document_ids:
        return jsonify({'success': False, 'error': 'document_id or document_ids is required'}), 400
    from services.connector_sync_job_service import get_connector_sync_job_service
    payload = {'document_ids': document_ids if isinstance(document_ids, list) else [document_ids], 'trigger': 'webhook'}
    job = get_connector_sync_job_service().submit('feishu_docs', payload, current_app._get_current_object())
    return jsonify({'success': True, 'job': job}), 202
