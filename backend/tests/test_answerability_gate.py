"""Tests for the pre-output answerability gate in `RetrievalPipelineService`."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services.database_service import DatabaseService  # noqa: E402
from services.retrieval_pipeline_service import RetrievalPipelineService  # noqa: E402

PRINCIPAL = {"tenant_id": "default", "user_id": "alice", "role_ids": [], "group_ids": []}
ALPHA_TEXT = "# Alpha Guide\n\nAlpha explains retrieval pipelines and vector indexes in detail."


def _make_db(tmp_path, docs=None):
    """Create a temp SQLite DB + answerability-ready document chunks."""
    from services.document_embedding_service import DocumentEmbeddingService

    db = DatabaseService(db_path=str(tmp_path / "kb.db"))
    embedding = DocumentEmbeddingService()
    for doc_id, text in (docs or {"doc_alpha": ALPHA_TEXT}).items():
        title = next((line[2:].strip() for line in text.splitlines() if line.startswith("# ")), doc_id)
        db.create_document(doc_id=doc_id, filename=f"{doc_id}.md", file_path="", file_size=len(text), file_type="md")
        db.save_parse_result(doc_id, text)
        chunks = embedding.enrich_chunks([
            {"chunk_type": "parent", "title": title, "content": text, "parent_id": "", "heading_path": [title]},
            {"chunk_type": "section", "title": title, "content": text, "parent_id": "parent_0", "heading_path": [title]},
        ])
        db.save_chunks(doc_id, chunks)
        db.update_document_summary(doc_id, title)
        db.update_document_status(doc_id, "ready")
    return db


@pytest.fixture()
def pipeline_env(tmp_path, monkeypatch):
    monkeypatch.setenv("DOCUMENT_EMBEDDING_PROVIDER", "local_hash")
    monkeypatch.setenv("DOCUMENT_VECTOR_STORE", "sqlite")
    monkeypatch.setenv("KB_QUERY_CACHE_TTL_SECONDS", "0")
    monkeypatch.setenv("RAG_NO_ANSWER_THRESHOLD", "0.0")
    monkeypatch.setenv("RAG_GENERATION_DEFAULT_ENABLED", "false")
    monkeypatch.setenv("RAG_MULTIMODAL_DEFAULT_ENABLED", "false")
    monkeypatch.delenv("ELASTICSEARCH_URL", raising=False)
    db = _make_db(tmp_path)
    monkeypatch.setattr("services.database_service._db_service", db)
    return db


def test_validate_answer_keeps_not_found_signal():
    citations = [{"citation_chunk_id": "chunk_1", "citation_image_id": None}]
    assert RetrievalPipelineService._validate_answer("NOT_FOUND", citations) == "NOT_FOUND"
    assert RetrievalPipelineService._validate_answer(" not_found ", citations) == "NOT_FOUND"
    # Existing behavior for real answers must be unchanged.
    assert RetrievalPipelineService._validate_answer("Grounded answer.", citations).endswith("[chunk_1]")
    assert RetrievalPipelineService._validate_answer("Grounded [chunk_1].", citations) == "Grounded [chunk_1]."


def test_assess_answerability_flags_missing_entity_and_low_coverage():
    results = [{"document_id": "doc_chroma", "document_name": "chroma.md", "content": "Chroma collection naming uses a namespace."}]
    assessment = RetrievalPipelineService._assess_answerability(
        "How do I deploy Chroma to a Kubernetes cluster?", results, {"doc_chroma": {"filename": "chroma.md", "summary": "Chroma"}},
    )
    assert assessment["answerable"] is False
    assert "missing_entities" in assessment["reasons"]
    assert "low_term_coverage" in assessment["reasons"]
    assert assessment["missing_entities"] == ["Kubernetes"]
    assert assessment["term_coverage"] < 0.5


def test_assess_answerability_rejects_unqualified_absolutes():
    results = [{"document_id": "doc_mm", "document_name": "mm.md", "content": "image embedding outperforms caption only on layout tasks."}]
    assessment = RetrievalPipelineService._assess_answerability("Does image embedding outperform OCR for every task?", results)
    assert assessment["answerable"] is False
    assert "missing_qualifiers" in assessment["reasons"]
    assert "every" in assessment["missing_qualifiers"]


def test_assess_answerability_accepts_grounded_question():
    results = [{"document_id": "doc_alpha", "document_name": "doc_alpha.md", "content": ALPHA_TEXT}]
    assessment = RetrievalPipelineService._assess_answerability("What does Alpha explain?", results)
    assert assessment["answerable"] is True
    assert assessment["reasons"] == []


def test_retrieve_refuses_unanswerable_query_without_leaking_results(pipeline_env):
    pipeline = RetrievalPipelineService()
    response = pipeline.retrieve("How do I deploy Chroma to a Kubernetes cluster?", PRINCIPAL, top_k=3, options={})
    assert response["no_answer"] is True
    assert response["answer"] == "NOT_FOUND"
    assert response["results"] == []
    gate = response["trace"]["answerability"]
    assert gate["enabled"] is True and gate["refused"] is True
    assert "missing_entities" in gate["reasons"]
    assert gate["requery_attempts"] == 1
    assert gate["candidate_count"] > 0
    assert response["answerability"]["answerable"] is False


def test_retrieve_answers_grounded_query_and_can_disable_gate(pipeline_env):
    pipeline = RetrievalPipelineService()
    answered = pipeline.retrieve("What does Alpha explain?", PRINCIPAL, top_k=3, options={})
    assert answered["no_answer"] is False
    assert answered["results"]
    assert answered["trace"]["answerability"]["answerable"] is True

    baseline = pipeline.retrieve("How do I deploy Chroma to a Kubernetes cluster?", PRINCIPAL, top_k=3, options={"answerability": False})
    assert baseline["no_answer"] is False
    assert baseline["results"]
    assert baseline["trace"]["answerability"] == {"enabled": False, "refused": False}


def test_requery_recovers_when_second_retrieval_covers_missing_entity(pipeline_env, monkeypatch):
    """First pass only sees Chroma text; the requery appends missing terms and surfaces the K8s chunk."""
    monkeypatch.setenv("RAG_ANSWERABILITY_DEFAULT_ENABLED", "true")
    pipeline = RetrievalPipelineService()

    seen_queries = []
    original_query = "How do I deploy Chroma to a Kubernetes cluster?"

    def fake_candidates(query, rewrites, options, db, documents, principal, top_k, timings):
        seen_queries.append(query)
        # The requery appends the missing entity/terms after the original question.
        if query != original_query:
            content = "Kubernetes deployment deploys Chroma with a helm chart."
        else:
            content = "Chroma collection naming uses a namespace."
        result = {
            "citation_chunk_id": "chunk_x", "citation_image_id": None, "chunk_type": "section", "document_id": "doc_alpha",
            "document_name": "doc_alpha.md", "content": content, "parent_content": "", "rrf_score": 0.03,
            "bm25_score": 1.0, "vector_score": 0.1, "rerank_score": 0.03, "retrieval_sources": ["vector"], "matched_terms": [],
        }
        return {"vector": []}, [{"id": "doc_alpha"}], [result], False

    monkeypatch.setattr(pipeline, "_retrieve_candidates", fake_candidates)
    response = pipeline.retrieve("How do I deploy Chroma to a Kubernetes cluster?", PRINCIPAL, top_k=3, options={})

    assert len(seen_queries) == 2
    assert "kubernetes" in seen_queries[1].lower()
    assert response["trace"]["answerability"]["answerable"] is True
    assert response["trace"]["answerability"]["requery_attempts"] == 1
    assert response["trace"]["answerability"]["requery_log"][0]["answerable"] is True
    assert response["no_answer"] is False
    assert response["results"]


def test_requery_attempts_can_be_disabled(pipeline_env):
    pipeline = RetrievalPipelineService()
    response = pipeline.retrieve(
        "How do I deploy Chroma to a Kubernetes cluster?", PRINCIPAL, top_k=3,
        options={"answerability_requery_attempts": 0},
    )
    assert response["no_answer"] is True
    assert response["trace"]["answerability"]["requery_attempts"] == 0


def test_agent_dispatcher_uses_pipeline_options_contract(monkeypatch):
    from services.chat.agent_dispatcher import AgentDispatcher

    captured = {}

    class FakePipeline:
        def retrieve(self, query, principal, top_k=6, options=None):
            captured.update({"query": query, "principal": principal, "top_k": top_k, "options": options})
            return {
                "no_answer": False,
                "results": [
                    {"citation_chunk_id": "chunk_1", "citation_image_id": None, "document_id": "doc_1", "document_name": "arch.md",
                     "content": "body", "parent_content": "parent body", "rrf_score": 0.9, "chunk_type": "section"},
                    {"citation_chunk_id": "chunk_2", "citation_image_id": None, "document_id": "doc_2", "document_name": "other.md",
                     "content": "other", "parent_content": "", "rrf_score": 0.5, "chunk_type": "section"},
                ],
            }

    monkeypatch.setattr("services.retrieval_pipeline_service.get_retrieval_pipeline_service", lambda: FakePipeline())
    dispatcher = AgentDispatcher(llm_client=None, search_service=None)
    payload = dispatcher.retrieve_knowledge_base("what is arch?", user_id="alice", document_ids=["doc_1"], top_k=5)

    assert captured["query"] == "what is arch?"
    assert captured["top_k"] == 5
    assert captured["options"] == {"generate_answer": False}
    assert [item["chunk_id"] for item in payload["results"]] == ["chunk_1"]
    assert payload["results"][0]["title"] == "arch.md"
