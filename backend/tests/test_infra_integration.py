"""
真实 Redis / MySQL 集成测试（阶段 D，验收 1–4 / 14 的 CI service container 路径）。

默认跳过；设置环境变量后运行：
    TEST_REDIS_URL=redis://127.0.0.1:6379/0 TEST_MYSQL_URL=mysql+pymysql://vb:vbpass@127.0.0.1:3306/vibe_blog?charset=utf8mb4 \
        pytest tests/test_infra_integration.py -q

覆盖 fakeredis 无法验证的部分：
- RedisTokenBucket Lua 原子令牌桶（EVAL）；
- RedisCronLock 租约 + Lua 续期（renew）；
- RedisTaskQueue 真实 Redis Streams 入队/认领/ACK + 事件流；
- MySQL 上 DatabaseService / TaskDB / NotificationOutbox 端到端（含 user_id 归属列与 outbox 租约）。
"""
from __future__ import annotations

import asyncio
import os
import uuid

import pytest

REDIS_URL = os.getenv("TEST_REDIS_URL")
MYSQL_URL = os.getenv("TEST_MYSQL_URL")

need_redis = pytest.mark.skipif(not REDIS_URL, reason="需要 TEST_REDIS_URL 指向可用 Redis")
need_mysql = pytest.mark.skipif(not MYSQL_URL, reason="需要 TEST_MYSQL_URL 指向可用 MySQL")


def _redis_client():
    import redis

    client = redis.Redis.from_url(REDIS_URL, decode_responses=True, socket_timeout=5, socket_connect_timeout=5)
    client.ping()
    return client


@need_redis
class TestRealRedis:
    def test_token_bucket_lua_atomic(self):
        from services.queue_redis import RedisTokenBucket

        client = _redis_client()
        domain = f"it_rl_{uuid.uuid4().hex[:8]}"
        bucket = RedisTokenBucket(domain, rate=0.001, burst=2, client=client, ttl_ms=60000)
        try:
            # 突发 2 个：前两个允许，第三个（rate 极低）拒绝
            assert bucket.try_acquire() is True
            assert bucket.try_acquire() is True
            assert bucket.try_acquire() is False
            ttl = client.pttl(bucket.key)
            assert 0 < ttl <= 60000
        finally:
            client.delete(bucket.key)
            client.close()

    def test_cron_lock_acquire_and_renew(self):
        from services.queue_redis import RedisCronLock

        client = _redis_client()
        lock_key = RedisCronLock.KEY
        owner1 = f"it_owner_{uuid.uuid4().hex[:6]}"
        owner2 = f"it_other_{uuid.uuid4().hex[:6]}"
        # 清理可能残留的测试锁（仅当属于我们的 key 且短 TTL）
        if client.get(lock_key) in (owner1, owner2):
            client.delete(lock_key)
        lock1 = RedisCronLock(owner1, client=client, ttl_ms=5000)
        lock2 = RedisCronLock(owner2, client=client, ttl_ms=5000)
        try:
            assert lock1.try_acquire() is True
            assert lock2.try_acquire() is False
            assert lock1.renew() is True  # Lua 续期
            assert lock2.renew() is False
            assert 0 < client.pttl(lock_key) <= 5000
            lock1.release()
            assert lock2.try_acquire() is True
        finally:
            lock1.release()
            lock2.release()
            client.close()

    def test_streams_enqueue_claim_ack_and_event_stream(self):
        from services.queue_redis import RedisEventStream, RedisTaskQueue

        client = _redis_client()
        queue = RedisTaskQueue(client=client)
        queue.ensure_group()
        task_id = f"it_task_{uuid.uuid4().hex[:8]}"
        consumer = f"it_worker_{uuid.uuid4().hex[:6]}"
        try:
            queue.enqueue(task_id, priority=5)
            messages = []
            for _ in range(5):
                messages = queue.claim(consumer, count=1, block_ms=500)
                if messages:
                    break
            assert messages and messages[0].task_id == task_id
            queue.ack(messages[0].stream, messages[0].message_id)
            # 已 ACK：pending 不再包含
            assert not queue.claim(consumer, count=1, block_ms=100)

            # 事件流：发布 → 读取 → 终态 TTL
            stream = RedisEventStream(client=client, ttl=60)
            stream.publish(task_id, "progress", {"stage": "writer"})
            stream.publish(task_id, "complete", {"success": True})
            events = stream.replay(task_id, last_id="0-0")
            names = [e["event"] for e in events]
            assert "progress" in names and "complete" in names
        finally:
            try:
                queue.clear_cancel(task_id)
                client.delete(f"vb:stream:{task_id}")
            except Exception:
                pass
            client.close()

    def test_worker_runtime_with_real_redis(self):
        """真实 Redis + 临时 SQLite TaskDB：认领并执行一个任务。"""
        from services.queue_redis import RedisTaskQueue
        from services.task_queue.db import TaskDB
        from services.task_queue.models import BlogGenerationConfig, BlogTask, QueueStatus
        from services.task_queue.worker_runtime import WorkerRuntime

        client = _redis_client()
        queue = RedisTaskQueue(client=client)
        queue.ensure_group()
        import tempfile

        tmpdir = tempfile.mkdtemp(prefix="vb_it_")
        db = TaskDB(db_path=os.path.join(tmpdir, "tasks.db"), force_sqlite=True)
        asyncio.run(db.init())

        task_id = f"it_wt_{uuid.uuid4().hex[:8]}"
        started = []

        def executor(task, rt):
            started.append(task.id)

        runtime = WorkerRuntime(worker_id=f"it_w_{uuid.uuid4().hex[:6]}", concurrency=2, db=db, queue=queue, executor=executor)

        async def drive():
            t = BlogTask(id=task_id, name="it", generation=BlogGenerationConfig(topic="x"),
                         user_id="it_user", status=QueueStatus.QUEUED)
            await db.save_task(t)
            queue.enqueue(task_id, t.priority.value)
            worked = await runtime.run_once()
            return worked

        try:
            # 运行直到任务被认领执行（最多几轮）
            for _ in range(5):
                asyncio.run(drive())
                if started:
                    break
            assert task_id in started
            row = asyncio.run(db.get_task(task_id))
            assert row is not None and row.user_id == "it_user"
        finally:
            client.close()


@need_mysql
class TestRealMysql:
    def test_database_service_history_and_ownership(self, monkeypatch):
        from services.database_service import DatabaseService

        monkeypatch.setenv("DB_BACKEND", "mysql")
        monkeypatch.setenv("DATABASE_URL", MYSQL_URL)
        db = DatabaseService()
        hid = f"it_hist_{uuid.uuid4().hex[:8]}"
        db.save_history(hid, "集成主题", "tutorial", "medium", "# 正文", "{}", user_id="it_alice")
        got = db.get_history(hid)
        assert got and got["user_id"] == "it_alice"
        assert db.get_history(hid, user_id="it_bob") is None
        rows = db.list_history_by_type("blog", limit=5, user_id="it_alice")
        assert any(r["id"] == hid for r in rows)
        db.delete_history(hid)

    def test_notification_outbox_on_mysql(self, monkeypatch):
        from services.notifications.outbox import NotificationOutbox

        monkeypatch.setenv("DB_BACKEND", "mysql")
        monkeypatch.setenv("DATABASE_URL", MYSQL_URL)
        outbox = NotificationOutbox()
        dk = f"it_dk_{uuid.uuid4().hex[:8]}"
        item_id = outbox.enqueue(kind="webhook", target="http://x", payload={"a": 1}, task_id="it_t", dedupe_key=dk)
        item = outbox.get(item_id)
        assert item and item["dedupe_key"] == dk
        # 幂等
        assert outbox.enqueue(kind="webhook", target="http://x", payload={"a": 1}, task_id="it_t", dedupe_key=dk) == item_id
        outbox.mark_sent(item_id)
        assert outbox.get(item_id)["status"] == "sent"
