"""Enterprise knowledge-base upload, retrieval and dashboard endpoints."""
from __future__ import annotations

import os
import json
from pathlib import Path

from flask import Blueprint, current_app, jsonify, request
from werkzeug.utils import secure_filename

from services.document_ingest_service import create_document_from_bytes, create_document_from_path, is_supported_document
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
    principal = _principal()
    is_admin = 'admin' in (principal.get('role_ids') or [])
    incoming_bytes = int(request.content_length or 0)
    try:
        from services.auth.quotas import get_user_quota_service
        quota_decision = get_user_quota_service().check_kb_upload_quota(
            principal.get('user_id', 'anonymous'),
            incoming_bytes=incoming_bytes,
            is_admin=is_admin,
        )
        if not quota_decision.allowed:
            resp = jsonify({
                'success': False,
                'error': 'knowledge-base quota exceeded',
                'reason': quota_decision.reason,
                'quota': quota_decision.to_dict(),
            })
            resp.status_code = 429
            resp.headers['Retry-After'] = str(max(1, quota_decision.retry_after or 60))
            return resp
    except Exception:
        pass

    filename = _sanitize_filename(file.filename)
    body = request.form.to_dict()
    default_vis = (os.getenv('KB_DEFAULT_VISIBILITY', 'private').strip().lower() or 'private')
    if principal.get('user_id', 'anonymous') == 'anonymous' and 'visibility' not in body:
        default_vis = 'tenant'
    metadata = {
        **principal,
        'owner_id': principal.get('user_id', 'anonymous'),
        'visibility': (body.get('visibility') or default_vis).strip().lower(),
        'allowed_user_ids': [value.strip() for value in body.get('allowed_user_ids', '').split(',') if value.strip()],
        'allowed_role_ids': [value.strip() for value in body.get('allowed_role_ids', '').split(',') if value.strip()],
        'allowed_group_ids': [value.strip() for value in body.get('allowed_group_ids', '').split(',') if value.strip()],
        'category': (body.get('category') or '').strip(),
        'source': 'upload',
    }
    try:
        data = file.read()
    except Exception as exc:
        return jsonify({'success': False, 'error': f'file read failed: {exc}'}), 400
    if not data:
        return jsonify({'success': False, 'error': 'empty file'}), 400
    try:
        document_id = create_document_from_bytes(data, filename, current_app._get_current_object(), True, metadata)
    except ValueError as exc:
        return jsonify({'success': False, 'error': str(exc)}), 400
    get_retrieval_pipeline_service().invalidate_cache(principal.get('tenant_id', 'default'))
    from services.database_service import get_db_service
    record = get_db_service().get_document(document_id, bypass_owner_check=True) or {}
    return jsonify({
        'success': True,
        'document_id': document_id,
        'status': 'pending',
        'visibility': metadata['visibility'],
        'storage_uri': record.get('storage_uri'),
        'storage_backend': record.get('storage_backend') or 'local',
    }), 202


def _sanitize_filename(raw_name: str) -> str:
    """保留 Unicode 文件名，只去掉路径与危险字符（secure_filename 会清空中文名）。"""
    name = os.path.basename((raw_name or '').replace('\\', '/')).strip()
    name = ''.join(ch for ch in name if ch not in '\x00<>:"|?*' and ord(ch) >= 32).strip('. ')
    return name[:200] or 'document'


def _visible_document_record(document_id: str):
    """读取文档并按当前请求的租户/用户/角色/用户组做 ACL 判定，返回 (db, record, allowed)."""
    from services.database_service import get_db_service

    db = get_db_service()
    record = db.get_document(document_id, bypass_owner_check=True)
    if not record or record.get('deleted_at'):
        return db, None, False
    principal = _principal()
    allowed = db.is_document_accessible(record, principal['tenant_id'], principal['user_id'], principal['role_ids'], principal['group_ids'])
    return db, record, allowed


def _can_manage_document(record: dict, principal: dict) -> bool:
    if 'admin' in (principal.get('role_ids') or []):
        return True
    owner_id = record.get('owner_id') or record.get('user_id')
    return owner_id in (principal.get('user_id'), 'anonymous') or principal.get('user_id') == 'anonymous'


def _public_document_row(document: dict) -> dict:
    hidden = {'markdown_content', 'unified_document', 'embedding'}
    return {key: value for key, value in document.items() if key not in hidden}


@knowledge_base_bp.get('/storage/status')
def storage_status():
    from services.kb_object_storage import get_kb_object_store

    store = get_kb_object_store()
    return jsonify({'success': True, 'backend': store.name, 'isolated': True})


@knowledge_base_bp.get('/quota')
def knowledge_base_quota():
    """Return current user's knowledge-base usage and configured quota limits."""
    from services.database_service import get_db_service
    from services.auth.quotas import get_user_quota_service
    principal = _principal()
    uid = principal.get('user_id', 'anonymous')
    quota_svc = get_user_quota_service()
    usage = get_db_service().get_user_kb_usage(uid) if uid != 'anonymous' else {'document_count': 0, 'total_bytes': 0, 'daily_uploads': 0}
    return jsonify({
        'success': True,
        'user_id': uid,
        'tenant_id': principal.get('tenant_id', 'default'),
        'usage': usage,
        'limits': quota_svc.get_kb_quota_limits(),
    })


@knowledge_base_bp.get('/documents')
def list_documents():
    from services.database_service import get_db_service
    db = get_db_service()
    docs = db.list_accessible_documents_for_browse(**_principal())
    for doc in docs:
        doc['chunks_count'] = len(db.get_chunks_by_document(doc['id'])) if doc.get('status') == 'ready' else 0
    return jsonify({'success': True, 'documents': docs, 'count': len(docs)})


@knowledge_base_bp.get('/documents/<document_id>')
def document_status(document_id: str):
    """文档详情：元数据 + 分块数 + AI 概览 + 结论出处 + 版本列表（按 ACL 过滤）。"""
    from services.kb_overview_service import compute_conclusion_citations, parse_overview

    db, document, allowed = _visible_document_record(document_id)
    if not document:
        return jsonify({'success': False, 'error': 'document not found'}), 404
    if not allowed:
        return jsonify({'success': False, 'error': 'forbidden'}), 403
    chunks = db.get_chunks_by_document(document_id)
    citations = compute_conclusion_citations(document, chunks) if document.get('status') == 'ready' else []
    return jsonify({
        'success': True,
        'document': _public_document_row(document),
        'markdown': document.get('markdown_content') or '',
        'chunks_count': len([c for c in chunks if c.get('chunk_type') != 'parent']),
        'overview': parse_overview(document.get('ai_overview')),
        'citations': citations,
        'versions': db.list_document_versions(document_id),
        'images_count': len(db.get_images_by_document(document_id)),
    })


@knowledge_base_bp.get('/documents/<document_id>/text')
def document_text(document_id: str):
    """文档正文（markdown）与分块列表，用于预览/文本/编辑页。"""
    db, document, allowed = _visible_document_record(document_id)
    if not document:
        return jsonify({'success': False, 'error': 'document not found'}), 404
    if not allowed:
        return jsonify({'success': False, 'error': 'forbidden'}), 403
    chunks = [c for c in db.get_chunks_by_document(document_id) if c.get('chunk_type') != 'parent']
    return jsonify({
        'success': True,
        'markdown': document.get('markdown_content') or '',
        'chunks': [
            {'id': c.get('id'), 'index': c.get('chunk_index'), 'title': c.get('title'), 'chunk_type': c.get('chunk_type'), 'content': c.get('content')}
            for c in chunks
        ],
    })


@knowledge_base_bp.get('/documents/<document_id>/download')
def document_download(document_id: str):
    """下载原始文件：从对象存储回读（带 ACL 过滤）。"""
    import io
    from flask import send_file
    from services.document_ingest_service import read_document_raw_bytes

    db, document, allowed = _visible_document_record(document_id)
    if not document:
        return jsonify({'success': False, 'error': 'document not found'}), 404
    if not allowed:
        return jsonify({'success': False, 'error': 'forbidden'}), 403
    try:
        data = read_document_raw_bytes(document)
    except Exception as exc:
        return jsonify({'success': False, 'error': f'raw file unavailable: {exc}'}), 404
    return send_file(io.BytesIO(data), mimetype='application/octet-stream', as_attachment=True, download_name=document.get('filename') or 'document')


@knowledge_base_bp.patch('/documents/<document_id>')
def update_document(document_id: str):
    """更新文档分类 / 可见性 / 授权信息（仅所有者或管理员）。"""
    db, document, allowed = _visible_document_record(document_id)
    if not document:
        return jsonify({'success': False, 'error': 'document not found'}), 404
    if not allowed:
        return jsonify({'success': False, 'error': 'forbidden'}), 403
    principal = _principal()
    if not _can_manage_document(document, principal):
        return jsonify({'success': False, 'error': 'forbidden'}), 403
    body = request.get_json(silent=True) or {}

    def _list_field(name):
        value = body.get(name)
        if value is None:
            return None
        if isinstance(value, list):
            return [str(v).strip() for v in value if str(v).strip()]
        return [v.strip() for v in str(value).split(',') if v.strip()]

    visibility = body.get('visibility')
    if visibility is not None:
        visibility = str(visibility).strip().lower()
        if visibility not in ('tenant', 'public', 'private', 'restricted'):
            return jsonify({'success': False, 'error': 'invalid visibility'}), 400
    updated = db.update_document_metadata(
        document_id,
        category=(str(body['category']).strip()[:80] if 'category' in body and body.get('category') is not None else None),
        visibility=visibility,
        allowed_user_ids=_list_field('allowed_user_ids'),
        allowed_role_ids=_list_field('allowed_role_ids'),
        allowed_group_ids=_list_field('allowed_group_ids'),
    )
    get_retrieval_pipeline_service().invalidate_cache(principal.get('tenant_id', 'default'))
    return jsonify({'success': True, 'document': _public_document_row(updated or {})})


@knowledge_base_bp.delete('/documents/<document_id>')
def delete_document(document_id: str):
    """删除文档：清理向量/BM25 索引、对象存储原始文件并软删除记录。"""
    from services.document_ingest_service import purge_document

    db, document, allowed = _visible_document_record(document_id)
    if not document:
        return jsonify({'success': False, 'error': 'document not found'}), 404
    if not allowed:
        return jsonify({'success': False, 'error': 'forbidden'}), 403
    principal = _principal()
    if not _can_manage_document(document, principal):
        return jsonify({'success': False, 'error': 'forbidden'}), 403
    purge_document(document_id)
    get_retrieval_pipeline_service().invalidate_cache(principal.get('tenant_id', 'default'))
    return jsonify({'success': True, 'document_id': document_id})


@knowledge_base_bp.put('/documents/<document_id>/content')
def edit_document_content(document_id: str):
    """在线编辑 markdown 正文：保存旧版本快照、重建分块与索引、重新生成概览。"""
    from services.document_ingest_service import rebuild_document_content
    from services.kb_overview_service import compute_conclusion_citations, parse_overview

    db, document, allowed = _visible_document_record(document_id)
    if not document:
        return jsonify({'success': False, 'error': 'document not found'}), 404
    if not allowed:
        return jsonify({'success': False, 'error': 'forbidden'}), 403
    principal = _principal()
    if not _can_manage_document(document, principal):
        return jsonify({'success': False, 'error': 'forbidden'}), 403
    body = request.get_json(silent=True) or {}
    markdown = body.get('markdown')
    if markdown is None or not str(markdown).strip():
        return jsonify({'success': False, 'error': 'markdown is required'}), 400
    filename = _sanitize_filename(body.get('filename') or document.get('filename') or 'document.md')
    if not is_supported_document(filename):
        filename = document.get('filename') or 'document.md'
    rebuild_document_content(document_id, str(markdown), filename=filename, created_by=principal.get('user_id'))
    get_retrieval_pipeline_service().invalidate_cache(principal.get('tenant_id', 'default'))
    refreshed = db.get_document(document_id, bypass_owner_check=True) or {}
    chunks = db.get_chunks_by_document(document_id)
    return jsonify({
        'success': True,
        'document': _public_document_row(refreshed),
        'markdown': refreshed.get('markdown_content') or '',
        'overview': parse_overview(refreshed.get('ai_overview')),
        'citations': compute_conclusion_citations(refreshed, chunks),
        'versions': db.list_document_versions(document_id),
        'chunks_count': len([c for c in chunks if c.get('chunk_type') != 'parent']),
    })


@knowledge_base_bp.post('/documents/<document_id>/overview')
def regenerate_overview(document_id: str):
    """重新生成 AI 概览。"""
    from services.kb_overview_service import generate_document_overview

    db, document, allowed = _visible_document_record(document_id)
    if not document:
        return jsonify({'success': False, 'error': 'document not found'}), 404
    if not allowed:
        return jsonify({'success': False, 'error': 'forbidden'}), 403
    if not (document.get('markdown_content') or '').strip():
        return jsonify({'success': False, 'error': 'document has no parsed content yet'}), 409
    try:
        from services import get_llm_service
        llm_service = get_llm_service()
    except Exception:
        llm_service = None
    overview = generate_document_overview(document_id, llm_service=llm_service)
    return jsonify({'success': True, 'overview': overview})


@knowledge_base_bp.post('/documents/<document_id>/reparse')
def reparse_document(document_id: str):
    """重新解析失败的文档（从对象存储读取原始文件再走一遍解析管线）。"""
    from services.document_ingest_service import retry_document_parse

    db, document, allowed = _visible_document_record(document_id)
    if not document:
        return jsonify({'success': False, 'error': 'document not found'}), 404
    if not allowed:
        return jsonify({'success': False, 'error': 'forbidden'}), 403
    principal = _principal()
    if not _can_manage_document(document, principal):
        return jsonify({'success': False, 'error': 'forbidden'}), 403
    if not document.get('storage_uri') and not document.get('file_path'):
        return jsonify({'success': False, 'error': 'raw object missing'}), 409
    try:
        retry_document_parse(document_id, current_app._get_current_object(), parse_async=True)
    except ValueError as exc:
        return jsonify({'success': False, 'error': str(exc)}), 400
    get_retrieval_pipeline_service().invalidate_cache(principal.get('tenant_id', 'default'))
    return jsonify({'success': True, 'document_id': document_id, 'status': 'pending'}), 202


@knowledge_base_bp.get('/documents/<document_id>/versions')
def document_versions(document_id: str):
    db, document, allowed = _visible_document_record(document_id)
    if not document:
        return jsonify({'success': False, 'error': 'document not found'}), 404
    if not allowed:
        return jsonify({'success': False, 'error': 'forbidden'}), 403
    return jsonify({
        'success': True,
        'current_version': int(document.get('version') or 1),
        'versions': db.list_document_versions(document_id),
    })


@knowledge_base_bp.get('/documents/<document_id>/versions/<int:version>')
def document_version_detail(document_id: str, version: int):
    db, document, allowed = _visible_document_record(document_id)
    if not document:
        return jsonify({'success': False, 'error': 'document not found'}), 404
    if not allowed:
        return jsonify({'success': False, 'error': 'forbidden'}), 403
    record = db.get_document_version(document_id, version)
    if not record:
        return jsonify({'success': False, 'error': 'version not found'}), 404
    return jsonify({'success': True, 'version': record})


@knowledge_base_bp.get('/catalog')
def knowledge_catalog():
    """知识库目录：左侧分类树 + 文档条目（含 pending/parsing/error 状态，按 ACL 过滤）。"""
    from services.database_service import get_db_service

    db = get_db_service()
    principal = _principal()
    docs = db.list_accessible_documents_for_browse(**principal)
    visited = {doc['id'] for doc in docs}
    for doc in docs:
        doc['chunks_count'] = len(db.get_chunks_by_document(doc['id'])) if doc.get('status') == 'ready' else 0
        doc['accessible'] = True
    return jsonify({'success': True, 'documents': docs, 'count': len(docs), 'visible_ids': sorted(visited)})


@knowledge_base_bp.post('/query')
def query():
    body = request.get_json(silent=True) or {}
    question = str(body.get('query') or body.get('question') or '').strip()
    if not question:
        return jsonify({'success': False, 'error': 'query is required'}), 400
    principal = _principal()
    if os.getenv('KB_QUERY_RATE_LIMIT_ENABLED', 'false').lower() == 'true' or os.getenv('RATE_LIMIT_PER_USER', 'false').lower() == 'true':
        try:
            from services.auth.quotas import get_user_quota_service
            uid = principal.get('user_id', 'anonymous')
            if uid != 'anonymous' and not get_user_quota_service().acquire_user_token(uid, domain='kb_query'):
                resp = jsonify({'success': False, 'error': 'query rate limit exceeded'})
                resp.status_code = 429
                resp.headers['Retry-After'] = '5'
                return resp
        except Exception:
            pass
    options = body.get('options') if isinstance(body.get('options'), dict) else {}
    result = get_retrieval_pipeline_service().retrieve(question, principal, max(1, min(int(body.get('top_k', 6)), 12)), options)
    return jsonify({'success': True, 'citations': result['results'], **result})


@knowledge_base_bp.get('/debug/retrievals')
def retrieval_debug():
    """Recent retrieval audit records scoped by tenant and user (admins see full tenant)."""
    from services.database_service import get_db_service
    limit = max(1, min(int(request.args.get('limit', 30)), 100))
    principal = _principal()
    is_admin = 'admin' in (principal.get('role_ids') or [])
    audits = get_db_service().list_retrieval_audits(
        limit=limit,
        tenant_id=principal['tenant_id'],
        user_id=principal['user_id'],
        is_admin=is_admin,
    )
    return jsonify({'success': True, 'retrievals': audits})


@knowledge_base_bp.get('/observability/summary')
def observability_summary():
    """Tenant/user-scoped rolling retrieval metrics for the operations console."""
    from services.database_service import get_db_service
    principal = _principal()
    tenant_id = principal['tenant_id']
    is_admin = 'admin' in (principal.get('role_ids') or [])
    audits = get_db_service().list_retrieval_audits(
        limit=200,
        tenant_id=tenant_id,
        user_id=principal['user_id'],
        is_admin=is_admin,
    )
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
    principal = _principal()
    is_admin = 'admin' in (principal.get('role_ids') or [])
    docs = db.list_accessible_documents_for_browse(**principal)
    chunks = sum(len(db.get_chunks_by_document(item['id'])) for item in docs if item.get('status') == 'ready')
    sync_records = db.list_sync_records(
        tenant_id=principal['tenant_id'],
        owner_id=principal['user_id'],
        is_admin=is_admin,
    )
    return jsonify({'success': True, 'metrics': {'documents': len(docs), 'chunks': chunks, 'ready_documents': sum(item.get('status') == 'ready' for item in docs), 'connectors': len({item['connector_id'] for item in sync_records}), 'failed_syncs': sum(item.get('sync_status') == 'error' for item in sync_records)}, 'sync_records': sync_records[:10]})
