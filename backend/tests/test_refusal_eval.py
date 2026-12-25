"""Tests for the refusal evaluation script (`eval/run_refusal_eval.py`)."""

from __future__ import annotations

import csv
import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from eval.run_refusal_eval import (  # noqa: E402
    build_fixture,
    evaluate_refusal,
    offline_environment,
    run_refusal_eval,
)


class StubPipeline:
    """Records retrieve() calls and returns canned responses keyed by query.

    Mirrors the real pipeline's gate: a non-empty result set is refused when its max
    RRF score is below `RAG_NO_ANSWER_THRESHOLD` (unless the canned response already
    says `no_answer` / `NOT_FOUND`).
    """

    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def retrieve(self, query, principal, top_k=6, options=None):
        self.calls.append({"query": query, "principal": principal, "top_k": top_k, "options": options})
        response = dict(self.responses[query])
        threshold = float(os.environ.get("RAG_NO_ANSWER_THRESHOLD", "0.008"))
        max_rrf = max((item.get("rrf_score", 0.0) for item in response.get("results") or []), default=0.0)
        if not response.get("no_answer") and (not response.get("results") or max_rrf < threshold):
            response["no_answer"] = True
            response["answer"] = "NOT_FOUND"
        return response


def _response(rrf_score: float, no_answer: bool = False, answer: str = "Grounded [chunk_1]", results: int = 1):
    items = [{"citation_chunk_id": f"chunk_{index}", "citation_image_id": None, "chunk_type": "section", "document_id": "doc_1",
              "rrf_score": rrf_score, "bm25_score": 1.0, "vector_score": 0.1, "retrieval_sources": ["bm25"]} for index in range(results)]
    return {
        "query": "", "results": items if not no_answer else items, "answer": answer, "no_answer": no_answer,
        "documents_considered": 1, "trace": {"latency_ms": 5},
    }


def test_evaluate_refusal_sends_negative_queries_through_pipeline():
    queries = [
        {"id": "neg_1", "category": "no_answer", "query": "How do I deploy Chroma to Kubernetes?", "negative_case": True,
         "expected_answer": "NOT_FOUND", "principal": {"tenant_id": "default", "user_id": "eval-user", "role_ids": [], "group_ids": []}},
        {"id": "neg_2", "category": "no_answer", "query": "Does the corpus contain Vue components?", "negative_case": True,
         "expected_answer": "NOT_FOUND", "principal": {"tenant_id": "default", "user_id": "eval-user", "role_ids": [], "group_ids": []}},
        {"id": "pos_1", "category": "text", "query": "What is RRF?", "negative_case": False, "expected_answer": "fusion",
         "relevant_chunk_ids": ["chunk_0"], "principal": {"tenant_id": "default", "user_id": "eval-user", "role_ids": [], "group_ids": []}},
    ]
    stub = StubPipeline({
        "How do I deploy Chroma to Kubernetes?": _response(0.038, no_answer=False, answer="Chroma is a vector store."),
        "Does the corpus contain Vue components?": _response(0.016, no_answer=False, answer="Some answer."),
        "What is RRF?": _response(0.039, no_answer=False, answer="Reciprocal rank fusion [chunk_0]"),
    })

    report = evaluate_refusal(queries, stub, top_k=5, include_positives=True, threshold=0.008)

    assert [call["query"] for call in stub.calls] == [
        "How do I deploy Chroma to Kubernetes?", "Does the corpus contain Vue components?", "What is RRF?",
    ]
    assert all(call["top_k"] == 5 for call in stub.calls)
    summary = report["summary"]
    assert summary["negative_queries"] == 2
    assert summary["negative_refused"] == 0
    assert summary["negative_refusal_rate"] == 0.0
    assert summary["negative_max_rrf_scores"] == {"neg_1": 0.038, "neg_2": 0.016}
    assert summary["positive_queries"] == 1
    assert summary["positive_refused"] == 0
    assert summary["positive_false_refusal_rate"] == 0.0
    assert summary["positive_fixture_chunk_hit_rate"] == 1.0
    # Threshold sweep is recomputed from the recorded scores.
    sweep = {row["threshold"]: row for row in summary["threshold_sweep"]["grid"]}
    assert sweep[0.008]["negative_refused"] == 0
    assert sweep[0.039]["negative_refused"] == 2 and sweep[0.039]["positive_false_refusal"] == 0
    assert sweep[0.04]["positive_false_refusal"] == 1
    assert summary["threshold_sweep"]["highest_threshold_with_zero_positive_false_refusal"]["threshold"] == 0.039
    assert summary["threshold_sweep"]["lowest_threshold_refusing_all_negatives"]["threshold"] == 0.038001


def test_evaluate_refusal_counts_no_answer_flag_and_not_found_answer():
    queries = [
        {"id": "neg_flag", "query": "q1", "negative_case": True},
        {"id": "neg_text", "query": "q2", "negative_case": True},
        {"id": "neg_ok", "query": "q3", "negative_case": True},
    ]
    stub = StubPipeline({
        "q1": _response(0.001, no_answer=True, answer="NOT_FOUND"),
        "q2": _response(0.03, no_answer=False, answer="  not_found "),
        "q3": _response(0.03, no_answer=False, answer="Answer with citation [chunk_0]"),
    })
    report = evaluate_refusal(queries, stub, include_positives=False)
    refused = {row["id"]: row["refused"] for row in report["negative_results"]}
    assert refused == {"neg_flag": True, "neg_text": True, "neg_ok": False}
    assert report["summary"]["negative_refused"] == 2
    assert report["summary"]["negative_refusal_rate"] == round(2 / 3, 4)
    assert report["positive_results"] == []


def test_threshold_override_changes_refusal_outcome():
    queries = [{"id": "neg", "query": "q", "negative_case": True}]
    stub = StubPipeline({"q": _response(0.02)})
    assert evaluate_refusal(queries, stub, threshold=0.008)["summary"]["negative_refused"] == 0
    assert evaluate_refusal(queries, stub, threshold=0.021)["summary"]["negative_refused"] == 1


def test_build_fixture_reconstructs_eval_corpus_and_restores_env(tmp_path, monkeypatch):
    from services import database_service as database_module

    monkeypatch.setenv("ELASTICSEARCH_URL", "http://example.invalid:9200")
    monkeypatch.setenv("RAG_NO_ANSWER_THRESHOLD", "0.008")
    with offline_environment():
        assert "ELASTICSEARCH_URL" not in os.environ
        assert os.environ["DOCUMENT_EMBEDDING_PROVIDER"] == "local_hash"
        db = database_module.DatabaseService(db_path=str(tmp_path / "fixture.db"))
        stats = build_fixture(db, Path(__file__).resolve().parents[1] / "eval" / "chunk_manifest.csv", Path(__file__).resolve().parents[1] / "eval")
        documents = db.list_ready_documents_for_retrieval()
        chunks = db.get_chunks_by_documents([document["id"] for document in documents])
    assert os.environ["ELASTICSEARCH_URL"] == "http://example.invalid:9200"
    assert stats["documents"] == 15
    assert stats["chunks_total"] == 334
    assert stats["retrievable_chunks"] == 197
    assert stats["ragas_context_conflicts"] == 0
    assert stats["content_from_ragas_contexts"] + stats["content_from_manifest_preview"] == 334
    assert stats["search_text_rebuilt"] == 30
    assert len(documents) == 15
    assert len(chunks) == 334
    table = next(chunk for chunk in chunks if chunk["chunk_type"] == "table")
    assert table["search_text"].startswith("表格标题：")


def test_run_refusal_eval_drives_real_pipeline_on_small_fixture(tmp_path):
    manifest = tmp_path / "chunk_manifest.csv"
    fieldnames = ["document_id", "chunk_id", "chunk_index", "chunk_type", "parent_id", "heading_path", "title", "search_text_preview", "content_preview"]
    with manifest.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows([
            {"document_id": "doc_a", "chunk_id": "chunk_doc_a_0", "chunk_index": 0, "chunk_type": "parent", "parent_id": "parent_0",
             "heading_path": "", "title": "", "search_text_preview": "", "content_preview": "# Alpha Guide"},
            {"document_id": "doc_a", "chunk_id": "chunk_doc_a_1", "chunk_index": 1, "chunk_type": "section", "parent_id": "parent_0",
             "heading_path": '["Alpha Guide"]', "title": "Alpha Guide", "search_text_preview": "",
             "content_preview": "# Alpha Guide\nAlpha explains retrieval pipelines and vector indexes in detail."},
        ])
    queries = tmp_path / "queries.jsonl"
    rows = [
        {"id": "neg_1", "category": "no_answer", "query": "How do I deploy Chroma to a Kubernetes cluster?", "negative_case": True,
         "expected_answer": "NOT_FOUND", "principal": {"tenant_id": "default", "user_id": "eval-user", "role_ids": [], "group_ids": []}},
        {"id": "pos_1", "category": "text", "query": "What does Alpha explain?", "negative_case": False, "expected_answer": "pipelines",
         "relevant_chunk_ids": ["chunk_doc_a_1"], "principal": {"tenant_id": "default", "user_id": "eval-user", "role_ids": [], "group_ids": []}},
    ]
    queries.write_text("\n".join(json.dumps(row) for row in rows), encoding="utf-8")

    report = run_refusal_eval(queries, manifest_path=manifest, eval_dir=tmp_path, top_k=3, include_positives=True, threshold=0.008)

    assert report["fixture"]["ready_documents"] == 1
    assert report["environment"]["no_answer_threshold"] == 0.008
    assert report["summary"]["negative_queries"] == 1
    assert report["summary"]["positive_queries"] == 1
    assert len(report["negative_results"]) == 1
    assert report["negative_results"][0]["documents_considered"] == 1
    assert report["positive_results"][0]["gold_chunk_hit"] is True
    # An absurd threshold must refuse both the negative and the positive query via the real pipeline.
    strict = run_refusal_eval(queries, manifest_path=manifest, eval_dir=tmp_path, top_k=3, include_positives=True, threshold=1.0)
    assert strict["summary"]["negative_refused"] == 1
    assert strict["summary"]["positive_refused"] == 1
    assert strict["negative_results"][0]["answer_is_not_found"] is True
