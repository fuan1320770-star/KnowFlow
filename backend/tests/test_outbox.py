"""
通知 Outbox 测试：入队幂等 / 认领与租约 / 成功标记 / 失败退避重试 / 进 dead / replay /
崩溃后重新投递（sending 租约过期被再认领）/ 多分发器不重复认领。
"""
from datetime import datetime, timedelta

import pytest

from services.db.connection import connection_scope
from services.db.dialect import SQLITE_DIALECT, apply_ddl
from services.db.schema import INFRA_SCHEMA_SQL
from services.notifications import (
    OutboxDispatcher,
    OutboxItem,
    STATUS_DEAD,
    STATUS_PENDING,
    STATUS_SENDING,
    STATUS_SENT,
    make_dedupe_key,
)
from services.notifications.outbox import NotificationOutbox


@pytest.fixture
def outbox(tmp_path):
    db_path = str(tmp_path / "outbox.db")
    with connection_scope(db_path) as conn:
        apply_ddl(conn, INFRA_SCHEMA_SQL, SQLITE_DIALECT)
    return NotificationOutbox(db_path=db_path, lease_seconds=120)


class TestEnqueue:
    def test_enqueue_creates_pending(self, outbox):
        item_id = outbox.enqueue(kind="feishu_card", target="chat_1", template="tpl", payload={"x": 1}, task_id="task-1", stage="progress")
        item = outbox.get(item_id)
        assert item["status"] == STATUS_PENDING
        assert item["kind"] == "feishu_card"
        assert item["target"] == "chat_1"
        assert item["task_id"] == "task-1"

    def test_dedupe_prevents_duplicate(self, outbox):
        payload = {"k": 1}
        id1 = outbox.enqueue(kind="webhook", target="http://x", payload=payload, task_id="t-dupe", stage="completed", dedupe_key="fixed-key")
        id2 = outbox.enqueue(kind="webhook", target="http://x", payload=payload, task_id="t-dupe", stage="completed", dedupe_key="fixed-key")
        assert id1 == id2
        assert outbox.stats()[STATUS_PENDING] == 1

    def test_make_dedupe_key_is_stable(self):
        k1 = make_dedupe_key("task-1", "feishu_card", "completed", "chat_a")
        k2 = make_dedupe_key("task-1", "feishu_card", "completed", "chat_a")
        k3 = make_dedupe_key("task-1", "feishu_card", "completed", "chat_b")
        assert k1 == k2 and k1 != k3

    def test_default_dedupe_derived_from_fields(self, outbox):
        a = outbox.enqueue(kind="feishu_card", target="chat_1", task_id="t-auto", stage="started")
        b = outbox.enqueue(kind="feishu_card", target="chat_1", task_id="t-auto", stage="started")
        assert a == b


class TestClaimAndLease:
    def test_claim_marks_sending_and_increments_attempts(self, outbox):
        item_id = outbox.enqueue(kind="webhook", target="http://x", task_id="t1", stage="s")
        claimed = outbox.claim_batch("dispatcher-1", limit=10)
        assert len(claimed) == 1
        assert claimed[0].id == item_id
        assert claimed[0].status == STATUS_SENDING
        assert claimed[0].attempts == 1
        row = outbox.get(item_id)
        assert row["status"] == STATUS_SENDING
        assert row["lease_owner"] == "dispatcher-1"

    def test_second_dispatcher_cannot_claim_active_lease(self, outbox):
        outbox.enqueue(kind="webhook", target="http://x", task_id="t2", stage="s")
        first = outbox.claim_batch("d1", limit=10)
        second = outbox.claim_batch("d2", limit=10)
        assert len(first) == 1
        assert second == []

    def test_expired_lease_is_reclaimed(self, outbox):
        item_id = outbox.enqueue(kind="webhook", target="http://x", task_id="t3", stage="s")
        outbox.claim_batch("dead-dispatcher", limit=10)
        # 把租约改成过去时间
        with connection_scope(outbox.db_path) as conn:
            conn.execute(
                "UPDATE notification_outbox SET lease_expires_at = ? WHERE id = ?",
                ((datetime.now() - timedelta(seconds=10)).isoformat(), item_id),
            )
        reclaimed = outbox.claim_batch("new-dispatcher", limit=10)
        assert len(reclaimed) == 1
        assert reclaimed[0].id == item_id
        assert reclaimed[0].attempts == 2

    def test_not_yet_due_item_skipped(self, outbox):
        outbox.enqueue(
            kind="webhook", target="http://x", task_id="t4", stage="s",
            next_retry_at=datetime.now() + timedelta(seconds=300),
        )
        assert outbox.claim_batch("d1", limit=10) == []


class TestResults:
    def test_mark_sent(self, outbox):
        item_id = outbox.enqueue(kind="webhook", target="http://x", task_id="t5", stage="s")
        outbox.claim_batch("d1", limit=10)
        outbox.mark_sent(item_id)
        row = outbox.get(item_id)
        assert row["status"] == STATUS_SENT
        assert row["sent_at"] is not None

    def test_mark_retry_schedules_backoff(self, outbox):
        item_id = outbox.enqueue(kind="webhook", target="http://x", task_id="t6", stage="s", max_attempts=5)
        outbox.claim_batch("d1", limit=10)
        status = outbox.mark_retry(item_id, "timeout", attempts=1)
        assert status == STATUS_PENDING
        row = outbox.get(item_id)
        assert row["status"] == STATUS_PENDING
        assert row["last_error"] == "timeout"
        assert row["next_retry_at"] is not None
        # 未到重试时间，不会被认领
        assert outbox.claim_batch("d1", limit=10) == []

    def test_mark_retry_beyond_max_goes_dead(self, outbox):
        item_id = outbox.enqueue(kind="webhook", target="http://x", task_id="t7", stage="s", max_attempts=2)
        with connection_scope(outbox.db_path) as conn:
            conn.execute("UPDATE notification_outbox SET attempts = 2 WHERE id = ?", (item_id,))
        status = outbox.mark_retry(item_id, "perm fail", attempts=2)
        assert status == STATUS_DEAD
        assert outbox.get(item_id)["status"] == STATUS_DEAD
        assert item_id in [it["id"] for it in outbox.list_items(status="dead")]

    def test_replay_dead_item(self, outbox):
        item_id = outbox.enqueue(kind="webhook", target="http://x", task_id="t8", stage="s")
        outbox.mark_dead(item_id, "boom")
        assert outbox.get(item_id)["status"] == STATUS_DEAD
        assert outbox.replay(item_id) is True
        row = outbox.get(item_id)
        assert row["status"] == STATUS_PENDING
        assert row["attempts"] == 0
        assert row["last_error"] is None


class TestDispatcher:
    def test_dispatcher_sends_and_marks_sent(self, outbox):
        outbox.enqueue(kind="webhook", target="http://x", task_id="t9", stage="s", payload={"a": 1})
        sent = []
        dispatcher = OutboxDispatcher(outbox=outbox, sender=lambda item: sent.append(item.id) or True)
        assert dispatcher.process_once() == 1
        assert outbox.stats()[STATUS_SENT] == 1
        assert len(sent) == 1

    def test_dispatcher_sender_exception_marks_retry(self, outbox):
        outbox.enqueue(kind="webhook", target="http://x", task_id="t10", stage="s", max_attempts=5)

        def bad_sender(item):
            raise RuntimeError("network down")

        dispatcher = OutboxDispatcher(outbox=outbox, sender=bad_sender)
        dispatcher.process_once()
        row = outbox.get(outbox.list_items(limit=1)[0]["id"])
        assert row["status"] == STATUS_PENDING  # 退避重试
        assert "network down" in row["last_error"]

    def test_dispatcher_sender_false_marks_retry(self, outbox):
        outbox.enqueue(kind="webhook", target="http://x", task_id="t11", stage="s", max_attempts=5)
        dispatcher = OutboxDispatcher(outbox=outbox, sender=lambda item: False)
        dispatcher.process_once()
        row = outbox.list_items(limit=1)[0]
        assert row["status"] == STATUS_PENDING

    def test_dispatcher_does_not_send_duplicate_dedupe(self, outbox):
        outbox.enqueue(kind="webhook", target="http://x", task_id="t12", stage="completed", dedupe_key="d12")
        outbox.enqueue(kind="webhook", target="http://x", task_id="t12", stage="completed", dedupe_key="d12")
        sent = []
        dispatcher = OutboxDispatcher(outbox=outbox, sender=lambda item: sent.append(item.id) or True)
        dispatcher.process_once()
        assert len(sent) == 1

    def test_crash_then_restart_delivers_once(self, outbox):
        """模拟分发器认领后进程被杀：租约过期后新分发器重新投递，最终只成功 1 次。"""
        item_id = outbox.enqueue(kind="webhook", target="http://x", task_id="t13", stage="s")
        first_claim = outbox.claim_batch("crashed-dispatcher", limit=10)
        assert len(first_claim) == 1
        # 进程死掉（没有 mark_sent / mark_retry）
        with connection_scope(outbox.db_path) as conn:
            conn.execute(
                "UPDATE notification_outbox SET lease_expires_at = ? WHERE id = ?",
                ((datetime.now() - timedelta(seconds=1)).isoformat(), item_id),
            )
        delivered = []
        dispatcher = OutboxDispatcher(outbox=outbox, sender=lambda item: delivered.append(item.id) or True)
        assert dispatcher.process_once() == 1
        assert delivered == [item_id]
        assert outbox.stats()[STATUS_SENT] == 1
        # 再跑一次不会重复投递
        assert dispatcher.process_once() == 0

    def test_start_stop_thread(self, outbox):
        import time

        outbox.enqueue(kind="webhook", target="http://x", task_id="t14", stage="s")
        sent = []
        dispatcher = OutboxDispatcher(outbox=outbox, sender=lambda item: sent.append(item.id) or True, poll_interval=0.05)
        dispatcher.start()
        deadline = time.time() + 3
        while not sent and time.time() < deadline:
            time.sleep(0.05)
        dispatcher.stop()
        assert len(sent) == 1


class TestOutboxItem:
    def test_payload_parsing_resilient(self):
        item = OutboxItem(id="1", kind="k", target=None, template=None, payload_json="not json", task_id=None, dedupe_key="d", status="pending", attempts=0, max_attempts=5)
        assert item.payload == {}
