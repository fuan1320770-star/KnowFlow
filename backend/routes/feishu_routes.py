"""
飞书机器人 Webhook 路由

接收飞书事件订阅（im.message.receive_v1），解析用户消息，
路由到对话式写作 API，并通过飞书 API 回复结果。

飞书开发者后台配置：
  1. 创建企业自建应用 → 获取 App ID / App Secret
  2. 添加机器人能力
  3. 权限管理 → 开通 im:message（发消息）、im:message.receive_v1（收消息）
  4. 事件订阅 → 请求地址: https://your-domain/api/feishu/webhook
  5. 添加事件: im.message.receive_v1
"""
import hashlib
import hmac
import json
import logging
import os
import re
import time
import threading
from collections import defaultdict
from functools import lru_cache
from urllib.parse import quote

import requests
from flask import Blueprint, current_app, jsonify, request

logger = logging.getLogger(__name__)

feishu_bp = Blueprint('feishu', __name__, url_prefix='/api/feishu')

# ========== 配置 ==========

FEISHU_APP_ID = os.getenv('FEISHU_APP_ID', '')
FEISHU_APP_SECRET = os.getenv('FEISHU_APP_SECRET', '')
FEISHU_VERIFICATION_TOKEN = os.getenv('FEISHU_VERIFICATION_TOKEN', '')
FEISHU_ENCRYPT_KEY = os.getenv('FEISHU_ENCRYPT_KEY', '')

FEISHU_API_BASE = 'https://open.feishu.cn/open-apis'

# 内部 API 地址（同进程调用）
VIBE_BLOG_INTERNAL = os.getenv('VIBE_BLOG_INTERNAL', 'http://localhost:5001')
FEISHU_INTERNAL_API_TIMEOUT = int(os.getenv('FEISHU_INTERNAL_API_TIMEOUT', '1800'))
FEISHU_BLOG_TARGET_LENGTH = os.getenv('FEISHU_BLOG_TARGET_LENGTH', 'medium').strip().lower()
if FEISHU_BLOG_TARGET_LENGTH not in {'mini', 'short', 'medium', 'long', 'custom'}:
    logger.warning('FEISHU_BLOG_TARGET_LENGTH=%s 无效，已回退为 medium', FEISHU_BLOG_TARGET_LENGTH)
    FEISHU_BLOG_TARGET_LENGTH = 'medium'

# 飞书卡片模板 ID（在飞书后台卡片搭建工具中创建）
CARD_TEMPLATES = {
    'help': os.getenv('FEISHU_TPL_HELP', ''),
    'task_started': os.getenv('FEISHU_TPL_TASK_STARTED', ''),
    'progress': os.getenv('FEISHU_TPL_PROGRESS', ''),
    'completed': os.getenv('FEISHU_TPL_COMPLETED', ''),
    'failed': os.getenv('FEISHU_TPL_FAILED', ''),
    'info': os.getenv('FEISHU_TPL_INFO', ''),
}

# ========== Token 管理 ==========

_token_cache = {'token': '', 'expires_at': 0}

# 飞书可能重试同一事件；消息去重可避免重复生成或重复发布。
_processed_message_ids = {}
_processed_lock = threading.Lock()
_user_locks = defaultdict(threading.Lock)
_user_pending_documents = defaultdict(list)
_confirmed_outline_task_ids = set()
_confirmed_outline_lock = threading.Lock()
_outline_notified_task_ids = set()
_outline_notified_lock = threading.Lock()
_watching_task_ids = set()
_watching_lock = threading.Lock()


def _claim_message(message_id, ttl=3600):
    """原子认领消息 ID；已处理过则返回 False。"""
    if not message_id:
        return True
    now = time.time()
    with _processed_lock:
        expired = [mid for mid, ts in _processed_message_ids.items() if now - ts > ttl]
        for mid in expired:
            _processed_message_ids.pop(mid, None)
        if message_id in _processed_message_ids:
            return False
        _processed_message_ids[message_id] = now
        return True


def _get_tenant_access_token():
    """获取飞书 tenant_access_token（带缓存）。"""
    now = time.time()
    if _token_cache['token'] and _token_cache['expires_at'] > now + 60:
        return _token_cache['token']

    resp = requests.post(
        f'{FEISHU_API_BASE}/auth/v3/tenant_access_token/internal',
        json={'app_id': FEISHU_APP_ID, 'app_secret': FEISHU_APP_SECRET},
        timeout=10,
    )
    data = resp.json()
    if data.get('code') != 0:
        logger.error('获取飞书 token 失败: %s', data)
        return ''

    token = data['tenant_access_token']
    _token_cache['token'] = token
    _token_cache['expires_at'] = now + data.get('expire', 7200)
    return token


# ========== 飞书消息发送 ==========

def _send_feishu_message(chat_id, text, msg_type='chat_id'):
    """通过飞书 API 发送文本消息到群聊。"""
    token = _get_tenant_access_token()
    if not token:
        logger.error('无法发送飞书消息：token 为空')
        return

    resp = requests.post(
        f'{FEISHU_API_BASE}/im/v1/messages',
        params={'receive_id_type': msg_type},
        headers={
            'Authorization': f'Bearer {token}',
            'Content-Type': 'application/json; charset=utf-8',
        },
        json={
            'receive_id': chat_id,
            'msg_type': 'text',
            'content': json.dumps({'text': text}),
        },
        timeout=10,
    )
    data = resp.json()
    if data.get('code') != 0:
        logger.error('飞书发送消息失败: %s', data)


def _reply_feishu_message(message_id, text):
    """回复飞书消息（引用回复）。"""
    token = _get_tenant_access_token()
    if not token:
        logger.error('无法回复飞书消息：token 为空')
        return

    resp = requests.post(
        f'{FEISHU_API_BASE}/im/v1/messages/{message_id}/reply',
        headers={
            'Authorization': f'Bearer {token}',
            'Content-Type': 'application/json; charset=utf-8',
        },
        json={
            'msg_type': 'text',
            'content': json.dumps({'text': text}),
        },
        timeout=10,
    )
    data = resp.json()
    if data.get('code') != 0:
        logger.error('飞书回复消息失败: %s', data)


# ========== 飞书卡片消息 ==========

def _build_card(title, elements, header_color='blue'):
    """构建飞书 Interactive Card（代码构建方式，作为模板的降级方案）。"""
    return {
        'config': {'wide_screen_mode': True},
        'header': {
            'title': {'tag': 'plain_text', 'content': title},
            'template': header_color,
        },
        'elements': elements,
    }


def _build_template_content(template_key, variables=None):
    """构建飞书卡片模板内容。

    Args:
        template_key: 模板键名 (help/task_started/progress/completed/failed/info)
        variables: 模板变量字典
    Returns:
        模板内容 dict，或 None（未配置模板时）
    """
    tpl_id = CARD_TEMPLATES.get(template_key, '')
    if not tpl_id:
        return None
    return {
        'type': 'template',
        'data': {
            'template_id': tpl_id,
            'template_variable': variables or {},
        },
    }


def _md_element(content):
    """Markdown 文本元素。"""
    return {'tag': 'div', 'text': {'tag': 'lark_md', 'content': content}}


def _hr_element():
    """分割线元素。"""
    return {'tag': 'hr'}


def _note_element(content):
    """备注元素（灰色小字）。"""
    return {
        'tag': 'note',
        'elements': [{'tag': 'lark_md', 'content': content}],
    }


def _url_button_element(text, url):
    """URL 跳转按钮。"""
    return {
        'tag': 'action',
        'actions': [
            {
                'tag': 'button',
                'text': {'tag': 'plain_text', 'content': text},
                'type': 'primary',
                'url': url,
            }
        ],
    }


def _send_url_preview_text(chat_id, platform, url):
    """发送裸 URL 文本消息，用于触发飞书客户端的链接预览。"""
    if not url:
        return
    label = _platform_display_name(platform) if platform else '文章'
    _send_feishu_message(chat_id, f'{label} 发布地址：\n{url}')


def _reply_card(message_id, title, elements, header_color='blue',
               template_key=None, variables=None):
    """用卡片消息回复飞书消息。模板优先，无模板时降级为代码构建。"""
    token = _get_tenant_access_token()
    if not token:
        logger.error('无法回复飞书卡片：token 为空')
        return

    tpl_content = _build_template_content(template_key, variables) if template_key else None
    if tpl_content:
        content = json.dumps(tpl_content)
    else:
        content = json.dumps(_build_card(title, elements, header_color))

    resp = requests.post(
        f'{FEISHU_API_BASE}/im/v1/messages/{message_id}/reply',
        headers={
            'Authorization': f'Bearer {token}',
            'Content-Type': 'application/json; charset=utf-8',
        },
        json={
            'msg_type': 'interactive',
            'content': content,
        },
        timeout=10,
    )
    data = resp.json()
    if data.get('code') != 0:
        logger.error('飞书卡片回复失败: %s', data)


def _send_card(chat_id, title, elements, header_color='blue', msg_type='chat_id',
               template_key=None, variables=None):
    """主动发送卡片消息到聊天。模板优先，无模板时降级为代码构建。"""
    token = _get_tenant_access_token()
    if not token:
        logger.error('无法发送飞书卡片：token 为空')
        return

    tpl_content = _build_template_content(template_key, variables) if template_key else None
    if tpl_content:
        content = json.dumps(tpl_content)
    else:
        content = json.dumps(_build_card(title, elements, header_color))

    resp = requests.post(
        f'{FEISHU_API_BASE}/im/v1/messages',
        params={'receive_id_type': msg_type},
        headers={
            'Authorization': f'Bearer {token}',
            'Content-Type': 'application/json; charset=utf-8',
        },
        json={
            'receive_id': chat_id,
            'msg_type': 'interactive',
            'content': content,
        },
        timeout=10,
    )
    data = resp.json()
    if data.get('code') != 0:
        logger.error('飞书卡片发送失败: %s', data)


# ========== 飞书文件资料 ==========

def _safe_filename(filename):
    filename = (filename or '').strip().replace('\\', '_').replace('/', '_')
    filename = re.sub(r'[\x00-\x1f<>:"|?*]+', '_', filename)
    return filename.strip(' .') or 'feishu_document'


def _extract_file_payload(content):
    file_key = (
        content.get('file_key')
        or content.get('fileKey')
        or content.get('image_key')
        or content.get('imageKey')
    )
    filename = (
        content.get('file_name')
        or content.get('filename')
        or content.get('name')
        or f'{file_key or "feishu_document"}.dat'
    )
    return file_key, _safe_filename(filename)


def _download_feishu_resource(message_id, file_key, resource_type, filename, app=None):
    token = _get_tenant_access_token()
    if not token:
        raise RuntimeError('飞书 tenant_access_token 获取失败')

    if not app:
        app = current_app._get_current_object()
    upload_folder = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'uploads')
    os.makedirs(upload_folder, exist_ok=True)

    filename = _safe_filename(filename)
    local_name = f'feishu_{_safe_filename(message_id)}_{filename}'
    file_path = os.path.join(upload_folder, local_name)

    url = (
        f'{FEISHU_API_BASE}/im/v1/messages/'
        f'{quote(message_id, safe="")}/resources/{quote(file_key, safe="")}'
    )
    resp = requests.get(
        url,
        params={'type': resource_type},
        headers={'Authorization': f'Bearer {token}'},
        timeout=120,
        stream=True,
    )
    if not resp.ok:
        raise RuntimeError(f'下载飞书资源失败: HTTP {resp.status_code} {resp.text[:200]}')

    with open(file_path, 'wb') as f:
        for chunk in resp.iter_content(chunk_size=1024 * 1024):
            if chunk:
                f.write(chunk)
    return file_path


def _append_document_to_session(session_id, doc_id, user_id):
    from routes import chat_routes
    session_mgr = getattr(chat_routes, '_session_mgr', None)
    if not session_mgr:
        return []
    session = session_mgr.get(session_id, user_id=user_id or None)
    if not session:
        return []
    document_ids = list(getattr(session, 'document_ids', []) or [])
    if doc_id not in document_ids:
        document_ids.append(doc_id)
        session_mgr.update(session_id, document_ids=document_ids)
    return document_ids


def _session_document_ids(session_id, user_id):
    if not session_id:
        return []
    try:
        from routes import chat_routes
        session_mgr = getattr(chat_routes, '_session_mgr', None)
        session_obj = session_mgr.get(session_id, user_id=user_id or None) if session_mgr else None
        return list(getattr(session_obj, 'document_ids', []) or []) if session_obj else []
    except Exception:
        logger.warning('读取会话资料失败: session=%s', session_id, exc_info=True)
        return []


def _take_pending_documents(user_id):
    docs = list(_user_pending_documents.get(user_id) or [])
    _user_pending_documents[user_id].clear()
    return docs


def _document_status_report(document_ids):
    from services.database_service import get_db_service
    db_service = get_db_service()
    pending = []
    errors = []
    ready = []
    for doc_id in document_ids:
        doc = db_service.get_document(doc_id)
        if not doc:
            errors.append((doc_id, '文档不存在'))
            continue
        status = doc.get('status')
        filename = doc.get('filename') or doc_id
        if status == 'ready':
            ready.append(doc_id)
        elif status == 'error':
            errors.append((filename, doc.get('error_message') or '解析失败'))
        else:
            pending.append((filename, status or 'pending'))
    return ready, pending, errors


def _load_document_knowledge(document_ids):
    if not document_ids:
        return []
    from services.database_service import get_db_service
    db_service = get_db_service()
    docs = db_service.get_documents_by_ids(document_ids)
    document_knowledge = []
    for doc in docs:
        markdown = doc.get('markdown_content', '')
        if not markdown:
            continue
        doc_id = doc.get('id', '')
        document_knowledge.append({
            'id': doc_id,
            'file_name': doc.get('filename', ''),
            'content': markdown,
            'summary': doc.get('summary', ''),
            'source_type': 'feishu_file',
            'chunks': db_service.get_chunks_by_document(doc_id) if doc_id else [],
            'images': db_service.get_images_by_document(doc_id) if doc_id else [],
        })
    return document_knowledge


def _format_outline_markdown(outline, max_sections=12):
    outline = outline or {}
    title = outline.get('title') or '未命名大纲'
    sections = outline.get('sections') or []
    lines = [f'**标题**：{title}', '']
    for idx, section in enumerate(sections[:max_sections], 1):
        section_title = section.get('title') or f'章节 {idx}'
        lines.append(f'{idx}. **{section_title}**')
        points = (
            section.get('content_outline')
            or section.get('key_points')
            or section.get('points')
            or []
        )
        if isinstance(points, str):
            points = [points]
        for point in points[:3]:
            lines.append(f'   - {str(point)[:120]}')
        target_words = section.get('target_words')
        if target_words:
            lines.append(f'   - 目标字数：{target_words}')
    if len(sections) > max_sections:
        lines.append(f'\n...另有 {len(sections) - max_sections} 个章节未展示')
    return '\n'.join(lines)


def _save_outline_to_session(session_id, user_id, outline, status='awaiting_outline_review', task_id=''):
    if not session_id or not outline:
        return
    try:
        from routes import chat_routes
        session_mgr = getattr(chat_routes, '_session_mgr', None)
        if session_mgr:
            sections = [{
                'id': s.get('id') or f'section_{idx + 1}',
                'title': s.get('title') or f'章节 {idx + 1}',
                'content': '',
            } for idx, s in enumerate(outline.get('sections') or [])]
            updates = {'outline': outline, 'sections': sections, 'status': status}
            if task_id:
                updates['active_task_id'] = task_id
            session_mgr.update(session_id, **updates)
    except Exception:
        logger.warning('保存飞书大纲到会话失败: session=%s', session_id, exc_info=True)


def _get_session_outline(session_id, user_id):
    try:
        from routes import chat_routes
        session_mgr = getattr(chat_routes, '_session_mgr', None)
        session_obj = session_mgr.get(session_id, user_id=user_id or None) if session_mgr else None
        return getattr(session_obj, 'outline', None) if session_obj else None
    except Exception:
        logger.warning('读取飞书会话大纲失败: session=%s', session_id, exc_info=True)
        return None


def _update_writing_session(session_id, **updates):
    if not session_id or not updates:
        return
    try:
        from routes import chat_routes
        session_mgr = getattr(chat_routes, '_session_mgr', None)
        if session_mgr:
            session_mgr.update(session_id, **updates)
    except Exception:
        logger.warning('更新飞书写作会话失败: session=%s', session_id, exc_info=True)


def _session_cache_from_detail(detail):
    if not detail:
        return None
    return {
        'session_id': detail.get('session_id'),
        'topic': detail.get('topic', ''),
        'status': detail.get('status', 'created'),
        'task_id': detail.get('active_task_id') or '',
        'document_ids': detail.get('document_ids') or [],
        'outline': detail.get('outline'),
    }


def _load_session_detail(session_id, user_id):
    return _call_chat_api('GET', f'/api/chat/session/{session_id}', user_id)


def _try_load_session_detail(session_id, user_id):
    """读取会话详情；找不到时返回 None，避免飞书侧把普通切换失败打成 ERROR。"""
    if not session_id:
        return None
    try:
        from dataclasses import asdict
        from routes import chat_routes
        session_mgr = getattr(chat_routes, '_session_mgr', None)
        session_obj = session_mgr.get(session_id, user_id=user_id or None) if session_mgr else None
        if session_obj:
            return asdict(session_obj)
    except Exception:
        logger.debug('直接读取 writing_session 失败: session=%s', session_id, exc_info=True)

    try:
        return _load_session_detail(session_id, user_id)
    except Exception as exc:
        if '404' in str(exc) or 'Session not found' in str(exc):
            return None
        raise


def _load_recent_sessions(user_id, limit=10):
    return _call_chat_api('GET', f'/api/chat/sessions?limit={limit}', user_id)


def _switch_user_session(user_id, detail):
    cached = _session_cache_from_detail(detail)
    if cached and cached.get('session_id'):
        _user_sessions[user_id] = cached
    return cached


def _status_next_hint(status):
    hints = {
        'created': '发送 `继续` 会开始生成大纲。',
        'researched': '发送 `继续` 会开始生成大纲。',
        'outlined': '发送 `继续` 会启动交互式 workflow。',
        'generating_outline': '大纲正在生成中，发送 `状态` 查看进度。',
        'awaiting_outline_review': '发送 `确认大纲` / `继续` 可继续生成正文，或发送 `修改大纲 <建议>`。',
        'generating': '正文正在生成中，发送 `状态` 查看进度。',
        'awaiting_review': '发送 `预览` 查看文章，或发送 `修改 <建议>` / `发布到 <平台>`。',
        'completed': '发送 `预览` 查看文章，或发送 `发布到 <平台>`。',
        'published': '文章已发布。可以切换其他会话继续处理。',
        'failed': '发送 `继续` 可尝试重新生成。',
    }
    return hints.get(status or '', '发送 `状态` 查看当前进度，或发送 `帮助` 查看指令。')


def _find_latest_queue_task_for_topic(topic):
    """Best-effort fallback: find latest task_queue record by topic/name."""
    if not topic:
        return None
    try:
        import sqlite3
        db_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'data', 'task_queue.db')
        if not os.path.exists(db_path):
            return None
        con = sqlite3.connect(db_path)
        con.row_factory = sqlite3.Row
        try:
            rows = con.execute(
                """
                SELECT id, name, status, progress, current_stage, stage_detail, created_at, updated_at
                FROM task_queue
                WHERE name = ? OR name LIKE ?
                ORDER BY created_at DESC
                LIMIT 1
                """,
                (f'博客: {topic}', f'博客: {topic}%'),
            ).fetchall()
            if not rows:
                return None
            task = dict(rows[0])
            err = con.execute(
                """
                SELECT error
                FROM execution_history
                WHERE task_id = ? AND error IS NOT NULL AND error != ''
                ORDER BY started_at DESC
                LIMIT 1
                """,
                (task.get('id'),),
            ).fetchone()
            if err:
                task['error'] = err['error']
            return task
        finally:
            con.close()
    except Exception:
        logger.debug('读取 task_queue 兜底状态失败: topic=%s', topic, exc_info=True)
        return None


def _load_feishu_task_records(user_id, chat_id, limit=8):
    """读取飞书相关的定时/队列任务，包含尚未生成 writing_session 的失败任务。"""
    try:
        import sqlite3
        db_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'data', 'task_queue.db')
        if not os.path.exists(db_path):
            return []

        records = []

        def loads(value, default):
            try:
                return json.loads(value or '')
            except Exception:
                return default

        def belongs(row_user_id, publish_config, tags):
            tags = tags or []
            if user_id and row_user_id and row_user_id == user_id:
                return True
            if chat_id and publish_config.get('notify_target') == chat_id:
                return True
            return 'feishu' in tags or 'scheduled_review' in tags

        def tag_session_id(tags):
            for tag in tags or []:
                tag = str(tag or '')
                if tag.startswith('session:'):
                    return tag.split(':', 1)[1].strip()
            return ''

        con = sqlite3.connect(db_path)
        con.row_factory = sqlite3.Row
        try:
            cron_rows = con.execute(
                """
                SELECT id, name, enabled, schedule_kind, schedule_at, next_run_at,
                       last_run_at, last_status, last_error, generation_config,
                       publish_config, tags, user_id, created_at, updated_at
                FROM cron_jobs
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (max(limit * 3, 20),),
            ).fetchall()
            for row in cron_rows:
                data = dict(row)
                generation = loads(data.get('generation_config'), {})
                publish = loads(data.get('publish_config'), {})
                tags = loads(data.get('tags'), [])
                if not belongs(data.get('user_id'), publish, tags):
                    continue
                topic = generation.get('topic') or data.get('name') or data.get('id')
                status = data.get('last_status') or ('scheduled' if data.get('enabled') else 'disabled')
                records.append({
                    'id': data.get('id'),
                    'type': 'schedule',
                    'session_id': tag_session_id(tags),
                    'topic': topic,
                    'status': status,
                    'time': data.get('schedule_at') or data.get('next_run_at') or data.get('last_run_at') or data.get('created_at'),
                    'platforms': publish.get('platforms') or ([publish.get('platform')] if publish.get('platform') else []),
                    'error': data.get('last_error') or '',
                    'updated_at': data.get('updated_at') or data.get('created_at'),
                })

            latest_errors = {}
            error_rows = con.execute(
                """
                SELECT task_id, error
                FROM execution_history
                WHERE error IS NOT NULL AND error != ''
                ORDER BY started_at DESC
                LIMIT 100
                """
            ).fetchall()
            for row in error_rows:
                data = dict(row)
                latest_errors.setdefault(data.get('task_id'), data.get('error'))

            task_rows = con.execute(
                """
                SELECT id, name, status, progress, current_stage, stage_detail,
                       generation_config, publish_config, tags, user_id,
                       created_at, updated_at, completed_at
                FROM task_queue
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (max(limit * 4, 30),),
            ).fetchall()
            for row in task_rows:
                data = dict(row)
                generation = loads(data.get('generation_config'), {})
                publish = loads(data.get('publish_config'), {})
                tags = loads(data.get('tags'), [])
                if not belongs(data.get('user_id'), publish, tags):
                    continue
                topic = generation.get('topic') or data.get('name') or data.get('id')
                records.append({
                    'id': data.get('id'),
                    'type': 'queue',
                    'session_id': tag_session_id(tags),
                    'topic': topic,
                    'status': data.get('status') or 'unknown',
                    'time': data.get('completed_at') or data.get('updated_at') or data.get('created_at'),
                    'platforms': publish.get('platforms') or ([publish.get('platform')] if publish.get('platform') else []),
                    'error': latest_errors.get(data.get('id')) or (data.get('stage_detail') if data.get('status') == 'failed' else ''),
                    'updated_at': data.get('updated_at') or data.get('created_at'),
                })
        finally:
            con.close()

        unique = {}
        for item in records:
            key = (item.get('type'), item.get('id'))
            if key not in unique:
                unique[key] = item
        return sorted(unique.values(), key=lambda x: x.get('updated_at') or '', reverse=True)[:limit]
    except Exception:
        logger.debug('读取飞书定时/队列任务失败: user=%s chat=%s', user_id, chat_id, exc_info=True)
        return []


def _revise_outline_with_llm(outline, instructions, topic=''):
    """根据自然语言建议修改大纲，返回新的 outline dict。"""
    from services import get_llm_service

    llm_service = get_llm_service()
    if not llm_service:
        raise RuntimeError('LLM 服务不可用，无法根据自然语言修改大纲')

    prompt = f"""请根据用户建议修改博客大纲，并只返回严格 JSON，不要返回 Markdown 代码块。

主题：{topic}

当前大纲 JSON：
{json.dumps(outline or {}, ensure_ascii=False, indent=2)}

用户修改建议：
{instructions}

返回要求：
1. 保持原有 JSON 字段结构，至少包含 title 和 sections。
2. sections 中尽量保留 id、title、content_outline、target_words 等已有字段。
3. 只返回修改后的 JSON 对象。"""

    response = llm_service.chat(
        [
            {'role': 'system', 'content': '你是专业技术博客策划编辑，擅长根据审核意见调整文章大纲。'},
            {'role': 'user', 'content': prompt},
        ],
        response_format={'type': 'json_object'},
        caller='feishu_revise_outline',
    )
    if not response:
        raise RuntimeError('LLM 未返回修改后的大纲')

    revised = json.loads(response)
    if not isinstance(revised, dict) or not revised.get('sections'):
        raise RuntimeError('LLM 返回的大纲格式不正确')
    return revised


def _handle_file_message(chat_id, user_id, message_id, content, resource_type, app=None):
    file_key, filename = _extract_file_payload(content)
    if not file_key:
        _reply_feishu_message(message_id, '没有在消息里找到文件标识，暂时无法下载这个附件。')
        return

    try:
        from services.document_ingest_service import (
            create_document_from_path,
            is_supported_document,
        )
        if not is_supported_document(filename):
            _reply_feishu_message(
                message_id,
                f'暂不支持这个文件类型：{filename}\n目前支持 PDF、Markdown、TXT。',
            )
            return

        _reply_feishu_message(message_id, f'已收到资料「{filename}」，正在下载并解析。')
        file_path = _download_feishu_resource(message_id, file_key, resource_type, filename, app=app)
        doc_id = create_document_from_path(file_path, filename, app=app, parse_async=True)

        session = _user_sessions.get(user_id)
        bindable_statuses = {'idle', 'created', 'searching', 'outlined', 'awaiting_review', 'completed'}
        if session and session.get('session_id') and session.get('status') in bindable_statuses:
            document_ids = _append_document_to_session(session['session_id'], doc_id, user_id)
            session['document_ids'] = document_ids
            _send_card(chat_id, '📎 资料已绑定到当前会话', [
                _md_element(f'**文件**：{filename}\n**文档 ID**：`{doc_id}`'),
                _hr_element(),
                _md_element('解析完成后，发送 `写作` 或 `生成` 会自动带上这份资料。'),
            ], header_color='green')
        else:
            _user_pending_documents[user_id].append(doc_id)
            _send_card(chat_id, '📎 资料已暂存', [
                _md_element(f'**文件**：{filename}\n**文档 ID**：`{doc_id}`'),
                _hr_element(),
                _md_element('接下来创建或生成新主题时，会自动使用这份资料。'),
            ], header_color='green')
    except Exception as exc:
        logger.exception('处理飞书文件失败: message=%s', message_id)
        _reply_feishu_message(message_id, f'资料处理失败：{str(exc)[:200]}')


# ========== 进度轮询推送 ==========

def _sync_completed_blog_to_session(session_id, topic, outputs):
    """Write full workflow markdown back to the chat writing session."""
    markdown = outputs.get('markdown') or ''
    if not markdown:
        return False

    outline = outputs.get('outline') or {'title': topic, 'sections': []}
    section_count = outputs.get('section_count') or outputs.get('sections_count') or 1
    sections = [{
        'id': 'full_article',
        'title': outline.get('title') or topic,
        'content': markdown,
    }]

    try:
        from routes import chat_routes
        session_mgr = getattr(chat_routes, '_session_mgr', None)
        if not session_mgr:
            return False
        session_mgr.update(
            session_id,
            outline=outline,
            sections=sections,
            markdown_content=markdown,
            status='awaiting_review',
        )
        logger.info(
            '完整 workflow 结果已同步到飞书写作会话: session=%s, sections=%s, markdown=%s',
            session_id, section_count, len(markdown),
        )
        return True
    except Exception:
        logger.warning('同步完整 workflow 结果到写作会话失败: session=%s', session_id, exc_info=True)
        return False


def _start_full_workflow_generation(topic, app=None, document_ids=None):
    """Start the same full BlogService/LangGraph generation path used by the frontend."""
    from services import get_blog_service, get_task_manager

    document_ids = list(document_ids or [])
    document_knowledge = _load_document_knowledge(document_ids)

    blog_service = get_blog_service()
    if not blog_service:
        raise RuntimeError('博客生成服务不可用')

    task_manager = get_task_manager()
    task_id = task_manager.create_task()

    try:
        from routes.blog_routes import _record_task_to_queue
        if not app:
            app = current_app._get_current_object()
        with app.app_context():
            _record_task_to_queue(task_id, topic, 'problem-solution', FEISHU_BLOG_TARGET_LENGTH, '')
    except Exception:
        logger.debug('飞书任务写入队列统计失败: %s', task_id, exc_info=True)

    blog_service.generate_async(
        task_id=task_id,
        topic=topic,
        article_type='problem-solution',
        target_audience='beginner',
        audience_adaptation='default',
        target_length=FEISHU_BLOG_TARGET_LENGTH,
        source_material=None,
        document_ids=document_ids,
        document_knowledge=document_knowledge,
        image_style='',
        generate_cover_video=False,
        video_aspect_ratio='16:9',
        custom_config=None,
        deep_thinking=False,
        background_investigation=True,
        interactive=True,
        task_manager=task_manager,
        app=app,
    )
    return task_id


def _resume_full_workflow_generation(task_id, outline=None):
    from services import get_blog_service

    blog_service = get_blog_service()
    if not blog_service:
        raise RuntimeError('博客生成服务不可用')
    action = 'edit' if outline else 'accept'
    success = blog_service.resume_generation(task_id, action=action, outline=outline)
    if not success:
        raise RuntimeError('任务不存在或当前不在大纲确认阶段')
    return True


def _poll_task_progress(task_id, chat_id, user_id, topic, session_id=None):
    """轮询任务进度，关键节点主动推送飞书卡片通知。"""
    from services.task_service import TaskManager
    tm = TaskManager()

    last_stage = ''
    poll_interval = 5  # 秒
    max_wait = int(os.getenv('FEISHU_PROGRESS_WATCH_MAX_WAIT', '7200'))  # 默认最多等 2 小时
    elapsed = 0

    while elapsed < max_wait:
        time.sleep(poll_interval)
        elapsed += poll_interval

        task = tm.get_task(task_id)
        if not task:
            break

        # P0：大纲生成完成，等待用户确认/修改
        interrupt_like = (
            task.status == 'awaiting_outline_review'
            or task.current_stage == 'outline_review'
            or str(task.current_stage or '').strip() == '__interrupt__'
        )
        if interrupt_like:
            outline = (task.outputs or {}).get('outline') or {}
            if session_id and outline:
                _save_outline_to_session(
                    session_id, user_id, outline,
                    status='awaiting_outline_review',
                    task_id=task_id,
                )
            should_notify_outline = False
            with _outline_notified_lock:
                if task_id not in _outline_notified_task_ids:
                    _outline_notified_task_ids.add(task_id)
                    should_notify_outline = True
            if should_notify_outline:
                elements = []
                if outline:
                    elements.append(_md_element(_format_outline_markdown(outline)))
                    elements.append(_hr_element())
                    elements.append(_md_element(
                        '请审核大纲后发送：\n'
                        '• `确认大纲` / `继续写作` — 按此大纲继续生成正文\n'
                        '• `修改大纲 <你的建议>` — 先调整大纲，再继续确认'
                    ))
                else:
                    elements.append(_md_element(
                        '检测到 workflow 已暂停在大纲确认节点，但当前进程没有拿到大纲内容。\n'
                        '这通常是旧版本运行过程中的状态同步缺失。请重启后端后重新生成，或发送 `写作` 重新启动。'
                    ))
                _send_card(chat_id, f'📋 大纲待确认：{topic}', elements, header_color='orange')
                _user_sessions[user_id] = {
                    **_user_sessions.get(user_id, {}),
                    'status': 'awaiting_outline_review',
                    'task_id': task_id,
                    'outline': outline,
                }
            continue

        # 阶段变化时推送进度
        if task.current_stage and task.current_stage != last_stage:
            last_stage = task.current_stage
            stage_names = {
                'analyze': '📊 分析主题',
                'metaphor': '🎭 构思比喻',
                'outline': '📋 生成大纲',
                'research': '🔍 调研搜索',
                'content': '✍️ 撰写内容',
                'image': '🎨 生成配图',
                'review': '🔍 审阅优化',
                'assemble': '📦 组装文章',
            }
            stage_label = stage_names.get(last_stage, f'⚙️ {last_stage}')
            progress = task.overall_progress or 0
            bar = _progress_bar(progress)
            _send_card(chat_id, f'⏳ 生成中：{topic}', [
                _md_element(f'**当前阶段**：{stage_label}'),
                _md_element(f'**总体进度**：{bar} {progress}%'),
            ], header_color='blue',
               template_key='progress',
               variables={'topic': topic, 'stage': stage_label, 'progress': f'{progress}%'})

        # 完成
        if task.status == 'completed':
            outputs = task.outputs or {}
            word_count = outputs.get('word_count', 0)
            section_count = outputs.get('section_count') or outputs.get('sections_count') or 0
            markdown = outputs.get('markdown') or ''
            if not markdown:
                _send_card(chat_id, f'❌ 生成失败：{topic}', [
                    _md_element('生成流程结束，但正文为空。请检查后端日志后重试。'),
                ], header_color='red')
                _user_sessions[user_id] = {
                    **_user_sessions.get(user_id, {}),
                    'status': 'failed',
                }
                return

            if session_id:
                _sync_completed_blog_to_session(session_id, topic, outputs)

            preview = markdown[:2500]
            if len(markdown) > len(preview):
                preview += '\n\n...(预览已截断)'
            _send_card(chat_id, f'✅ 待审核：{topic}', [
                _md_element(
                    f'**字数**：~{word_count}\n'
                    f'**章节**：{section_count}\n'
                ),
                _hr_element(),
                _md_element(preview),
                _hr_element(),
                _md_element(
                    '请审核后发送：\n'
                    '• `修改 <你的建议>` — Agent 修改后再次送审\n'
                    '• `发布` — 查看发布确认提示\n'
                    '• `确认发布` — 确认后执行外部发布'
                ),
            ], header_color='green',
               template_key='completed',
               variables={'topic': topic, 'word_count': str(word_count), 'section_count': str(section_count)})
            _user_sessions[user_id] = {
                **_user_sessions.get(user_id, {}),
                'status': 'awaiting_review',
            }
            return


def _enqueue_feishu_notification(task_id, chat_id, user_id, topic, stage='progress'):
    """写一条飞书通知到 notification_outbox（dedupe 幂等；由 Worker/分发器发送）。"""
    from services.notifications import NotificationOutbox, make_dedupe_key

    elements = [
        _md_element(f'**主题**：{topic}\n**任务 ID**：`{task_id}`'),
        _hr_element(),
        _note_element('完成后会自动通知你'),
    ]
    try:
        NotificationOutbox().enqueue(
            kind='feishu_card',
            target=chat_id,
            template='task_progress',
            payload={
                'title': f'🚀 开始写作：{topic}',
                'elements': elements,
                'header_color': 'blue',
                'template_key': 'task_started',
                'variables': {'topic': topic, 'task_id': task_id},
            },
            task_id=task_id,
            user_id=user_id,
            channel='feishu',
            stage=stage,
            dedupe_key=make_dedupe_key(task_id, 'feishu_card', stage, chat_id or ''),
        )
    except Exception as exc:
        logger.warning('写入飞书通知 Outbox 失败（降级为同步发送）: %s', exc)
        try:
            _send_card(chat_id, f'🚀 开始写作：{topic}', elements, header_color='blue',
                       template_key='task_started', variables={'topic': topic, 'task_id': task_id})
        except Exception:
            pass


def _progress_bar(percent, length=10):
    """生成文本进度条。"""
    filled = int(length * percent / 100)
    return '█' * filled + '░' * (length - filled)


def _start_progress_watcher(task_id, chat_id, user_id, topic, session_id=None):
    """启动进度轮询线程；若启用 Redis Outbox 模式则同时写入 Outbox。"""
    if os.getenv('QUEUE_BACKEND', 'local').lower() == 'redis':
        try:
            _enqueue_feishu_notification(task_id, chat_id, user_id, topic, stage='task_started')
        except Exception:
            logger.debug('写入飞书 Outbox 通知失败: task=%s', task_id, exc_info=True)
    with _watching_lock:
        if task_id in _watching_task_ids:
            logger.info('忽略重复进度 watcher: task=%s', task_id)
            return
        _watching_task_ids.add(task_id)

    def run_watcher():
        try:
            _poll_task_progress(task_id, chat_id, user_id, topic, session_id)
        finally:
            with _watching_lock:
                _watching_task_ids.discard(task_id)

    threading.Thread(
        target=run_watcher,
        daemon=True,
    ).start()


def _ensure_session_entry(user_id, **fields):
    """写飞书会话字段（Redis hash 优先，进程内 dict 兜底）。"""
    if _session_redis is not None:
        view = _get_user_session(user_id)
        for k, v in fields.items():
            view[k] = v
        return
    _user_sessions.setdefault(user_id, {}).update(fields)


# ========== 意图识别 ==========

def _strip_topic_wrappers(topic):
    """Normalize topic text extracted from natural language commands."""
    topic = topic.strip()
    topic = re.sub(r'^[《<「“"\']+', '', topic)
    topic = re.sub(r'[》>」”"\']+$', '', topic)
    return topic.strip(' \t\r\n，,。.!！?？：:')


def _extract_generation_topic(text):
    """Extract a topic from natural Chinese blog generation requests."""
    patterns = [
        r'^(?:帮我|请|麻烦)?\s*(?:生成|写|撰写|创作)\s*一?篇?\s*(?:关于|有关|围绕)\s*(.+?)\s*(?:的)?\s*(?:博客|文章|博文|技术博客)?\s*$',
        r'^(?:帮我|请|麻烦)?\s*(?:生成|写|撰写|创作)\s*一?篇?\s*(?:博客|文章|博文|技术博客)\s*[:：]\s*(.+?)\s*$',
    ]
    for pattern in patterns:
        m = re.match(pattern, text, re.IGNORECASE)
        if m:
            topic = _strip_topic_wrappers(m.group(1))
            if topic:
                return topic
    return ''


def _parse_intent(text):
    """解析用户消息意图，映射到对话式写作 API 操作。"""
    t = text.strip()

    # 写 <主题> — 一键生成
    m = re.match(r'^写[写作]?\s+(.+)', t)
    if m:
        return {'action': 'write_full', 'topic': m.group(1).strip()}

    # 自然语言一键生成：生成一篇关于 <主题> 的博客
    topic = _extract_generation_topic(t)
    if topic:
        return {'action': 'write_full', 'topic': topic}

    # 新话题 <主题>
    m = re.match(r'^(新话题|新主题|new)\s+(.+)', t, re.IGNORECASE)
    if m:
        return {'action': 'create', 'topic': m.group(2).strip()}

    m = re.match(r'^(切换到|切换|选择|打开|使用|switch)\s*(.+)', t, re.IGNORECASE)
    if m:
        return {'action': 'switch_session', 'target': m.group(2).strip()}

    if re.match(r'^(继续|继续当前|继续会话|resume)$', t, re.IGNORECASE):
        return {'action': 'continue_session'}

    if re.match(r'^(继续草稿|完善草稿|整理草稿|草稿成文|完成草稿|finalize\s+draft)$', t, re.IGNORECASE):
        return {'action': 'finalize_draft'}

    if re.match(r'^(搜索|调研|research|search)', t, re.IGNORECASE):
        return {'action': 'search'}

    if re.match(r'^(大纲|outline)', t, re.IGNORECASE):
        return {'action': 'outline'}

    if re.match(r'^(确认大纲|大纲确认|大纲通过|通过大纲|确认继续|继续写作|继续生成|outline\s+ok|approve\s+outline)', t, re.IGNORECASE):
        return {'action': 'confirm_outline'}

    m = re.match(r'^(修改大纲|调整大纲|改大纲|outline\s+edit)\s*[:：]?\s*(.+)', t, re.IGNORECASE | re.DOTALL)
    if m:
        return {'action': 'revise_outline', 'instructions': m.group(2).strip()}

    if re.match(r'^(写作|开始写|生成|generate|write)', t, re.IGNORECASE):
        return {'action': 'generate'}

    if re.match(r'^(预览|preview)', t, re.IGNORECASE):
        return {'action': 'preview'}

    m = re.match(r'^(修改|调整|改一下|revision)\s*[:：]?\s*(.+)', t, re.IGNORECASE | re.DOTALL)
    if m:
        return {'action': 'revise', 'instructions': m.group(2).strip()}

    m = re.match(
        r'^(确认发布|无需修改[，,、\s]*发布|不需要修改[，,、\s]*发布)'
        r'\s*(?:到|至|发到)?\s*(.*)$',
        t,
        re.IGNORECASE | re.DOTALL,
    )
    if m:
        return {
            'action': 'confirm_publish',
            'platforms': _parse_publish_platforms(m.group(2)),
        }

    m = re.match(r'^(绑定账号|绑定|扫码绑定|bind)\s*(.*)$', t, re.IGNORECASE | re.DOTALL)
    if m:
        return {'action': 'bind_publish_account', 'platforms': _parse_publish_platforms(m.group(2))}

    m = re.match(r'^(解绑账号|解除绑定|解绑|unbind)\s*(.*)$', t, re.IGNORECASE | re.DOTALL)
    if m:
        return {'action': 'unbind_publish_account', 'platforms': _parse_publish_platforms(m.group(2))}

    if re.match(r'^(绑定状态|账号状态|发布账号|publish\s+accounts?)$', t, re.IGNORECASE):
        return {'action': 'publish_account_status'}

    m = re.match(
        r'^(?:定时审核|定时生成审核|schedule\s+review)\s+'
        r'(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2})\s+'
        r'(.+?)(?:\s+(?:到|至|发布到|to)\s*(.+))?$',
        t,
        re.IGNORECASE | re.DOTALL,
    )
    if m:
        return {
            'action': 'schedule_review',
            'scheduled_at': m.group(1).replace(' ', 'T'),
            'topic': m.group(2).strip(),
            'platforms': _parse_publish_platforms(m.group(3)),
        }

    if re.match(r'^(查看发布|发布结果|查看链接|打开文章|查看文章|发布链接|publish\s+result)', t, re.IGNORECASE):
        return {'action': 'view_publish_results'}

    m = re.match(r'^(发布|publish)\s*(?:到|至|发到)?\s*(.*)$', t, re.IGNORECASE | re.DOTALL)
    if m:
        return {'action': 'publish_request', 'platforms': _parse_publish_platforms(m.group(2))}

    if re.match(r'^(状态|status)', t, re.IGNORECASE):
        return {'action': 'status'}

    if re.match(r'^(帮助|help|/help|\?)', t, re.IGNORECASE):
        return {'action': 'help'}

    if re.match(r'^(列表|类别查看|列表查看|任务列表|查看任务|失败任务|list|tasks|我的文章)', t, re.IGNORECASE):
        return {'action': 'list'}

    return {'action': 'auto', 'text': t}


HELP_TEXT = """📝 vibe-blog 对话式写作

指令：
• 写 <主题> — 启动 workflow，先生成大纲待确认
• 新话题 <主题> — 创建写作会话
• 搜索 — 调研当前主题
• 大纲 — 生成文章大纲
• 写作 — 生成大纲；大纲审核阶段表示确认继续
• 确认大纲 / 继续写作 — 确认 P0 大纲并继续生成正文
• 修改大纲 <建议> — P0 阶段调整大纲
• 预览 — 预览文章
• 继续草稿 / 完善草稿 — 将失败草稿整理成可发布文章
• 修改 <建议> — P1 阶段按审核建议修改全文
• 发布 / 发布到 csdn, 知乎 — 查看发布确认
• 确认发布 / 确认发布到 csdn, 知乎 — 执行外部发布
• 查看发布 / 发布结果 — 查看已发布平台和链接
• 发送 PDF/Markdown/TXT 文件 — 作为当前或下一篇博客的补充资料
• 状态 — 查看当前进度
• 列表 — 查看所有文章
• 切换到 <编号/session_id> — 切换当前操作的博客
• 继续 — 根据当前博客状态继续下一步
• 帮助 — 显示此帮助

直接发送主题也可以开始写作！"""


# ========== 内部 API 调用 ==========

def _call_chat_api(method, path, user_id, body=None):
    """调用 vibe-blog 对话式写作 API。"""
    url = f'{VIBE_BLOG_INTERNAL}{path}'
    headers = {'Content-Type': 'application/json'}
    if user_id:
        headers['X-User-Id'] = user_id

    try:
        if method == 'GET':
            resp = requests.get(url, headers=headers, timeout=FEISHU_INTERNAL_API_TIMEOUT)
        else:
            resp = requests.post(
                url, headers=headers, json=body or {}, timeout=FEISHU_INTERNAL_API_TIMEOUT
            )

        if not resp.ok:
            try:
                payload = resp.json()
                message = payload.get('error') or payload.get('message') or str(payload)
            except Exception:
                message = resp.text[:300]
            raise Exception(f'API {resp.status_code}: {message}')
        return resp.json()
    except Exception as e:
        logger.error('调用对话式写作 API 失败: %s %s → %s', method, path, e)
        raise


def _platform_display_name(platform):
    names = {
        'csdn': 'CSDN',
        'zhihu': '知乎',
        'juejin': '掘金',
        'xiaohongshu': '小红书',
    }
    return names.get((platform or '').lower(), platform or '未知平台')


SUPPORTED_PUBLISH_PLATFORMS = {'csdn', 'zhihu', 'juejin', 'xiaohongshu'}


def _normalize_publish_platform(raw):
    value = (raw or '').strip().lower()
    value = value.strip(' ，,、;；')
    aliases = {
        'csdn': 'csdn',
        'c': 'csdn',
        '知乎': 'zhihu',
        'zhihu': 'zhihu',
        '掘金': 'juejin',
        'juejin': 'juejin',
        '小红书': 'xiaohongshu',
        'xiaohongshu': 'xiaohongshu',
        'xhs': 'xiaohongshu',
        '小紅書': 'xiaohongshu',
    }
    return aliases.get(value, value)


def _unsupported_publish_platforms(platforms):
    return [p for p in (platforms or []) if p not in SUPPORTED_PUBLISH_PLATFORMS]


def _parse_publish_platforms(text):
    raw = (text or '').strip()
    if not raw:
        return []
    raw = re.sub(r'^(到|至|发布到|发到)\s*', '', raw, flags=re.IGNORECASE)
    raw = re.sub(r'(或者|或|和|与|以及|及|\+|&)', ',', raw, flags=re.IGNORECASE)
    parts = re.split(r'[，,、/;；\s]+', raw)
    platforms = []
    for part in parts:
        platform = _normalize_publish_platform(part)
        if platform and platform not in platforms:
            platforms.append(platform)
    return platforms


def _get_publish_cookies_for_platform(platform):
    """复用聊天发布 API 的 Cookie 读取逻辑，只做存在性预检，不记录敏感内容。"""
    try:
        from routes.chat_routes import _load_publish_cookies
        return _load_publish_cookies(platform)
    except Exception:
        logger.warning('飞书发布 Cookie 预检失败: platform=%s', platform, exc_info=True)
        return []


def _has_publish_login_for_platform(platform):
    """判断发布平台是否已有 Cookie 或扫码绑定登录态。"""
    if _get_publish_cookies_for_platform(platform):
        return True
    try:
        from services.publish_account_service import PublishAccountService
        return bool(PublishAccountService().get_state_path(platform))
    except Exception:
        logger.warning('飞书发布绑定账号预检失败: platform=%s', platform, exc_info=True)
        return False


# ========== 会话管理（内存缓存，按 user_id 隔离） ==========

# 飞书用户活跃会话：优先存 Redis hash `vb:feishu:user:<open_id>`（TTL 7 天，多进程共享）；
# Redis 不可用时退化到进程内 dict。
_session_redis = None
try:
    from services.redis_client import get_redis as _get_redis_client, ping as _redis_ping

    if os.getenv('FEISHU_SESSION_REDIS', 'true').lower() == 'true':
        _candidate = _get_redis_client()
        if _redis_ping(_candidate):
            _session_redis = _candidate
except Exception:
    _session_redis = None

_SESSION_TTL = 7 * 24 * 3600
_user_sessions = {}


class _SessionView(dict):
    """让 `_user_sessions[user_id]` 读写同时落到 Redis hash 的兼容视图。"""

    def __init__(self, user_id):
        super().__init__()
        self._uid = user_id
        loaded = {}
        if _session_redis is not None:
            try:
                loaded = _session_redis.hgetall(f'vb:feishu:user:{user_id}') or {}
            except Exception:
                loaded = {}
        if not loaded and user_id in _user_sessions:
            loaded = dict(_user_sessions[user_id])
        dict.update(self, loaded)

    def __setitem__(self, key, value):
        dict.__setitem__(self, key, value)
        if _session_redis is not None:
            try:
                _session_redis.hset(f'vb:feishu:user:{self._uid}', key, str(value))
                _session_redis.expire(f'vb:feishu:user:{self._uid}', _SESSION_TTL)
            except Exception:
                pass
        else:
            _user_sessions.setdefault(self._uid, {})[key] = value


def _get_user_session(user_id):
    return _SessionView(user_id) if user_id else None


# ========== 消息处理核心 ==========

def _handle_message(chat_id, user_id, text, message_id, app=None):
    """处理飞书消息，路由到对话式写作 API。按 user_id 隔离会话。"""
    intent = _parse_intent(text)
    session = (_get_user_session(user_id) if _session_redis is not None else _user_sessions.get(user_id)) if user_id else None

    # 服务重启后，从 SQLite 持久化会话恢复该用户最近一次上下文。
    if not session and intent['action'] not in ('write_full', 'create', 'help', 'list'):
        try:
            sessions = _call_chat_api('GET', '/api/chat/sessions?limit=1', user_id)
            if sessions:
                latest = sessions[0]
                session = {
                    'session_id': latest['session_id'],
                    'topic': latest['topic'],
                    'status': latest['status'],
                }
                _user_sessions[user_id] = session
        except Exception:
            logger.warning('恢复飞书用户会话失败: user=%s', user_id, exc_info=True)

    # 审核阶段允许直接发送自然语言建议，无需强制加“修改”前缀。
    if intent['action'] == 'auto' and session and session.get('status') == 'awaiting_review':
        intent = {'action': 'revise', 'instructions': intent['text']}

    # P0：大纲审核阶段允许直接说修改建议；“写作/生成”视为确认大纲。
    if session and session.get('status') == 'awaiting_outline_review':
        if intent['action'] == 'auto':
            intent = {'action': 'revise_outline', 'instructions': intent['text']}
        elif intent['action'] == 'revise':
            intent = {'action': 'revise_outline', 'instructions': intent['instructions']}
        elif intent['action'] == 'generate':
            intent = {'action': 'confirm_outline'}

    def reply_text(msg):
        _reply_feishu_message(message_id, msg)

    def reply_card(title, elements, color='blue', tpl=None, tpl_vars=None):
        _reply_card(message_id, title, elements, color,
                    template_key=tpl, variables=tpl_vars)

    def send_card(title, elements, color='blue', tpl=None, tpl_vars=None):
        _send_card(chat_id, title, elements, color,
                   template_key=tpl, variables=tpl_vars)

    def ensure_documents_ready(document_ids):
        if not document_ids:
            return True
        ready, pending, errors = _document_status_report(document_ids)
        if errors:
            lines = '\n'.join(f'• {name}: {err}' for name, err in errors[:5])
            reply_card('⚠️ 资料解析失败', [
                _md_element(lines),
                _hr_element(),
                _md_element('请重新上传资料，或发送不带资料的新主题。'),
            ], color='orange')
            return False
        if pending:
            lines = '\n'.join(f'• {name}: {status}' for name, status in pending[:5])
            reply_card('⏳ 资料仍在解析', [
                _md_element(lines),
                _hr_element(),
                _md_element('请稍等片刻后再发送 `写作` 或重新发送生成指令。'),
            ], color='blue')
            return False
        return len(ready) == len(document_ids)

    try:
        # ---- 定时生成，完成后发飞书审核 ----
        if intent['action'] == 'schedule_review':
            topic = (intent.get('topic') or '').strip()
            scheduled_at = (intent.get('scheduled_at') or '').strip()
            platforms = intent.get('platforms') or [_normalize_publish_platform(os.getenv('FEISHU_PUBLISH_PLATFORM', 'csdn'))]
            unsupported = _unsupported_publish_platforms(platforms)
            if unsupported:
                reply_card('⚠️ 不支持的发布平台', [
                    _md_element(
                        f'无法识别：**{"、".join(unsupported)}**\n\n'
                        '当前支持：`csdn`、`zhihu`、`juejin`、`xiaohongshu`。'
                    ),
                ], color='orange')
                return
            if not topic or not scheduled_at:
                reply_card('⚠️ 定时审核格式不完整', [
                    _md_element(
                        '请使用：\n'
                        '`定时审核 2026-07-25 21:30 Redis 性能优化 到 CSDN`\n\n'
                        '也支持英文：\n'
                        '`schedule review 2026-07-25 21:30 Redis performance to csdn`'
                    ),
                ], color='orange')
                return

            try:
                from datetime import datetime as _datetime, timedelta as _timedelta
                scheduled_dt = _datetime.fromisoformat(scheduled_at)
                if scheduled_dt <= _datetime.now():
                    example_time = (_datetime.now() + _timedelta(minutes=30)).strftime('%Y-%m-%d %H:%M')
                    reply_card('⚠️ 定时审核时间已过', [
                        _md_element(
                            f'执行时间：`{scheduled_at}`\n'
                            f'当前时间：`{_datetime.now().strftime("%Y-%m-%dT%H:%M")}`\n\n'
                            '请设置一个未来时间，例如：\n'
                            f'`定时审核 {example_time} Redis 性能优化 到 CSDN`'
                        ),
                    ], color='orange')
                    return
            except ValueError:
                reply_card('⚠️ 定时审核时间格式不正确', [
                    _md_element('请使用：`YYYY-MM-DD HH:mm`，例如：`2026-07-30 21:30`。'),
                ], color='orange')
                return

            article_type = os.getenv('FEISHU_BLOG_ARTICLE_TYPE', 'tutorial')
            document_ids = _take_pending_documents(user_id)
            try:
                created_session = _call_chat_api('POST', '/api/chat/session', user_id, {
                    'topic': topic,
                    'article_type': article_type,
                    'target_length': FEISHU_BLOG_TARGET_LENGTH,
                    'document_ids': document_ids,
                })
                session_id = created_session.get('session_id')
                if not session_id:
                    raise RuntimeError('创建 writing_session 未返回 session_id')
                _update_writing_session(
                    session_id,
                    status='scheduled_review',
                    document_ids=document_ids,
                )
            except Exception as exc:
                reply_card('❌ 定时审核会话创建失败', [
                    _md_element(f'原因：`{str(exc)[:300]}`'),
                ], color='red')
                return

            payload = {
                'name': f'飞书定时审核: {topic[:30]}',
                'description': '由飞书创建：定时生成博客，完成后发送飞书审核卡片',
                'trigger': {
                    'type': 'once',
                    'scheduled_at': scheduled_at,
                    'timezone': 'Asia/Shanghai',
                },
                'generation': {
                    'topic': topic,
                    'article_type': article_type,
                    'target_length': FEISHU_BLOG_TARGET_LENGTH,
                },
                'publish': {
                    'auto_publish': True,
                    'require_review': True,
                    'platforms': platforms,
                    'notify_channel': 'feishu',
                    'notify_target': chat_id,
                },
                'timeout_seconds': int(os.getenv('FEISHU_SCHEDULED_REVIEW_TIMEOUT', '3600')),
                'tags': ['feishu', 'scheduled_review', f'session:{session_id}'],
                'user_id': user_id,
            }
            try:
                resp = requests.post(
                    f'{VIBE_BLOG_INTERNAL}/api/scheduler/tasks',
                    headers={'Content-Type': 'application/json'},
                    json=payload,
                    timeout=30,
                )
                if not resp.ok:
                    try:
                        err = resp.json().get('error') or resp.text[:300]
                    except Exception:
                        err = resp.text[:300]
                    raise RuntimeError(err)
                created = resp.json()
            except Exception as exc:
                reply_card('❌ 定时审核任务创建失败', [
                    _md_element(f'原因：`{str(exc)[:300]}`'),
                ], color='red')
                return

            _user_sessions[user_id] = {
                **(_user_sessions.get(user_id) or {}),
                'session_id': session_id,
                'topic': topic,
                'status': 'scheduled_review',
                'scheduled_task_id': created.get('task_id'),
                'pending_publish_platforms': platforms,
                'document_ids': document_ids,
            }
            _update_writing_session(session_id, active_task_id=created.get('task_id') or '')

            reply_card('⏰ 定时审核任务已创建', [
                _md_element(
                    f'**主题**：{topic}\n'
                    f'**执行时间**：`{scheduled_at}`\n'
                    f'**会话 ID**：`{session_id}`\n'
                    f'**默认发布平台**：{"、".join(_platform_display_name(p) for p in platforms)}\n'
                    f'**任务 ID**：`{created.get("task_id")}`\n\n'
                    '这篇博客已经进入写作会话列表；到点后会继续推进同一个会话，并把文章发回飞书等待你审核。'
                ),
            ], color='green')
            return

        # ---- 发布账号绑定 / 状态 ----
        if intent['action'] in ('publish_account_status', 'bind_publish_account', 'unbind_publish_account'):
            try:
                from services.publish_account_service import PublishAccountService
                account_service = PublishAccountService()
            except Exception as exc:
                reply_card('❌ 发布账号服务不可用', [
                    _md_element(f'初始化发布账号绑定服务失败：`{str(exc)[:300]}`'),
                ], color='red')
                return

            if intent['action'] == 'publish_account_status':
                statuses = account_service.list_status()
                lines = [
                    f'• **{item.get("platform_name") or item.get("platform")}**：'
                    f'{"已绑定" if item.get("bound") else "未绑定"}'
                    f'{("，更新：" + item.get("updated_at")) if item.get("updated_at") else ""}'
                    for item in statuses
                ]
                reply_card('🔐 发布账号绑定状态', [
                    _md_element('\n'.join(lines)),
                    _hr_element(),
                    _md_element('可发送 `绑定 CSDN` / `绑定 juejin` / `绑定 zhihu` / `绑定 xiaohongshu` 进行扫码绑定。'),
                ], color='blue')
                return

            platforms = intent.get('platforms') or []
            if not platforms:
                reply_card('⚠️ 请指定要绑定的平台', [
                    _md_element('示例：`绑定 CSDN`、`绑定 juejin`、`解绑 zhihu`、`绑定状态`'),
                ], color='orange')
                return

            unsupported = _unsupported_publish_platforms(platforms)
            if unsupported:
                reply_card('⚠️ 不支持的平台', [
                    _md_element(
                        f'无法识别：**{"、".join(unsupported)}**\n\n'
                        '当前支持：`csdn`、`zhihu`、`juejin`、`xiaohongshu`。'
                    ),
                ], color='orange')
                return

            if intent['action'] == 'unbind_publish_account':
                lines = []
                for platform in platforms:
                    removed = account_service.remove(platform)
                    lines.append(
                        f'• **{_platform_display_name(platform)}**：{"已解除绑定" if removed else "原本未绑定"}'
                    )
                reply_card('🔓 发布账号解绑结果', [_md_element('\n'.join(lines))], color='green')
                return

            platform = platforms[0]
            reply_card('🔐 开始扫码绑定', [
                _md_element(
                    f'平台：**{_platform_display_name(platform)}**\n\n'
                    '后端会在运行后端的这台电脑上打开浏览器窗口。请在浏览器中扫码/登录，完成后我会把结果发回飞书。\n\n'
                    '如果后端跑在云服务器或无桌面环境，建议先在前端页面完成绑定。'
                ),
            ], color='blue')

            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:
                result = loop.run_until_complete(account_service.bind(platform, timeout_seconds=180))
            finally:
                loop.close()

            if result.get('success'):
                account = result.get('account') or {}
                send_card('✅ 发布账号绑定成功', [
                    _md_element(
                        f'平台：**{account.get("platform_name") or _platform_display_name(platform)}**\n'
                        f'更新时间：`{account.get("updated_at") or ""}`\n\n'
                        f'后续可直接发送 `发布到 {_platform_display_name(platform)}`，不需要再配置 Cookie。'
                    ),
                ], color='green')
            else:
                send_card('❌ 发布账号绑定失败', [
                    _md_element(result.get('message') or result.get('error') or '绑定失败'),
                ], color='red')
            return

        # ---- 帮助 ----
        if intent['action'] == 'help':
            reply_card('📝 vibe-blog 对话式写作', [
                _md_element(
                    '**指令列表**\n'
                    '• `写 <主题>` — 启动 workflow，先生成大纲待确认\n'
                    '• `新话题 <主题>` — 创建写作会话\n'
                    '• `搜索` — 调研当前主题\n'
                    '• `大纲` — 生成文章大纲\n'
                    '• `写作` — 生成大纲；大纲审核阶段表示确认继续\n'
                    '• `确认大纲` / `继续写作` — 确认 P0 大纲并继续生成正文\n'
                    '• `修改大纲 <建议>` — P0 阶段调整大纲\n'
                    '• `预览` — 预览文章\n'
                    '• `继续草稿` / `完善草稿` — 将失败草稿整理成可发布文章\n'
                    '• `修改 <建议>` — P1 阶段按审核建议修改\n'
                    '• `发布` / `发布到 csdn, 知乎` — 查看发布确认\n'
                    '• `确认发布` / `确认发布到 csdn, 知乎` — 执行外部发布\n'
                    '• `查看发布` / `发布结果` — 查看已发布平台和链接\n'
                    '• `绑定状态` / `绑定 CSDN` / `解绑 CSDN` — 查看或管理发布平台账号绑定\n'
                    '• `定时审核 2026-07-25 21:30 主题 到 CSDN` — 到点生成文章并发送飞书审核\n'
                    '• 发送 PDF/Markdown/TXT 文件 — 作为当前或下一篇博客的补充资料\n'
                    '• `状态` — 查看当前进度\n'
                    '• `列表` — 查看所有文章\n'
                    '• `切换到 <编号/session_id>` — 切换当前操作的博客\n'
                    '• `继续` — 根据当前博客状态继续下一步\n'
                    '• `帮助` — 显示此帮助'
                ),
                _hr_element(),
                _note_element('直接发送主题也可以开始写作'),
            ], color='purple', tpl='help')
            return

        # ---- 列表 ----
        if intent['action'] == 'list':
            sessions = _load_recent_sessions(user_id, limit=10)
            task_records = _load_feishu_task_records(user_id, chat_id, limit=8)
            active_id = (session or {}).get('session_id')
            tasks_by_session = {}
            orphan_tasks = []
            for item in task_records:
                sid = item.get('session_id') or ''
                if sid:
                    tasks_by_session.setdefault(sid, []).append(item)
                else:
                    orphan_tasks.append(item)

            lines = []
            for i, s in enumerate(sessions, 1):
                marker = ' ← 当前' if s.get('session_id') == active_id else ''
                sid = s.get('session_id', '')
                status = s.get('status', 'unknown')
                queue_task = _find_latest_queue_task_for_topic(s.get('topic', ''))
                if queue_task and queue_task.get('status') == 'running':
                    stage = str(queue_task.get('current_stage') or '')
                    if '__interrupt__' in stage:
                        status = 'awaiting_outline_review'
                    elif status in ('created', 'failed'):
                        status = 'running'
                bound_tasks = tasks_by_session.get(sid) or []
                task_hint = ''
                if bound_tasks:
                    latest_task = bound_tasks[0]
                    platforms = latest_task.get('platforms') or []
                    platform_text = f' → {"、".join(_platform_display_name(p) for p in platforms)}' if platforms else ''
                    error_text = f'，错误：{str(latest_task.get("error") or "")[:80]}' if latest_task.get('error') else ''
                    task_hint = (
                        f'\n   调度/执行：{latest_task.get("type")} / {latest_task.get("status")}'
                        f'{platform_text}，任务 ID：`{latest_task.get("id")}`{error_text}'
                    )
                lines.append(
                    f'{i}. **{s.get("topic", "未命名")}** ({status}){marker}\n'
                    f'   `{sid}`{task_hint}'
                )
            task_lines = []
            for item in orphan_tasks:
                platforms = item.get('platforms') or []
                platform_text = f' → {"、".join(_platform_display_name(p) for p in platforms)}' if platforms else ''
                error_text = f'\n   失败原因：{str(item.get("error") or "")[:120]}' if item.get('error') else ''
                task_lines.append(
                    f'- **{item.get("topic", "未命名任务")}** ({item.get("type")} / {item.get("status")}){platform_text}\n'
                    f'   任务 ID：`{item.get("id")}`，时间：`{item.get("time") or "未知"}`{error_text}'
                )

            elements = []
            if lines:
                elements.append(_md_element('**写作会话**\n' + '\n'.join(lines)))
            if task_lines:
                if elements:
                    elements.append(_hr_element())
                elements.append(_md_element('**旧数据/未绑定任务**\n' + '\n'.join(task_lines)))
            if not elements:
                reply_card('📭 暂无写作会话或定时任务', [
                    _md_element('发送 **写 <主题>** 开始创作，或发送 `定时审核 <时间> <主题> 到 CSDN` 创建定时任务。'),
                ], color='grey')
                return
            elements.append(_hr_element())
            elements.append(_md_element('发送 `切换到 1` 或 `切换到 <session_id>` 继续这篇博客；定时任务只是这篇博客的执行记录。'))
            reply_card('📋 你的博客写作会话', elements, color='blue')
            return

        # ---- 切换会话 ----
        if intent['action'] == 'switch_session':
            target = intent.get('target', '').strip()
            if not target:
                reply_card('⚠️ 缺少切换目标', [
                    _md_element('请发送 `切换到 1` 或 `切换到 <session_id>`。'),
                ], color='orange')
                return
            detail = None
            if re.fullmatch(r'\d+', target):
                idx = int(target)
                sessions = _load_recent_sessions(user_id, limit=20)
                if idx < 1 or idx > len(sessions):
                    reply_card('⚠️ 编号不存在', [
                        _md_element(f'当前只找到 **{len(sessions)}** 篇文章。发送 `列表` 查看可切换项。'),
                    ], color='orange')
                    return
                detail = _try_load_session_detail(sessions[idx - 1]['session_id'], user_id)
            else:
                detail = _try_load_session_detail(target, user_id)
                if not detail:
                    task_records = _load_feishu_task_records(user_id, chat_id, limit=20)
                    matched_task = next((r for r in task_records if str(r.get('id', '')).startswith(target)), None)
                    if matched_task:
                        bound_sid = matched_task.get('session_id') or ''
                        if bound_sid:
                            detail = _try_load_session_detail(bound_sid, user_id)
                        if not detail:
                            reply_card('⚠️ 这是旧数据/未绑定任务', [
                                _md_element(
                                    f'你输入的 `{target}` 匹配到任务：**{matched_task.get("topic", "")}**\n\n'
                                    f'任务状态：**{matched_task.get("status", "unknown")}**\n\n'
                                    '新建的定时任务会自动绑定 writing_session；这条记录没有可切换的会话。'
                                ),
                            ], color='orange')
                            return

            switched = _switch_user_session(user_id, detail)
            if not switched:
                reply_card('❌ 切换失败', [
                    _md_element('没有找到这个会话，发送 `列表` 查看可用会话。'),
                ], color='red')
                return
            queue_task = _find_latest_queue_task_for_topic(switched.get('topic', ''))
            if queue_task and queue_task.get('status') == 'running':
                switched['task_id'] = switched.get('task_id') or queue_task.get('id')
                stage = str(queue_task.get('current_stage') or '')
                if '__interrupt__' in stage:
                    switched['status'] = 'awaiting_outline_review'
                    _user_sessions[user_id] = {**_user_sessions.get(user_id, {}), **switched}
            reply_card(f'✅ 已切换：{switched["topic"]}', [
                _md_element(
                    f'**状态**：{switched["status"]}\n'
                    f'**会话 ID**：`{switched["session_id"]}`\n'
                    f'**任务 ID**：`{switched.get("task_id") or "无"}`'
                ),
                _hr_element(),
                _md_element(_status_next_hint(switched.get('status'))),
            ], color='green')
            return

        # ---- 继续当前会话 ----
        if intent['action'] == 'continue_session':
            if not session:
                sessions = _load_recent_sessions(user_id, limit=1)
                if sessions:
                    detail = _load_session_detail(sessions[0]['session_id'], user_id)
                    session = _switch_user_session(user_id, detail)
                if not session:
                    reply_card('💡 没有可继续的会话', [
                        _md_element('发送 `写 <主题>` 创建一篇新博客，或发送 `列表` 查看历史会话。'),
                    ], color='grey')
                    return

            detail = _load_session_detail(session['session_id'], user_id)
            session = _switch_user_session(user_id, detail) or session
            status = session.get('status')
            queue_task = _find_latest_queue_task_for_topic(session.get('topic', ''))
            if queue_task and queue_task.get('status') == 'running':
                _user_sessions[user_id]['task_id'] = _user_sessions[user_id].get('task_id') or queue_task.get('id')
                if '__interrupt__' in str(queue_task.get('current_stage') or ''):
                    status = 'awaiting_outline_review'
                    _user_sessions[user_id]['status'] = status

            if status == 'awaiting_outline_review':
                task_id = session.get('task_id') or detail.get('active_task_id')
                if not task_id and queue_task:
                    task_id = queue_task.get('id')
                if not task_id:
                    reply_card('⚠️ 这篇文章缺少可恢复任务', [
                        _md_element(
                            '当前大纲还在待确认状态，但没有找到 `task_id`。\n'
                            '这通常发生在后端重启或旧任务未持久化时。\n\n'
                            '你可以发送 `写作` 重新启动生成流程。'
                        ),
                    ], color='orange')
                    return
                outline = detail.get('outline') or session.get('outline')
                with _confirmed_outline_lock:
                    if task_id in _confirmed_outline_task_ids:
                        reply_card('ℹ️ 大纲已确认过', [
                            _md_element('这篇文章已经进入正文生成流程，请不要重复确认。\n发送 `状态` 查看当前进度。'),
                        ], color='blue')
                        return
                    _confirmed_outline_task_ids.add(task_id)
                _update_writing_session(session['session_id'], status='generating')
                _user_sessions[user_id]['status'] = 'generating'
                try:
                    _resume_full_workflow_generation(task_id, outline=outline)
                except Exception as exc:
                    with _confirmed_outline_lock:
                        _confirmed_outline_task_ids.discard(task_id)
                    _update_writing_session(session['session_id'], status='awaiting_outline_review')
                    _user_sessions[user_id]['status'] = 'awaiting_outline_review'
                    reply_card('⚠️ 这篇文章暂时不能继续', [
                        _md_element(
                            f'检测到它停在大纲确认阶段，但恢复任务失败：{str(exc)[:300]}\n\n'
                            '这通常是旧版本运行时没有持久化 interrupt 信息导致的。\n'
                            '可以发送 `写作` 为这篇主题重新启动交互式生成。'
                        ),
                    ], color='orange')
                    return
                reply_card('✅ 已继续：开始生成正文', [
                    _md_element(f'**主题**：{session["topic"]}\n**任务 ID**：`{task_id}`'),
                ], color='blue')
                return

            if status in ('created', 'researched', 'outlined', 'failed'):
                document_ids = detail.get('document_ids') or []
                if not ensure_documents_ready(document_ids):
                    return
                task_id = _start_full_workflow_generation(
                    session['topic'], app=app, document_ids=document_ids
                )
                _update_writing_session(
                    session['session_id'],
                    status='generating_outline',
                    active_task_id=task_id,
                )
                _user_sessions[user_id] = {
                    **_user_sessions.get(user_id, {}),
                    'status': 'generating_outline',
                    'task_id': task_id,
                }
                reply_card('▶️ 已继续：开始生成大纲', [
                    _md_element(f'**主题**：{session["topic"]}\n**任务 ID**：`{task_id}`'),
                    _hr_element(),
                    _note_element('大纲完成后会先发给你确认。'),
                ], color='blue')
                _start_progress_watcher(task_id, chat_id, user_id, session['topic'], session['session_id'])
                return

            if status in ('generating_outline', 'generating', 'publishing', 'revising', 'revising_outline'):
                reply_card('⏳ 当前任务正在执行', [
                    _md_element(
                        f'**主题**：{session["topic"]}\n'
                        f'**状态**：{status}\n'
                        f'**任务 ID**：`{session.get("task_id") or detail.get("active_task_id") or "无"}`'
                    ),
                    _hr_element(),
                    _md_element('发送 `状态` 查看最新进度。'),
                ], color='blue')
                return

            if status in ('awaiting_review', 'completed'):
                preview = _call_chat_api('GET', f'/api/chat/session/{session["session_id"]}/preview', user_id)
                content = preview.get('preview') or '(暂无内容)'
                if len(content) > 2500:
                    content = content[:2500] + '\n\n...(已截断)'
                reply_card(f'📖 继续审核：{session["topic"]}', [
                    _md_element(content),
                    _hr_element(),
                    _md_element('发送 `修改 <建议>` 继续修改，或发送 `发布到 <平台>`。'),
                ], color='indigo')
                return

            if status == 'published':
                reply_card('✅ 这篇文章已发布', [
                    _md_element('可以发送 `列表` 切换其他文章，或发送新主题开始下一篇。'),
                ], color='green')
                return

            reply_card('📌 当前会话', [
                _md_element(
                    f'**主题**：{session.get("topic", "")}\n'
                    f'**状态**：{status or "unknown"}'
                ),
                _hr_element(),
                _md_element(_status_next_hint(status)),
            ], color='blue')
            return

        # ---- 状态 ----
        if intent['action'] == 'status':
            if not session:
                reply_card('💡 提示', [
                    _md_element('没有活跃的写作会话。\n发送 **写 <主题>** 开始创作！'),
                ], color='grey')
                return
            if session.get('status') == 'scheduled_review' and not session.get('session_id'):
                task_id = session.get('scheduled_task_id') or ''
                platforms = session.get('pending_publish_platforms') or []
                reply_card(f'⏰ 定时审核任务：{session.get("topic", "")}', [
                    _md_element(
                        f'**状态**：scheduled_review\n'
                        f'**任务 ID**：`{task_id or "无"}`\n'
                        f'**默认发布平台**：{"、".join(_platform_display_name(p) for p in platforms) if platforms else "未指定"}\n\n'
                        '任务到点后会进入后台生成；生成完成会发回飞书审核。'
                    ),
                ], color='blue')
                return
            detail = _call_chat_api('GET', f'/api/chat/session/{session["session_id"]}', user_id)
            section_count = len(detail.get('sections') or [])
            word_count = sum(len(s.get('content', '')) for s in (detail.get('sections') or []))
            document_count = len(detail.get('document_ids') or [])
            status = detail.get('status')
            task_id = detail.get('active_task_id') or session.get('task_id') or ''
            queue_task = _find_latest_queue_task_for_topic(detail.get('topic') or session.get('topic', ''))
            if queue_task and queue_task.get('status') == 'failed':
                task_id = task_id or queue_task.get('id', '')
                error_msg = queue_task.get('error') or queue_task.get('stage_detail') or '未知错误'
                _user_sessions[user_id] = {
                    **(_user_sessions.get(user_id) or {}),
                    'status': 'failed',
                    'task_id': task_id,
                }
                reply_card(f'❌ 生成失败：{detail.get("topic") or session.get("topic", "")}', [
                    _md_element(
                        f'**状态**：failed\n'
                        f'**任务 ID**：`{task_id or "无"}`\n'
                        f'**原因**：`{str(error_msg)[:700]}`'
                    ),
                    _hr_element(),
                    _md_element('建议先处理失败原因后重新生成；如果是 recursion limit，需要收敛质量循环或提高上限。'),
                ], color='red')
                return
            if queue_task and queue_task.get('status') == 'running':
                task_id = task_id or queue_task.get('id', '')
                stage = str(queue_task.get('current_stage') or '')
                if '__interrupt__' in stage:
                    status = 'awaiting_outline_review'
                elif status in ('created', 'failed'):
                    status = 'running'
            reply_card(f'📊 {detail["topic"]}', [
                _md_element(
                    f'**状态**：{status}\n'
                    f'**任务 ID**：`{task_id or "无"}`\n'
                    f'**章节**：{section_count}\n'
                    f'**字数**：~{word_count}\n'
                    f'**绑定资料**：{document_count} 份'
                ),
            ], color='blue')
            return

        # ---- 写/新话题 ----
        if intent['action'] in ('write_full', 'create'):
            topic = intent['topic']
            pending_document_ids = _take_pending_documents(user_id)

            created = _call_chat_api('POST', '/api/chat/session', user_id, {
                'topic': topic,
                'article_type': 'problem-solution',
                'target_audience': 'beginner',
                'target_length': 'medium',
                'document_ids': pending_document_ids,
            })

            _user_sessions[user_id] = {
                'session_id': created['session_id'],
                'topic': topic,
                'status': 'created',
                'document_ids': pending_document_ids,
            }

            if intent['action'] == 'create':
                reply_card(f'✅ 会话已创建', [
                    _md_element(
                        f'**主题**：{topic}\n'
                        f'**会话 ID**：`{created["session_id"]}`\n'
                        f'**已绑定资料**：{len(pending_document_ids)} 份'
                    ),
                    _hr_element(),
                    _md_element(
                        '接下来可以发送：\n'
                        '• **搜索** — 调研主题\n'
                        '• **大纲** — 生成大纲\n'
                        '• **写作** — 先生成大纲，确认后再写正文'
                    ),
                ], color='green')
                return

            # write_full: 触发交互式完整 workflow，先在大纲节点暂停
            if not ensure_documents_ready(pending_document_ids):
                return

            reply_card(f'🚀 开始写作：{topic}', [
                _md_element(f'正在启动完整 workflow，第一步会先生成大纲给你确认。\n已绑定资料：**{len(pending_document_ids)}** 份'),
            ], color='blue')

            task_id = _start_full_workflow_generation(
                topic, app=app, document_ids=pending_document_ids
            )
            _update_writing_session(
                created["session_id"],
                status='generating_outline',
                active_task_id=task_id,
            )
            _user_sessions[user_id]['status'] = 'generating_outline'
            _user_sessions[user_id]['task_id'] = task_id

            send_card(f'⏳ 大纲生成已启动', [
                _md_element(
                    f'**主题**：{topic}\n'
                    f'**任务 ID**：`{task_id}`'
                ),
                _hr_element(),
                _note_element('大纲完成后会先发给你确认；确认后才会继续写正文'),
            ], color='blue',
               tpl='task_started', tpl_vars={'topic': topic, 'task_id': task_id})

            _start_progress_watcher(task_id, chat_id, user_id, topic, created["session_id"])
            return

        # ---- P0：确认大纲，恢复完整 workflow ----
        if intent['action'] == 'confirm_outline':
            if not session:
                reply_card('❌ 无活跃会话', [
                    _md_element('没有正在等待确认的大纲。'),
                ], color='red')
                return
            try:
                detail = _load_session_detail(session['session_id'], user_id)
                session = _switch_user_session(user_id, detail) or session
            except Exception:
                logger.debug('确认大纲前刷新会话失败: session=%s', session.get('session_id'), exc_info=True)

            if session.get('status') != 'awaiting_outline_review':
                reply_card('⚠️ 当前不在大纲确认阶段', [
                    _md_element(
                        f'当前状态：**{session.get("status", "unknown")}**\n\n'
                        '如果已经开始生成正文，请等待完成；发送 `状态` 查看进度。'
                    ),
                ], color='orange')
                return

            task_id = session.get('task_id')
            if not task_id:
                reply_card('❌ 缺少任务 ID', [
                    _md_element('找不到可恢复的生成任务，请重新发送主题。'),
                ], color='red')
                return

            with _confirmed_outline_lock:
                if task_id in _confirmed_outline_task_ids:
                    reply_card('ℹ️ 大纲已确认过', [
                        _md_element('这篇文章已经进入正文生成流程，请不要重复确认。\n发送 `状态` 查看当前进度。'),
                    ], color='blue')
                    return
                _confirmed_outline_task_ids.add(task_id)

            outline = _get_session_outline(session.get('session_id'), user_id) or session.get('outline')
            _update_writing_session(session['session_id'], status='generating')
            _user_sessions[user_id]['status'] = 'generating'
            try:
                _resume_full_workflow_generation(task_id, outline=outline)
            except Exception:
                with _confirmed_outline_lock:
                    _confirmed_outline_task_ids.discard(task_id)
                _update_writing_session(session['session_id'], status='awaiting_outline_review')
                _user_sessions[user_id]['status'] = 'awaiting_outline_review'
                raise
            _start_progress_watcher(task_id, chat_id, user_id, session['topic'], session['session_id'])
            reply_card('✅ 大纲已确认，继续生成正文', [
                _md_element(f'主题：**{session["topic"]}**'),
                _hr_element(),
                _md_element('Agent 将基于当前大纲继续跑完整 workflow。'),
            ], color='blue')
            return

        # ---- P0：修改大纲，但不继续生成；修改后继续等待确认 ----
        if intent['action'] == 'revise_outline':
            if not session:
                reply_card('❌ 无活跃会话', [
                    _md_element('没有可修改的大纲。'),
                ], color='red')
                return
            if session.get('status') != 'awaiting_outline_review':
                reply_card('⚠️ 当前不能修改大纲', [
                    _md_element(f'当前状态：**{session.get("status", "unknown")}**'),
                ], color='orange')
                return

            original_outline = _get_session_outline(session.get('session_id'), user_id) or session.get('outline')
            if not original_outline:
                reply_card('❌ 没有找到当前大纲', [
                    _md_element('请稍等大纲卡片出现后再修改。'),
                ], color='red')
                return

            instructions = intent['instructions']
            reply_card('🛠️ 已收到大纲修改建议', [
                _md_element(f'**建议**：{instructions[:500]}'),
                _note_element('正在调整大纲，调整后仍会等待你确认。'),
            ], color='blue')
            _user_sessions[user_id]['status'] = 'revising_outline'
            revised_outline = _revise_outline_with_llm(original_outline, instructions, topic=session.get('topic', ''))
            _save_outline_to_session(session['session_id'], user_id, revised_outline, status='awaiting_outline_review')
            _user_sessions[user_id] = {
                **_user_sessions.get(user_id, {}),
                'status': 'awaiting_outline_review',
                'outline': revised_outline,
            }
            send_card(f'📋 大纲已修改，等待确认：{session["topic"]}', [
                _md_element(_format_outline_markdown(revised_outline)),
                _hr_element(),
                _md_element('满意请发送 `确认大纲` 或 `继续写作`；还不满意继续发送 `修改大纲 <建议>`。'),
            ], color='green')
            return

        # ---- 搜索 ----
        if intent['action'] == 'search':
            if not session:
                reply_card('❌ 无活跃会话', [
                    _md_element('先发送 **新话题 <主题>** 创建一个。'),
                ], color='red')
                return
            reply_card('🔍 正在调研...', [
                _md_element(f'主题：**{session["topic"]}**'),
            ], color='blue')
            result = _call_chat_api('POST', f'/api/chat/session/{session["session_id"]}/search', user_id)
            count = len(result.get('search_results') or [])
            send_card('✅ 调研完成', [
                _md_element(f'找到 **{count}** 条相关资料'),
                _hr_element(),
                _md_element('发送 **大纲** 继续'),
            ], color='green')
            _ensure_session_entry(user_id, status='researched')
            return

        # ---- 大纲 ----
        if intent['action'] == 'outline':
            if not session:
                reply_card('❌ 无活跃会话', [
                    _md_element('先发送 **新话题 <主题>** 创建一个。'),
                ], color='red')
                return
            reply_card('📋 正在生成大纲...', [
                _md_element(f'主题：**{session["topic"]}**'),
            ], color='blue')
            result = _call_chat_api('POST', f'/api/chat/session/{session["session_id"]}/outline', user_id)
            outline = result.get('outline')
            if outline:
                sections = '\n'.join(
                    f'{i+1}. **{s["title"]}**' for i, s in enumerate(outline.get('sections', []))
                )
                send_card(f'📋 大纲：{outline.get("title", session["topic"])}', [
                    _md_element(sections),
                    _hr_element(),
                    _md_element('发送 **写作** 开始写作'),
                ], color='green')
                _ensure_session_entry(user_id, status='outlined')
            else:
                send_card('⚠️ 大纲生成失败', [
                    _md_element('请重试'),
                ], color='orange')
            return

        # ---- 生成 ----
        if intent['action'] == 'generate':
            if not session:
                reply_card('❌ 无活跃会话', [
                    _md_element('先发送 **新话题 <主题>** 创建一个。'),
                ], color='red')
                return
            document_ids = _session_document_ids(session["session_id"], user_id)
            if not ensure_documents_ready(document_ids):
                return
            task_id = _start_full_workflow_generation(
                session['topic'], app=app, document_ids=document_ids
            )
            _update_writing_session(
                session["session_id"],
                status='generating_outline',
                active_task_id=task_id,
            )
            _user_sessions[user_id]['status'] = 'generating_outline'
            _user_sessions[user_id]['task_id'] = task_id

            reply_card('✍️ 开始生成大纲', [
                _md_element(
                    f'**主题**：{session["topic"]}\n'
                    f'**任务 ID**：`{task_id}`'
                ),
                _hr_element(),
                _note_element('大纲完成后会先发给你确认；确认后才会继续写正文'),
            ], color='blue',
               tpl='task_started', tpl_vars={'topic': session['topic'], 'task_id': task_id})

            _start_progress_watcher(task_id, chat_id, user_id, session['topic'], session["session_id"])
            return

        # ---- 审核修改 ----
        if intent['action'] == 'revise':
            if not session:
                reply_card('❌ 无活跃会话', [
                    _md_element('没有可修改的文章。'),
                ], color='red')
                return
            if session.get('status') not in ('awaiting_review', 'completed'):
                reply_card('⚠️ 当前不能修改', [
                    _md_element(f'当前状态：**{session.get("status", "unknown")}**'),
                ], color='orange')
                return

            instructions = intent['instructions']
            reply_card('🛠️ 已收到修改建议', [
                _md_element(f'**建议**：{instructions[:500]}'),
                _note_element('Agent 正在逐章修改，完成后会再次发回审核'),
            ], color='blue')
            _user_sessions[user_id]['status'] = 'revising'
            result = _call_chat_api(
                'POST', f'/api/chat/session/{session["session_id"]}/revise', user_id,
                {'instructions': instructions},
            )
            preview = result.get('preview') or '(暂无预览)'
            if len(preview) > 2500:
                preview = preview[:2500] + '\n\n...(预览已截断)'
            send_card(f'✅ 修改完成，等待再次审核：{session["topic"]}', [
                _md_element(preview),
                _hr_element(),
                _md_element('继续发送 `修改 <建议>`，或发送 `确认发布`。'),
            ], color='green')
            _user_sessions[user_id]['status'] = 'awaiting_review'
            return

        # ---- 失败草稿轻量成稿：不重新跑完整 LangGraph，只基于现有草稿整理为可发布版本 ----
        if intent['action'] == 'finalize_draft':
            if not session:
                reply_card('❌ 无活跃会话', [
                    _md_element('没有可继续处理的失败草稿。请先发送 `列表`，再 `切换到 <编号>`。'),
                ], color='red')
                return
            if session.get('status') not in ('awaiting_review', 'completed'):
                reply_card('⚠️ 当前不能继续草稿', [
                    _md_element(f'当前状态：**{session.get("status", "unknown")}**\n\n请等草稿进入审核状态后再发送 `继续草稿`。'),
                ], color='orange')
                return

            instructions = (
                '这是一份因工作流中断保存下来的失败草稿。请不要重新调研，也不要重写主题方向。'
                '请基于现有内容整理成一篇可发布的完整技术博客：\n'
                '1. 保留已有技术事实和核心结构；\n'
                '2. 补齐标题、导语、章节衔接和结尾；\n'
                '3. 删除重复段落、半截内容、调试痕迹和占位内容；\n'
                '4. 统一术语、语气和 Markdown 格式；\n'
                '5. 不要显著扩写，优先收敛成稿；\n'
                '6. 输出应达到可直接发布前审核的状态。'
            )
            reply_card('🧩 已开始整理失败草稿', [
                _md_element(f'**主题**：{session.get("topic", "")}\n\n我会基于现有草稿整理成可发布版本，不重新跑完整生成流程。'),
                _note_element('完成后会再次发回飞书审核'),
            ], color='blue')
            _user_sessions[user_id]['status'] = 'revising'
            result = _call_chat_api(
                'POST', f'/api/chat/session/{session["session_id"]}/revise', user_id,
                {'instructions': instructions},
            )
            preview = result.get('preview') or '(暂无预览)'
            if len(preview) > 2500:
                preview = preview[:2500] + '\n\n...(预览已截断)'
            send_card(f'✅ 草稿已整理成稿，等待审核：{session["topic"]}', [
                _md_element(preview),
                _hr_element(),
                _md_element('如果满意，发送 `发布到 CSDN` 或 `确认发布到 CSDN`；还不满意可发送 `修改 <建议>`。'),
            ], color='green')
            _user_sessions[user_id]['status'] = 'awaiting_review'
            _user_sessions[user_id]['failed_draft'] = False
            return

        # ---- 预览 ----
        if intent['action'] == 'preview':
            if not session:
                reply_card('❌ 无活跃会话', [
                    _md_element('没有可预览的内容。'),
                ], color='red')
                return
            result = _call_chat_api('GET', f'/api/chat/session/{session["session_id"]}/preview', user_id)
            preview = result.get('preview') or result.get('markdown') or result.get('content') or '(暂无内容)'
            if len(preview) > 3500:
                preview = preview[:3500] + '\n\n...(已截断)'
            reply_card(f'📖 预览：{session["topic"]}', [
                _md_element(preview),
                _hr_element(),
                _md_element('发送 `修改 <建议>` 继续修改，或发送 `确认发布` 执行发布。'),
            ], color='indigo')
            return

        # ---- 发布确认 ----
        if intent['action'] == 'publish_request':
            if not session:
                reply_card('❌ 无活跃会话', [
                    _md_element('没有可发布的内容。'),
                ], color='red')
                return

            detail = _call_chat_api('GET', f'/api/chat/session/{session["session_id"]}', user_id)
            session_status = detail.get('status') or session.get('status')
            _user_sessions[user_id] = {
                **_user_sessions.get(user_id, {}),
                'status': session_status,
            }
            if session_status not in ('awaiting_review', 'completed'):
                reply_card('⚠️ 当前还不能发布', [
                    _md_element(
                        f'当前状态：**{session_status or "unknown"}**\n\n'
                        '请先完成正文生成，并在待审核阶段确认内容。'
                    ),
                ], color='orange')
                return

            preview = _call_chat_api('GET', f'/api/chat/session/{session["session_id"]}/preview', user_id)
            if not (preview.get('preview') or '').strip():
                reply_card('⚠️ 文章正文为空，不能发布', [
                    _md_element('请先完成正文生成，或发送 `预览` 检查当前内容。'),
                ], color='orange')
                return

            platforms = intent.get('platforms') or [
                _normalize_publish_platform(os.getenv('FEISHU_PUBLISH_PLATFORM', 'csdn'))
            ]
            unsupported = _unsupported_publish_platforms(platforms)
            if unsupported:
                reply_card('⚠️ 不支持的发布平台', [
                    _md_element(
                        f'无法识别：**{"、".join(unsupported)}**\n\n'
                        '当前支持：`csdn`、`知乎`、`掘金`、`小红书`。\n'
                        '示例：`发布到 csdn, 小红书`'
                    ),
                ], color='orange')
                return
            cookie_lines = '\n'.join(
                f'• **{_platform_display_name(p)}**：{"已绑定/已配置" if _has_publish_login_for_platform(p) else "未配置"}'
                for p in platforms
            )
            _user_sessions[user_id] = {
                **_user_sessions.get(user_id, {}),
                'pending_publish_platforms': platforms,
            }
            reply_card('⚠️ 请确认外部发布', [
                _md_element(
                    f'即将发布：**{session["topic"]}**\n'
                    f'目标平台：**{"、".join(_platform_display_name(p) for p in platforms)}**\n\n'
                    f'发布账号：\n{cookie_lines}\n\n'
                    '发布会写入外部平台，且可能立即公开。'
                ),
                _hr_element(),
                _md_element(
                    '确认无误后，请发送 `确认发布`，将按上面的目标平台发布。\n'
                    '也可以发送 `确认发布到 csdn` / `确认发布到 csdn, 知乎, 小红书`。'
                ),
            ], color='orange')
            return

        if intent['action'] == 'confirm_publish':
            if not session:
                reply_card('❌ 无活跃会话', [
                    _md_element('没有可发布的内容。'),
                ], color='red')
                return
            detail = _call_chat_api('GET', f'/api/chat/session/{session["session_id"]}', user_id)
            session_status = detail.get('status') or session.get('status')
            _user_sessions[user_id] = {
                **_user_sessions.get(user_id, {}),
                'status': session_status,
            }
            if session_status not in ('awaiting_review', 'completed'):
                reply_card('⚠️ 当前不能发布', [
                    _md_element(f'当前状态：**{session_status or "unknown"}**'),
                ], color='orange')
                return

            platforms = (
                intent.get('platforms')
                or _user_sessions.get(user_id, {}).get('pending_publish_platforms')
                or [
                _normalize_publish_platform(os.getenv('FEISHU_PUBLISH_PLATFORM', 'csdn'))
                ]
            )
            unsupported = _unsupported_publish_platforms(platforms)
            if unsupported:
                reply_card('⚠️ 不支持的发布平台', [
                    _md_element(
                        f'无法识别：**{"、".join(unsupported)}**\n\n'
                        '当前支持：`csdn`、`知乎`、`掘金`、`小红书`。\n'
                        '示例：`确认发布到 csdn, 小红书`'
                    ),
                ], color='orange')
                return
            missing_login_platforms = [p for p in platforms if not _has_publish_login_for_platform(p)]
            if missing_login_platforms:
                reply_card('⚠️ 发布账号未绑定', [
                    _md_element(
                        f'平台：**{"、".join(_platform_display_name(p) for p in missing_login_platforms)}**\n\n'
                        '请先在前端扫码绑定对应平台账号，或在后端环境变量配置：\n'
                        '• `FEISHU_PUBLISH_COOKIES_JSON`\n'
                        '或\n'
                        '• `FEISHU_PUBLISH_COOKIES_FILE`\n\n'
                        '完成后再发送 `确认发布到 <平台>`。'
                    ),
                ], color='orange')
                return

            try:
                reply_card('🚀 已确认，开始发布', [
                    _md_element(
                        f'**平台**：{"、".join(_platform_display_name(p) for p in platforms)}\n'
                        f'**主题**：{session["topic"]}'
                    ),
                ], color='blue')
                _user_sessions[user_id]['status'] = 'publishing'
                result = _call_chat_api(
                    'POST', f'/api/chat/session/{session["session_id"]}/publish', user_id,
                    {'confirmed': True, 'platforms': platforms, 'headless': True},
                )
            except Exception as exc:
                _user_sessions[user_id]['status'] = 'awaiting_review'
                send_card('❌ 发布失败，已退回待审核', [
                    _md_element(
                        f'**平台**：{"、".join(_platform_display_name(p) for p in platforms)}\n'
                        f'**原因**：{str(exc)[:500]}'
                    ),
                    _hr_element(),
                    _md_element('修复配置或登录态后，可再次发送 `确认发布到 <平台>`。'),
                ], color='red')
                return

            if result.get('results'):
                _user_sessions[user_id].pop('pending_publish_platforms', None)
                lines = []
                elements = []
                preview_urls = []
                for item in result.get('results') or []:
                    p = item.get('platform', '')
                    ok = item.get('success')
                    url = item.get('url') or ''
                    message = item.get('message') or item.get('error') or ''
                    if ok:
                        if url:
                            lines.append(
                                f'✅ **{_platform_display_name(p)}**：发布成功\n'
                                f'   [打开文章]({url})'
                            )
                            elements.append(_url_button_element(f'打开{_platform_display_name(p)}文章', url))
                            preview_urls.append((p, url))
                        else:
                            lines.append(f'✅ **{_platform_display_name(p)}**：发布成功')
                    else:
                        lines.append(f'❌ **{_platform_display_name(p)}**：{message or "发布失败"}')
                title = '🎉 多平台发布完成' if result.get('success') else '⚠️ 多平台发布部分完成'
                send_card(title, [
                    _md_element(f'**主题**：{session["topic"]}\n\n' + '\n'.join(lines)),
                    *elements,
                ], color='green' if result.get('success') else 'orange')
                for p, url in preview_urls:
                    _send_url_preview_text(chat_id, p, url)
                _user_sessions[user_id]['status'] = result.get('status') or (
                    'published' if result.get('success') else 'awaiting_review'
                )
                return

            url = result.get('url') or ''
            platform = platforms[0]
            details = f'**主题**：{session["topic"]}\n**平台**：{_platform_display_name(platform)}'
            elements = []
            if url:
                details += f'\n**文章地址**：[打开文章]({url})'
                elements.append(_url_button_element('打开文章', url))
            send_card('🎉 文章发布成功', [_md_element(details), *elements], color='green')
            if url:
                _send_url_preview_text(chat_id, platform, url)
            _user_sessions[user_id]['status'] = result.get('status') or 'published'
            _user_sessions[user_id].pop('pending_publish_platforms', None)
            return

        # ---- 查看发布结果 ----
        if intent['action'] == 'view_publish_results':
            if not session:
                reply_card('❌ 无活跃会话', [
                    _md_element('没有可查看的发布结果。发送 `列表` 后切换到已发布文章。'),
                ], color='red')
                return

            detail = _call_chat_api('GET', f'/api/chat/session/{session["session_id"]}', user_id)
            publish_results = detail.get('publish_results') or []
            if not publish_results:
                reply_card('📭 暂无发布结果', [
                    _md_element(
                        f'**主题**：{detail.get("topic", session.get("topic", ""))}\n'
                        f'**状态**：{detail.get("status", session.get("status", "unknown"))}\n\n'
                        '这篇文章还没有保存的发布链接。'
                    ),
                    _hr_element(),
                    _md_element('如果文章已审核完成，可以发送 `发布到 <平台>`。'),
                ], color='grey')
                return

            lines = []
            elements = []
            preview_urls = []
            for item in publish_results:
                p = item.get('platform', '')
                ok = item.get('success')
                url = item.get('url') or ''
                message = item.get('message') or item.get('error') or ''
                if ok:
                    if url:
                        lines.append(f'✅ **{_platform_display_name(p)}**：[打开文章]({url})')
                        elements.append(_url_button_element(f'打开{_platform_display_name(p)}文章', url))
                        preview_urls.append((p, url))
                    else:
                        lines.append(f'✅ **{_platform_display_name(p)}**：已发布，但平台未返回 URL')
                else:
                    lines.append(f'❌ **{_platform_display_name(p)}**：{message or "发布失败"}')

            reply_card(f'🔗 发布结果：{detail.get("topic", session.get("topic", ""))}', [
                _md_element('\n'.join(lines)),
                *elements,
            ], color='green')
            for p, url in preview_urls:
                _send_url_preview_text(chat_id, p, url)
            return

        # ---- 自动（直接发主题） ----
        if intent['action'] == 'auto':
            if not session:
                topic = intent['text']
                pending_document_ids = _take_pending_documents(user_id)
                created = _call_chat_api('POST', '/api/chat/session', user_id, {
                    'topic': topic,
                    'document_ids': pending_document_ids,
                })
                _user_sessions[user_id] = {
                    'session_id': created['session_id'],
                    'topic': topic,
                    'status': 'created',
                    'document_ids': pending_document_ids,
                }
                if not ensure_documents_ready(pending_document_ids):
                    return
                task_id = _start_full_workflow_generation(
                    topic, app=app, document_ids=pending_document_ids
                )
                _update_writing_session(
                    created["session_id"],
                    status='generating_outline',
                    active_task_id=task_id,
                )
                _user_sessions[user_id]['status'] = 'generating_outline'
                _user_sessions[user_id]['task_id'] = task_id

                reply_card(f'🚀 开始写作：{topic}', [
                    _md_element(
                        f'已创建会话并启动交互式 workflow，先生成大纲给你确认\n'
                        f'**任务 ID**：`{task_id}`\n'
                        f'**绑定资料**：{len(pending_document_ids)} 份'
                    ),
                    _hr_element(),
                    _note_element('大纲确认后才会继续生成正文'),
                ], color='blue',
                   tpl='task_started', tpl_vars={'topic': topic, 'task_id': task_id})

                _start_progress_watcher(task_id, chat_id, user_id, topic, created["session_id"])
            else:
                reply_card(f'📌 当前会话', [
                    _md_element(
                        f'**主题**：{session["topic"]}\n'
                        f'**状态**：{session["status"]}'
                    ),
                    _hr_element(),
                    _md_element('发送 **帮助** 查看可用指令'),
                ], color='blue')
            return

    except Exception as e:
        logger.exception('处理飞书消息失败: chat_id=%s', chat_id)
        active = _user_sessions.get(user_id)
        if active and active.get('status') in ('revising', 'publishing'):
            active['status'] = 'awaiting_review'
        if active and active.get('status') == 'revising_outline':
            active['status'] = 'awaiting_outline_review'
        reply_card('❌ 操作失败', [
            _md_element(f'**错误**：{str(e)[:300]}'),
            _hr_element(),
            _md_element('请重试或发送 **帮助** 查看指令'),
        ], color='red',
           tpl='failed', tpl_vars={'topic': session['topic'] if session else '', 'error': str(e)[:300]})


# ========== Webhook 路由 ==========

def _handle_message_serialized(chat_id, user_id, text, message_id, app=None):
    """同一用户的修改、确认和发布严格串行，防止重复发布。"""
    try:
        intent = _parse_intent(text)
        if intent.get('action') in {'status', 'list', 'help', 'publish_account_status'}:
            _handle_message(chat_id, user_id, text, message_id, app=app)
            return
    except Exception:
        logger.debug("飞书只读指令快速通道解析失败，回退串行处理", exc_info=True)
    with _user_locks[user_id]:
        _handle_message(chat_id, user_id, text, message_id, app=app)


def _normalize_preview_url(url):
    """用于匹配发布结果 URL；忽略首尾空白和末尾 /。"""
    return (url or '').strip().rstrip('/')


def _extract_url_preview_url(payload):
    """从飞书 URL 预览回调中尽量兼容地提取 URL。"""
    event = payload.get('event') or {}

    # 常见字段优先，避免递归误取无关链接。
    for key in ('url', 'preview_url', 'link'):
        value = event.get(key) or payload.get(key)
        if isinstance(value, str) and value.startswith(('http://', 'https://')):
            return value

    urls = event.get('urls') or payload.get('urls')
    if isinstance(urls, list):
        for item in urls:
            if isinstance(item, str) and item.startswith(('http://', 'https://')):
                return item
            if isinstance(item, dict):
                for key in ('url', 'preview_url', 'link'):
                    value = item.get(key)
                    if isinstance(value, str) and value.startswith(('http://', 'https://')):
                        return value

    def walk(obj):
        if isinstance(obj, dict):
            for key, value in obj.items():
                if key in ('url', 'preview_url', 'link') and isinstance(value, str) and value.startswith(('http://', 'https://')):
                    return value
                found = walk(value)
                if found:
                    return found
        elif isinstance(obj, list):
            for item in obj:
                found = walk(item)
                if found:
                    return found
        return ''

    return walk(event) or walk(payload)


def _find_published_article_by_url(url):
    """在本地 writing_sessions 中查找某个已发布 URL 对应的文章。"""
    target = _normalize_preview_url(url)
    if not target:
        return None

    try:
        from routes import chat_routes
        session_mgr = getattr(chat_routes, '_session_mgr', None)
        if not session_mgr:
            return None

        # 链接预览没有用户上下文，因此查最近一批会话即可。
        for session_obj in session_mgr.list(limit=300):
            publish_results = getattr(session_obj, 'publish_results', None) or []
            for item in publish_results:
                item_url = _normalize_preview_url(item.get('url') if isinstance(item, dict) else '')
                if item_url == target:
                    return {
                        'session_id': getattr(session_obj, 'session_id', ''),
                        'topic': getattr(session_obj, 'topic', '') or '已发布文章',
                        'status': getattr(session_obj, 'status', ''),
                        'platform': item.get('platform', '') if isinstance(item, dict) else '',
                        'url': item.get('url', url) if isinstance(item, dict) else url,
                        'success': item.get('success') if isinstance(item, dict) else True,
                        'message': item.get('message') or item.get('error') if isinstance(item, dict) else '',
                    }
    except Exception:
        logger.warning('查找飞书链接预览文章失败: url=%s', url, exc_info=True)
    return None


def _build_url_preview_inline(article, url):
    platform = _platform_display_name(article.get('platform', '')) if article else '文章'
    topic = article.get('topic') if article else '博客文章'
    title = f'{platform}｜{topic}'
    return {
        'inline': {
            'title': title,
            'i18n_title': {
                'zh_cn': title,
                'en_us': title,
            },
        }
    }


def _handle_url_preview_callback(payload):
    """处理飞书自定义链接预览回调。"""
    url = _extract_url_preview_url(payload)
    if not url:
        logger.info('飞书链接预览回调未找到 URL: %s', payload)
        return jsonify({})

    article = _find_published_article_by_url(url)
    if not article:
        logger.info('飞书链接预览未命中本地发布结果: %s', url)
        return jsonify({})

    logger.info(
        '飞书链接预览命中: platform=%s, session=%s, url=%s',
        article.get('platform'), article.get('session_id'), url,
    )
    return jsonify(_build_url_preview_inline(article, url))


@feishu_bp.route('/webhook', methods=['POST'])
def feishu_webhook():
    """飞书事件订阅 Webhook 入口。"""
    data = request.get_json(silent=True) or {}

    # 1. URL 验证（飞书首次配置事件订阅时发送）
    if 'challenge' in data:
        return jsonify({'challenge': data['challenge']})

    # 2. 验证 token（可选但推荐）
    if FEISHU_VERIFICATION_TOKEN:
        token = data.get('token') or (data.get('header') or {}).get('token', '')
        if token != FEISHU_VERIFICATION_TOKEN:
            logger.warning('飞书 webhook token 验证失败')
            return jsonify({'error': 'invalid token'}), 403

    # 3. 解析事件
    # v2.0 事件格式
    header = data.get('header', {})
    event = data.get('event', {})

    event_type = header.get('event_type', '') or data.get('event_type', '') or data.get('type', '')

    if event_type == 'url.preview.get':
        return _handle_url_preview_callback(data)

    if event_type == 'im.message.receive_v1':
        message = event.get('message', {})
        msg_type = message.get('message_type', '')
        chat_id = message.get('chat_id', '')
        message_id = message.get('message_id', '')

        # 提取发送者信息作为 user_id
        sender = event.get('sender', {}).get('sender_id', {})
        user_id = sender.get('open_id', '') or sender.get('user_id', '')

        if not _claim_message(message_id):
            logger.info('忽略重复飞书消息: %s', message_id)
            return jsonify({'code': 0})

        # 解析消息内容
        try:
            content = json.loads(message.get('content', '{}'))
        except (json.JSONDecodeError, TypeError):
            content = {}

        if msg_type == 'file':
            logger.info('飞书文件消息: chat_id=%s, user=%s, message_id=%s', chat_id, user_id, message_id)
            app = current_app._get_current_object()
            threading.Thread(
                target=_handle_file_message,
                args=(chat_id, user_id, message_id, content, 'file', app),
                daemon=True,
            ).start()
            return jsonify({'code': 0})

        # 只处理文本和文件消息
        if msg_type != 'text':
            _reply_feishu_message(message_id, '目前支持文本消息和 PDF/Markdown/TXT 文件资料。')
            return jsonify({'code': 0})

        text = content.get('text', '').strip()

        if not text:
            return jsonify({'code': 0})

        # 去掉 @机器人 的部分
        text = re.sub(r'@_user_\d+\s*', '', text).strip()
        if not text:
            return jsonify({'code': 0})

        logger.info('飞书消息: chat_id=%s, user=%s, text=%s', chat_id, user_id, text[:100])

        # 异步处理（避免飞书 webhook 超时）
        app = current_app._get_current_object()
        threading.Thread(
            target=_handle_message_serialized,
            args=(chat_id, user_id, text, message_id, app),
            daemon=True,
        ).start()

        return jsonify({'code': 0})

    # 未知事件类型
    logger.debug('飞书未处理事件: %s', event_type)
    return jsonify({'code': 0})
