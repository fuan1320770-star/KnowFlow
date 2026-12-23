"""
TaskQueueManager 桥接 — 生成过程中同步进度/状态到排队系统。

两种模式：
- API 进程（默认）：经 Flask app 上的 `queue_manager`（SQLite/local）；
- Worker 进程（Redis 队列模式）：`set_runtime_context(db, queue, worker_id)` 注入后，
  直接用 TaskDB 的乐观锁方法写进度/终态，不再触碰 Flask 上下文。
"""
import logging
from contextlib import contextmanager
from datetime import datetime

logger = logging.getLogger(__name__)

_runtime_ctx = None  # dict: {db, queue, worker_id}


@contextmanager
def runtime_context(db, queue=None, worker_id: str = ""):
    global _runtime_ctx
    _runtime_ctx = {"db": db, "queue": queue, "worker_id": worker_id}
    try:
        yield
    finally:
        _runtime_ctx = None


def set_runtime_context(db, queue=None, worker_id: str = ""):
    global _runtime_ctx
    _runtime_ctx = {"db": db, "queue": queue, "worker_id": worker_id}


def clear_runtime_context():
    global _runtime_ctx
    _runtime_ctx = None


def _run(coro):
    """在同步上下文中运行异步协程（常驻事件循环，见 utils/async_runtime.py）。"""
    from utils.async_runtime import run_coroutine_sync
    return run_coroutine_sync(coro)


def _get_queue_manager():
    """获取 queue_manager 实例，失败返回 None"""
    try:
        from flask import current_app
        return getattr(current_app._get_current_object(), 'queue_manager', None)
    except Exception:
        return None


def update_queue_progress(
    task_id: str,
    progress: int,
    stage: str = "",
    detail: str = "",
):
    """更新任务进度到排队系统（供 Dashboard 进度条展示）。"""
    try:
        if _runtime_ctx is not None:
            db = _runtime_ctx["db"]
            _run(db.update_progress_fields(task_id, progress, stage, detail))
            return
        qm = _get_queue_manager()
        if not qm:
            return

        async def _update():
            await qm.update_progress(task_id, progress, stage, detail)

        _run(_update())
    except Exception as e:
        logger.debug(f"更新进度失败: {e}")


def update_queue_status(
    task_id: str,
    status: str,
    word_count: int = 0,
    image_count: int = 0,
    error_msg: str = "",
):
    """
    更新任务最终状态到排队系统。

    Worker 模式直接写权威表（status/completed_at/输出计数），并写一条 Outbox 通知。
    """
    try:
        if _runtime_ctx is not None:
            db = _runtime_ctx["db"]
            progress = 100 if status == "completed" else None
            stage = "done" if status == "completed" else ("cancelled" if status == "cancelled" else "failed")
            _run(db.finish_task(
                task_id, status,
                progress=progress,
                stage=stage,
                detail=error_msg[:200] if error_msg else None,
                error=error_msg or None,
                output_word_count=word_count if status == "completed" else None,
                output_image_count=image_count if status == "completed" else None,
            ))
            _enqueue_terminal_notification(task_id, status, word_count, image_count, error_msg)
            return

        qm = _get_queue_manager()
        if not qm:
            return

        from services.task_queue.models import QueueStatus

        async def _update():
            task = await qm.db.get_task(task_id)
            if not task:
                logger.warning(f"[QueueBridge] 任务 {task_id} 不存在，跳过状态更新")
                return
            task.status = QueueStatus(status)
            task.completed_at = datetime.now()
            task.progress = 100 if status == "completed" else task.progress
            if status == "completed":
                task.output_word_count = word_count
                task.output_image_count = image_count
                task.current_stage = "done"
            else:
                task.current_stage = "failed"
                task.stage_detail = error_msg[:200] if error_msg else "unknown"
            await qm.db.save_task(task)
            logger.info(f"[QueueBridge] 任务 {task_id} 状态更新: {status}")

        _run(_update())
    except Exception as e:
        logger.warning(f"[QueueBridge] 更新状态失败 ({task_id} → {status}): {e}")


def _enqueue_terminal_notification(task_id: str, status: str, word_count: int, image_count: int, error_msg: str):
    """任务终态写一条通知 Outbox（dedupe 幂等；由分发器发送）。"""
    try:
        from services.notifications import NotificationOutbox, make_dedupe_key

        topic = ""
        try:
            ctx = _runtime_ctx
            if ctx is not None:
                task = _run(ctx["db"].get_task(task_id))
                if task is not None:
                    topic = task.generation.topic or task.name or ""
        except Exception:
            pass
        NotificationOutbox().enqueue(
            kind="task_terminal",
            target=None,
            template=f"task_{status}",
            payload={
                "task_id": task_id,
                "topic": topic,
                "status": status,
                "word_count": word_count,
                "image_count": image_count,
                "error": (error_msg or "")[:500],
            },
            task_id=task_id,
            stage=status,
            dedupe_key=make_dedupe_key(task_id, "task_terminal", status),
        )
    except Exception as exc:
        logger.debug("[QueueBridge] 写终态通知 Outbox 失败（非关键）: %s", exc)


def record_interrupted(task_id: str) -> None:
    """
    Worker 模式下把任务标为 interrupted 并记录持有它的 worker（TTL 30 分钟）。

    未配置 Worker（进程内线程执行，API 进程自己持有中断）时记录 `__local__`，
    resume 路由据此走本地恢复。
    """
    ctx = _runtime_ctx
    try:
        if ctx is None:
            from services.task_queue.db import TaskDB
            db = TaskDB()
            updated = _run(db.mark_interrupted(task_id, "__local__", ttl_seconds=1800, force=True))
            if not updated:
                # API 进程内 local 模式没有 _record_task_to_queue 记录（或无 queue_manager）：忽略
                logger.debug("[QueueBridge] 本地模式无 task_queue 行，跳过 interrupted 记录")
            return
        _run(ctx["db"].mark_interrupted(task_id, ctx.get("worker_id") or "", ttl_seconds=1800))
    except Exception as exc:
        logger.debug("[QueueBridge] 记录 interrupted 失败: %s", exc)


def finish_after_resume(task_id: str) -> None:
    """resume 收尾：仅当任务仍处于 interrupted（成功/失败路径已写过终态时提前返回）。"""
    ctx = _runtime_ctx
    if ctx is None:
        return
    try:
        db = ctx["db"]
        queue = ctx.get("queue")

        async def _finish():
            task = await db.get_task(task_id)
            if task is None or task.status.value != "interrupted":
                return
            cancelled = False
            try:
                cancelled = bool(queue and queue.is_cancel_requested(task_id))
            except Exception:
                pass
            status = "cancelled" if cancelled else "completed"
            await db.finish_task(
                task_id, status, progress=100 if not cancelled else None,
                stage="cancelled" if cancelled else "done",
                detail="大纲确认后恢复执行结束",
            )
            _enqueue_terminal_notification(task_id, status, 0, 0, "")

        _run(_finish())
    except Exception as exc:
        logger.debug("[QueueBridge] resume 收尾失败: %s", exc)
