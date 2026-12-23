"""Integration tests verifying Hybrid RAG wired with Phase A-H auth, DB, quotas, and chat agents."""
from __future__ import annotations

import io
from pathlib import Path
from unittest.mock import MagicMock

from api import create_app
from services.auth.context import issue_token
from services.chat.agent_dispatcher import AgentDispatcher
from services.chat.writing_session import WritingSession
from services.database_service import DatabaseService
from services.document_ingest_service import create_document_from_path
from services.document_vector_store_service import DocumentVectorStoreService
from services.elasticsearch_retrieval_service import ElasticsearchRetrievalService
from services.retrieval_pipeline_service import RetrievalPipelineService


def test_bearer_token_flows_into_knowledge_base_acl(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "kb_auth_integration.db"
    monkeypatch.setenv("DB_BACKEND", "sqlite")
    monkeypatch.setenv("USER_TOKEN_SECRET", "test-secret-key")
    monkeypatch.setenv("RAG_GENERATION_DEFAULT_ENABLED", "false")
    monkeypatch.setenv("RAG_NO_ANSWER_THRESHOLD", "0.0")

    db = DatabaseService(db_path=str(db_path))
    monkeypatch.setattr("services.database_service._db_service", db)

    doc_file = tmp_path / "eng_spec.md"
    doc_file.write_text("# 架构规范\n\n混合 RAG 平台支持 RRF 融合与多用户 ACL 权限隔离。\n", encoding="utf-8")

    doc_id = create_document_from_path(
        str(doc_file),
        "eng_spec.md",
        app=None,
        parse_async=False,
        metadata={
            "tenant_id": "default",
            "owner_id": "alice",
            "visibility": "restricted",
            "allowed_role_ids": ["engineering"],
        },
    )
    record = db.get_document(doc_id, user_id="alice")
    assert record is not None
    assert record["owner_id"] == "alice"
    assert record["user_id"] == "alice"
    assert db.get_document(doc_id, user_id="bob") is None

    app = create_app()
    monkeypatch.setattr("services.database_service._db_service", db)
    client = app.test_client()

    alice_token = issue_token("alice", roles=["engineering"])
    bob_token = issue_token("bob", roles=["sales"])

    res_alice = client.get(
        "/api/knowledge-base/documents",
        headers={"Authorization": f"Bearer {alice_token}"},
    )
    assert res_alice.status_code == 200
    alice_ids = [d["id"] for d in res_alice.get_json()["documents"]]
    assert doc_id in alice_ids

    res_bob = client.get(
        "/api/knowledge-base/documents",
        headers={"Authorization": f"Bearer {bob_token}"},
    )
    assert res_bob.status_code == 200
    bob_ids = [d["id"] for d in res_bob.get_json()["documents"]]
    assert doc_id not in bob_ids


def test_private_default_visibility_and_kb_upload_quota(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "kb_private_quota.db"
    monkeypatch.setenv("DB_BACKEND", "sqlite")
    monkeypatch.setenv("USER_TOKEN_SECRET", "test-secret-key")
    monkeypatch.setenv("KB_DEFAULT_VISIBILITY", "private")
    monkeypatch.setenv("KB_USER_MAX_DOCUMENTS", "1")
    monkeypatch.setenv("USER_QUOTA_ENABLED", "true")

    db = DatabaseService(db_path=str(db_path))
    app = create_app()
    app.config["UPLOAD_FOLDER"] = str(tmp_path / "uploads")
    monkeypatch.setattr("services.database_service._db_service", db)
    client = app.test_client()

    alice_token = issue_token("alice", roles=["user"])
    bob_token = issue_token("bob", roles=["user"])

    # 1. Alice uploads without explicit visibility -> defaults to private
    res1 = client.post(
        "/api/knowledge-base/documents",
        headers={"Authorization": f"Bearer {alice_token}"},
        data={"file": (io.BytesIO(b"# Private Note\nSecret roadmap."), "note1.md")},
        content_type="multipart/form-data",
    )
    assert res1.status_code == 202
    assert res1.get_json()["visibility"] == "private"
    doc_id = res1.get_json()["document_id"]
    db.save_parse_result(doc_id, "# Private Note\nSecret roadmap.")

    # Bob cannot see Alice's private document
    res_bob = client.get("/api/knowledge-base/documents", headers={"Authorization": f"Bearer {bob_token}"})
    assert doc_id not in [d["id"] for d in res_bob.get_json()["documents"]]

    # Alice can see her own private document
    res_alice = client.get("/api/knowledge-base/documents", headers={"Authorization": f"Bearer {alice_token}"})
    assert doc_id in [d["id"] for d in res_alice.get_json()["documents"]]

    # 2. Alice hits max_documents=1 quota -> 429
    res2 = client.post(
        "/api/knowledge-base/documents",
        headers={"Authorization": f"Bearer {alice_token}"},
        data={"file": (io.BytesIO(b"# Second Note"), "note2.md")},
        content_type="multipart/form-data",
    )
    assert res2.status_code == 429
    assert res2.get_json()["reason"] == "kb_max_documents_exceeded"

    # 3. Quota endpoint reflects usage
    q_res = client.get("/api/knowledge-base/quota", headers={"Authorization": f"Bearer {alice_token}"})
    assert q_res.status_code == 200
    assert q_res.get_json()["usage"]["document_count"] == 1
    assert q_res.get_json()["limits"]["max_documents"] == 1


def test_connector_schedules_and_retrieval_audits_are_user_isolated(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "kb_connector_audit_iso.db"
    monkeypatch.setenv("DB_BACKEND", "sqlite")
    monkeypatch.setenv("USER_TOKEN_SECRET", "test-secret-key")

    db = DatabaseService(db_path=str(db_path))
    app = create_app()
    monkeypatch.setattr("services.database_service._db_service", db)
    client = app.test_client()

    alice_token = issue_token("alice", roles=["user"])
    bob_token = issue_token("bob", roles=["user"])
    admin_token = issue_token("admin1", roles=["admin"])

    # Alice creates a connector schedule
    created = client.post(
        "/api/connectors/local_files/schedules",
        headers={"Authorization": f"Bearer {alice_token}"},
        json={"directory": str(tmp_path), "interval_seconds": 300},
    )
    assert created.status_code == 201
    sched_id = created.get_json()["schedule"]["id"]

    # Bob cannot see or pause Alice's schedule
    bob_list = client.get("/api/connectors/schedules", headers={"Authorization": f"Bearer {bob_token}"})
    assert sched_id not in [s["id"] for s in bob_list.get_json()["schedules"]]
    bob_pause = client.post(f"/api/connectors/schedules/{sched_id}/pause", headers={"Authorization": f"Bearer {bob_token}"})
    assert bob_pause.status_code == 403

    # Admin can see Alice's schedule
    admin_list = client.get("/api/connectors/schedules", headers={"Authorization": f"Bearer {admin_token}"})
    assert sched_id in [s["id"] for s in admin_list.get_json()["schedules"]]

    # Retrieval audits are isolated per user (admin sees all)
    db.save_retrieval_audit("default", "alice", "alice query", 1, 10, False, {})
    db.save_retrieval_audit("default", "bob", "bob query", 1, 12, False, {})

    alice_audits = client.get("/api/knowledge-base/debug/retrievals", headers={"Authorization": f"Bearer {alice_token}"}).get_json()["retrievals"]
    assert [a["query"] for a in alice_audits] == ["alice query"]
    admin_audits = client.get("/api/knowledge-base/debug/retrievals", headers={"Authorization": f"Bearer {admin_token}"}).get_json()["retrievals"]
    assert len(admin_audits) == 2


def test_vector_store_and_es_acl_metadata_and_scoped_cache(tmp_path: Path, monkeypatch):
    # Chroma metadata includes owner_id
    chunk_meta = DocumentVectorStoreService._metadata({
        "document_id": "d1", "tenant_id": "t1", "owner_id": "alice", "visibility": "private",
    })
    assert chunk_meta["owner_id"] == "alice"
    assert chunk_meta["tenant_id"] == "t1"
    assert chunk_meta["visibility"] == "private"

    # ES native ACL filter includes tenant_id and owner_id / role / group clauses
    es_filter = ElasticsearchRetrievalService.build_acl_filter(
        principal={"tenant_id": "t1", "user_id": "alice", "role_ids": ["eng"], "group_ids": ["g1"]},
        allowed_document_ids=["d1"],
    )
    filters = es_filter["bool"]["filter"]
    assert {"term": {"tenant_id": "t1"}} in filters
    assert any("bool" in f and "should" in f["bool"] for f in filters)

    # Retrieval cache isolates users and invalidates on document updates
    monkeypatch.setenv("KB_QUERY_CACHE_TTL_SECONDS", "60")
    monkeypatch.setenv("RAG_NO_ANSWER_THRESHOLD", "0.0")
    db = DatabaseService(db_path=str(tmp_path / "cache_iso.db"))
    monkeypatch.setattr("services.database_service._db_service", db)
    doc_file = tmp_path / "alice_only.md"
    doc_file.write_text("# Secret\nAlice private token alpha123.\n", encoding="utf-8")
    create_document_from_path(
        str(doc_file), "alice_only.md", app=None, parse_async=False,
        metadata={"tenant_id": "default", "owner_id": "alice", "visibility": "private"},
    )

    pipeline = RetrievalPipelineService()
    res_alice_1 = pipeline.retrieve("alpha123", {"tenant_id": "default", "user_id": "alice", "role_ids": [], "group_ids": []})
    res_alice_2 = pipeline.retrieve("alpha123", {"tenant_id": "default", "user_id": "alice", "role_ids": [], "group_ids": []})
    res_bob = pipeline.retrieve("alpha123", {"tenant_id": "default", "user_id": "bob", "role_ids": [], "group_ids": []})

    assert res_alice_1["documents_considered"] == 1
    assert res_alice_2.get("cache_hit") is True
    assert res_bob["documents_considered"] == 0
    assert not res_bob.get("cache_hit")

    pipeline.invalidate_cache("default")
    res_alice_3 = pipeline.retrieve("alpha123", {"tenant_id": "default", "user_id": "alice", "role_ids": [], "group_ids": []})
    assert not res_alice_3.get("cache_hit")


def test_agent_dispatcher_search_merges_hybrid_rag_with_web_search(monkeypatch):
    fake_pipeline = MagicMock()
    fake_pipeline.retrieve.return_value = {
        "no_answer": False,
        "results": [
            {
                "document_id": "doc_rag_1",
                "chunk_id": "chunk_1",
                "filename": "architecture.md",
                "title": "Hybrid RAG 架构",
                "content": "使用 BM25 + 向量 + RRF 重排。",
                "parent_content": "完整父块：使用 BM25 + 向量 + RRF 重排并接入 ACL 过滤。",
                "heading_path": ["架构", "检索"],
                "score": 0.92,
            }
        ],
        "citations": [{"document_id": "doc_rag_1", "chunk_id": "chunk_1"}],
    }
    monkeypatch.setattr(
        "services.retrieval_pipeline_service.get_retrieval_pipeline_service",
        lambda: fake_pipeline,
    )

    llm_client = MagicMock()
    dispatcher = AgentDispatcher(llm_client=llm_client, search_service=None)
    dispatcher.researcher.search = MagicMock(
        return_value=[{"title": "Web Result", "content": "web snippet", "url": "https://example.com"}]
    )

    session = WritingSession(session_id="ws_test_1", topic="Hybrid RAG 架构设计", user_id="alice")
    out = dispatcher.search(session)

    assert len(out["kb_results"]) == 1
    assert out["kb_results"][0]["source"] == "knowledge_base"
    assert out["kb_results"][0]["document_id"] == "doc_rag_1"
    assert len(out["search_results"]) == 2
    assert out["search_results"][0]["source"] == "knowledge_base"
    assert out["search_results"][1]["title"] == "Web Result"
    assert len(out["kb_citations"]) == 1
    fake_pipeline.retrieve.assert_called_once()
