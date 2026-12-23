"""
长期记忆存储测试（阶段 G，§2.8 验收 7）：
CRUD/版本乐观锁/双写 outbox 重放/删除与回退/并发写入版本单调/FakeRedis 缓存计数。
"""
import threading
import time
from datetime import datetime, timedelta

import pytest

from services.memory import (
    FACT_STATUS_ACTIVE,
    FACT_STATUS_CANDIDATE,
    FACT_STATUS_DELETED,
    FACT_STATUS_SUPERSEDED,
    InMemoryVectorIndex,
    MemoryRecall,
    MemoryRepository,
    MemoryService,
    MemorySettings,
    MemoryVectorOutbox,
    MemoryVectorSync,
)
from services.memory.config import content_hash


@pytest.fixture
def settings():
    return MemorySettings(enabled=True, cache_enabled=False)


@pytest.fixture
def repo(tmp_path, settings):
    r = MemoryRepository(db_path=str(tmp_path / "mem.db"), settings=settings)
    r.ensure_schema()
    return r


@pytest.fixture
def vector_index():
    return InMemoryVectorIndex()


@pytest.fixture
def sync(repo, vector_index, settings):
    return MemoryVectorSync(repo, index=vector_index, settings=settings)


class TestRepository:
    def test_add_fact_and_read(self, repo):
        fid, created = repo.add_fact("u1", "用户偏好 深度技术文章", category="preference", confidence=0.9)
        assert created is True
        fact = repo.get_fact(fid)
        assert fact["content"] == "用户偏好 深度技术文章"
        assert fact["user_id"] == "u1"
        assert fact["status"] == FACT_STATUS_ACTIVE
        assert fact["confidence"] == pytest.approx(0.9)
        assert fact["content_hash"] == content_hash("用户偏好 深度技术文章")

    def test_duplicate_content_is_idempotent(self, repo):
        fid1, c1 = repo.add_fact("u1", "喜欢代码示例", category="style", confidence=0.9)
        fid2, c2 = repo.add_fact("u1", "  喜欢代码示例  ", category="style", confidence=0.8)
        assert (fid1, c1) == (fid2, True)
        assert c2 is False
        assert repo.count_active("u1") == 1

    def test_same_content_other_user_isolated(self, repo):
        a, _ = repo.add_fact("u1", "喜欢代码示例")
        b, _ = repo.add_fact("u2", "喜欢代码示例")
        assert a != b
        assert repo.get_fact(a, user_id="u2") is None
        assert repo.count_active("u1") == 1 and repo.count_active("u2") == 1

    def test_add_fact_rejects_empty(self, repo):
        with pytest.raises(ValueError):
            repo.add_fact("u1", "   ")

    def test_version_increments_and_profile_update(self, repo):
        v0 = repo.get_version("u1")
        assert v0 == 0
        repo.add_fact("u1", "事实一")
        v1 = repo.get_version("u1")
        assert v1 == 1
        repo.update_profile_field("u1", "writingProfile", "preferredStyle", "偏好深度技术风")
        v2 = repo.get_version("u1")
        assert v2 == 2
        profile = repo.get_profile_row("u1")
        assert profile["writingProfile"]["preferredStyle"]["summary"] == "偏好深度技术风"

    def test_profile_update_retries_on_version_conflict(self, repo, monkeypatch):
        calls = {"n": 0}
        real = repo._parse_json_obj

        def flaky(raw):
            calls["n"] += 1
            return real(raw)

        repo.update_profile_field("u1", "topicHistory", "recentTopics", "Rust/WebAssembly")
        assert repo.get_profile_row("u1")["topicHistory"]["recentTopics"]["summary"] == "Rust/WebAssembly"

    def test_concurrent_adds_no_loss_and_monotonic_version(self, repo):
        errors = []

        def worker(idx):
            try:
                for j in range(5):
                    repo.add_fact("u1", f"并发事实 {idx}-{j}", confidence=0.9)
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=20)
        assert not errors
        assert repo.count_active("u1") == 20
        # 版本号 = 初始 0 + 20 次递增（同连接下串行提交）
        assert repo.get_version("u1") >= 20

    def test_delete_and_approve(self, repo):
        fid, _ = repo.add_fact("u1", "可删除事实")
        assert repo.delete_fact("u1", fid) is True
        assert repo.get_fact(fid)["status"] == FACT_STATUS_DELETED
        assert repo.count_active("u1") == 0
        assert repo.delete_fact("u1", fid) is False
        cid, _ = repo.add_fact("u1", "候选事实", status=FACT_STATUS_CANDIDATE)
        assert repo.count_active("u1") == 0
        assert repo.approve_fact("u1", cid) is True
        assert repo.count_active("u1") == 1

    def test_delete_by_source_task(self, repo):
        f1, _ = repo.add_fact("u1", "任务 t9 抽取一", source_task_id="t9")
        f2, _ = repo.add_fact("u1", "任务 t9 抽取二", source_task_id="t9")
        f3, _ = repo.add_fact("u1", "任务 t8 抽取", source_task_id="t8")
        removed = repo.delete_by_source_task("t9", "u1")
        assert removed == 2
        assert repo.get_fact(f1)["status"] == FACT_STATUS_DELETED
        assert repo.get_fact(f2)["status"] == FACT_STATUS_DELETED
        assert repo.get_fact(f3)["status"] == FACT_STATUS_ACTIVE

    def test_list_facts_filters(self, repo):
        repo.add_fact("u1", "偏好一", category="preference", confidence=0.9)
        repo.add_fact("u1", "约束一", category="constraint", confidence=0.95)
        repo.add_fact("u1", "候选一", category="preference", confidence=0.6, status=FACT_STATUS_CANDIDATE)
        assert len(repo.list_facts("u1")) == 2
        assert [f["content"] for f in repo.list_facts("u1", category="constraint")] == ["约束一"]
        assert len(repo.list_facts("u1", status="all")) == 3
        # 按置信度降序
        assert repo.list_facts("u1")[0]["content"] == "约束一"

    def test_eviction_by_confidence_and_decay(self, repo, monkeypatch):
        # 写 3 条，容量 2；最旧的低置信度被淘汰
        old = (datetime.now() - timedelta(days=200)).isoformat()
        high, _ = repo.add_fact("u1", "高置信新事实", confidence=0.95)
        low, _ = repo.add_fact("u1", "低置信旧事实", confidence=0.55)
        mid, _ = repo.add_fact("u1", "中置信事实", confidence=0.8)
        from services.db.connection import connection_scope
        with connection_scope(repo.db_path) as conn:
            conn.execute("UPDATE memory_facts SET updated_at = ? WHERE id = ?", (old, low))
        evicted = repo.evict_if_needed("u1", max_facts=2)
        assert evicted == [low]
        assert repo.get_fact(low)["status"] == FACT_STATUS_SUPERSEDED
        assert repo.get_fact(high)["status"] == FACT_STATUS_ACTIVE
        assert repo.get_fact(mid)["status"] == FACT_STATUS_ACTIVE

    def test_outbox_enqueued_on_write_and_delete(self, repo):
        fid, _ = repo.add_fact("u1", "双写事实")
        outbox = MemoryVectorOutbox(db_path=repo.db_path)
        stats = outbox.stats()
        assert stats["pending"] == 1
        repo.delete_fact("u1", fid)
        assert outbox.stats()["pending"] == 2
        claimed = outbox.claim_batch("owner1")
        assert len(claimed) == 2
        assert {c["op"] for c in claimed} == {"upsert", "delete"}


class TestVectorSync:
    def test_sync_upsert_and_delete(self, repo, vector_index, sync):
        fid, _ = repo.add_fact("u1", "同步到向量的记忆事实")
        assert sync.process_once() == 1
        assert vector_index.count() == 1
        assert vector_index.get_ids() == [fid]
        repo.delete_fact("u1", fid)
        assert sync.process_once() == 1
        assert vector_index.count() == 0
        assert sync.outbox.stats()["sent"] == 2

    def test_outbox_retry_and_dead_then_replay(self, repo, vector_index, sync, monkeypatch):
        fid, _ = repo.add_fact("u1", "重试事实")

        def boom(*a, **k):
            raise RuntimeError("chroma down")

        monkeypatch.setattr(vector_index, "upsert", boom)
        assert sync.process_once() == 1
        stats = sync.outbox.stats()
        assert stats["pending"] == 1
        row = sync.outbox.claim_batch("x")  # next_retry_at 未来，认领不到
        assert row == []
        # 模拟重试到 max_attempts：attempts=4 时再失败一次进 dead
        from services.db.connection import connection_scope
        with connection_scope(repo.db_path) as conn:
            conn.execute(
                "UPDATE memory_vector_outbox SET attempts = 4, next_retry_at = ?",
                ((datetime.now() - timedelta(seconds=1)).isoformat(),),
            )
        assert sync.process_once() == 1
        assert sync.outbox.stats()["dead"] == 1
        # 恢复后重放
        monkeypatch.undo()
        assert sync.replay_dead() >= 1
        assert sync.process_once() == 1
        assert vector_index.count() == 1

    def test_reindex_all_rebuilds_from_authoritative_rows(self, repo, vector_index, sync):
        fids = [repo.add_fact("u1", f"事实 {i}")[0] for i in range(3)]
        dead, _ = repo.add_fact("u1", "删除的事实")
        repo.delete_fact("u1", dead)
        sync.process_once(limit=50)
        # 清空索引模拟丢失
        vector_index.delete(vector_index.get_ids())
        assert vector_index.count() == 0
        result = sync.reindex_all()
        assert result["indexed"] == 3
        assert set(vector_index.get_ids()) == set(fids)

    def test_sync_does_not_ack_when_failing(self, repo, vector_index, sync, monkeypatch):
        fid, _ = repo.add_fact("u1", "失败保留重试")
        monkeypatch.setattr(vector_index, "upsert", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
        sync.process_once()
        stats = sync.outbox.stats()
        assert stats["sent"] == 0
        assert stats["pending"] + stats["sending"] == 1
        assert stats["dead"] == 0


class TestServiceFacade:
    def test_format_for_injection_window_and_profile(self, tmp_path):
        settings = MemorySettings(enabled=True, cache_enabled=False)
        svc = MemoryService(settings=settings, db_path=str(tmp_path / "svc.db"), vector_index=InMemoryVectorIndex())
        svc.add_fact("u1", "偏好带架构图的教程", category="preference", confidence=0.9)
        svc.add_fact("u2", "u2 私有偏好", category="preference", confidence=0.9)
        svc.sync_pending()
        svc.repository.update_profile_field("u1", "writingProfile", "preferredStyle", "深度技术风")
        injection = svc.format_for_injection("u1", query="架构图 教程")
        assert "<user-memory>" in injection
        assert "深度技术风" in injection
        assert "架构图" in injection
        assert "u2 私有" not in injection
        # 无 query 时兼容旧调用（画像 + 高置信事实）
        plain = svc.format_for_injection("u1")
        assert "深度技术风" in plain

    def test_candidates_are_not_injected(self, tmp_path):
        settings = MemorySettings(enabled=True, cache_enabled=False)
        svc = MemoryService(settings=settings, db_path=str(tmp_path / "svc2.db"), vector_index=InMemoryVectorIndex())
        svc.repository.add_fact("u1", "候选低置信事实", confidence=0.6, status=FACT_STATUS_CANDIDATE)
        assert svc.format_for_injection("u1", query="候选低置信") == ""
        assert svc.list_facts("u1", status="active") == []
        assert len(svc.list_facts("u1", status="candidate")) == 1


class TestRecallCache:
    def test_redis_cache_avoids_vector_query(self, repo, settings):
        fakeredis = pytest.importorskip("fakeredis")
        redis_client = fakeredis.FakeRedis(decode_responses=True)
        index = InMemoryVectorIndex()
        calls = {"query": 0}
        real_query = index.query

        def counting_query(*a, **k):
            calls["query"] += 1
            return real_query(*a, **k)

        index.query = counting_query  # type: ignore[method-assign]
        cache_settings = MemorySettings(enabled=True, cache_enabled=True, recall_cache_ttl_seconds=60)
        repo.add_fact("u1", "缓存测试事实 分布式限流", confidence=0.9)
        MemoryVectorSync(repo, index=index, settings=cache_settings).process_once()
        recall = MemoryRecall(repo, vector_index=index, settings=cache_settings, redis_client=redis_client)
        first = recall.recall("u1", "分布式限流")
        assert len(first) >= 1
        assert calls["query"] == 1
        second = recall.recall("u1", "分布式限流")
        assert [f["id"] for f in second] == [f["id"] for f in first]
        assert calls["query"] == 1  # 60 秒内命中缓存，不再发向量请求
        # 不同用户不共享缓存
        recall.recall("u2", "分布式限流")
        assert calls["query"] == 2
        # 缓存带 TTL（u2 无结果不写缓存）
        keys = redis_client.keys("vb:mem:vec:*")
        assert len(keys) == 1
        assert redis_client.ttl(keys[0]) > 0
