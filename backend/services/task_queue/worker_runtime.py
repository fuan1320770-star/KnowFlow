"""
WorkerRuntime —— Redis 队列模式下的任务执行器（独立 Worker 进程与测试共用的核心）。

对应方案 §2.3：

- `claim_loop`：按优先级从 `vb:queue:*` XREADGROUP，拿到 task_id 后在任务行上做
  乐观锁认领（`TaskDB.claim_task` → running），再投递到线程池执行；
- `recovery_loop`：XAUTOCLAIM 接管 pending 超时的消息（崩溃 Worker 遗留），
  按 `attempts < WORKER_MAX_ATTEMPTS` 自动重试，超限标 failed + XACK；
- `heartbeat_loop`：续租（任务行 lease）与 Worker 心跳（`vb:worker:<id>`）；
- `resume_loop`：监听 `vb:resume:<worker_id>`，触发 BlogService.resume_generation；
- `submit(task)` / `run_once()`：同步执行入口（Worker 线程池里调用 `executor`）。
"""
from __future__ import annotations

import asyncio
import logging
import os
import socket
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, Optional

from services.queue_redis import (
    QUEUE_KEYS,
    RedisTaskQueue,
    priority_name,
)
from .db import TaskDB
from .models import BlogTask, ExecutionRecord, QueueStatus

logger = logging.getLogger(__name__)


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


class WorkerRuntime:
    """
    参数：
      worker_id         worker 实例名（默认 hostname-pid-rand）
      concurrency       线程池大小（= 单进程并发上限）
      queue             RedisTaskQueue 实例（测试可注入 fakeredis 版）
      db                TaskDB 实例（与 API 共用同一库）
      executor          callable(task: BlogTask, runtime: WorkerRuntime) -> None
                        在 worker 线程里执行任务；默认 `default_executor`
      lease_seconds     任务租约秒数（默认 WORKER_LEASE_SECONDS=90）
      max_attempts      同一任务最多尝试次数（默认 WORKER_MAX_ATTEMPTS=3）
    """

    def __init__(
        self,
        worker_id: Optional[str] = None,
        concurrency: Optional[int] = None,
        queue: Optional[RedisTaskQueue] = None,
        db: Optional[TaskDB] = None,
        db_path: Optional[str] = None,
        executor: Optional[Callable[[BlogTask, "WorkerRuntime"], None]] = None,
        lease_seconds: Optional[int] = None,
        max_attempts: Optional[int] = None,
        group: str = None,
    ):
        self.worker_id = worker_id or f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:6]}"
        self.concurrency = concurrency or _env_int("WORKER_CONCURRENCY", 4)
        default_db_path = db_path or os.path.join(
            os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
            "data", "task_queue.db",
        )
        self.db = db or TaskDB(default_db_path)
        if queue is not None:
            self.queue = queue
        elif group:
            self.queue = RedisTaskQueue(group=group)
        else:
            self.queue = RedisTaskQueue()
        if isinstance(self.queue, RedisTaskQueue) and self.concurrency:
            self.queue.max_delivery = max_attempts or _env_int("WORKER_MAX_ATTEMPTS", 3)
        self.lease_seconds = lease_seconds or _env_int("WORKER_LEASE_SECONDS", 90)
        self.max_attempts = max_attempts or _env_int("WORKER_MAX_ATTEMPTS", 3)
        self.executor = executor or default_executor
        self._pool = ThreadPoolExecutor(max_workers=self.concurrency, thread_name_prefix=f"worker-{self.worker_id}")
        self._tasks: Dict[str, asyncio.Future] = {}
        self._running: set = set()
        self._lock = threading.Lock()
        self._stopping = False
        # 公平调度（§2.13）：按用户轮询认领；被让行的消息暂存内存（不 ACK），稍后重投
        self._running_by_user: Dict[str, int] = {}
        self._deferred: Dict[str, Any] = {}  # task_id -> QueueMessage
        self._last_served_user: Optional[str] = None

    # ── 生命周期 ──

    async def run(self) -> None:
        """事件循环主入口：并行跑 claim/recovery/heartbeat/resume。"""
        await self.db.init()
        self.queue.ensure_group()
        stop = asyncio.Event()
        workers = [
            asyncio.create_task(self._claim_loop(stop)),
            asyncio.create_task(self._recovery_loop(stop)),
            asyncio.create_task(self._heartbeat_loop(stop)),
            asyncio.create_task(self._resume_loop(stop)),
            asyncio.create_task(self._memory_sync_loop(stop)),
            asyncio.create_task(self._archive_loop(stop)),
            asyncio.create_task(self._workflow_reconcile_loop(stop)),
        ]
        try:
            await asyncio.gather(*workers)
        finally:
            self._stopping = True
            await self._drain()
            self._pool.shutdown(wait=True)
            self.queue.clear_heartbeat(self.worker_id)

    def request_stop(self) -> None:
        self._stopping = True

    async def _drain(self) -> None:
        """等待在飞任务（最多 WORKER_GRACEFUL_SHUTDOWN_SECONDS）。"""
        grace = float(os.getenv("WORKER_GRACEFUL_SHUTDOWN_SECONDS", "300"))
        deadline = time.monotonic() + max(0.0, grace)
        pending = [t for t in self._tasks.values() if not t.done()]
        if not pending:
            return
        logger.info("[Worker %s] 等待 %d 个在飞任务完成 (最多 %.0fs)", self.worker_id, len(pending), grace)
        try:
            await asyncio.wait(pending, timeout=max(0.0, deadline - time.monotonic()))
        except Exception:
            pass

    # ── 认领 ──

    async def _claim_loop(self, stop: asyncio.Event) -> None:
        loop = asyncio.get_running_loop()
        while not self._stopping and not stop.is_set():
            try:
                if len(self._running) >= self.concurrency:
                    await asyncio.sleep(0.1)
                    continue
                messages = await loop.run_in_executor(
                    None, lambda: self.queue.claim(self.worker_id, count=1, block_ms=1000)
                )
                for message in messages:
                    await self._handle_claimed(message, loop)
                await self._retry_deferred(loop)
                if not messages and self._deferred and len(self._running) < self.concurrency:
                    # 队列已空：被让行的任务此时运行是 work-conserving 的（没有其他用户等待）
                    await self._retry_one_deferred(loop)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                if self._stopping:
                    break
                logger.error("[Worker %s] 认领循环异常: %s", self.worker_id, exc)
                await asyncio.sleep(1)

    async def _handle_claimed(self, message, loop, bypass_fairness: bool = False) -> None:
        """处理一条已认领的队列消息（可能来自 XREADGROUP 或 XAUTOCLAIM）。"""
        task_id = message.task_id
        if not task_id:
            self.queue.ack(message.stream, message.message_id)
            return
        # 取消已请求且任务仍处于 queued：直接标 cancelled 并 ACK
        if await self._try_cancel_queued(task_id, message):
            return
        task = await self.db.get_task(task_id)
        if not task:
            logger.warning("[Worker %s] 任务不存在，ACK 丢弃: %s", self.worker_id, task_id)
            self.queue.ack(message.stream, message.message_id)
            return
        if task.status.value in ("completed", "failed", "cancelled"):
            self.queue.ack(message.stream, message.message_id)
            return

        # 已在本进程运行 / 已被其他 worker 认领且租约未过期 → 释放 pending 留给接管
        if task_id in self._running:
            return

        claim_from = ("queued",)
        require_expired = False
        if task.status.value in ("running", "assigned", "interrupted"):
            # XAUTOCLAIM 接管：仅当租约过期 / 中断租约过期
            claim_from = ("running", "assigned", "interrupted")
            require_expired = True

        # 公平调度（§2.13）：同一用户占用达上限时让行（不 ACK，稍后重投；队列空时会兜底运行）
        if not require_expired and not bypass_fairness and self._fairness_should_defer(task):
            self._deferred[task_id] = (message, task.user_id or "")
            logger.debug(
                "[Worker %s] 公平调度让行: task=%s user=%s (running_by_user=%s)",
                self.worker_id, task_id, task.user_id or "-", self._running_by_user,
            )
            return

        claimed = await self.db.claim_task(
            task_id, self.worker_id, lease_seconds=self.lease_seconds,
            from_statuses=claim_from, require_expired_lease=require_expired,
        )
        if not claimed:
            # 另一个 worker 抢先认领（或任务已被取消/终态）：不 ACK，让 pending 跟随对方或过期后接管
            return
        if claimed.attempts > self.max_attempts:
            await self._fail_exhausted(claimed, message)
            return
        logger.info(
            "[Worker %s] 认领任务 %s (attempt %d/%d, queue=%s)",
            self.worker_id, task_id, claimed.attempts, self.max_attempts, message.stream,
        )
        self._running.add(task_id)
        owner_key = claimed.user_id or ""
        self._running_by_user[owner_key] = self._running_by_user.get(owner_key, 0) + 1
        if owner_key:
            self._last_served_user = owner_key
        fut = asyncio.ensure_future(self._execute(claimed, message))

        def _on_done(_f, tid=task_id, owner=owner_key):
            self._running.discard(tid)
            self._tasks.pop(tid, None)
            remaining = self._running_by_user.get(owner, 0) - 1
            if remaining <= 0:
                self._running_by_user.pop(owner, None)
            else:
                self._running_by_user[owner] = remaining

        self._tasks[task_id] = fut
        fut.add_done_callback(_on_done)

    # ── 公平调度（§2.13） ──

    def _per_user_limit(self) -> int:
        concurrency = max(1, int(self.concurrency))
        per_user = max(1, int(os.getenv("WORKER_PER_USER_CONCURRENCY", str(max(1, concurrency - 1)))))
        return min(per_user, concurrency)

    def _fairness_should_defer(self, task: BlogTask) -> bool:
        """同一用户在本 Worker 上并发达上限时让行（让其他用户的任务先被认领）。"""
        if os.getenv("WORKER_FAIR_SCHEDULING", "true").lower() == "false":
            return False
        owner = task.user_id or ""
        if not owner:
            return False
        return self._running_by_user.get(owner, 0) >= self._per_user_limit()

    async def _retry_deferred(self, loop) -> None:
        """让行任务有额度时重新尝试（owner 的并发降到上限以下即可继续）。"""
        if not self._deferred or self._stopping:
            return
        if len(self._running) >= self.concurrency:
            return
        for task_id, (message, owner) in list(self._deferred.items()):
            if owner and self._running_by_user.get(owner, 0) >= self._per_user_limit():
                continue
            self._deferred.pop(task_id, None)
            await self._handle_claimed(message, loop)
            if len(self._running) >= self.concurrency:
                break

    async def _retry_one_deferred(self, loop) -> None:
        """队列已空时运行一个被让行的任务（work-conserving）。"""
        if not self._deferred:
            return
        task_id, item = next(iter(self._deferred.items()))
        self._deferred.pop(task_id, None)
        message, _owner = item
        await self._handle_claimed(message, loop, bypass_fairness=True)

    async def _try_cancel_queued(self, task_id: str, message) -> bool:
        if not self.queue.is_cancel_requested(task_id):
            return False
        task = await self.db.get_task(task_id)
        if task and task.status in (QueueStatus.QUEUED, QueueStatus.ASSIGNED, QueueStatus.INTERRUPTED):
            await self.db.finish_task(
                task_id, QueueStatus.CANCELLED.value,
                stage="cancelled", detail="任务在排队期间被取消",
            )
            self.queue.ack(message.stream, message.message_id)
            self.queue.release_task_lock(task_id)
            self.queue.clear_cancel(task_id)
            logger.info("[Worker %s] 取消排队任务 %s", self.worker_id, task_id)
            return True
        return False

    async def _fail_exhausted(self, task: BlogTask, message) -> None:
        await self.db.finish_task(
            task.id, QueueStatus.FAILED.value,
            error=f"超过最大重试次数 ({self.max_attempts})",
            stage="failed", detail="超过最大重试次数",
        )
        self.queue.ack(message.stream, message.message_id)
        self.queue.release_task_lock(task.id)
        logger.error("[Worker %s] 任务 %s 超过最大尝试次数，标记失败", self.worker_id, task.id)

    async def _execute(self, task: BlogTask, message) -> None:
        loop = asyncio.get_running_loop()
        started = time.monotonic()
        try:
            await loop.run_in_executor(self._pool, self._run_executor, task)
            duration_ms = int((time.monotonic() - started) * 1000)
            logger.info(
                "[Worker %s] 任务完成 %s duration_ms=%d attempts=%d",
                self.worker_id, task.id, duration_ms, task.attempts,
            )
            # executor 正常返回但未写终态（自定义 executor / 无终态路径）→ 兜底标 completed
            # 例外：Temporal 引擎任务交接成功即释放执行槽，终态由 TS -> Python 终态回写结算
            fresh = await self.db.get_task(task.id)
            if fresh and fresh.status.value in ("running", "assigned"):
                if (task.kind or "blog").lower() == "blog" and _engine_for_task(task) == "temporal":
                    # 交接成功：保留 running（等待 Temporal 终态回写），ACK 释放执行槽
                    self.queue.ack(message.stream, message.message_id)
                    self.queue.release_task_lock(task.id)
                    logger.info("[Worker %s] 任务 %s 已交接 Temporal，释放执行槽", self.worker_id, task.id)
                    return
                await self.db.finish_task(
                    task.id, QueueStatus.COMPLETED.value,
                    progress=100, stage="done", detail="任务执行完成",
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # executor 未自行处理异常（正常路径里 BlogService 会写终态）
            logger.error("[Worker %s] 任务执行异常 %s: %s", self.worker_id, task.id, exc, exc_info=True)
            fresh = await self.db.get_task(task.id)
            if fresh and fresh.status.value not in ("completed", "failed", "cancelled"):
                if task.attempts < self.max_attempts:
                    # 交给下一轮 XAUTOCLAIM 重试：保持 running（租约释放由这里主动清空）
                    def _release(conn):
                        conn.execute(
                            "UPDATE task_queue SET lease_expires_at = ?, updated_at = ? WHERE id = ? AND status = 'running'",
                            (datetime.now().isoformat(), datetime.now().isoformat(), task.id),
                        )
                    try:
                        await self.db._run(self.db._sync, _release)
                        return  # 不 ACK，等接管
                    except Exception:
                        pass
                await self.db.finish_task(
                    task.id, QueueStatus.FAILED.value, error=str(exc)[:1000], stage="failed"
                )
        finally:
            # 正常结束（终态已由 executor 写入）：ACK；非终态由 recovery 接管
            fresh = await self.db.get_task(task.id)
            if fresh and fresh.status.value in ("completed", "failed", "cancelled"):
                self.queue.ack(message.stream, message.message_id)
                self.queue.release_task_lock(task.id)
                self.queue.clear_cancel(task.id)
                await self._record_execution(fresh, started)

    def _run_executor(self, task: BlogTask) -> None:
        self.executor(task, self)

    async def _record_execution(self, task: BlogTask, started: float) -> None:
        if task.status == QueueStatus.COMPLETED and task.output_url is None and task.output_word_count is None:
            # executor 没填输出的场景：仍记录执行历史
            pass
        try:
            duration_ms = int((time.monotonic() - started) * 1000)
            record = ExecutionRecord(
                task_id=task.id, task_name=task.name,
                status=task.status,
                started_at=task.started_at or datetime.now(),
                completed_at=task.completed_at or datetime.now(),
                duration_ms=duration_ms,
                triggered_by=task.trigger.type.value,
                output_url=task.output_url,
                error=task.error,
            )
            await self.db.save_execution_record(record)
        except Exception as exc:
            logger.debug("[Worker] 记录执行历史失败: %s", exc)

    # ── 恢复 ──

    async def _recovery_loop(self, stop: asyncio.Event) -> None:
        loop = asyncio.get_running_loop()
        min_idle_ms = int(self.lease_seconds * 2 * 1000)
        interval = max(2.0, float(os.getenv("WORKER_RECOVERY_INTERVAL_SECONDS", "10")))
        while not self._stopping and not stop.is_set():
            try:
                await asyncio.sleep(interval)
                if self._stopping:
                    break
                claimed = await loop.run_in_executor(
                    None, lambda: self.queue.autoclaim(self.worker_id, min_idle_ms, count=10)
                )
                for message in claimed:
                    await self._handle_claimed(message, loop)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                if self._stopping:
                    break
                logger.error("[Worker %s] 恢复循环异常: %s", self.worker_id, exc)

    async def _memory_sync_loop(self, stop: asyncio.Event) -> None:
        """阶段 G：周期消费 memory_vector_outbox（事实 → Chroma 索引）；MEMORY_ENABLED=false 时空转。"""
        if os.getenv("MEMORY_ENABLED", "false").lower() != "true":
            return
        interval = max(2.0, float(os.getenv("WORKER_MEMORY_SYNC_INTERVAL_SECONDS", "10")))
        loop = asyncio.get_running_loop()
        while not self._stopping and not stop.is_set():
            try:
                await asyncio.sleep(interval)
                if self._stopping:
                    break
                await loop.run_in_executor(None, self._sync_memory_once)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                if self._stopping:
                    break
                logger.debug("[Worker %s] 记忆向量同步异常: %s", self.worker_id, exc)

    @staticmethod
    def _sync_memory_once() -> int:
        try:
            from services.memory import get_memory_service
            return get_memory_service().sync_pending(limit=50)
        except Exception:
            return 0

    async def _archive_loop(self, stop: asyncio.Event) -> None:
        """阶段 E：周期检查 ARCHIVE_CRON，到点且持 Cron 租约时执行会话归档（ARCHIVE_ENABLED=false 时空转）。"""
        if os.getenv("ARCHIVE_ENABLED", "false").lower() != "true":
            return
        try:
            from services.archive.job import ArchiveJob
            from services.queue_redis import RedisCronLock

            lock = RedisCronLock(self.worker_id)
            job = ArchiveJob(lock=lock)
        except Exception as exc:
            logger.warning("[Worker %s] 归档任务初始化失败: %s", self.worker_id, exc)
            return
        loop = asyncio.get_running_loop()
        while not self._stopping and not stop.is_set():
            try:
                await asyncio.sleep(30)
                if self._stopping:
                    break
                await loop.run_in_executor(None, job.run_if_due)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                if self._stopping:
                    break
                logger.warning("[Worker %s] 归档任务异常: %s", self.worker_id, exc)
                await asyncio.sleep(60)

    async def _workflow_reconcile_loop(self, stop: asyncio.Event) -> None:
        """持久化工作流对账（方案 §2 第 5 条）：补发待投递事件、补投审批 Signal、修复终态未回写任务。"""
        if os.getenv("WORKFLOW_RECONCILE_ENABLED", "true").lower() == "false":
            return
        try:
            from services.workflow_engine.config import get_config

            if get_config().default_engine != "temporal":
                # 未启用 Temporal 链路时仍做事件补发（成本低，能自愈 Redis 抖动导致的遗留事件）
                pass
        except Exception:
            return
        try:
            from services.workflow_engine.reconcile import Reconciler

            reconciler = Reconciler()
        except Exception as exc:
            logger.debug("[Worker %s] 对账初始化失败: %s", self.worker_id, exc)
            return
        interval = max(5.0, float(os.getenv("WORKFLOW_RECONCILE_INTERVAL_SECONDS", "30")))
        loop = asyncio.get_running_loop()
        while not self._stopping and not stop.is_set():
            try:
                await asyncio.sleep(interval)
                if self._stopping:
                    break
                stats = await loop.run_in_executor(None, reconciler.run_once)
                if stats.get("settled") or stats.get("events_flushed") or stats.get("approvals_resent"):
                    logger.info("[Worker %s] 对账完成: %s", self.worker_id, stats)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                if self._stopping:
                    break
                logger.debug("[Worker %s] 对账循环异常: %s", self.worker_id, exc)

    # ── 心跳 / 续租 ──

    async def _heartbeat_loop(self, stop: asyncio.Event) -> None:
        loop = asyncio.get_running_loop()
        interval = max(1.0, min(self.lease_seconds / 3.0, 30.0))
        while not self._stopping and not stop.is_set():
            try:
                self.queue.heartbeat(
                    self.worker_id,
                    ttl=max(30, int(self.lease_seconds * 2 / 3)),
                    info={
                        "concurrency": self.concurrency,
                        "inflight": len(self._running),
                        "pid": os.getpid(),
                        "host": socket.gethostname(),
                    },
                )
                for task_id in list(self._running):
                    await self.db.renew_lease(task_id, self.worker_id, lease_seconds=self.lease_seconds)
                await asyncio.sleep(interval)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                if self._stopping:
                    break
                logger.debug("[Worker %s] 心跳异常: %s", self.worker_id, exc)
                await asyncio.sleep(1)

    # ── resume 指令 ──

    async def _resume_loop(self, stop: asyncio.Event) -> None:
        loop = asyncio.get_running_loop()
        last_id = "$"
        while not self._stopping and not stop.is_set():
            try:
                payloads = await loop.run_in_executor(
                    None, lambda: self.queue.read_resume(self.worker_id, last_id=last_id, block_ms=1000)
                )
                for payload in payloads:
                    task_id = payload.get("task_id")
                    if not task_id:
                        continue
                    await self._handle_resume(task_id, payload)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                if self._stopping:
                    break
                logger.debug("[Worker %s] resume 监听异常: %s", self.worker_id, exc)
                await asyncio.sleep(1)

    def _db_sync_get(self, task_id: str):
        """同步读取任务行（resume 在 worker 线程里跑，不能 await）。"""
        import asyncio

        coro = self.db.get_task(task_id)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(coro)
        # 有 event loop 时（理论上不会走到这里），用新的 loop 执行
        return asyncio.new_event_loop().run_until_complete(coro)

    async def _handle_resume(self, task_id: str, payload: Dict[str, Any]) -> None:
        await self.db.clear_interrupt(task_id, worker_id=self.worker_id)
        logger.info("[Worker %s] 收到 resume 指令: %s action=%s", self.worker_id, task_id, payload.get("action"))

        def _do_resume():
            from services.blog_generator.blog_service import get_blog_service

            service = get_blog_service()
            if not service:
                logger.warning("[Worker %s] BlogService 未初始化，无法 resume %s", self.worker_id, task_id)
                return
            # 跨进程 resume：带上任务入队时保存的 payload（topic/target_length 等）
            try:
                task = self._db_sync_get(task_id)
                if task and task.payload:
                    payload.setdefault("payload_provided", True)
                    payload.setdefault("topic", task.payload.get("topic") or task.generation.topic)
                    payload.setdefault("article_type", task.payload.get("article_type") or task.generation.article_type)
                    payload.setdefault("target_length", task.payload.get("target_length") or task.generation.target_length)
                    for key in ("generate_cover_video", "video_aspect_ratio"):
                        if key in task.payload:
                            payload.setdefault(key, task.payload[key])
            except Exception as exc:
                logger.debug("[Worker %s] 读取 resume payload 失败: %s", self.worker_id, exc)
            service.resume_generation(
                task_id,
                action=payload.get("action", "accept"),
                outline=payload.get("outline"),
                payload=payload,
            )

        loop = asyncio.get_running_loop()
        fut = asyncio.ensure_future(loop.run_in_executor(self._pool, _do_resume))
        self._tasks[f"resume:{task_id}"] = fut
        fut.add_done_callback(lambda _f, tid=task_id: self._tasks.pop(f"resume:{tid}", None))
        return fut

    # ── 同步接口（测试/单次驱动） ──

    def run_sync(self) -> int:
        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(self.run())
        finally:
            loop.close()
        return 0

    async def run_once(self) -> int:
        """认领并处理当前可用的消息（测试用）；返回处理条数。"""
        await self.db.init()
        self.queue.ensure_group()
        loop = asyncio.get_running_loop()
        messages = await loop.run_in_executor(
            None, lambda: self.queue.claim(self.worker_id, count=1, block_ms=10)
        )
        handled = 0
        for message in messages:
            await self._handle_claimed(message, loop)
            handled += 1
        # 等本次产生的执行完成（含 resume 线程池任务）
        pending = [t for t in list(self._tasks.values()) if not t.done() and not t.cancelled()]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        return handled


# ══════════════════════════ 默认 executor（接入 BlogService） ══════════════════════════


def ensure_worker_services() -> None:
    """
    Worker 进程内初始化业务服务（不启动 Flask）：LLM / 搜索 / 知识 / BlogService。
    与 API 进程的 init_blog_services 等价，但只做与生成相关的最小集合。
    """
    import os
    from config import get_config

    cfg = get_config()
    try:
        from services.llm_service import init_llm_service, get_llm_service
        from services.database_service import init_db_service
        from services.knowledge_service import init_knowledge_service, get_knowledge_service
        from services.blog_generator.services.search_service import init_search_service
        from services.blog_generator.blog_service import init_blog_service, get_blog_service, LLMClientAdapter
        from services.image_service import init_image_service

        init_db_service()
        init_knowledge_service()
        init_image_service({
            "OUTPUT_FOLDER": os.path.join(
                os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "outputs"
            ),
            "IMAGE_OUTPUT_FOLDER": os.path.join(
                os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "outputs", "images"
            ),
        })
        if get_llm_service() is None:
            init_llm_service(cfg)
        try:
            init_search_service(vars(cfg) if not isinstance(cfg, dict) else cfg)
        except Exception as exc:
            logger.warning("Worker 初始化搜索服务失败: %s", exc)
        if get_blog_service() is None:
            llm = get_llm_service()
            adapter = LLMClientAdapter(llm) if llm is not None else None
            init_blog_service(adapter, _safe_search_service(), get_knowledge_service())
    except Exception as exc:
        logger.error("Worker 业务服务初始化失败: %s", exc, exc_info=True)


def _safe_search_service():
    try:
        from services.blog_generator.services.search_service import get_search_service
        return get_search_service()
    except Exception:
        return None


def default_executor(task: BlogTask, runtime: "WorkerRuntime") -> None:
    """
    线程池里执行一个已认领任务：按 kind 分发（blog / xhs / chat），写终态与事件。

    参数来自 `task.payload`（入队时保存的全量生成参数）；缺省时用 task.generation。
    业务异常会写入终态（failed）并把错误发到事件流；本函数不向外抛业务异常。
    """
    from logging_config import task_id_context
    from services.task_service import get_task_manager
    from services.blog_generator import queue_bridge
    from services.queue_redis import RedisEventStream

    token = task_id_context.set(task.id)
    from services.auth.context import reset_request_user, set_scope_user_id
    scope_user = task.user_id or (task.payload or {}).get("user_id")
    scope_token = set_scope_user_id(scope_user)
    mg_tokens = None
    mg_tokens = None
    try:
        from integrations.modelguard import set_task_context

        mg_tokens = set_task_context(task.id, scope_user)
    except Exception:
        pass
    try:
        task_manager = get_task_manager()
        task_manager.configure_event_sink(
            stream=RedisEventStream(),
            cancel_checker=runtime.queue.is_cancel_requested,
        )
        queue_bridge.set_runtime_context(db=runtime.db, queue=runtime.queue, worker_id=runtime.worker_id)
        try:
            kind = (task.kind or "blog").lower()
            if kind == "blog" and _engine_for_task(task) == "temporal":
                _handoff_temporal_task(task, task_manager, runtime)
            elif kind == "xhs":
                _execute_xhs(task, task_manager)
            elif kind == "chat":
                _execute_chat(task, task_manager)
            else:
                _execute_blog(task, task_manager)
        except Exception as exc:
            logger.error("[Worker %s] 任务 %s 执行失败: %s", runtime.worker_id, task.id, exc, exc_info=True)
            task_manager.send_event(task.id, 'error', {'message': str(exc), 'recoverable': False})
            queue_bridge.update_queue_status(task.id, "failed", error_msg=str(exc))
        finally:
            queue_bridge.clear_runtime_context()
    finally:
        if mg_tokens is not None:
            try:
                from integrations.modelguard import reset_task_context

                reset_task_context(mg_tokens)
            except Exception:
                pass
        reset_request_user(scope_token)
        task_id_context.reset(token)


def _engine_for_task(task: BlogTask) -> str:
    """引擎归属：任务行上持久化的 engine 字段优先（提交时写入），否则 payload，再否则环境默认。"""
    for candidate in (getattr(task, "engine", None), (task.payload or {}).get("workflow_engine"), (task.payload or {}).get("engine")):
        if candidate in ("python", "temporal"):
            return candidate
    try:
        from services.workflow_engine.config import get_config

        return get_config().default_engine
    except Exception:
        return "python"


def _handoff_temporal_task(task: BlogTask, task_manager, runtime: "WorkerRuntime") -> None:
    """Temporal 引擎：用稳定 workflow_id 启动 Workflow；确认已接收后 ACK 并释放执行槽。

    交接成功后任务状态由 Python 映射与终态回写维护（等待大纲确认期间不再占用 Worker 执行槽）。
    交接失败（TS 服务不可达且查询不到）时按普通失败写入终态，由用户重试（重试按同一 task_id / workflow_id 幂等）。
    """
    from services.workflow_engine.handoff import handoff_to_temporal

    payload = dict(task.payload or {})
    payload.setdefault("topic", task.generation.topic)
    payload.setdefault("user_id", task.user_id)
    ok, workflow_id = handoff_to_temporal(task.id, payload)
    if ok:
        logger.info("[Worker %s] 任务 %s 已交接 Temporal（workflow=%s），释放执行槽", runtime.worker_id, task.id, workflow_id)
        return
    raise RuntimeError(f"Temporal 交接失败（workflow={workflow_id}）")


def _execute_blog(task: BlogTask, task_manager) -> None:
    service = _get_blog_service()
    if service is None:
        ensure_worker_services()
        service = _get_blog_service()
    if service is None:
        raise RuntimeError("BlogService 未初始化")
    params = dict(task.payload or {})
    params.setdefault("topic", task.generation.topic)
    params.setdefault("article_type", task.generation.article_type)
    params.setdefault("target_length", task.generation.target_length)
    params.setdefault("image_style", task.generation.image_style or "")
    # document_knowledge 在 API 侧已按 document_ids 装载；Worker 只收到 ids 时重新装载
    if not params.get("document_knowledge") and params.get("document_ids"):
        try:
            params["document_knowledge"] = _load_document_knowledge(params["document_ids"])
        except Exception as exc:
            logger.warning("Worker 装载文档知识失败: %s", exc)
    service.generate_now(task_id=task.id, task_manager=task_manager, payload=params)


def _load_document_knowledge(document_ids):
    from services.database_service import get_db_service

    db_service = get_db_service()
    docs = db_service.get_documents_by_ids(document_ids)
    knowledge = []
    for doc in docs:
        markdown = doc.get('markdown_content', '')
        if not markdown:
            continue
        doc_id = doc.get('id', '')
        knowledge.append({
            'id': doc_id,
            'file_name': doc.get('filename', ''),
            'content': markdown,
            'summary': doc.get('summary', ''),
            'source_type': 'document',
            'chunks': db_service.get_chunks_by_document(doc_id) if doc_id else [],
            'images': db_service.get_images_by_document(doc_id) if doc_id else [],
        })
    return knowledge


def _execute_xhs(task: BlogTask, task_manager) -> None:
    import asyncio

    from services.xhs_service import XHSService

    def _get(name):
        try:
            mod = __import__("services", fromlist=[name])
            return getattr(mod, name)()
        except Exception:
            return None

    service = XHSService(
        llm_client=_get("get_llm_service"),
        image_service=_get("get_image_service"),
        video_service=_get("get_video_service"),
        oss_service=None,
    )
    params = dict(task.payload or {})
    asyncio.run(service._run_generation_with_sse(
        task_id=task.id,
        topic=params.get("topic") or task.generation.topic,
        count=int(params.get("count", 4) or 4),
        style=params.get("style", "hand_drawn"),
        content=params.get("content"),
        generate_video=bool(params.get("generate_video", True)),
        layouts=params.get("layouts"),
        task_manager=task_manager,
    ))


def _execute_chat(task: BlogTask, task_manager) -> None:
    from services.chat.agent_dispatcher import AgentDispatcher
    from services.chat.generate_service import run_chat_generate_sync
    from services.chat.writing_session import WritingSessionManager

    params = dict(task.payload or {})
    session_id = params.get("session_id") or task.session_id
    if not session_id:
        raise RuntimeError("chat 任务缺少 session_id")
    session_mgr = WritingSessionManager()
    dispatcher = AgentDispatcher(
        llm_client=_safe_call("get_llm_service"),
        search_service=_safe_call("get_search_service"),
    )
    run_chat_generate_sync(
        session_id=session_id,
        session_mgr=session_mgr,
        dispatcher=dispatcher,
        task_manager=task_manager,
        task_id=task.id,
    )


def _safe_call(name):
    try:
        import services

        return getattr(services, name)()
    except Exception:
        return None


def _get_blog_service():
    from services.blog_generator.blog_service import get_blog_service
    return get_blog_service()
