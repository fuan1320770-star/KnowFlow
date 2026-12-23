"""Integration tests verifying Hybrid RAG wired with Phase A-H auth, DB, and chat agents."""
from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from api import create_app
from services.auth.context import issue_token
from services.chat.agent_dispatcher import AgentDispatcher
from services.chat.writing_session import WritingSession
from services.database_service import DatabaseService, init_db_service
from services.document_ingest_service import create_document_from_path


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
