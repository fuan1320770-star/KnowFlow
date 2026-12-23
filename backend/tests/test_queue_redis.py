"""
Redis 队列与事件流测试（fakeredis 驱动；不依赖真实 Redis）。
覆盖：入队/认领/优先级/CAK/pending/自动接管/取消/事件流 TTL/断线回放/选主锁（无 Lua 时跳过）/
心跳/深度/消费者/Worker 心跳。
"""
import json
import time

import pytest

fakeredis = pytest.importorskip("fakeredis")

from services.queue_redis import (
    CONSUMER_GROUP,
    PRIORITY_ORDER,
    RedisCronLock,
    RedisEventStream,
    RedisTaskQueue,
    cancel_key,
    priority_name,
    queue_key,
    stream_key,
    worker_key,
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
def stream(client):
    return RedisEventStream(client=client, ttl=60)


class TestPriority:
    def test_priority_names(self):
        assert priority_name(10) == "high"
        assert priority_name(5) == "normal"
        assert priority_name(0) == "low"
        assert priority_name("bogus") == "normal"

    def test_queue_keys(self):
        assert queue_key("high") == "vb:queue:high"
        assert PRIORITY_ORDER == ("high", "normal", "low")


class TestEnqueueClaimAck:
    def test_enqueue_writes_stream_message_with_task_id(self, client, queue):
        msg_id = queue.enqueue("task-1", priority=5)
        assert msg_id
        entries = client.xrange(queue_key("normal"))
        assert len(entries) == 1
        assert entries[0][1]["task_id"] == "task-1"

    def test_claim_returns_message(self, queue):
        queue.enqueue("task-2", priority=5)
        messages = queue.claim("consumer-1", count=1, block_ms=10)
        assert len(messages) == 1
        msg = messages[0]
        assert msg.task_id == "task-2"
        assert msg.stream == queue_key("normal")

    def test_claim_is_exclusive(self, queue):
        queue.enqueue("task-3")
        first = queue.claim("c1", count=1, block_ms=10)
        second = queue.claim("c2", count=1, block_ms=10)
        assert [m.task_id for m in first] == ["task-3"]
        assert second == []

    def test_priority_order(self, queue):
        queue.enqueue("low-task", priority=0)
        queue.enqueue("normal-task", priority=5)
        queue.enqueue("high-task", priority=10)
        claimed = []
        for _ in range(3):
            msgs = queue.claim("c1", count=1, block_ms=10)
            claimed.append(msgs[0].task_id)
        assert claimed == ["high-task", "normal-task", "low-task"]

    def test_ack_removes_pending(self, queue, client):
        queue.enqueue("task-4")
        msg = queue.claim("c1", count=1, block_ms=10)[0]
        assert queue.pending_count() == 1
        queue.ack(msg.stream, msg.message_id)
        assert queue.pending_count() == 0

    def test_depth_and_consumers(self, queue):
        queue.enqueue("a", priority=10)
        queue.enqueue("b", priority=0)
        depth = queue.depth()
        assert depth["high"] == 1 and depth["low"] == 1 and depth["normal"] == 0
        queue.claim("c1", count=1, block_ms=10)
        assert queue.consumer_count() >= 1


class TestCancelAndLock:
    def test_cancel_flag(self, queue, client):
        assert queue.is_cancel_requested("t-x") is False
        queue.request_cancel("t-x", ttl=60)
        assert queue.is_cancel_requested("t-x") is True
        assert client.ttl(cancel_key("t-x")) > 0
        queue.clear_cancel("t-x")
        assert queue.is_cancel_requested("t-x") is False

    def test_task_lock_dedup(self, queue):
        assert queue.try_task_lock("t-lock") is True
        assert queue.try_task_lock("t-lock") is False
        queue.release_task_lock("t-lock")
        assert queue.try_task_lock("t-lock") is True


class TestAutoclaim:
    def test_autoclaim_takes_pending_from_dead_consumer(self, queue, client):
        queue.enqueue("t-orphan")
        first = queue.claim("dead-worker", count=1, block_ms=10)
        assert first[0].task_id == "t-orphan"
        # min_idle_ms=0 → 立即允许接管
        claimed = queue.autoclaim("new-worker", min_idle_ms=0, count=5)
        assert [m.task_id for m in claimed] == ["t-orphan"]
        assert queue.claim("new-worker", count=1, block_ms=10) == []

    def test_autoclaim_respects_idle_time(self, queue):
        queue.enqueue("t-fresh")
        queue.claim("c1", count=1, block_ms=10)
        claimed = queue.autoclaim("c2", min_idle_ms=60_000, count=5)
        assert claimed == []


class TestHeartbeatAndWorkers:
    def test_heartbeat_visible_in_list_workers(self, queue, client):
        queue.heartbeat("w1", ttl=60, info={"concurrency": 4})
        workers = queue.list_workers()
        assert [w["worker_id"] for w in workers] == ["w1"]
        assert workers[0]["concurrency"] == 4
        assert client.exists(worker_key("w1"))
        queue.clear_heartbeat("w1")
        assert queue.list_workers() == []


class TestResumeChannel:
    def test_publish_and_read_resume(self, queue):
        queue.publish_resume("w1", {"task_id": "t1", "action": "accept"})
        payloads = queue.read_resume("w1", last_id="0-0", block_ms=10)
        assert payloads == [{"task_id": "t1", "action": "accept"}]


class TestEventStream:
    def test_publish_and_read(self, stream, client):
        stream.publish("task-e", "progress", {"stage": "writer", "progress": 45})
        events = stream.read("task-e", last_id="0-0", block_ms=10)
        assert len(events) == 1
        ev = events[0]
        assert ev["event"] == "progress"
        assert ev["data"]["stage"] == "writer"
        assert ev["stream_id"]

    def test_replay_after_last_id(self, stream):
        stream.publish("task-r", "progress", {"n": 1})
        stream.publish("task-r", "progress", {"n": 2})
        stream.publish("task-r", "progress", {"n": 3})
        all_events = stream.replay("task-r", last_id="0-0")
        assert [e["data"]["n"] for e in all_events] == [1, 2, 3]
        after_first = stream.replay("task-r", last_id=all_events[0]["stream_id"])
        assert [e["data"]["n"] for e in after_first] == [2, 3]

    def test_terminal_event_sets_ttl(self, stream, client):
        stream.publish("task-t", "progress", {"p": 1})
        assert client.ttl(stream_key("task-t")) == -1
        stream.publish("task-t", "complete", {"ok": True})
        ttl = client.ttl(stream_key("task-t"))
        assert 0 < ttl <= 60

    def test_non_recoverable_error_is_terminal(self, stream, client):
        stream.publish("task-err", "error", {"message": "boom", "recoverable": False})
        assert client.ttl(stream_key("task-err")) > 0

    def test_payload_json_safe_for_unserializable(self, stream):
        class X:
            pass

        stream.publish("task-j", "progress", {"obj": X()})
        events = stream.read("task-j", last_id="0-0", block_ms=10)
        assert events and "obj" in events[0]["data"]


class TestCronLockNoLua:
    def test_acquire_is_exclusive_and_release(self, client):
        lock1 = RedisCronLock("inst-1", client=client, ttl_ms=5000)
        lock2 = RedisCronLock("inst-2", client=client, ttl_ms=5000)
        assert lock1.try_acquire() is True
        assert lock2.try_acquire() is False
        assert lock1.is_leader() is True
        lock1.release()
        assert lock2.try_acquire() is True
