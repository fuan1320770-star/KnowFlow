"""
任务管理路由
/api/generate, /api/tasks/<id>/stream, /api/tasks/<id>, /api/tasks/<id>/cancel

SSE 端点支持两种事件源：
- 本地模式（默认）：TaskManager 进程内 queue.Queue；
- Redis 队列模式（QUEUE_BACKEND=redis）：vb:stream:<task_id> Redis Stream，
  支持 Last-Event-ID / ?last_id 断线续传与跨进程订阅。
"""
import json
import os
import time
import logging
from queue import Empty

from flask import Blueprint, Response, jsonify, request, stream_with_context, current_app

from services import (
    get_llm_service, get_image_service,
    get_task_manager, create_pipeline_service,
)

logger = logging.getLogger(__name__)

task_bp = Blueprint('task', __name__)


@task_bp.route('/api/generate', methods=['POST'])
def generate_storybook():
    """创建生成任务，返回 task_id 用于订阅 SSE"""
    try:
        data = request.get_json()

        if not data:
            return jsonify({'success': False, 'error': '请提供 JSON 数据'}), 400

        content = data.get('content', '')
        if not content:
            return jsonify({'success': False, 'error': '请提供 content 参数'}), 400

        title = data.get('title', '')
        target_audience = data.get('target_audience', '技术小白')
        style = data.get('style', '可爱卡通风')
        page_count = data.get('page_count', 8)
        generate_images = data.get('generate_images', False)
        aspect_ratio = data.get('aspect_ratio', '16:9')

        llm_service = get_llm_service()
        if not llm_service or not llm_service.is_available():
            return jsonify({'success': False, 'error': 'LLM 服务不可用'}), 500

        task_manager = get_task_manager()
        task_id = task_manager.create_task()

        image_service = get_image_service()
        pipeline_service = create_pipeline_service(
            llm_service=llm_service,
            image_service=image_service,
            task_manager=task_manager
        )

        pipeline_service.run_pipeline_async(
            task_id=task_id,
            content=content,
            title=title,
            target_audience=target_audience,
            style=style,
            page_count=page_count,
            generate_images=generate_images,
            aspect_ratio=aspect_ratio,
            app=current_app._get_current_object()
        )

        return jsonify({
            'success': True,
            'task_id': task_id,
            'message': '任务已创建，请订阅 SSE 获取进度'
        }), 202

    except Exception as e:
        logger.error(f"创建生成任务失败: {e}", exc_info=True)
        return jsonify({'success': False, 'error': str(e)}), 500


def _sse_enabled() -> bool:
    """是否启用 SSE（默认开启；`SSE_ENABLED=false` 时回 503 引导改用轮询）。"""
    return os.getenv('SSE_ENABLED', 'true').lower() != 'false'


def _redis_mode() -> bool:
    return os.getenv('QUEUE_BACKEND', 'local').lower() == 'redis'


def _task_owner(task_id: str):
    """返回 (found, owner_user_id)：found=False 表示查不到任务行（本地模式未入库/测试）；owner 为 None 表示无归属信息。"""
    try:
        from services.db.connection import connection_scope, resolve_db_config

        if resolve_db_config().backend == "mysql":
            db_path = None
        else:
            db_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "task_queue.db")
        with connection_scope(db_path) as conn:
            row = conn.execute("SELECT user_id FROM task_queue WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            return False, None
        return True, (row["user_id"] or "").strip() or None
    except Exception:
        return False, None


def _task_access_denied(task_id: str, permission: str = ""):
    """任务访问校验（阶段 3）：优先按工作流映射的空间成员/角色判定；回落到任务所有者或 admin。

    - 任务绑定空间：当前用户为 active 成员且具备所需权限 → 放行（审批人可查看/审批同空间任务）；
    - 非成员/缺权限/跨租户 → 404（不暴露任务存在性）；
    - 未绑定空间或旧引擎任务：沿用 task_queue.user_id 归属校验（本人或 admin）。
    """
    from services.auth.context import current_user_context
    from services.task_access import decide_access

    user = current_user_context()
    decision, _ = decide_access(user, task_id, permission or "task:read")
    if decision == "deny":
        return jsonify({'success': False, 'error': '任务不存在'}), 404
    if decision == "allow":
        return None
    found, owner = _task_owner(task_id)
    if not owner:
        # 本地内存模式：任务归属记在 TaskManager.TaskProgress.user_id（mock/旧对象可能不是字符串，忽略）
        try:
            progress = get_task_manager().get_task(task_id)
            candidate = getattr(progress, "user_id", None) if progress is not None else None
            owner = candidate if isinstance(candidate, str) and candidate.strip() else None
        except Exception:
            owner = None
    if not owner:
        return None
    if user.is_admin or owner == user.user_id:
        return None
    return jsonify({'success': False, 'error': '任务不存在'}), 404


def _attach_mapping_fields(payload: dict, task_id: str) -> None:
    """为任务状态补全阶段 3 字段：当前用户权限 + 映射里的引擎/空间/审批轮次/结果引用。"""
    try:
        from services.auth.context import current_user_context
        from services.task_access import task_permissions
        from services.workflow_engine.store import WorkflowStore

        user = current_user_context()
        payload['permissions'] = task_permissions(user, task_id)
        mapping = WorkflowStore().get_map(task_id)
        if mapping:
            payload['engine'] = mapping.get('engine') or 'temporal'
            payload['workflow_id'] = mapping.get('workflow_id')
            payload['workspace_id'] = mapping.get('workspace_id') or ''
            payload['pending_approval_round'] = int(mapping.get('pending_approval_round') or 0)
            payload['approval_round'] = int(mapping.get('approval_round') or 0)
            payload['result_ref'] = mapping.get('result_ref') or ''
    except Exception:
        logger.debug("附加任务映射字段失败 task=%s", task_id, exc_info=True)


def _format_sse(event: dict) -> str:
    """把统一事件 dict 格式化为 SSE 文本；Redis 事件带 stream_id 时用它做 id。"""
    lines = []
    event_id = event.get('stream_id') or event.get('id')
    if event_id:
        lines.append(f"id: {event_id}")
    lines.append(f"event: {event.get('event', 'progress')}")
    data = event.get('data') or {}
    if isinstance(data, dict) and event.get('ts'):
        data.setdefault('_ts', event['ts'])
    lines.append(f"data: {json.dumps(data, ensure_ascii=False)}")
    return "\n".join(lines) + "\n\n"


def _is_terminal_event(event_type: str, data) -> bool:
    if event_type in ('complete', 'cancelled'):
        return True
    if event_type == 'error' and isinstance(data, dict) and not data.get('recoverable'):
        return True
    return False


def _stream_from_redis(task_id: str):
    """Redis 事件流转发：先回放 last_id 之后的历史，未结束则 XREAD BLOCK 持续转发。"""
    from services.queue_redis import RedisEventStream

    stream = RedisEventStream()
    last_id = (
        request.headers.get('Last-Event-ID')
        or request.args.get('last_id')
        or '0-0'
    )

    def generate_redis():
        logger.info("SSE(redis) 订阅: %s from %s", task_id, last_id)

        yield f"event: connected\ndata: {json.dumps({'task_id': task_id, 'status': 'connected'})}\n\n"

        cursor = last_id
        last_heartbeat = time.time()
        terminal = False
        # 1) 回放未收到的历史事件
        for event in stream.replay(task_id, last_id=cursor):
            yield _format_sse(event)
            cursor = event['stream_id']
            if _is_terminal_event(event['event'], event['data']):
                terminal = True
                break

        if terminal:
            return

        # 1.5) 先倒逼一次待投递事件补发（Redis 中断恢复后，事件在库里的 pending 记录）
        try:
            from services.workflow_engine.events import get_projector

            get_projector(stream=stream).flush(task_id)
        except Exception:
            pass
        for event in stream.replay(task_id, last_id=cursor):
            yield _format_sse(event)
            cursor = event['stream_id']
            if _is_terminal_event(event['event'], event['data']):
                terminal = True
                break
        if terminal:
            return

        # 1.6) 游标失效/缺口：以业务状态快照补报待审批与终态（按逻辑事件去重，不倒退）
        try:
            from services.workflow_engine.terminal import TerminalHandler

            settlement = TerminalHandler().store.get_settlement(task_id)
            if settlement is not None:
                status = settlement.get('status') or 'completed'
                event_type = 'complete' if status == 'completed' else ('cancelled' if status == 'cancelled' else 'error')
                yield f"event: {event_type}\ndata: {json.dumps({'status': status, 'result_ref': settlement.get('result_ref'), 'from_snapshot': True}, ensure_ascii=False)}\n\n"
                return
        except Exception:
            pass

        # 2) 持续阻塞读取
        while True:
            try:
                events = stream.read(task_id, last_id=cursor, block_ms=10000)
                if events:
                    for event in events:
                        yield _format_sse(event)
                        cursor = event['stream_id']
                        if _is_terminal_event(event['event'], event['data']):
                            return
                if time.time() - last_heartbeat > 10:
                    yield f"event: heartbeat\ndata: {json.dumps({'timestamp': time.time()})}\n\n"
                    last_heartbeat = time.time()
            except GeneratorExit:
                logger.info("SSE(redis) 连接关闭: %s", task_id)
                return
            except Exception as exc:
                logger.error("SSE(redis) 错误: %s", exc)
                return

    return Response(
        stream_with_context(generate_redis()),
        mimetype='text/event-stream',
        headers={
            'Cache-Control': 'no-cache',
            'Connection': 'keep-alive',
            'X-Accel-Buffering': 'no',
            'Access-Control-Allow-Origin': '*',
        },
        status=200,
    )


@task_bp.route('/api/tasks/<task_id>/stream')
def stream_task_progress(task_id: str):
    """SSE 进度推送端点（本地队列或 Redis 事件流）"""
    if not _sse_enabled():
        return jsonify({'success': False, 'error': 'SSE 已关闭（SSE_ENABLED=false）'}), 503
    denied = _task_access_denied(task_id)
    if denied is not None:
        return denied
    if _redis_mode():
        return _stream_from_redis(task_id)

    def generate():
        task_manager = get_task_manager()

        yield f"event: connected\ndata: {json.dumps({'task_id': task_id, 'status': 'connected'})}\n\n"

        queue = task_manager.get_queue(task_id)
        if not queue:
            yield f"event: error\ndata: {json.dumps({'message': '任务不存在', 'recoverable': False})}\n\n"
            return

        last_heartbeat = time.time()

        while True:
            try:
                try:
                    message = queue.get(timeout=1)
                except Empty:
                    message = None

                if message:
                    event_type = message.get('event', 'progress')
                    data = message.get('data', {})
                    event_id = message.get('id', '')
                    timestamp = message.get('timestamp')
                    if timestamp:
                        data['_ts'] = timestamp
                    lines = []
                    if event_id:
                        lines.append(f"id: {event_id}")
                    lines.append(f"event: {event_type}")
                    lines.append(f"data: {json.dumps(data, ensure_ascii=False)}")
                    yield "".join(line + "\n" for line in lines) + "\n"

                    if event_type in ('complete', 'cancelled'):
                        break
                    if event_type == 'error' and not data.get('recoverable'):
                        break

                if time.time() - last_heartbeat > 10:
                    yield f"event: heartbeat\ndata: {json.dumps({'timestamp': time.time()})}\n\n"
                    last_heartbeat = time.time()

            except GeneratorExit:
                logger.info(f"SSE 连接关闭: {task_id}")
                break
            except Exception as e:
                logger.error(f"SSE 错误: {e}")
                break

        task_manager.cleanup_task(task_id)

    return Response(
        stream_with_context(generate()),
        mimetype='text/event-stream',
        headers={
            'Cache-Control': 'no-cache',
            'Connection': 'keep-alive',
            'X-Accel-Buffering': 'no',
            'Access-Control-Allow-Origin': '*'
        }
    )


@task_bp.route('/api/tasks/<task_id>')
def get_task_status(task_id: str):
    """获取任务状态（本地内存优先；Redis 模式下回 MySQL 权威表）"""
    denied = _task_access_denied(task_id)
    if denied is not None:
        return denied
    task_manager = get_task_manager()
    task = task_manager.get_task(task_id)

    if task:
        payload = {
            'task_id': task.task_id,
            'status': task.status,
            'current_stage': task.current_stage,
            'stage_progress': task.stage_progress,
            'overall_progress': task.overall_progress,
            'message': task.message,
            'error': task.error
        }
        _attach_mapping_fields(payload, task_id)
        return jsonify({'success': True, 'task': payload})

    if _redis_mode():
        from services.task_queue.db import TaskDB
        from utils.async_runtime import run_coroutine_sync

        row = run_coroutine_sync(TaskDB().get_task(task_id))
        if row is not None:
            payload = {
                'task_id': row.id,
                'status': row.status.value,
                'current_stage': row.current_stage,
                'stage_progress': row.progress,
                'overall_progress': row.progress,
                'message': row.stage_detail,
                'error': row.error,
                'worker_id': row.worker_id,
                'attempts': row.attempts,
            }
            # Temporal 引擎任务：附带审批轮次/引擎归属（来自持久化映射）
            _attach_mapping_fields(payload, task_id)
            return jsonify({'success': True, 'task': payload})

    return jsonify({'success': False, 'error': '任务不存在'}), 404


@task_bp.route('/api/tasks/<task_id>/timeline')
def get_task_timeline(task_id: str):
    """任务时间线（阶段 3 写作工作台刷新/重连恢复）：业务状态 + 事件序列 + 审批记录 + 大纲 + 权限。

    以业务库（事件投影表/映射/结算/审批请求）为权威读数，SSE 只做实时通知；游玩/刷新后据此恢复当前步骤、
    待确认大纲与可用操作。
    """
    denied = _task_access_denied(task_id, permission='task:read')
    if denied is not None:
        return denied
    from services.auth.context import current_user_context

    user = current_user_context()
    try:
        from services.workflow_engine.events import get_projector
        from services.workflow_engine.store import WorkflowStore
        from services.task_access import task_permissions

        store = WorkflowStore()
        snapshot = get_projector().task_snapshot(task_id)
        mapping = snapshot.get("workflow") or {}
        settlement = store.get_settlement(task_id)
        try:
            with store._scope() as conn:
                approvals = [dict(r) for r in conn.execute(
                    "SELECT task_id, round, request_id, action, actor, delivered, created_at FROM workflow_approval_requests "
                    "WHERE task_id = ? ORDER BY created_at ASC", (task_id,)
                ).fetchall()]
        except Exception:
            approvals = []
        events = snapshot.get("events") or []
        outline = None
        for ev in reversed(events):
            data = ev.get("data") or {}
            if ev.get("type") in ("awaiting_approval", "outline_ready") and isinstance(data.get("outline"), dict):
                outline = data.get("outline")
                break
        # 历史任务兼容：旧引擎任务无事件表 → 从 task_queue 取权威状态
        task_info = {}
        try:
            from services.db.connection import connection_scope, resolve_db_config

            db_path = None if resolve_db_config().backend == "mysql" else os.path.join(
                os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "task_queue.db"
            )
            with connection_scope(db_path) as conn:
                row = conn.execute(
                    "SELECT id, name, status, progress, current_stage, stage_detail, error, engine, workspace_id, user_id FROM task_queue WHERE id = ?",
                    (task_id,),
                ).fetchone()
                if row is not None:
                    task_info = dict(row)
        except Exception:
            task_info = {}
        status = (settlement or {}).get("status") or mapping.get("status") or task_info.get("status") or ""
        result_ref = (settlement or {}).get("result_ref") or mapping.get("result_ref") or ""
        permissions = task_permissions(user, task_id)
        pending_round = int(mapping.get("pending_approval_round") or 0)
        return jsonify({
            "success": True,
            "task_id": task_id,
            "status": status,
            "engine": mapping.get("engine") or task_info.get("engine") or "",
            "workspace_id": mapping.get("workspace_id") or task_info.get("workspace_id") or "",
            "result_ref": result_ref,
            "progress": task_info.get("progress"),
            "current_stage": task_info.get("current_stage"),
            "error": task_info.get("error") or (settlement or {}).get("detail") or "",
            "pending_approval_round": pending_round,
            "approval_round": int(mapping.get("approval_round") or 0),
            "awaiting_approval": bool(pending_round > 0 and status not in ("completed", "failed", "cancelled")),
            "outline": outline,
            "events": events,
            "approvals": approvals,
            "last_seq": snapshot.get("last_seq") or 0,
            "permissions": permissions,
        })
    except Exception as exc:
        logger.warning("读取任务时间线失败 task=%s: %s", task_id, exc, exc_info=True)
        return jsonify({"success": False, "error": str(exc)}), 500


@task_bp.route('/api/tasks/<task_id>/cancel', methods=['POST'])
def cancel_task(task_id: str):
    """取消正在执行的任务"""
    denied = _task_access_denied(task_id, permission='task:cancel')
    if denied is not None:
        return denied

    # 按任务映射分派：Temporal 任务请求 Temporal 取消并等待确认
    try:
        from services.workflow_engine.approval import get_approval_handler

        handler = get_approval_handler()
        if handler.is_temporal_task(task_id):
            body = request.get_json(silent=True) or {}
            from services.auth.context import current_user_context

            user = current_user_context()
            status, payload = handler.cancel(
                task_id,
                request_id=str(body.get('request_id') or request.headers.get('X-Request-Id') or ''),
                actor=user.user_id,
                tenant_id=str(getattr(user, 'tenant_id', None) or ''),
                is_admin=bool(getattr(user, 'is_admin', False)),
            )
            return jsonify(payload), status
    except Exception as exc:
        logger.warning("Temporal 取消转发失败: %s", exc, exc_info=True)
        return jsonify({'success': False, 'error': '取消服务暂不可用'}), 503

    task_manager = get_task_manager()

    if task_manager.cancel_task(task_id):
        return jsonify({
            'success': True,
            'message': '任务已取消',
            'task_id': task_id
        })

    if _redis_mode():
        from services.task_queue.db import TaskDB
        from services.queue_redis import RedisTaskQueue
        from utils.async_runtime import run_coroutine_sync

        db = TaskDB()

        async def _cancel_remote():
            row = await db.get_task(task_id)
            if row is None:
                return None, 'not_found'
            if row.status.value not in ('queued', 'assigned', 'running', 'interrupted'):
                return row, 'bad_state'
            RedisTaskQueue().request_cancel(task_id)
            if row.status.value in ('queued', 'assigned'):
                await db.finish_task(
                    task_id, 'cancelled', stage='cancelled', detail='任务在排队期间被取消'
                )
            return row, 'ok'

        row, outcome = run_coroutine_sync(_cancel_remote())
        if outcome == 'not_found':
            return jsonify({'success': False, 'error': '任务不存在'}), 404
        if outcome == 'bad_state':
            return jsonify({'success': False, 'error': f'无法取消任务，当前状态: {row.status.value}'}), 400
        return jsonify({'success': True, 'message': '取消请求已提交', 'task_id': task_id})

    task = task_manager.get_task(task_id)
    if not task:
        return jsonify({'success': False, 'error': '任务不存在'}), 404
    return jsonify({
        'success': False,
        'error': f'无法取消任务，当前状态: {task.status}'
    }), 400


@task_bp.route('/api/tasks/<task_id>/tool-calls', methods=['GET'])
def get_task_tool_calls(task_id: str):
    """列出该任务的所有工具调用（方案 §2.6：断线后可查看进度/已抓查询）。"""
    denied = _task_access_denied(task_id)
    if denied is not None:
        return denied
    from services.blog_generator.tools.invoke import ToolCallStore

    try:
        records = ToolCallStore().list_for_task(task_id)
    except Exception as exc:
        return jsonify({'success': False, 'error': str(exc)}), 500
    # result_ref 可能很大：列表只给摘要长度
    items = []
    for r in records:
        item = dict(r)
        ref = item.pop('result_ref', None)
        item['result_length'] = len(ref) if ref else 0
        items.append(item)
    return jsonify({'success': True, 'task_id': task_id, 'tool_calls': items, 'count': len(items)})
