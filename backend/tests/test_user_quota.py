"""
多用户配额与公平调度测试（阶段 H，§2.13 验收 13）：
- 并发上限：A 已有 2 个进行中任务时，第 3 个提交返回 429 + Retry-After；
- 日任务上限：达到 limit 后 429；
- 两用户各 2 任务、Worker 并发 4 时都按轮询被认领（无饿死）；
- outputs 签名 URL：启用时无签名 403、签名有效 200/302、过期/篡改 403；
- 每用户限流令牌桶调用（fakeredis 不支持 EVAL → 用 fake bucket 验证接线）。
"""
import asyncio
import time

import pytest

from services.auth.quotas import QuotaDecision, UserQuotaService, default_task_db_path


@pytest.fixture
def quota_service(tmp_path, monkeypatch):
    monkeypatch.setenv("USER_MAX_CONCURRENT_TASKS", "2")
    monkeypatch.setenv("USER_DAILY_TASK_LIMIT", "50")
    monkeypatch.setenv("USER_QUOTA_REDIS", "false")
    monkeypatch.setenv("RATE_LIMIT_PER_USER", "false")  # 无 Redis 时不拦截
    from services.db.connection import connection_scope
    from services.task_queue.db import TaskDB

    db_path = str(tmp_path / "tasks.db")
    asyncio.run(TaskDB(db_path=db_path).init())
    svc = UserQuotaService(db_path=db_path)
    svc.ensure_schema()
    return svc, db_path


def _insert_task(db_path, task_id, user_id, status="running", created_at=None):
    from services.db.connection import connection_scope
    from datetime import datetime

    now = created_at or datetime.now().isoformat()
    with connection_scope(db_path) as conn:
        conn.execute(
            "INSERT INTO task_queue (id, name, generation_config, status, user_id, created_at, updated_at) "
            "VALUES (?, ?, '{}', ?, ?, ?, ?)",
            (task_id, f"task {task_id}", status, user_id, now, now),
        )


class TestQuota:
    def test_concurrent_limit_returns_decision(self, quota_service):
        svc, db_path = quota_service
        _insert_task(db_path, "t1", "alice", "running")
        _insert_task(db_path, "t2", "alice", "queued")
        assert svc.active_count("alice") == 2
        decision = svc.check_can_submit("alice")
        assert decision.allowed is False
        assert decision.reason == "concurrent_limit"
        assert decision.retry_after > 0 and decision.limit == 2 and decision.used == 2
        # 其他用户不受影响
        assert svc.check_can_submit("bob").allowed is True
        # 完成的/失败的不计入
        _insert_task(db_path, "t3", "alice", "completed")
        _insert_task(db_path, "t4", "alice", "failed")
        assert svc.active_count("alice") == 2

    def test_daily_limit(self, quota_service, monkeypatch):
        svc, db_path = quota_service
        svc.set_quota("alice", max_concurrent=100, daily_task_limit=2)
        _insert_task(db_path, "d1", "alice", "completed")
        _insert_task(db_path, "d2", "alice", "failed")
        decision = svc.check_can_submit("alice")
        assert decision.allowed is False
        assert decision.reason == "daily_task_limit"
        assert decision.retry_after >= 60
        # 昨天的任务不算今日
        svc.set_quota("bob", max_concurrent=100, daily_task_limit=1)
        _insert_task(db_path, "y1", "bob", "completed", created_at="2020-01-01T00:00:00")
        assert svc.check_can_submit("bob").allowed is True

    def test_admin_bypasses_quota(self, quota_service):
        svc, db_path = quota_service
        for i in range(5):
            _insert_task(db_path, f"a{i}", "boss", "running")
        assert svc.check_can_submit("boss", is_admin=True).allowed is True
        assert svc.check_can_submit("boss", is_admin=False).allowed is False

    def test_redis_daily_counter_used_when_available(self, quota_service, monkeypatch):
        fakeredis = pytest.importorskip("fakeredis")
        svc, db_path = quota_service
        client = fakeredis.FakeRedis(decode_responses=True)
        monkeypatch.setenv("USER_QUOTA_REDIS", "true")
        svc2 = UserQuotaService(db_path=db_path, redis_client=client)
        svc2.set_quota("carol", max_concurrent=100, daily_task_limit=2)
        svc2.record_submit("carol")
        svc2.record_submit("carol")
        assert svc2.daily_count("carol") == 2
        assert svc2.check_can_submit("carol").allowed is False
        keys = [k for k in client.keys("vb:user:carol:daily:*")]
        assert len(keys) == 1 and client.ttl(keys[0]) > 0

    def test_user_token_bucket_wiring(self, quota_service, monkeypatch):
        import services.queue_redis as queue_redis

        class FakeBucket:
            calls = []

            def __init__(self, domain, rate, burst=1, client=None, ttl_ms=0):
                FakeBucket.calls.append((domain, rate, burst))
                self._ok = False

            def try_acquire(self):
                return self._ok

        monkeypatch.setattr(queue_redis, "RedisTokenBucket", FakeBucket)
        monkeypatch.setenv("RATE_LIMIT_PER_USER", "true")
        monkeypatch.setenv("USER_RATE_LIMIT_PER_MINUTE", "60")
        svc, db_path = quota_service
        svc._redis = object()  # 触发每用户限流路径
        assert svc.acquire_user_token("alice", "generate") is False
        assert FakeBucket.calls and FakeBucket.calls[0][0] == "user:alice:generate"
        assert FakeBucket.calls[0][1] == pytest.approx(1.0)

    def test_roles_and_channels(self, quota_service, monkeypatch):
        monkeypatch.setenv("USER_ADMIN_IDS", "")
        svc, db_path = quota_service
        assert svc.is_admin("u1") is False
        svc.grant_role("u1", "admin")
        svc.grant_role("u1", "admin")  # 幂等
        assert svc.is_admin("u1") is True
        assert svc.roles_for("u1") == ["admin"]
        cid = svc.register_channel("u1", "feishu_chat_id", "oc_123", verified=True)
        channels = svc.list_channels("u1", kind="feishu_chat_id")
        assert len(channels) == 1 and channels[0]["address"] == "oc_123"
        assert svc.list_channels("u2") == []


class TestOutputsSignedUrl:
    def test_signed_url_roundtrip(self, monkeypatch):
        monkeypatch.setenv("OUTPUTS_SIGNED_URL", "true")
        monkeypatch.setenv("OUTPUTS_URL_TTL_SECONDS", "3600")
        from services.auth.signatures import signed_output_url, verify_output_signature

        url = signed_output_url("images/cover.png", user_id="alice")
        assert "exp=" in url and "sig=" in url and "u=alice" in url
        from urllib.parse import urlparse, parse_qs

        qs = parse_qs(urlparse(url).query)
        assert verify_output_signature("images/cover.png", qs["exp"][0], qs["sig"][0], qs["u"][0])
        # 篡改路径/签名 → 失败
        assert not verify_output_signature("images/other.png", qs["exp"][0], qs["sig"][0], qs["u"][0])
        assert not verify_output_signature("images/cover.png", qs["exp"][0], "bad", qs["u"][0])
        # 过期 → 失败
        assert not verify_output_signature("images/cover.png", str(int(time.time()) - 10), qs["sig"][0], qs["u"][0])

    def test_unsigned_mode_returns_plain_url(self, monkeypatch):
        monkeypatch.setenv("OUTPUTS_SIGNED_URL", "false")
        from services.auth.signatures import signed_output_url, check_output_request

        assert signed_output_url("images/a.png") == "/outputs/images/a.png"
        assert check_output_request("images/a.png") is True

    def test_outputs_route_guard_when_signed_enabled(self, monkeypatch, tmp_path):
        monkeypatch.setenv("OUTPUTS_SIGNED_URL", "true")
        import routes.static_routes as static_routes
        from routes.static_routes import static_bp
        from flask import Flask

        outputs_dir = tmp_path / "outputs"
        (outputs_dir / "images").mkdir(parents=True)
        (outputs_dir / "images" / "pic.png").write_bytes(b"png")
        monkeypatch.setattr(static_routes, "_outputs_folder", str(outputs_dir))

        app = Flask(__name__)
        app.register_blueprint(static_bp)
        client = app.test_client()

        # 无签名 → 403
        assert client.get("/outputs/images/pic.png").status_code == 403
        # 有效签名 → 200
        from services.auth.signatures import signed_output_url

        url = signed_output_url("images/pic.png")
        assert client.get(url).status_code == 200
        # 过期签名 → 403
        expired = signed_output_url("images/pic.png", ttl=-100)
        assert client.get(expired).status_code == 403


class TestFairScheduling:
    """两用户各 2 任务，Worker 并发 2：用户 A 先塞满 2 个后，B 的任务仍能被认领（不饿死）。"""

    def test_round_robin_no_starvation(self, tmp_path):
        fakeredis = pytest.importorskip("fakeredis")
        from services.queue_redis import RedisTaskQueue
        from services.task_queue.db import TaskDB
        from services.task_queue.models import BlogGenerationConfig, BlogTask, QueueStatus
        from services.task_queue.worker_runtime import WorkerRuntime

        client = fakeredis.FakeRedis(decode_responses=True)
        queue = RedisTaskQueue(client=client)
        queue.ensure_group()
        db = TaskDB(db_path=str(tmp_path / "tasks.db"))
        asyncio.run(db.init())

        started = []
        release = []

        def executor(task, rt):
            started.append(task.user_id)
            import threading

            event = threading.Event()
            release.append(event)
            event.wait(timeout=5)

        runtime = WorkerRuntime(
            worker_id="w1", concurrency=2, db=db, queue=queue, executor=executor, max_attempts=3,
        )

        async def drive():
            # 用户 A 先提交 3 个，再用户 B 提交 2 个（A 的任务全部排在队列前面）
            for i in range(3):
                t = BlogTask(id=f"a{i}", name=f"A{i}", generation=BlogGenerationConfig(topic="x"),
                             user_id="alice", status=QueueStatus.QUEUED)
                await db.save_task(t)
                queue.enqueue(t.id, t.priority.value)
            for i in range(2):
                t = BlogTask(id=f"b{i}", name=f"B{i}", generation=BlogGenerationConfig(topic="y"),
                             user_id="bob", status=QueueStatus.QUEUED)
                await db.save_task(t)
                queue.enqueue(t.id, t.priority.value)

            # 先让前两个被认领（alice 的 a0 占住并发 1，a1/a2 让行，bob 的 b0 被认领）
            claim_task = asyncio.create_task(runtime._claim_loop(asyncio.Event()))
            deadline = time.time() + 15
            while len(started) < 2 and time.time() < deadline:
                await asyncio.sleep(0.05)
            first_two = list(started)
            # 反复释放已完成的任务，直到 4 个都被认领
            deadline = time.time() + 20
            while len(started) < 4 and time.time() < deadline:
                for ev in list(release):
                    ev.set()
                await asyncio.sleep(0.05)
            runtime._stopping = True
            claim_task.cancel()
            try:
                await claim_task
            except (asyncio.CancelledError, Exception):
                pass
            for ev in list(release):
                ev.set()
            return first_two

        first_two = asyncio.run(drive())
        # FIFO：第一个是 alice 的 a0；随后 alice 达到并发上限让行，bob 在 alice 第 2 个之前被认领
        assert first_two[0] == "alice"
        assert first_two[1] == "bob"
        asyncio.run(drive())
        # FIFO：第一个是 alice 的 a0；随后 alice 达到并发上限让行，bob 在 alice 第 2 个之前被认领
        assert started[:4].count("alice") <= 2  # WORKER_PER_USER_CONCURRENCY 默认 concurrency-1=1 → 同一时刻 alice 最多 1 个在飞
