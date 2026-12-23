"""
TaskQueueManager — 排队引擎 + Worker + 事件系统

功能：
- asyncio.PriorityQueue 内存排队（优先级 + FIFO）
- asyncio.Semaphore 并发控制
- SQLite 持久化
- 事件回调系统（SSE 桥接）
"""
import asyncio
import logging
import json
import os
import uuid
from datetime import datetime, timedelta
from typing import Callable, Optional

from .db import TaskDB
from .models import BlogTask, ExecutionRecord, QueueStatus, TaskPriority
from .pipeline import PublishPipeline

DEFAULT_GRACE_SECONDS = 300


def _env_seconds(name: str, default: int) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return float(default)

logger = logging.getLogger(__name__)


class TaskQueueManager:
    def __init__(self, db_path: str = "data/task_queue.db",
                 max_concurrent: int = 2, graceful_seconds: float = None,
                 redis_queue=None, queue_backend: str = None):
        self.db = TaskDB(db_path)
        self.max_concurrent = max_concurrent
        self.graceful_seconds = (
            graceful_seconds if graceful_seconds is not None
            else _env_seconds("WORKER_GRACEFUL_SHUTDOWN_SECONDS", DEFAULT_GRACE_SECONDS)
        )
        self._inflight: set = set()
        self._stopping = False
        # Redis 队列模式（QUEUE_BACKEND=redis 或显式注入 redis_queue）

        self.redis_queue = None
        if redis_queue is not None:
            self.redis_queue = redis_queue
        elif queue_backend is None and os.getenv('QUEUE_BACKEND', 'local').lower() == 'redis':
            from services.queue_redis import RedisTaskQueue
            self.redis_queue = RedisTaskQueue()
        self.queue_backend = 'redis' if self.redis_queue is not None else 'local'
        self._reconcile_task: Optional[asyncio.Task] = None
        self._semaphore = asyncio.Semaphore(max_concurrent)
        self._queue: asyncio.PriorityQueue = asyncio.PriorityQueue()
        self._running_tasks: dict[str, asyncio.Task] = {}
        self._callbacks: dict[str, list[Callable]] = {
            'task_queued': [],
            'task_started': [],
            'task_progress': [],
            'task_completed': [],
            'task_failed': [],
            'task_cancelled': [],
        }
        self._worker_task: Optional[asyncio.Task] = None
        self._blog_generator = None
        self._publish_pipeline = PublishPipeline()

    @property
    def is_redis_mode(self) -> bool:
        return self.redis_queue is not None

    async def init(self):
        """初始化数据库 + 恢复未完成任务"""
        await self.db.init()
        if self.is_redis_mode:
            # Redis 模式：MySQL 是权威状态。不清理 queued/running（由 Worker 认领/接管），
            # 只把「入队后未来得及 XADD」的排队行补发到 Redis。
            self.redis_queue.ensure_group()
            await self._requeue_orphans()
        else:
            await self._recover_queued_tasks()

    async def _requeue_orphans(self, min_age_seconds: int = 30) -> int:
        """扫 MySQL 中 queued 且超过 min_age 的行，幂等补发 XADD（Redis 丢消息兜底）。"""
        try:
            queued = await self.db.get_tasks_by_status(QueueStatus.QUEUED, limit=200)
        except Exception as exc:
            logger.debug(f"[Queue] 读取排队任务失败: {exc}")
            return 0
        now = datetime.now()
        sent = 0
        for task in queued:
            created = task.created_at
            if isinstance(created, str):
                try:
                    created = datetime.fromisoformat(created)
                except ValueError:
                    created = now
            if created and (now - created).total_seconds() < min_age_seconds:
                continue
            try:
                self.redis_queue.enqueue(task.id, task.priority.value)
                sent += 1
            except Exception as exc:
                logger.warning(f"[Queue] 补发排队消息失败 {task.id}: {exc}")
        return sent

    def set_blog_generator(self, generator):
        self._blog_generator = generator

    # ── 公开 API ──

    async def enqueue(self, task: BlogTask) -> str:
        """入队，返回 task_id（Redis 模式：先落库 status=queued，再 XADD 唤醒 Worker）"""
        queued_count = await self.db.count_by_status(QueueStatus.QUEUED)
        task.queue_position = queued_count + 1
        if self.is_redis_mode:
            task.status = QueueStatus.QUEUED
            await self.db.save_task(task)
            self.redis_queue.enqueue(task.id, task.priority.value)
        else:
            await self.db.save_task(task)
            await self._queue.put((
                -task.priority.value,
                task.created_at.timestamp(),
                task.id,
            ))
        await self._emit('task_queued', task)
        logger.info(
            f"[Queue] 入队: {task.id} '{task.name}' "
            f"(位置 #{task.queue_position}, backend={self.queue_backend})"
        )
        return task.id

    async def cancel(self, task_id: str) -> bool:
        """取消任务"""
        task = await self.db.get_task(task_id)
        if not task:
            return False
        if task.status not in (QueueStatus.QUEUED, QueueStatus.ASSIGNED, QueueStatus.RUNNING, QueueStatus.INTERRUPTED):
            return False
        if self.is_redis_mode:
            if task.status in (QueueStatus.QUEUED, QueueStatus.ASSIGNED):
                # 尚未被 Worker 认领：直接写终态并通知 Worker 跳过
                self.redis_queue.request_cancel(task_id)
                await self.db.finish_task(
                    task_id, QueueStatus.CANCELLED.value,
                    stage='cancelled', detail='任务在排队期间被取消',
                )
            else:
                # 运行中：写取消标记，Worker 在事件回调点检查
                self.redis_queue.request_cancel(task_id)
                await self._mark_cancel_requested(task_id)
            fresh = await self.db.get_task(task_id)
            if fresh:
                await self._emit('task_cancelled', fresh)
                task = fresh
            logger.info(f"[Queue] 已请求取消: {task_id}")
            return True
        task.status = QueueStatus.CANCELLED
        task.updated_at = datetime.now()
        task.completed_at = datetime.now()
        await self.db.save_task(task)
        if task_id in self._running_tasks:
            self._running_tasks[task_id].cancel()
        await self._emit('task_cancelled', task)
        logger.info(f"[Queue] 已取消: {task_id}")
        return True

    async def _mark_cancel_requested(self, task_id: str):
        """记录 cancel_requested_at（失败只记日志）。"""
        try:
            def _upd(conn):
                conn.execute(
                    "UPDATE task_queue SET cancel_requested_at = ?, updated_at = ? WHERE id = ?",
                    (datetime.now().isoformat(), datetime.now().isoformat(), task_id),
                )
            await self.db._run(self.db._sync, _upd)
        except Exception as exc:
            logger.debug(f"[Queue] 记录取消时间失败: {exc}")

    async def get_task(self, task_id: str) -> Optional[BlogTask]:
        return await self.db.get_task(task_id)

    async def get_queue_snapshot(self) -> dict:
        """Dashboard 用的队列快照（Redis 模式附带队列深度/消费者/Worker 心跳）"""
        snapshot = await self._get_queue_snapshot_base()
        if self.is_redis_mode:
            try:
                snapshot['queue'] = {
                    'backend': 'redis',
                    'depth': self.redis_queue.depth(),
                    'pending': self.redis_queue.pending_count(),
                    'consumers': self.redis_queue.consumer_count(),
                    'workers': self.redis_queue.list_workers(),
                }
            except Exception as exc:
                snapshot['queue'] = {'backend': 'redis', 'error': str(exc)}
        return snapshot

    async def _get_queue_snapshot_base(self) -> dict:
        return {
            'queued': [t.model_dump() for t in
                       await self.db.get_tasks_by_status(QueueStatus.QUEUED)],
            'running': [t.model_dump() for t in
                        await self.db.get_tasks_by_status(QueueStatus.RUNNING)],
            'completed': [t.model_dump() for t in
                          await self.db.get_tasks_by_status(
                              QueueStatus.COMPLETED, limit=20)],
            'failed': [t.model_dump() for t in
                       await self.db.get_tasks_by_status(
                           QueueStatus.FAILED, limit=10)],
            'cancelled': [t.model_dump() for t in
                          await self.db.get_tasks_by_status(
                              QueueStatus.CANCELLED, limit=10)],
            'stats': {
                'queued_count': await self.db.count_by_status(
                    QueueStatus.QUEUED),
                'running_count': await self.db.count_by_status(
                    QueueStatus.RUNNING),
                'completed_today': await self.db.count_completed_today(),
                'failed_count': await self.db.count_by_status(
                    QueueStatus.FAILED),
                'cancelled_count': await self.db.count_by_status(
                    QueueStatus.CANCELLED),
                'max_concurrent': self.max_concurrent,
            },
        }

    async def update_progress(self, task_id: str, progress: int,
                              stage: str = "", detail: str = ""):
        if self.is_redis_mode:
            # 只更新进度列（乐观锁，避免整行覆盖终态）
            await self.db.update_progress_fields(task_id, progress, stage, detail)
            task = await self.db.get_task(task_id)
            if task:
                await self._emit('task_progress', task)
            return
        task = await self.db.get_task(task_id)
        if task and task.status == QueueStatus.RUNNING:
            task.progress = progress
            task.current_stage = stage
            task.stage_detail = detail
            task.updated_at = datetime.now()
            await self.db.save_task(task)
            await self._emit('task_progress', task)

    # ── Worker ──

    async def start_worker(self):
        self._worker_task = asyncio.create_task(self._worker_loop())
        logger.info(
            f"[Queue] Worker 已启动 "
            f"(max_concurrent={self.max_concurrent})"
        )

    async def stop_worker(self, graceful: bool = True):
        """停止 Worker：先停止认领，再等待在飞任务到 grace，最后取消循环。"""
        self._stopping = True
        if self._worker_task:
            self._worker_task.cancel()
        if graceful and self._inflight:
            deadline = asyncio.get_event_loop().time() + min(self.graceful_seconds, 30)
            while self._inflight and asyncio.get_event_loop().time() < deadline:
                await asyncio.sleep(0.05)

    async def _worker_loop(self):
        while True:
            try:
                _, _, task_id = await self._queue.get()
                await self._semaphore.acquire()
                task = await self.db.get_task(task_id)
                if not task or task.status == QueueStatus.CANCELLED:
                    self._semaphore.release()
                    continue
                exec_task = asyncio.create_task(
                    self._execute_task(task_id)
                )
                self._running_tasks[task_id] = exec_task
                self._inflight.add(exec_task)
                exec_task.add_done_callback(
                    lambda t, tid=task_id:
                        (self._running_tasks.pop(tid, None), self._inflight.discard(t))
                )
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"[Queue] Worker 异常: {e}")
                await asyncio.sleep(1)

    async def _execute_task(self, task_id: str):
        task = await self.db.get_task(task_id)
        if not task:
            self._semaphore.release()
            return
        start_time = datetime.now()
        try:
            task.status = QueueStatus.RUNNING
            task.started_at = start_time
            task.progress = 0
            await self.db.save_task(task)
            await self._emit('task_started', task)
            result = await self._run_task_core(task)
            task.status = QueueStatus.COMPLETED
            task.completed_at = datetime.now()
            task.progress = 100
            if result:
                task.output_url = result.get('url')
                if not task.output_url:
                    task.output_url = result.get('publish_url')
                task.output_word_count = result.get('word_count')
                task.output_image_count = result.get('image_count')
            await self.db.save_task(task)
            duration = int(
                (task.completed_at - start_time).total_seconds() * 1000
            )
            await self.db.save_execution_record(ExecutionRecord(
                task_id=task.id, task_name=task.name,
                status=QueueStatus.COMPLETED,
                started_at=start_time,
                completed_at=task.completed_at,
                duration_ms=duration,
                triggered_by=task.trigger.type.value,
                output_url=task.output_url,
                published=bool((result or {}).get('published')),
                publish_url=(result or {}).get('publish_url'),
            ))
            await self._emit('task_completed', task)
        except asyncio.CancelledError:
            task.status = QueueStatus.CANCELLED
            task.completed_at = datetime.now()
            await self.db.save_task(task)
        except Exception as e:
            task.status = QueueStatus.FAILED
            task.completed_at = datetime.now()
            had_failed_draft_sent = task.stage_detail == 'failed_draft_sent'
            task.stage_detail = 'failed_draft_sent' if had_failed_draft_sent else str(e)[:500]
            bound_session_id = self._bound_session_id(task)
            if bound_session_id and not had_failed_draft_sent:
                self._update_writing_session(
                    bound_session_id,
                    status='failed',
                    active_task_id=task.id,
                )
            await self.db.save_task(task)
            duration = int(
                (datetime.now() - start_time).total_seconds() * 1000
            )
            await self.db.save_execution_record(ExecutionRecord(
                task_id=task.id, task_name=task.name,
                status=QueueStatus.FAILED,
                started_at=start_time,
                completed_at=datetime.now(),
                duration_ms=duration,
                triggered_by=task.trigger.type.value,
                error=str(e),
            ))
            await self._emit('task_failed', task)
            self._notify_scheduled_review_failed(task, str(e))
            logger.error(f"[Queue] 失败: {task_id} - {e}")
        finally:
            self._semaphore.release()

    async def _run_task_core(self, task: BlogTask) -> dict | None:
        bound_session_id = self._bound_session_id(task)
        if bound_session_id:
            self._update_writing_session(bound_session_id, status='generating', active_task_id=task.id)

        result = await self._run_blog_generation(task)
        result = result or {}
        if result.get('success') is False:
            if (
                task.publish.auto_publish
                and task.publish.require_review
                and result.get('draft_available')
            ):
                draft_result = self._send_failed_draft_to_feishu(task, result)
                if draft_result.get('success'):
                    task.stage_detail = 'failed_draft_sent'
            raise RuntimeError(result.get('error') or '博客生成失败')

        markdown = (result.get('markdown') or result.get('content') or '').strip()
        if task.publish.auto_publish and task.publish.require_review and len(markdown) < 200:
            raise RuntimeError(
                result.get('error')
                or f'博客生成结果为空或过短（{len(markdown)} 字），已阻止发送审核'
            )

        if not task.publish.history_id and result.get('markdown'):
            history_id = self._save_generated_history(task, result)
            if history_id:
                result['history_id'] = history_id

        if task.publish.auto_publish:
            if task.publish.require_review:
                review_result = self._send_review_to_feishu(task, result)
                if not review_result.get('success'):
                    raise RuntimeError(review_result.get('error') or '飞书审核通知失败')
                return {
                    **result,
                    'published': False,
                    'review_required': True,
                    'review_result': review_result,
                }
            await self.update_progress(task.id, 92, 'publishing', '定时发布到平台')
            publish_result = await self._publish_pipeline.execute(task, result)
            result = {
                **result,
                'published': bool(publish_result.get('success')),
                'publish_result': publish_result,
                'publish_url': publish_result.get('publish_url'),
            }
            if publish_result.get('status') == 'failed' and not publish_result.get('success'):
                raise RuntimeError(publish_result.get('error') or '定时发布失败')

        return result

    @staticmethod
    def _bound_session_id(task: BlogTask) -> str:
        """从 tags 中读取绑定的 writing_session id。格式：session:ws_xxx。"""
        for tag in task.tags or []:
            tag = str(tag or '')
            if tag.startswith('session:'):
                return tag.split(':', 1)[1].strip()
        return ''

    @staticmethod
    def _update_writing_session(session_id: str, **updates):
        if not session_id or not updates:
            return
        try:
            from routes import chat_routes
            session_mgr = getattr(chat_routes, '_session_mgr', None)
            if session_mgr:
                session_mgr.update(session_id, **updates)
        except Exception:
            logger.warning("[Queue] 更新 writing_session 失败: session=%s", session_id, exc_info=True)

    @staticmethod
    def _get_or_create_review_session(task: BlogTask, result: dict, topic: str, user_id: str):
        """优先使用定时任务创建时绑定的 writing_session；没有绑定时兼容旧任务，临时创建。"""
        from routes import chat_routes
        session_mgr = getattr(chat_routes, '_session_mgr', None)
        if not session_mgr:
            return None, 'WritingSessionManager 未初始化'

        session_id = TaskQueueManager._bound_session_id(task)
        if session_id:
            session = session_mgr.get(session_id, user_id=user_id or None)
            if session:
                return session, None
            logger.warning("[Queue] 绑定的 writing_session 不存在，将兼容创建新会话: %s", session_id)

        session = session_mgr.create(
            topic=topic,
            user_id=user_id,
            article_type=task.generation.article_type,
            target_length=task.generation.target_length,
        )
        return session, None

    def _send_review_to_feishu(self, task: BlogTask, result: dict) -> dict:
        """定时生成完成后，创建飞书可继续操作的写作会话并发送审核卡片。"""
        if (task.publish.notify_channel or '').lower() != 'feishu':
            return {'success': False, 'error': 'notify_channel 不是 feishu'}
        chat_id = (task.publish.notify_target or '').strip()
        user_id = (task.user_id or '').strip()
        if not chat_id or not user_id:
            return {'success': False, 'error': '缺少飞书 chat_id 或 user_id'}

        try:
            from routes import feishu_routes

            topic = task.generation.topic or result.get('topic') or task.name
            session, err = self._get_or_create_review_session(task, result, topic, user_id)
            if err:
                return {'success': False, 'error': err}
            outputs = {
                'markdown': result.get('markdown') or result.get('content') or '',
                'outline': result.get('outline') or {'title': topic, 'sections': []},
                'sections_count': result.get('sections_count') or 1,
            }
            feishu_routes._sync_completed_blog_to_session(session.session_id, topic, outputs)

            platforms = task.publish.platforms or ([task.publish.platform] if task.publish.platform else [])
            if platforms:
                feishu_routes._user_sessions[user_id] = {
                    'session_id': session.session_id,
                    'topic': topic,
                    'status': 'awaiting_review',
                    'pending_publish_platforms': platforms,
                    'scheduled_task_id': task.id,
                }
            else:
                feishu_routes._user_sessions[user_id] = {
                    'session_id': session.session_id,
                    'topic': topic,
                'status': 'awaiting_review',
                'scheduled_task_id': task.id,
            }

            word_count = len(outputs['markdown'])
            platform_text = '、'.join(platforms) if platforms else '未指定'
            feishu_routes._send_card(chat_id, f'⏰ 定时博客待审核：{topic}', [
                feishu_routes._md_element(
                    f'**会话 ID**：`{session.session_id}`\n'
                    f'**字数**：{word_count}\n'
                    f'**默认发布平台**：{platform_text}\n\n'
                    '文章已生成，但尚未发布。'
                ),
                feishu_routes._hr_element(),
                feishu_routes._md_element(
                    '可发送：\n'
                    '• `预览` 查看全文\n'
                    '• `修改 <建议>` 让 Agent 修改\n'
                    '• `发布到 CSDN` 查看发布确认\n'
                    '• `确认发布` 按默认平台发布'
                ),
            ], header_color='orange')
            return {'success': True, 'session_id': session.session_id}
        except Exception as exc:
            logger.warning("[Queue] 飞书审核通知失败: task=%s", task.id, exc_info=True)
            return {'success': False, 'error': str(exc)}

    def _send_failed_draft_to_feishu(self, task: BlogTask, result: dict) -> dict:
        """生成失败但存在可用正文草稿时，创建飞书审核会话，避免用户白等后重跑。"""
        if (task.publish.notify_channel or '').lower() != 'feishu':
            return {'success': False, 'error': 'notify_channel 不是 feishu'}
        chat_id = (task.publish.notify_target or '').strip()
        user_id = (task.user_id or '').strip()
        if not chat_id or not user_id:
            return {'success': False, 'error': '缺少飞书 chat_id 或 user_id'}

        draft = result.get('failed_draft') or {}
        markdown = draft.get('markdown') or result.get('markdown') or ''
        if not markdown.strip():
            return {'success': False, 'error': '失败草稿为空'}

        try:
            from routes import feishu_routes

            topic = task.generation.topic or result.get('topic') or task.name
            session, err = self._get_or_create_review_session(task, result, topic, user_id)
            if err:
                return {'success': False, 'error': err}
            outputs = {
                'markdown': markdown,
                'outline': draft.get('outline') or result.get('outline') or {'title': topic, 'sections': []},
                'sections_count': draft.get('sections_count') or result.get('sections_count') or 1,
            }
            synced = feishu_routes._sync_completed_blog_to_session(session.session_id, topic, outputs)
            if not synced:
                return {'success': False, 'error': '同步失败草稿到 writing_session 失败'}

            platforms = task.publish.platforms or ([task.publish.platform] if task.publish.platform else [])
            feishu_routes._user_sessions[user_id] = {
                'session_id': session.session_id,
                'topic': topic,
                'status': 'awaiting_review',
                'pending_publish_platforms': platforms,
                'scheduled_task_id': task.id,
                'failed_draft': True,
            }

            error_msg = (result.get('error') or draft.get('error') or '未知错误').replace('`', "'")[:500]
            platform_text = '、'.join(platforms) if platforms else '未指定'
            word_count = len(markdown)
            feishu_routes._send_card(chat_id, f'⚠️ 生成失败，但已保存草稿：{topic}', [
                feishu_routes._md_element(
                    f'**任务 ID**：`{task.id}`\n'
                    f'**会话 ID**：`{session.session_id}`\n'
                    f'**草稿字数**：{word_count}\n'
                    f'**默认发布平台**：{platform_text}\n'
                    f'**失败原因**：`{error_msg}`\n\n'
                    '这是失败前保存的最后草稿，不是完整 END 产物。你可以先审核、修改，确认没问题后再发布。'
                ),
                feishu_routes._hr_element(),
                feishu_routes._md_element(
                    '可发送：\n'
                    '• `预览` 查看草稿\n'
                    '• `继续草稿` 整理成可发布文章\n'
                    '• `修改 <建议>` 继续修改\n'
                    '• `发布到 CSDN` 查看发布确认'
                ),
            ], header_color='orange')
            return {'success': True, 'session_id': session.session_id}
        except Exception as exc:
            logger.warning("[Queue] 飞书失败草稿通知失败: task=%s", task.id, exc_info=True)
            return {'success': False, 'error': str(exc)}

    def _notify_scheduled_review_failed(self, task: BlogTask, error: str):
        """定时审核链路失败时主动通知飞书，避免用户只看到任务沉默。"""
        if not (task.publish.auto_publish and task.publish.require_review):
            return
        if (task.publish.notify_channel or '').lower() != 'feishu':
            return
        chat_id = (task.publish.notify_target or '').strip()
        if not chat_id:
            return
        if task.stage_detail == 'failed_draft_sent':
            return

        try:
            from routes import feishu_routes

            topic = task.generation.topic or task.name or task.id
            safe_error = (error or '未知错误').replace('`', "'")[:800]
            feishu_routes._send_card(chat_id, f'❌ 定时博客生成失败：{topic}', [
                feishu_routes._md_element(
                    f'**任务 ID**：`{task.id}`\n'
                    f'**状态**：failed\n'
                    f'**原因**：`{safe_error}`\n\n'
                    '可以发送 `状态` 查看当前记录，或重新创建定时审核任务。'
                ),
            ], header_color='red')
        except Exception:
            logger.warning("[Queue] 发送飞书失败通知失败: task=%s", task.id, exc_info=True)

    def _save_generated_history(self, task: BlogTask, result: dict) -> str | None:
        markdown = result.get('markdown') or result.get('content') or ''
        if not markdown:
            return None
        try:
            from services.database_service import get_db_service
            history_id = result.get('history_id') or f"scheduled_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}"
            outline = result.get('outline') or {}
            get_db_service().save_history(
                history_id=history_id,
                topic=task.generation.topic,
                article_type=task.generation.article_type,
                target_length=task.generation.target_length,
                markdown_content=markdown,
                outline=json.dumps(outline, ensure_ascii=False) if not isinstance(outline, str) else outline,
                sections_count=int(result.get('sections_count') or 0),
                code_blocks_count=int(result.get('code_blocks_count') or 0),
                images_count=int(result.get('images_count') or 0),
                review_score=int(result.get('review_score') or 0),
                target_sections_count=task.generation.custom_sections,
                target_images_count=task.generation.custom_images,
                target_code_blocks_count=task.generation.custom_code_blocks,
                target_word_count=task.generation.custom_word_count,
            )
            return history_id
        except Exception:
            logger.warning("[Queue] 保存定时生成历史失败: task=%s", task.id, exc_info=True)
            return None

    async def _run_blog_generation(self, task: BlogTask) -> dict | None:
        if task.publish.auto_publish and task.publish.history_id and not task.generation.topic:
            return {'history_id': task.publish.history_id}
        if not self._blog_generator:
            try:
                from services import get_blog_service
                blog_service = get_blog_service()
                if blog_service:
                    return await asyncio.to_thread(
                        blog_service.generate_sync,
                        topic=task.generation.topic,
                        article_type=task.generation.article_type,
                        target_length=task.generation.target_length,
                    )
            except Exception:
                logger.warning("[Queue] 使用 BlogService 生成失败", exc_info=True)
            raise RuntimeError("BlogGenerator 未注入")
        config = {
            'topic': task.generation.topic,
            'article_type': task.generation.article_type,
            'target_length': task.generation.target_length,
            'image_style': task.generation.image_style,
        }

        async def progress_callback(progress, stage, detail=""):
            await self.update_progress(task.id, progress, stage, detail)

        return await self._blog_generator.generate(
            config=config, progress_callback=progress_callback,
        )

    # ── 恢复 ──
    async def _recover_queued_tasks(self):
        """重启恢复：SQLite/local 模式下把未完成任务清理为失败（无法恢复）。"""
        queued = await self.db.get_tasks_by_status(QueueStatus.QUEUED)
        running = await self.db.get_tasks_by_status(QueueStatus.RUNNING)

        # RUNNING 状态的任务在重启后标记为 FAILED（线程已丢失，无法恢复）
        for task in running:
            task.status = QueueStatus.FAILED
            task.completed_at = datetime.now()
            task.stage_detail = "服务重启，任务中断"
            bound_session_id = self._bound_session_id(task)
            if bound_session_id:
                self._update_writing_session(
                    bound_session_id,
                    status='failed',
                    active_task_id=task.id,
                )
            await self.db.save_task(task)
            logger.warning(
                f"[Queue] 标记中断任务为失败: {task.id} '{task.name}'"
            )

        # QUEUED 状态的任务也标记为 FAILED（无 worker 消费）
        for task in queued:
            task.status = QueueStatus.FAILED
            task.completed_at = datetime.now()
            task.stage_detail = "服务重启，排队任务已清理"
            bound_session_id = self._bound_session_id(task)
            if bound_session_id:
                self._update_writing_session(
                    bound_session_id,
                    status='failed',
                    active_task_id=task.id,
                )
            await self.db.save_task(task)

        total = len(running) + len(queued)
        if total:
            logger.info(
                f"[Queue] 清理 {total} 个残留任务 "
                f"(running={len(running)}, queued={len(queued)})"
            )

    async def _run_blog_generation(self, task: BlogTask) -> dict | None:
        if not self._blog_generator:
            raise RuntimeError("BlogGenerator 未注入")
        config = {
            'topic': task.generation.topic,
            'article_type': task.generation.article_type,
            'target_length': task.generation.target_length,
            'image_style': task.generation.image_style,
        }

        async def progress_callback(progress, stage, detail=""):
            await self.update_progress(task.id, progress, stage, detail)

        return await self._blog_generator.generate(
            config=config, progress_callback=progress_callback,
        )

    # ── 恢复 ──

    # ── 事件系统 ──

    def on(self, event: str, callback: Callable):
        if event in self._callbacks:
            self._callbacks[event].append(callback)

    async def _emit(self, event: str, task: BlogTask):
        for cb in self._callbacks.get(event, []):
            try:
                if asyncio.iscoroutinefunction(cb):
                    await cb(task)
                else:
                    cb(task)
            except Exception as e:
                logger.error(
                    f"[Queue] 事件回调异常 ({event}): {e}"
                )
