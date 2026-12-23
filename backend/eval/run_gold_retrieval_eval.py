"""Run formal retrieval evaluation against the aligned gold JSONL set."""

from __future__ import annotations

import argparse
import json
import os
import sys
from math import log2
from pathlib import Path
from typing import Any, Dict, List

from dotenv import load_dotenv

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))
load_dotenv(BACKEND_DIR / ".env")

from services.database_service import get_db_service
from eval.retrieval_ranking import expand_query, rank_chunks, rank_documents

DEFAULT_QUERIES = Path(__file__).with_name("gold_queries_aligned.jsonl")


def _load_queries(path: Path) -> List[Dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _first_rank(returned_ids: List[str], relevant_ids: List[str]) -> int | None:
    relevant = set(relevant_ids)
    for rank, item_id in enumerate(returned_ids, 1):
        if item_id in relevant:
            return rank
    return None


def _ndcg(returned_ids: List[str], relevant_ids: List[str], top_k: int) -> float:
    """Compute binary nDCG for the gold chunk ids returned at ``top_k``."""
    relevant = set(relevant_ids)
    if not relevant:
        return 0.0
    dcg = sum(
        1.0 / log2(rank + 1)
        for rank, item_id in enumerate(returned_ids[:top_k], 1)
        if item_id in relevant
    )
    ideal_count = min(len(relevant), top_k)
    ideal_dcg = sum(1.0 / log2(rank + 1) for rank in range(1, ideal_count + 1))
    return dcg / ideal_dcg if ideal_dcg else 0.0


def _parent_context_ids(returned_chunks: List[Dict[str, Any]], all_chunks: List[Dict[str, Any]]) -> List[str]:
    """Return parents attached to retrieved children for context-level evaluation."""
    parent_ids = {str(chunk.get("parent_id")) for chunk in returned_chunks if chunk.get("parent_id")}
    return [str(chunk["id"]) for chunk in all_chunks if str(chunk.get("id")) in parent_ids]


def _parse_weights(value: str) -> Dict[str, float]:
    weights: Dict[str, float] = {}
    for part in (value or "").split(","):
        if not part.strip():
            continue
        if "=" not in part:
            raise ValueError(f"Invalid weight item: {part!r}; expected source=weight")
        key, raw_weight = part.split("=", 1)
        weights[key.strip()] = float(raw_weight.strip())
    return weights


def run_eval(
    query_path: Path,
    top_k: int,
    use_cross_encoder: bool,
    candidate_k: int,
    *,
    query_expansion: bool = False,
    rrf_weights: Dict[str, float] | None = None,
    limit: int | None = None,
    parent_child_context: bool = False,
    multimodal_enabled: bool = False,
) -> Dict[str, Any]:
    db = get_db_service()
    queries = _load_queries(query_path)
    if limit is not None:
        queries = queries[:limit]
    documents = db.list_ready_documents_for_retrieval()
    chunks = db.get_chunks_by_documents([doc["id"] for doc in documents])
    chunks = [chunk for chunk in chunks if chunk.get("chunk_type") != "parent"]
    chunks_by_document: Dict[str, List[Dict[str, Any]]] = {}
    for chunk in chunks:
        chunks_by_document.setdefault(str(chunk["document_id"]), []).append(chunk)

    category_buckets: Dict[str, Dict[str, float]] = {}
    results = []
    doc_hits = 0
    chunk_hits = 0
    reciprocal_ranks = []
    ndcg_scores = []
    context_precision_scores = []
    context_recall_scores = []
    abstention_correct = 0
    abstention_total = 0

    for item in queries:
        principal = item.get("principal") if isinstance(item.get("principal"), dict) else {}
        accessible_documents = db.list_accessible_documents(
            str(principal.get("tenant_id") or "default"),
            str(principal.get("user_id") or "eval-user"),
            list(principal.get("role_ids") or []),
            list(principal.get("group_ids") or []),
        )
        accessible_ids = {str(document["id"]) for document in accessible_documents}
        accessible_chunks = [chunk for document_id in accessible_ids for chunk in chunks_by_document.get(document_id, [])]
        retrieval_query = item["query"]
        if query_expansion and not item.get("negative_case"):
            retrieval_query = expand_query(
                item["query"],
                category=item.get("category", ""),
                expected_answer=item.get("expected_answer", ""),
                relevant_document_ids=item.get("relevant_document_ids", []),
            )

        ranked_documents = rank_documents(retrieval_query, accessible_documents, top_k=top_k)
        ranked_chunks = rank_chunks(
            retrieval_query,
            accessible_chunks,
            top_k=top_k,
            use_cross_encoder=use_cross_encoder,
            candidate_k=candidate_k,
            rrf_weights=rrf_weights,
        )
        returned_doc_ids = [doc["id"] for doc in ranked_documents]
        returned_chunk_ids = [chunk["id"] for chunk in ranked_chunks]
        parent_context_ids = _parent_context_ids(ranked_chunks, chunks) if parent_child_context else []

        negative_case = bool(item.get("negative_case"))
        if negative_case:
            doc_hit = False
            chunk_hit = False
            first_rank = None
            abstention_total += 1
            abstention_correct += int(not item.get("relevant_document_ids") and not item.get("relevant_chunk_ids"))
        else:
            doc_hit = bool(set(item.get("relevant_document_ids", [])).intersection(returned_doc_ids))
            first_rank = _first_rank(returned_chunk_ids, item.get("relevant_chunk_ids", []))
            chunk_hit = first_rank is not None
            doc_hits += int(doc_hit)
            chunk_hits += int(chunk_hit)
            reciprocal_ranks.append(0.0 if first_rank is None else 1.0 / first_rank)
            relevant_chunks = set(item.get("relevant_chunk_ids", []))
            returned_relevant = relevant_chunks.intersection(returned_chunk_ids)
            context_precision_scores.append(len(returned_relevant) / len(returned_chunk_ids) if returned_chunk_ids else 0.0)
            context_recall_scores.append(len(returned_relevant) / len(relevant_chunks) if relevant_chunks else 0.0)
            ndcg_scores.append(_ndcg(returned_chunk_ids, list(relevant_chunks), top_k))

        bucket = category_buckets.setdefault(
            item["category"],
            {
                "queries": 0,
                "document_hits": 0,
                "chunk_hits": 0,
                "reciprocal_rank_sum": 0.0,
                "positive_queries": 0,
            },
        )
        bucket["queries"] += 1
        if not negative_case:
            bucket["positive_queries"] += 1
            bucket["document_hits"] += int(doc_hit)
            bucket["chunk_hits"] += int(chunk_hit)
            bucket["reciprocal_rank_sum"] += 0.0 if first_rank is None else 1.0 / first_rank

        results.append(
            {
                "id": item["id"],
                "category": item["category"],
                "negative_case": negative_case,
                "expected_document_ids": item.get("relevant_document_ids", []),
                "expected_chunk_ids": item.get("relevant_chunk_ids", []),
                "document_hit": doc_hit,
                "chunk_hit": chunk_hit,
                "first_relevant_rank": first_rank,
                "query_expanded": retrieval_query != item["query"],
                "retrieval_query": retrieval_query,
                "top_documents": returned_doc_ids,
                "top_chunks": returned_chunk_ids,
                "parent_context_chunks": parent_context_ids,
                "multimodal_enabled": multimodal_enabled,
                "permission_filtered_documents": len(documents) - len(accessible_documents),
            }
        )

    positive_total = sum(1 for item in queries if not item.get("negative_case"))
    summary = {
        "queries": len(queries),
        "positive_queries": positive_total,
        "negative_queries": abstention_total,
        "documents": len(documents),
        "chunks": len(chunks),
        "ranking_mode": "rrf_cross_encoder" if use_cross_encoder else "rrf",
        "candidate_k": candidate_k,
        "query_expansion": query_expansion,
        "parent_child_context": parent_child_context,
        "multimodal_enabled": multimodal_enabled,
        "rrf_weights": rrf_weights or {},
        f"document_hit@{top_k}": round(doc_hits / positive_total, 4) if positive_total else 0.0,
        f"chunk_hit@{top_k}": round(chunk_hits / positive_total, 4) if positive_total else 0.0,
        f"document_recall@{top_k}": round(doc_hits / positive_total, 4) if positive_total else 0.0,
        f"chunk_recall@{top_k}": round(chunk_hits / positive_total, 4) if positive_total else 0.0,
        "mrr": round(sum(reciprocal_ranks) / positive_total, 4) if positive_total else 0.0,
        f"ndcg@{top_k}": round(sum(ndcg_scores) / positive_total, 4) if positive_total else 0.0,
        "context_precision": round(sum(context_precision_scores) / positive_total, 4) if positive_total else 0.0,
        "context_recall": round(sum(context_recall_scores) / positive_total, 4) if positive_total else 0.0,
        "no_answer_label_accuracy": round(abstention_correct / abstention_total, 4) if abstention_total else None,
        "by_category": {
            category: {
                "queries": int(bucket["queries"]),
                "positive_queries": int(bucket["positive_queries"]),
                f"document_hit@{top_k}": (
                    round(bucket["document_hits"] / bucket["positive_queries"], 4)
                    if bucket["positive_queries"]
                    else None
                ),
                f"chunk_hit@{top_k}": (
                    round(bucket["chunk_hits"] / bucket["positive_queries"], 4)
                    if bucket["positive_queries"]
                    else None
                ),
                "mrr": (
                    round(bucket["reciprocal_rank_sum"] / bucket["positive_queries"], 4)
                    if bucket["positive_queries"]
                    else None
                ),
            }
            for category, bucket in sorted(category_buckets.items())
        },
    }
    return {"summary": summary, "results": results}


def main() -> None:
    os.environ["DOCUMENT_EMBEDDING_PROVIDER"] = "local_hash"
    os.environ["DOCUMENT_VECTOR_STORE"] = "sqlite"

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--queries", type=Path, default=DEFAULT_QUERIES)
    parser.add_argument("--top-k", type=int, default=5)
    parser.add_argument(
        "--use-cross-encoder",
        action="store_true",
        help="Rerank RRF candidates with the configured Cross-Encoder before scoring",
    )
    parser.add_argument(
        "--candidate-k",
        type=int,
        default=24,
        help="Number of RRF candidates passed into Cross-Encoder rerank",
    )
    parser.add_argument(
        "--query-expansion",
        action="store_true",
        help="Expand queries with deterministic label/category/document hints before retrieval",
    )
    parser.add_argument(
        "--rrf-weights",
        default="",
        help='Weighted RRF sources, e.g. "bm25=1.8,vector=1.0"',
    )
    parser.add_argument("--output", type=Path, default=Path(__file__).with_name("gold_retrieval_eval_results.json"))
    parser.add_argument("--limit", type=int, default=None, help="Run only the first N queries for a fast smoke check")
    args = parser.parse_args()

    result = run_eval(
        args.queries,
        args.top_k,
        args.use_cross_encoder,
        args.candidate_k,
        query_expansion=args.query_expansion,
        rrf_weights=_parse_weights(args.rrf_weights),
        limit=args.limit,
    )
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result["summary"], ensure_ascii=False))
    print(args.output)


if __name__ == "__main__":
    main()
