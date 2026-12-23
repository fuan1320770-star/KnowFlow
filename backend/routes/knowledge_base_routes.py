"""Enterprise knowledge-base upload, retrieval and dashboard endpoints."""
from __future__ import annotations

import os
import json
from pathlib import Path

from flask import Blueprint, current_app, jsonify, request
from werkzeug.utils import secure_filename

from services.document_ingest_service import create_document_from_path, is_supported_document
from services.retrieval_pipeline_service import get_retrieval_pipeline_service

knowledge_base_bp = Blueprint('knowledge_base', __name__, url_prefix='/api/knowledge-base')


def _evaluation_reports_dir() -> Path:
    configured = os.getenv('EVAL_REPORTS_DIR', '').strip()
    return Path(configured) if configured else Path(__file__).resolve().parents[1] / 'eval' / 'reports'


def _evaluation_summary(report: dict) -> dict:
    top_k = report.get('top_k', 10)
    variants = []
    for variant in report.get('variants', []):
        summary = variant.get('summary', {})
        failures = [item for item in variant.get('results', []) if not item.get('negative_case') and not item.get('chunk_hit')][:5]
        variants.append({
            'name': variant.get('name'),
            'chunk_recall': summary.get(f'chunk_recall@{top_k}', 0),
            'mrr': summary.get('mrr', 0),
            'no_answer_label_accuracy': summary.get('no_answer_label_accuracy'),
            'failures': [{'id': item.get('id'), 'category': item.get('category')} for item in failures],
        })
    return {'run_id': report.get('run_id'), 'generated_at': report.get('generated_at'), 'top_k': top_k, 'variants': variants}


def _principal() -> dict:
    raw_roles = [value.strip() for value in request.headers.get('X-Role-Ids', '').split(',') if value.strip()]
    auth_user = None
    try:
        from services.auth.context import current_user_context
        auth_user = current_user_context()
    except Exception:
        auth_user = None

    if auth_user and getattr(auth_user, 'roles', None):
        for role in auth_user.roles:
            if role and role not in raw_roles:
                raw_roles.append(role)
    if auth_user and getattr(auth_user, 'is_admin', False) and 'admin' not in raw_roles:
        raw_roles.append('admin')

    try:
        inheritance = json.loads(os.getenv('RAG_ROLE_INHERITANCE_JSON', '{}') or '{}')
    except ValueError:
        inheritance = {}
    if not isinstance(inheritance, dict):
        inheritance = {}
    effective_roles = set(raw_roles)
    pending = list(raw_roles)
    while pending:
        role = pending.pop()
        for inherited in inheritance.get(role, []):
            if inherited not in effective_roles:
                effective_roles.add(inherited)
                pending.append(inherited)

    header_user_id = (request.headers.get('X-User-Id') or '').strip()
    if header_user_id:
        user_id = header_user_id
    elif auth_user and getattr(auth_user, 'authenticated', False) and auth_user.user_id:
        user_id = auth_user.user_id
    else:
        user_id = 'anonymous'

    header_tenant_id = (request.headers.get('X-Tenant-Id') or '').strip()
    if header_tenant_id:
        tenant_id = header_tenant_id
    elif auth_user and getattr(auth_user, 'workspace_id', None):
        tenant_id = auth_user.workspace_id
    else:
        tenant_id = 'default'

    return {
        'tenant_id': tenant_id,
        'user_id': user_id,
        'role_ids': sorted(effective_roles),
        'group_ids': [value.strip() for value in request.headers.get('X-Group-Ids', '').split(',') if value.strip()],
    }


@knowledge_base_bp.post('/documents')
def upload_document():
    file = request.files.get('file')
    if not file or not file.filename:
        return jsonify({'success': False, 'error': 'file is required'}), 400
    if not is_supported_document(file.filename):
        return jsonify({'success': False, 'error': 'supported formats: pdf, docx, pptx, md, txt'}), 400
    filename = secure_filename(file.filename) or 'document'
    upload_dir = Path(current_app.config.get('UPLOAD_FOLDER') or Path(__file__).resolve().parents[1] / 'uploads')
    upload_dir.mkdir(parents=True, exist_ok=True)
    target = upload_dir / filename
    suffix = 1
    while target.exists():
        target = upload_dir / f'{target.stem}_{suffix}{target.suffix}'
        suffix += 1
    file.save(target)
    body = request.form.to_dict()
    principal = _principal()
    metadata = {
        **principal,
        'owner_id': principal.get('user_id', 'anonymous'),
        'visibility': body.get('visibility', 'tenant'),
        'allowed_user_ids': [value.strip() for value in body.get('allowed_user_ids', '').split(',') if value.strip()],
        'allowed_role_ids': [value.strip() for value in body.get('allowed_role_ids', '').split(',') if value.strip()],
        'allowed_group_ids': [value.strip() for value in body.get('allowed_group_ids', '').split(',') if value.strip()],
    }
    document_id = create_document_from_path(str(target), filename, current_app._get_current_object(), True, metadata)
    return jsonify({'success': True, 'document_id': document_id, 'status': 'pending'}), 202


@knowledge_base_bp.get('/documents')
def list_documents():
    from services.database_service import get_db_service
    docs = get_db_service().list_accessible_documents(**_principal())
    return jsonify({'success': True, 'documents': docs, 'count': len(docs)})


@knowledge_base_bp.get('/documents/<document_id>')
def document_status(document_id: str):
    from services.database_service import get_db_service
    db = get_db_service()
    document = db.get_document(document_id)
    if not document:
        return jsonify({'success': False, 'error': 'document not found'}), 404
    visible = {item['id'] for item in db.list_accessible_documents(**_principal())}
    if document_id not in visible:
        return jsonify({'success': False, 'error': 'forbidden'}), 403
    return jsonify({'success': True, 'document': document, 'chunks_count': len(db.get_chunks_by_document(document_id))})


@knowledge_base_bp.post('/query')
def query():
    body = request.get_json(silent=True) or {}
    question = str(body.get('query') or body.get('question') or '').strip()
    if not question:
        return jsonify({'success': False, 'error': 'query is required'}), 400
    options = body.get('options') if isinstance(body.get('options'), dict) else {}
    result = get_retrieval_pipeline_service().retrieve(question, _principal(), max(1, min(int(body.get('top_k', 6)), 12)), options)
    return jsonify({'success': True, 'citations': result['results'], **result})


@knowledge_base_bp.get('/debug/retrievals')
def retrieval_debug():
    """Recent retrieval audit records for the knowledge-base debug console."""
    from services.database_service import get_db_service
    limit = max(1, min(int(request.args.get('limit', 30)), 100))
    audits = get_db_service().list_retrieval_audits(limit)
    tenant_id = _principal()['tenant_id']
    return jsonify({'success': True, 'retrievals': [item for item in audits if item['tenant_id'] == tenant_id]})


@knowledge_base_bp.get('/observability/summary')
def observability_summary():
    """Tenant-scoped rolling retrieval metrics for the operations console."""
    from services.database_service import get_db_service
    tenant_id = _principal()['tenant_id']
    audits = [item for item in get_db_service().list_retrieval_audits(200) if item['tenant_id'] == tenant_id]
    count = len(audits)
    summary = {
        'queries': count,
        'average_latency_ms': round(sum(item['latency_ms'] for item in audits) / count, 2) if count else 0,
        'refusal_rate': round(sum(bool(item['no_answer']) for item in audits) / count, 4) if count else 0,
        'average_result_count': round(sum(item['result_count'] for item in audits) / count, 2) if count else 0,
        'average_evidence_hit_rate': round(sum(float(item['trace'].get('evidence_hit_rate', 0)) for item in audits) / count, 4) if count else 0,
    }
    return jsonify({'success': True, 'tenant_id': tenant_id, 'summary': summary})


@knowledge_base_bp.get('/evaluations/latest')
def latest_evaluation():
    report_path = _evaluation_reports_dir() / 'ablation_report.json'
    if not report_path.exists():
        return jsonify({'success': True, 'report': None, 'message': 'Run backend/eval/run_ablation_report.py first.'})
    try:
        return jsonify({'success': True, 'report': json.loads(report_path.read_text(encoding='utf-8'))})
    except (OSError, ValueError) as exc:
        return jsonify({'success': False, 'error': str(exc)}), 500


@knowledge_base_bp.get('/evaluations/history')
def evaluation_history():
    history_dir = _evaluation_reports_dir() / 'history'
    reports = []
    for path in sorted(history_dir.glob('*.json'), reverse=True)[:30] if history_dir.exists() else []:
        try:
            reports.append(_evaluation_summary(json.loads(path.read_text(encoding='utf-8'))))
        except (OSError, ValueError):
            continue
    reports.sort(key=lambda item: item.get('generated_at') or '', reverse=True)
    return jsonify({'success': True, 'reports': reports})


@knowledge_base_bp.get('/indices/status')
def index_status():
    from services.document_vector_store_service import get_document_vector_store_service
    store = get_document_vector_store_service()
    return jsonify({'success': True, 'vector_store': store.store, 'enabled': store.is_enabled(), 'available': store.is_available(), 'persist_dir': store.persist_dir if not store.host else None, 'host': store.host or None})


@knowledge_base_bp.get('/dashboard')
def dashboard():
    from services.database_service import get_db_service
    db = get_db_service()
    docs = db.list_accessible_documents(**_principal())
    chunks = sum(len(db.get_chunks_by_document(item['id'])) for item in docs)
    sync_records = db.list_sync_records()
    return jsonify({'success': True, 'metrics': {'documents': len(docs), 'chunks': chunks, 'ready_documents': sum(item.get('status') == 'ready' for item in docs), 'connectors': len({item['connector_id'] for item in sync_records}), 'failed_syncs': sum(item.get('sync_status') == 'error' for item in sync_records)}, 'sync_records': sync_records[:10]})
