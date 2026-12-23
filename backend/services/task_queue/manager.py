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
import os
from datetime import datetime, timedelta
from typing import Callable, Optional

from .db import TaskDB
from .models import BlogTask, ExecutionRecord, QueueStatus, TaskPriority

DEFAULT_GRACE_SECONDS = 300


def _env_seconds(name: str, default: int) -> int:
    import os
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
            result = await self._run_blog_generation(task)
            task.status = QueueStatus.COMPLETED
            task.completed_at = datetime.now()
            task.progress = 100
            if result:
                task.output_url = result.get('url')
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
            ))
            await self._emit('task_completed', task)
        except asyncio.CancelledError:
            task.status = QueueStatus.CANCELLED
            task.completed_at = datetime.now()
            await self.db.save_task(task)
        except Exception as e:
            task.status = QueueStatus.FAILED
            task.completed_at = datetime.now()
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
            logger.error(f"[Queue] 失败: {task_id} - {e}")
        finally:
            self._semaphore.release()

    async def _recover_queued_tasks(self):
        """重启恢复：SQLite/local 模式下把未完成任务清理为失败（无法恢复）。"""
        queued = await self.db.get_tasks_by_status(QueueStatus.QUEUED)
        running = await self.db.get_tasks_by_status(QueueStatus.RUNNING)

        # RUNNING 状态的任务在重启后标记为 FAILED（线程已丢失，无法恢复）
        for task in running:
            task.status = QueueStatus.FAILED
            task.completed_at = datetime.now()
            task.stage_detail = "服务重启，任务中断"
            await self.db.save_task(task)
            logger.warning(
                f"[Queue] 标记中断任务为失败: {task.id} '{task.name}'"
            )

        # QUEUED 状态的任务也标记为 FAILED（无 worker 消费）
        for task in queued:
            task.status = QueueStatus.FAILED
            task.completed_at = datetime.now()
            task.stage_detail = "服务重启，排队任务已清理"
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
