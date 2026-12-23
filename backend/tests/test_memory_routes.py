"""
长期记忆 REST API 测试（阶段 G）：路由注册 + 事实 CRUD / 召回 / 注入 / outbox / 审计。
使用独立 Flask 应用，避免依赖完整 create_app 的 playwright 等可选依赖。
"""
import pytest
from flask import Flask

from services.memory import InMemoryVectorIndex, MemoryService, MemorySettings, set_memory_service, reset_memory_service


@pytest.fixture
def memory_service(tmp_path):
    settings = MemorySettings(enabled=True, cache_enabled=False)
    svc = MemoryService(settings=settings, db_path=str(tmp_path / "api.db"), vector_index=InMemoryVectorIndex())
    set_memory_service(svc)
    yield svc
    reset_memory_service()


@pytest.fixture
def client(memory_service):
    from routes.memory_routes import memory_bp

    app = Flask(__name__)
    app.register_blueprint(memory_bp)
    return app.test_client()


class TestMemoryApi:
    def test_list_empty(self, client):
        resp = client.get("/api/memory/facts?user_id=u1")
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["facts"] == [] and body["count"] == 0

    def test_add_list_and_approve_delete(self, client):
        resp = client.post("/api/memory/facts", json={
            "user_id": "u1", "content": "偏好深度技术长文", "category": "preference", "confidence": 0.9,
        })
        assert resp.status_code == 201
        fact_id = resp.get_json()["fact_id"]

        listed = client.get("/api/memory/facts?user_id=u1").get_json()
        assert [f["id"] for f in listed["facts"]] == [fact_id]

        # 其他用户看不到
        assert client.get("/api/memory/facts?user_id=u2").get_json()["facts"] == []

        # 删除
        deleted = client.delete(f"/api/memory/facts/{fact_id}?user_id=u1")
        assert deleted.status_code == 200
        assert client.get("/api/memory/facts?user_id=u1").get_json()["count"] == 0
        # 重复删除 404
        assert client.delete(f"/api/memory/facts/{fact_id}?user_id=u1").status_code == 404

    def test_add_fact_requires_content(self, client):
        resp = client.post("/api/memory/facts", json={"user_id": "u1", "content": "  "})
        assert resp.status_code == 400

    def test_candidate_approve(self, client, memory_service):
        memory_service.repository.add_fact("u1", "候选事实内容", confidence=0.6, status="candidate")
        cand_id = memory_service.list_facts("u1", status="candidate")[0]["id"]
        assert memory_service.list_facts("u1", status="active") == []
        resp = client.post(f"/api/memory/facts/{cand_id}/approve", json={"user_id": "u1"})
        assert resp.status_code == 200
        assert memory_service.list_facts("u1", status="active")[0]["id"] == cand_id
        # 不存在 / 他人 → 404
        assert client.post("/api/memory/facts/nope/approve", json={"user_id": "u1"}).status_code == 404
        assert client.post(f"/api/memory/facts/{cand_id}/approve", json={"user_id": "u2"}).status_code == 404

    def test_recall_and_injection(self, client, memory_service):
        memory_service.add_fact("u1", "用户喜欢带代码示例的深度教程", category="preference", confidence=0.9)
        memory_service.sync_pending()
        recall = client.post("/api/memory/recall", json={"user_id": "u1", "query": "代码示例 教程"})
        assert recall.status_code == 200
        facts = recall.get_json()["facts"]
        assert facts and "代码示例" in facts[0]["content"]
        assert "score" in facts[0]
        injection = client.get("/api/memory/injection?user_id=u1&query=代码示例").get_json()
        assert "<user-memory>" in injection["injection"]

    def test_recall_requires_query(self, client):
        assert client.post("/api/memory/recall", json={"user_id": "u1"}).status_code == 400

    def test_outbox_stats_and_sync(self, client, memory_service):
        memory_service.add_fact("u1", "待同步事实")
        stats0 = client.get("/api/memory/outbox/stats").get_json()["stats"]
        assert stats0["pending"] == 1
        synced = client.post("/api/memory/outbox/sync", json={"limit": 10}).get_json()
        assert synced["processed"] == 1
        assert client.get("/api/memory/outbox/stats").get_json()["stats"]["sent"] == 1

    def test_profile_endpoint(self, client, memory_service):
        memory_service.update_profile_field("u1", "writingProfile", "preferredStyle", "深度技术风")
        profile = client.get("/api/memory/profile?user_id=u1").get_json()["profile"]
        assert profile["writingProfile"]["preferredStyle"]["summary"] == "深度技术风"
        assert profile["version"] >= 1

    def test_x_user_id_header_takes_precedence(self, client, memory_service):
        memory_service.add_fact("hdr-user", "header 用户事实", confidence=0.9)
        resp = client.get("/api/memory/facts?user_id=query-user", headers={"X-User-Id": "hdr-user"})
        assert resp.get_json()["user_id"] == "hdr-user"
        assert resp.get_json()["count"] == 1

    def test_extract_runs_endpoint(self, client, memory_service):
        memory_service.repository.record_extract_run("r1", "t1", "u1", "m", "v1", 2, 1, 0, 1)
        runs = client.get("/api/memory/extract-runs?task_id=t1").get_json()["runs"]
        assert len(runs) == 1 and runs[0]["candidates"] == 2
