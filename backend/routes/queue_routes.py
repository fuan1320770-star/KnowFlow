"""
队列 REST API — Flask Blueprint

接口：
- POST /api/queue/tasks   提交任务入队
- GET  /api/queue/tasks   获取队列快照
- GET  /api/queue/tasks/<id>  获取单个任务
- DELETE /api/queue/tasks/<id>  取消任务
- GET  /api/queue/history  获取执行历史
"""
import logging

from flask import Blueprint, jsonify, request

logger = logging.getLogger(__name__)

queue_bp = Blueprint('queue', __name__, url_prefix='/api/queue')

# 全局引用，由 Flask 启动时注入
_queue_manager = None


def init_queue_routes(queue_manager):
    global _queue_manager
    _queue_manager = queue_manager


def _run_async(coro):
    """在同步 Flask 上下文中运行异步协程（复用进程内常驻事件循环）"""
    from utils.async_runtime import run_coroutine_sync
    return run_coroutine_sync(coro)


def _admin_guard():
    """队列管理视图要求 admin（USER_OPS_ADMIN_ONLY=true，默认 true）；未启用鉴权模式（X-User-Id 未提供）时放行。"""
    import os

    if os.getenv('USER_OPS_ADMIN_ONLY', 'true').lower() == 'false':
        return None
    try:
        from services.auth.context import current_user_context, is_admin
        from flask import g
        # 仅当请求显式携带身份信息时才要求 admin：兼容本地无鉴权开发/测试
        has_identity = bool(request.headers.get('X-User-Id') or request.headers.get('Authorization'))
        if not has_identity:
            return None
        if is_admin(current_user_context()):
            return None
    except Exception:
        return None
    return jsonify({'error': '需要管理员权限'}), 403


@queue_bp.route('/tasks', methods=['POST'])
def submit_task():
    """提交任务入队"""
    if not _queue_manager:
        return jsonify({'error': '队列服务未初始化'}), 503

    data = request.get_json()
    if not data or not data.get('topic'):
        return jsonify({'error': '缺少 topic 参数'}), 400

    from services.task_queue.models import (
        BlogTask, BlogGenerationConfig, PublishConfig,
        TriggerConfig, TaskPriority,
    )

    generation = BlogGenerationConfig(
        topic=data['topic'],
        article_type=data.get('article_type', 'tutorial'),
        target_length=data.get('target_length', 'medium'),
        image_style=data.get('image_style'),
    )
    priority_val = data.get('priority', 5)
    priority = TaskPriority(priority_val) if priority_val in (0, 5, 10) \
        else TaskPriority.NORMAL

    from services.auth.context import current_user_context
    from services.auth.quotas import get_user_quota_service

    user = current_user_context()
    quota = get_user_quota_service()
    decision = quota.check_can_submit(user.user_id, is_admin=user.is_admin)
    if not decision.allowed:
        resp = jsonify({'error': '已超过配额限制', 'reason': decision.reason})
        resp.status_code = 429
        resp.headers['Retry-After'] = str(max(1, decision.retry_after or 30))
        return resp

    task = BlogTask(
        name=data.get('name', f"博客: {data['topic'][:30]}"),
        description=data.get('description'),
        generation=generation,
        publish=PublishConfig(**data.get('publish', {})),
        priority=priority,
        tags=data.get('tags', []),
        user_id=data.get('user_id') or user.user_id,
    )

    task_id = _run_async(_queue_manager.enqueue(task))
    quota.record_submit(task.user_id)
    return jsonify({
        'task_id': task_id,
        'status': 'queued',
        'queue_position': task.queue_position,
    }), 201


@queue_bp.route('/tasks', methods=['GET'])
def get_queue_snapshot():
    """获取队列快照（Dashboard 用）"""
    guard = _admin_guard()
    if guard is not None:
        return guard
    if not _queue_manager:
        return jsonify({'error': '队列服务未初始化'}), 503
    snapshot = _run_async(_queue_manager.get_queue_snapshot())
    return jsonify(snapshot)


@queue_bp.route('/tasks/<task_id>', methods=['GET'])
def get_task(task_id):
    """获取单个任务详情"""
    if not _queue_manager:
        return jsonify({'error': '队列服务未初始化'}), 503
    task = _run_async(_queue_manager.get_task(task_id))
    if not task:
        return jsonify({'error': '任务不存在'}), 404
    return jsonify(task.model_dump(mode='json'))


@queue_bp.route('/tasks/<task_id>', methods=['DELETE'])
def cancel_task(task_id):
    """取消任务"""
    if not _queue_manager:
        return jsonify({'error': '队列服务未初始化'}), 503
    try:
        from services.auth.context import current_user_context
        task = _run_async(_queue_manager.get_task(task_id))
        if task is not None and getattr(task, 'user_id', None):
            user = current_user_context()
            if not user.is_admin and task.user_id != user.user_id:
                return jsonify({'error': '任务不存在'}), 404
    except Exception:
        pass
    result = _run_async(_queue_manager.cancel(task_id))
    if result:
        return jsonify({'status': 'cancelled', 'task_id': task_id})
    return jsonify({'error': '无法取消（任务不存在或已完成）'}), 400


@queue_bp.route('/history', methods=['GET'])
def get_history():
    """获取执行历史"""
    if not _queue_manager:
        return jsonify({'error': '队列服务未初始化'}), 503
    task_id = request.args.get('task_id')
    limit = int(request.args.get('limit', 50))
    history = _run_async(
        _queue_manager.db.get_execution_history(task_id, limit)
    )
    return jsonify([r.model_dump(mode='json') for r in history])
