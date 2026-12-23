"""
vibe-blog 独立 Worker 进程入口（方案 §2.3）

用法：
    python worker.py                 # 按环境变量启动（WORKER_CONCURRENCY 等）
    python worker.py --concurrency 8 --worker-id w1
    python worker.py --once          # 处理一轮后退出（测试/批处理）

职责：
- 从 Redis Streams 队列（vb:queue:*，消费组 vb-workers）认领 task_id；
- 在固定大小线程池里执行 BlogService 生成（单进程并发 = WORKER_CONCURRENCY）；
- 续租 + XAUTOCLAIM 崩溃接管 + resume 指令监听 + Worker 心跳；
- 可选：内置通知 Outbox 分发器线程（OUTBOX_DISPATCHER_IN_WORKER=true，默认 true）；
- 可选：Cron 选主（WORKER_CRON_ENABLED=true），抢到 `vb:cron:leader` 租约的实例运行 CronScheduler。

优雅停机：SIGTERM/SIGINT → 停止认领 → 等待在飞任务到 WORKER_GRACEFUL_SHUTDOWN_SECONDS
→ 未完成任务保持 running（租约到期后由其他 Worker 接管）。
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import signal
import sys
import threading
import uuid

BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

try:
    from dotenv import load_dotenv
    load_dotenv(os.path.join(BACKEND_DIR, ".env"))
except ImportError:
    pass

from logging_config import setup_logging  # noqa: E402

logger = logging.getLogger("worker")


def _env_bool(name: str, default: bool) -> bool:
    return os.getenv(name, "true" if default else "false").lower() == "true"


def _start_outbox_dispatcher() -> threading.Event:
    """在 Worker 内启动通知 Outbox 分发器（默认开启）。"""
    stop = threading.Event()
    if not _env_bool("OUTBOX_DISPATCHER_ENABLED", True):
        return stop
    try:
        from services.notifications import OutboxDispatcher, feishu_sender

        dispatcher = OutboxDispatcher(sender=feishu_sender)
        dispatcher.start()
        stop.dispatcher = dispatcher  # type: ignore[attr-defined]
        logger.info("Outbox 分发器已启动 (owner=%s)", dispatcher.owner)
    except Exception as exc:
        logger.warning("Outbox 分发器启动失败: %s", exc)
    return stop


class CronLeaderRunner:
    """Cron 选主：只有持有 `vb:cron:leader` 租约的 Worker 实例运行 CronScheduler。"""

    def __init__(self, instance_id: str, db_path: str):
        self.instance_id = instance_id
        self.db_path = db_path
        self._stop = threading.Event()
        self._thread = None
        self._scheduler = None

    def start(self) -> None:
        if not _env_bool("WORKER_CRON_ENABLED", False):
            return
        self._thread = threading.Thread(target=self._run, name="cron-leader", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        try:
            from services.queue_redis import RedisCronLock
        except Exception as exc:
            logger.warning("Cron 选主初始化失败: %s", exc)
            return
        lock = RedisCronLock(self.instance_id)
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            while not self._stop.is_set():
                if lock.try_acquire() or lock.renew():
                    if self._scheduler is None:
                        self._scheduler = self._build_scheduler(loop)
                        if self._scheduler is not None:
                            loop.run_until_complete(self._scheduler.start())
                            logger.info("Cron 选主成功，本实例运行 CronScheduler (instance=%s)", self.instance_id)
                    loop.run_until_complete(asyncio.sleep(10))
                else:
                    if self._scheduler is not None:
                        # 失去租约：停止调度器，交给新主
                        self._scheduler.stop()
                        self._scheduler = None
                        logger.warning("失去 Cron 选主租约，停止 CronScheduler (instance=%s)", self.instance_id)
                    self._stop.wait(10)
        finally:
            if self._scheduler is not None:
                self._scheduler.stop()
            lock.release()
            loop.close()

    def _build_scheduler(self, loop):
        try:
            from services.task_queue.cron_scheduler import CronScheduler

            class _RedisQueueManager:
                """Cron 触发时把任务入队到权威表 + Redis 队列（而不是本地内存队列）。"""

                def __init__(self, db_path):
                    from services.task_queue.db import TaskDB
                    self.db = TaskDB(db_path)
                    self._redis_queue = None

                async def enqueue(self, task):
                    if self._redis_queue is None:
                        from services.queue_redis import RedisTaskQueue
                        self._redis_queue = RedisTaskQueue()
                    queued_count = await self.db.count_by_status(task.status.QUEUED)
                    task.queue_position = queued_count + 1
                    await self.db.save_task(task)
                    self._redis_queue.enqueue(task.id, task.priority.value)
                    return task.id

            scheduler = CronScheduler(_RedisQueueManager(self.db_path), db_path=self.db_path)
            return scheduler
        except Exception as exc:
            logger.warning("构建 CronScheduler 失败: %s", exc)
            return None

    def stop(self) -> None:
        self._stop.set()


def build_runtime(args):
    from services.task_queue.worker_runtime import WorkerRuntime

    worker_id = args.worker_id or f"{os.getenv('HOSTNAME', 'w')}-{os.getpid()}-{uuid.uuid4().hex[:4]}"
    runtime = WorkerRuntime(
        worker_id=worker_id,
        concurrency=args.concurrency or int(os.getenv("WORKER_CONCURRENCY", "4")),
    )
    return runtime


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="vibe-blog Worker 进程")
    parser.add_argument("--concurrency", type=int, default=None)
    parser.add_argument("--worker-id", default=None)
    parser.add_argument("--once", action="store_true", help="处理一轮后退出（测试）")
    args = parser.parse_args(argv)

    setup_logging(os.getenv("LOG_LEVEL", "INFO"))
    logger.info("启动 vibe-blog Worker (pid=%s)", os.getpid())

    runtime = build_runtime(args)

    if args.once:
        return 0 if asyncio.run(runtime.run_once()) >= 0 else 1

    # 业务服务初始化（失败不阻塞启动：没有 API Key 时任务会报错，但队列仍可运行）
    try:
        from services.task_queue.worker_runtime import ensure_worker_services
        ensure_worker_services()
    except Exception as exc:
        logger.warning("Worker 业务服务初始化失败（继续启动队列循环）: %s", exc)

    outbox_stop = _start_outbox_dispatcher()
    cron_runner = CronLeaderRunner(runtime.worker_id, runtime.db.db_path)
    if runtime.db.is_mysql is False:
        cron_runner.start()

    stop_event = threading.Event()

    def _on_signal(signum, _frame):
        logger.info("收到信号 %s，开始优雅停机", signum)
        runtime.request_stop()
        stop_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _on_signal)
        except (ValueError, OSError):
            pass

    try:
        asyncio.run(runtime.run())
    finally:
        cron_runner.stop()
        dispatcher = getattr(outbox_stop, "dispatcher", None)
        if dispatcher is not None:
            dispatcher.stop()
        logger.info("Worker 已退出")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
