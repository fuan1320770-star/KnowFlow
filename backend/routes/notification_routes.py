"""
通知 Outbox 运维接口（方案 §2.9）。

- GET  /api/notifications/outbox?status=dead&limit=100      列表（可按 status/task_id/user_id 过滤）
- GET  /api/notifications/outbox/stats                      状态计数（Dashboard）
- POST /api/notifications/outbox/<id>/retry                死信/已发重放
- POST /api/notifications/outbox/dispatch                   手动触发一次分发（调试；正式由 Worker 分发器）
"""
import logging

from flask import Blueprint, jsonify, request

logger = logging.getLogger(__name__)

notifications_bp = Blueprint('notifications', __name__, url_prefix='/api/notifications')


def _ops_guard():
    """运维接口（outbox 列表/统计/重试/分发）要求 admin（USER_OPS_ADMIN_ONLY=true，默认 true）。
    非 admin 返回 403 响应，通过返回 None。"""
    import os

    if os.getenv('USER_OPS_ADMIN_ONLY', 'true').lower() == 'false':
        return None
    try:
        from services.auth.context import current_user_context, is_admin
        user = current_user_context()
        if is_admin(user):
            return None
    except Exception:
        pass
    return jsonify({'success': False, 'error': '需要管理员权限'}), 403


@notifications_bp.route('/outbox', methods=['GET'])
def list_outbox():
    guard = _ops_guard()
    if guard is not None:
        return guard
    from services.notifications import NotificationOutbox

    outbox = NotificationOutbox()
    status = request.args.get('status') or None
    task_id = request.args.get('task_id') or None
    user_id = request.args.get('user_id') or None
    try:
        limit = min(int(request.args.get('limit', 100)), 500)
    except ValueError:
        limit = 100
    items = outbox.list_items(status=status, task_id=task_id, user_id=user_id, limit=limit)
    return jsonify({'success': True, 'items': items, 'count': len(items)})


@notifications_bp.route('/outbox/stats', methods=['GET'])
def outbox_stats():
    guard = _ops_guard()
    if guard is not None:
        return guard
    from services.notifications import NotificationOutbox

    try:
        return jsonify({'success': True, 'stats': NotificationOutbox().stats()})
    except Exception as exc:
        return jsonify({'success': False, 'error': str(exc)}), 500


@notifications_bp.route('/outbox/<item_id>/retry', methods=['POST'])
def retry_outbox(item_id):
    guard = _ops_guard()
    if guard is not None:
        return guard
    from services.notifications import NotificationOutbox

    outbox = NotificationOutbox()
    item = outbox.get(item_id)
    if not item:
        return jsonify({'success': False, 'error': '通知不存在'}), 404
    ok = outbox.replay(item_id)
    return jsonify({'success': ok, 'id': item_id, 'status': 'pending' if ok else item.get('status')})


@notifications_bp.route('/outbox/dispatch', methods=['POST'])
def dispatch_outbox():
    guard = _ops_guard()
    if guard is not None:
        return guard
    from services.notifications import OutboxDispatcher, feishu_sender

    try:
        processed = OutboxDispatcher(sender=feishu_sender).process_once()
        return jsonify({'success': True, 'processed': processed})
    except Exception as exc:
        logger.error('手动分发 Outbox 失败: %s', exc)
        return jsonify({'success': False, 'error': str(exc)}), 500
