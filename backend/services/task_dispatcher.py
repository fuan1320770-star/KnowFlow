"""
任务提交与分发 —— API 侧把生成任务写入权威表并入队；Worker 侧按 kind 执行。

两种后端（QUEUE_BACKEND）：
- local（默认）：不起队列，沿用进程内线程（BlogService.generate_async 等）；
- redis：先把 BlogTask 行写入 task_queue（status=queued，payload 存全量生成参数），
  再 XADD 到 `vb:queue:{priority}`；由独立 Worker 进程认领执行。

对外入口（路由只调这两个）：
- `submit_blog_task(...)` / `submit_kind_task(kind, ...)`：返回 task_id（已入队）
- `is_redis_queue_mode()`：当前是否 Redis 队列模式
"""
from __future__ import annotations

import logging
import os
from typing import Any, Dict, Optional

from services.task_queue.models import (
    BlogGenerationConfig,
    BlogTask,
    PublishConfig,
    QueueStatus,
    TaskPriority,
    TriggerConfig,
)

logger = logging.getLogger(__name__)


def is_redis_queue_mode() -> bool:
    return os.getenv("QUEUE_BACKEND", "local").strip().lower() == "redis"


def submit_task(
    task_id: str,
    kind: str,
    payload: Dict[str, Any],
    *,
    name: Optional[str] = None,
    priority: int = TaskPriority.NORMAL.value,
    user_id: Optional[str] = None,
    session_id: Optional[str] = None,
    idempotency_key: Optional[str] = None,
    trigger: Optional[TriggerConfig] = None,
    publish: Optional[PublishConfig] = None,
) -> Optional[str]:
    """
    写入任务行并入 Redis 队列（幂等：同 idempotency_key 不重复入队）。

    返回 task_id；失败抛异常（由路由转 503）。
    """
    from services.queue_redis import RedisTaskQueue
    from services.task_queue.db import TaskDB
    from utils.async_runtime import run_coroutine_sync

    topic = payload.get("topic") or payload.get("name") or ""
    generation = BlogGenerationConfig(
        topic=topic,
        article_type=payload.get("article_type", "tutorial") or "tutorial",
        target_length=payload.get("target_length", "medium") or "medium",
        image_style=payload.get("image_style") or None,
    )
    try:
        from services.workflow_engine.handoff import resolve_engine

        engine = resolve_engine(payload.get("workflow_engine"), payload) if kind == "blog" else "python"
    except Exception:
        engine = "python"
    task = BlogTask(
        id=task_id,
        name=name or f"博客: {str(topic)[:30]}",
        trigger=trigger or TriggerConfig(),
        generation=generation,
        publish=publish or PublishConfig(),
        status=QueueStatus.QUEUED,
        priority=TaskPriority(priority) if priority in (0, 5, 10) else TaskPriority.NORMAL,
        user_id=user_id,
        kind=kind,
        session_id=session_id,
        idempotency_key=idempotency_key,
        engine=engine,
        workspace_id=payload.get("workspace_id") or None,
        payload=dict(payload),
    )
    db = TaskDB()
    redis_queue = RedisTaskQueue()

    async def _submit():
        if idempotency_key:
            existing = await db.get_task_by_idempotency_key(idempotency_key)
            if existing is not None:
                return existing.id, False
        queued_count = await db.count_by_status(QueueStatus.QUEUED)
        task.queue_position = queued_count + 1
        await db.save_task(task)
        return task.id, True

    actual_id, created = run_coroutine_sync(_submit())
    if created:
        # 持久化任务映射（引擎归属 / 稳定 workflow_id / 租户 / 空间 / 所有者）；重复提交返回同一份映射
        try:
            from services.workflow_engine.handoff import prepare_task

            prepare_task(actual_id, payload, engine=payload.get("workflow_engine"), user=None)
        except Exception as exc:
            logger.warning("[Dispatcher] 持久化任务映射失败（不影响入队）: %s", exc)
        redis_queue.enqueue(actual_id, task.priority.value, kind=kind)
        logger.info("[Dispatcher] 入队 task=%s kind=%s priority=%s", actual_id, kind, task.priority.value)
    else:
        # 重复提交：沿用既有任务映射（同一 task_id / workflow_id），不重复入队
        try:
            from services.workflow_engine.handoff import prepare_task

            prepare_task(actual_id, payload, engine=payload.get("workflow_engine"), user=None)
        except Exception:
            pass
    return actual_id
