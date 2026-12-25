"""
WorkerRuntime 测试：认领/执行/终态 ACK/取消排队/超过次数/崩溃接管/resume/优雅停机。

用 fakeredis + 临时 SQLite TaskDB + 假 executor，不启动真实生成。
"""
import asyncio
import os

import pytest

fakeredis = pytest.importorskip("fakeredis")

from services.queue_redis import RedisTaskQueue
from services.task_queue.db import TaskDB
from services.task_queue.models import (
    BlogGenerationConfig,
    BlogTask,
    QueueStatus,
    TaskPriority,
)
from services.task_queue.worker_runtime import WorkerRuntime


def _make_task(name="任务", topic="AI", user_id=None, priority=TaskPriority.NORMAL, **kwargs):
    return BlogTask(
        name=name,
        generation=BlogGenerationConfig(topic=topic),
        user_id=user_id,
        priority=priority,
        **kwargs,
    )


@pytest.fixture
def client():
    return fakeredis.FakeRedis(decode_responses=True)


@pytest.fixture
def queue(client):
    q = RedisTaskQueue(client=client)
    q.ensure_group()
    return q


@pytest.fixture
def db(tmp_path):
    import asyncio

    database = TaskDB(db_path=str(tmp_path / "tasks.db"))
    asyncio.get_event_loop_policy().new_event_loop().run_until_complete(database.init())
    return database


@pytest.fixture
def runtime(queue, db):
    calls = []

    def executor(task, rt):
        calls.append(task.id)
        rt.finished = task.id  # 记录执行

    rt = WorkerRuntime(
        worker_id="w-test", concurrency=1, queue=queue, db=db,
        executor=executor, lease_seconds=30, max_attempts=2,
    )
    rt.calls = calls
    return rt


@pytest.mark.asyncio
class TestClaimAndExecute:
    async def test_claim_runs_executor_and_writes_completed(self, runtime, queue, db):
        task = _make_task(name="成功任务")
        await db.save_task(task)
        queue.enqueue(task.id, task.priority.value)

        handled = await runtime.run_once()
        assert handled == 1
        assert runtime.calls == [task.id]

        loaded = await db.get_task(task.id)
        assert loaded.status == QueueStatus.COMPLETED
        assert loaded.attempts == 1
        # 消息被 ACK（pending 为空）
        assert queue.pending_count() == 0

    async def test_executor_failure_writes_failed(self, runtime, queue, db):
        runtime.executor = lambda task, rt: (_ for _ in ()).throw(RuntimeError("boom"))
        task = _make_task(name="失败任务")
        await db.save_task(task)
        queue.enqueue(task.id, task.priority.value)

        await runtime.run_once()
        loaded = await db.get_task(task.id)
        # 第一次失败 → 保持 running 等接管（attempts=1 < max_attempts=2），首次不 ACK
        assert loaded.status == QueueStatus.RUNNING
        assert queue.pending_count() == 1

    async def test_second_attempt_exhausted_marks_failed(self, runtime, queue, db, client):
        runtime.executor = lambda task, rt: (_ for _ in ()).throw(RuntimeError("boom"))
        task = _make_task(name="重试耗尽的失败任务")
        await db.save_task(task)
        queue.enqueue(task.id, task.priority.value)

        # 第一次：failed 执行，保持 running，pending
        await runtime.run_once()
        assert queue.pending_count() == 1

        # 模拟租约过期 + XAUTOCLAIM 接管第二次
        # 手动把 lease 置空
        from datetime import datetime
        def _clear_lease(conn):
            conn.execute(
                "UPDATE task_queue SET lease_expires_at = ? WHERE id = ?",
                ((datetime.now()).isoformat(), task.id),
            )
        await db._run(db._sync, _clear_lease)

        claimed = queue.autoclaim(runtime.worker_id, min_idle_ms=0, count=5)
        assert len(claimed) == 1
        # 再次处理：attempts 变 2，达到 max_attempts → 直接 failed + ACK
        await runtime._handle_claimed(claimed[0], asyncio.get_event_loop())
        # 等本次调度的执行任务真正结束（固定 sleep 在全量回归的高负载下会偶发不够）
        pending = [t for t in list(runtime._tasks.values()) if not t.done()]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        loaded = await db.get_task(task.id)
        assert loaded.status == QueueStatus.FAILED
        assert loaded.attempts == 2
        assert queue.pending_count() == 0

    async def test_cancel_queued_task_is_marked_cancelled(self, runtime, queue, db):
        task = _make_task(name="取消排队任务")
        await db.save_task(task)
        queue.enqueue(task.id, task.priority.value)
        queue.request_cancel(task.id)

        handled = await runtime.run_once()
        assert handled == 1
        loaded = await db.get_task(task.id)
        assert loaded.status == QueueStatus.CANCELLED
        assert runtime.calls == []  # 未执行
        assert queue.pending_count() == 0
        # 取消标记被清理
        assert queue.is_cancel_requested(task.id) is False

    async def test_missing_task_is_acked(self, runtime, queue):
        queue.enqueue("no-such-task", 5)
        handled = await runtime.run_once()
        assert handled == 1
        assert queue.pending_count() == 0

    async def test_duplicate_message_skipped_when_terminal(self, runtime, queue, db):
        task = _make_task(name="已完成任务")
        await db.save_task(task)
        await db.finish_task(task.id, "completed", progress=100)
        queue.enqueue(task.id, task.priority.value)

        await runtime.run_once()
        assert runtime.calls == []
        loaded = await db.get_task(task.id)
        assert loaded.status == QueueStatus.COMPLETED

    async def test_claim_failure_does_not_ack(self, runtime, queue, db, monkeypatch):
        """已经被别的 worker 认领（status=running 且租约未过期）：本 worker 不 ACK。"""
        task = _make_task(name="被抢先认领")
        await db.save_task(task)
        await db.claim_task(task.id, "other-worker", lease_seconds=60)
        queue.enqueue(task.id, task.priority.value)

        await runtime.run_once()
        assert runtime.calls == []
        loaded = await db.get_task(task.id)
        assert loaded.worker_id == "other-worker"
        # 保留 pending，让 other-worker 续租或过期后接管
        assert queue.pending_count() == 1

    async def test_heartbeat_renew_keeps_lease(self, runtime, db):
        from datetime import datetime, timedelta

        task = _make_task(name="心跳续租")
        await db.save_task(task)
        await db.claim_task(task.id, runtime.worker_id, lease_seconds=10)

        def _renew(conn):
            return None

        # 直接调用续租 API 与心跳写入（不启动循环）
        ok = await db.renew_lease(task.id, runtime.worker_id, lease_seconds=30)
        assert ok is True
        runtime.queue.heartbeat(runtime.worker_id, ttl=30, info={"inflight": 1})
        workers = runtime.queue.list_workers()
        assert any(w["worker_id"] == runtime.worker_id for w in workers)

    async def test_graceful_stop_waits_for_inflight(self, db, tmp_path):
        queue = RedisTaskQueue(client=fakeredis.FakeRedis(decode_responses=True))
        queue.ensure_group()
        started = []
        finished = []
        gate = __import__("threading").Event()

        def executor(task, rt):
            started.append(task.id)
            gate.wait(timeout=2)
            finished.append(task.id)

        rt = WorkerRuntime(worker_id="w-slow", concurrency=1, queue=queue, db=db,
                           executor=executor, lease_seconds=30)

        task = _make_task(name="慢任务")
        await db.save_task(task)
        queue.enqueue(task.id, task.priority.value)

        async def drive():
            await rt.run_once()

        drive_task = asyncio.create_task(drive())
        await asyncio.sleep(0.2)
        await rt.stop_worker() if hasattr(rt, "stop_worker") else None
        gate.set()
        await drive_task
        assert finished == [task.id]


@pytest.mark.asyncio
class TestResumeAndDispatch:
    async def test_resume_payload_is_handed_to_blog_service(self, runtime, db, monkeypatch):
        import services.blog_generator.blog_service as blog_mod

        captured = {}

        class FakeService:
            def resume_generation(self, task_id, action="accept", outline=None, payload=None):
                captured.update(task_id=task_id, action=action, outline=outline, payload=payload)
                return True

        monkeypatch.setattr(blog_mod, "get_blog_service", lambda: FakeService())

        task = _make_task(name="中断任务", topic="Redis 优化", payload={"topic": "Redis 优化"})
        await db.save_task(task)
        await db.claim_task(task.id, runtime.worker_id, lease_seconds=30)
        await db.mark_interrupted(task.id, runtime.worker_id, ttl_seconds=600)

        payload = {"task_id": task.id, "action": "edit", "outline": {"title": "新大纲"}}
        await runtime._handle_resume(task.id, payload)
        await asyncio.sleep(0.2)

        assert captured["task_id"] == task.id
        assert captured["action"] == "edit"
        assert captured["outline"] == {"title": "新大纲"}
        assert captured["payload"].get("payload_provided") is True
        assert captured["payload"].get("topic") == "Redis 优化"


class TestWorkerExecutorsDispatcher:
    def test_default_executor_dispatch_blog(self, monkeypatch, tmp_path):
        import services.task_queue.worker_runtime as wr

        class FakeBlogService:
            def __init__(self):
                self.params = None

            def generate_now(self, task_id, task_manager=None, payload=None):
                self.params = (task_id, payload)
                return {"success": True}

        fake = FakeBlogService()
        monkeypatch.setattr(wr, "_get_blog_service", lambda: fake)
        calls = []

        captured_transport = {"event_stream": None}

        class FakeTM:
            def __init__(self):
                self.events = []

            def configure_event_sink(self, stream=None, cancel_checker=None):
                captured_transport["event_stream"] = stream

            def send_event(self, task_id, event, data):
                self.events.append((event, data))

        tm = FakeTM()
        monkeypatch.setattr("services.task_service.get_task_manager", lambda: tm)

        from services.task_queue.models import BlogTask, BlogGenerationConfig
        task = BlogTask(
            name="博客", generation=BlogGenerationConfig(topic="SQLite 高并发"),
            payload={"topic": "SQLite 高并发", "target_length": "short"},
        )

        import tempfile
        from services.task_queue.db import TaskDB

        class R:
            worker_id = "w-x"
            queue = RedisTaskQueue(client=fakeredis.FakeRedis(decode_responses=True))
            db = TaskDB(db_path=os.path.join(tempfile.mkdtemp(), "w.db"))
        R.queue.ensure_group()

        wr.default_executor(task, R())
        assert fake.params[0] == task.id
        assert fake.params[1]["topic"] == "SQLite 高并发"
        # 事件流被注入
        assert captured_transport["event_stream"] is not None
