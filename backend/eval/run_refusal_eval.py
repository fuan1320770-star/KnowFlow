"""Run the no-answer gold queries through the real retrieval/refusal pipeline.

`run_gold_retrieval_eval.py` only verifies that the five `negative_case` rows carry empty
relevance labels; it never sends them to the answer/refusal path. This script drives
`RetrievalPipelineService.retrieve()` (the same entry used by `/api/knowledge-base/query`)
for every query in the gold JSONL and records the actual `no_answer` / `NOT_FOUND` outcome.

The original 15-document corpus zip is not stored in the repository. Unless `--db-path`
points at an already imported corpus database (copied to a temp file so the source stays
read-only), the script rebuilds an isolated SQLite fixture from `chunk_manifest.csv`
(chunk layout) plus the full chunk texts embedded in `ragas_eval*.json`
(`retrieved_contexts` / `reference_contexts`); chunks missing from those files fall back to
the manifest preview, and table/image `search_text` is rebuilt with the parser's own
builders. Embeddings use the deterministic `local_hash` provider and no Chroma/ES/reranker.

Modes:
- `full` (default): the pipeline runs with its default settings (answerability gate on).
  Records `no_answer` / `NOT_FOUND`, the gate's decision & reasons, requery attempts and latency.
- `threshold_only`: disables the answerability gate (experiment A baseline) to measure
  what the pure `RAG_NO_ANSWER_THRESHOLD` gate does on the same queries.
"""

from __future__ import annotations

import argparse
import contextlib
import csv
import glob
import json
import os
import sqlite3
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

from dotenv import load_dotenv

BACKEND_DIR = Path(__file__).resolve().parents[1]
EVAL_DIR = Path(__file__).resolve().parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))
load_dotenv(BACKEND_DIR / ".env")

OFFLINE_ENV = {
    "DB_BACKEND": "sqlite",
    "DOCUMENT_EMBEDDING_PROVIDER": "local_hash",
    "DOCUMENT_VECTOR_STORE": "sqlite",
    "ELASTICSEARCH_VECTOR_ENABLED": "false",
    "CROSS_ENCODER_RERANK_ENABLED": "false",
    "RAG_GENERATION_DEFAULT_ENABLED": "false",
    "RAG_MULTIMODAL_DEFAULT_ENABLED": "false",
    "RAG_HYDE_ENABLED": "false",
    "KB_QUERY_CACHE_TTL_SECONDS": "0",
}
UNSET_ENV = ("ELASTICSEARCH_URL",)

DEFAULT_QUERIES = EVAL_DIR / "gold_queries_aligned.jsonl"
DEFAULT_MANIFEST = EVAL_DIR / "chunk_manifest.csv"
DEFAULT_OUTPUT = EVAL_DIR / "refusal_eval_results.json"
DEFAULT_THRESHOLD = 0.008
THRESHOLD_GRID = [0.004, 0.006, 0.008, 0.01, 0.012, 0.016, 0.02, 0.024, 0.028, 0.032, 0.036, 0.039, 0.04, 0.045, 0.05]


@contextlib.contextmanager
def offline_environment() -> Iterator[None]:
    """Force the offline deterministic stack and restore the caller env afterwards."""
    saved = {key: os.environ.get(key) for key in (*OFFLINE_ENV, *UNSET_ENV)}
    os.environ.update(OFFLINE_ENV)
    for key in UNSET_ENV:
        os.environ.pop(key, None)
    try:
        yield
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _load_queries(path: Path) -> List[Dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _collect_ragas_contexts(eval_dir: Path) -> Tuple[Dict[str, str], int]:
    """Recover full chunk texts saved in earlier RAGAS eval outputs, keyed by chunk id."""
    texts: Dict[str, str] = {}
    conflicts = 0
    for path in sorted(glob.glob(str(eval_dir / "ragas_eval*.json"))):
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        rows = data.get("rows") if isinstance(data, dict) else data
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            for ids_key, ctx_key in (("retrieved_context_ids", "retrieved_contexts"), ("reference_context_ids", "reference_contexts")):
                ids = row.get(ids_key) or []
                contexts = row.get(ctx_key) or []
                for chunk_id, text in zip(ids, contexts):
                    if not chunk_id or text == chunk_id:
                        continue
                    if chunk_id in texts and texts[chunk_id] != text:
                        conflicts += 1
                    texts.setdefault(chunk_id, text)
    return texts, conflicts


def _parse_context_content(row: Dict[str, str], context: str) -> str:
    """Strip the `doc_id=... type=...` / heading_path / title header added by run_ragas_eval.py."""
    lines = context.split("\n")
    expected_prefix = f"doc_id={row['document_id']} type={row['chunk_type']}"
    if lines and lines[0] == expected_prefix:
        index = 1
        if row.get("heading_path") and index < len(lines) and lines[index] == row["heading_path"]:
            index += 1
        if row.get("title") and index < len(lines) and lines[index] == row["title"]:
            index += 1
        return "\n".join(lines[index:])
    return context


def _build_search_text(parser: Any, chunk: Dict[str, Any]) -> str:
    if chunk["chunk_type"] == "table":
        return parser._build_table_search_text(title=chunk.get("title", ""), content=chunk.get("content", ""), heading_path=chunk.get("heading_path", []))
    if chunk["chunk_type"] == "image":
        fields: Dict[str, str] = {}
        for line in chunk.get("content", "").split("\n"):
            if ": " in line:
                key, value = line.split(": ", 1)
                fields[key] = value
        return parser._build_image_search_text(
            title=chunk.get("title", ""), heading_path=chunk.get("heading_path", []),
            alt_text=fields.get("Alt text", ""), caption=fields.get("Caption", ""), ocr_text=fields.get("OCR", ""), filename="",
        )
    return ""


def build_fixture(db: Any, manifest_path: Path, eval_dir: Path) -> Dict[str, Any]:
    """Populate `db` with the 15-document eval corpus reconstructed from repo artefacts."""
    from services.document_embedding_service import get_document_embedding_service
    from services.file_parser_service import get_file_parser, init_file_parser

    parser = get_file_parser() or init_file_parser(mineru_token="")
    embedding = get_document_embedding_service()
    with manifest_path.open(encoding="utf-8-sig", newline="") as handle:
        manifest_rows = list(csv.DictReader(handle))
    contexts, conflicts = _collect_ragas_contexts(eval_dir)

    by_doc: Dict[str, List[Dict[str, str]]] = {}
    for row in manifest_rows:
        by_doc.setdefault(row["document_id"], []).append(row)

    stats = {
        "documents": 0,
        "chunks_total": 0,
        "retrievable_chunks": 0,
        "content_from_ragas_contexts": 0,
        "content_from_manifest_preview": 0,
        "manifest_preview_truncated_chunks": 0,
        "search_text_rebuilt": 0,
        "ragas_context_conflicts": conflicts,
    }

    for doc_id, rows in by_doc.items():
        rows.sort(key=lambda item: int(item["chunk_index"]))
        indexes = [int(item["chunk_index"]) for item in rows]
        if indexes != list(range(len(rows))):
            raise ValueError(f"Non-contiguous chunk_index for {doc_id}: {indexes}")
        chunks: List[Dict[str, Any]] = []
        image_index = 0
        for row in rows:
            context = contexts.get(row["chunk_id"])
            if context:
                content = _parse_context_content(row, context)
                stats["content_from_ragas_contexts"] += 1
            else:
                content = row.get("content_preview", "")
                stats["content_from_manifest_preview"] += 1
                if len(content) >= 180:
                    stats["manifest_preview_truncated_chunks"] += 1
            chunk: Dict[str, Any] = {
                "chunk_type": row["chunk_type"],
                "parent_id": row.get("parent_id", ""),
                "heading_path": json.loads(row["heading_path"]) if row.get("heading_path") else [],
                "title": row.get("title", ""),
                "content": content,
                "search_text": "",
                "token_count": parser._estimate_tokens(content) if hasattr(parser, "_estimate_tokens") else 0,
                "start_pos": 0,
                "end_pos": len(content),
            }
            if row["chunk_type"] == "image":
                chunk["image_index"] = image_index
                image_index += 1
            if row["chunk_type"] in {"table", "image"}:
                chunk["search_text"] = _build_search_text(parser, chunk)
                stats["search_text_rebuilt"] += 1
            chunks.append(chunk)

        markdown = "\n\n".join(chunk["content"] for chunk in chunks if chunk["chunk_type"] == "section")
        title = next(
            (line[2:].strip() for chunk in chunks if chunk["chunk_type"] == "section" for line in chunk["content"].splitlines() if line.startswith("# ")),
            doc_id,
        )
        db.create_document(doc_id=doc_id, filename=f"{doc_id}.md", file_path="", file_size=len(markdown), file_type="md")
        db.save_parse_result(doc_id, markdown or doc_id)
        saved = embedding.enrich_chunks(chunks)
        db.save_chunks(doc_id, saved)
        db.update_document_summary(doc_id, title)
        enriched = embedding.enrich_document({
            "id": doc_id, "filename": f"{doc_id}.md", "file_type": "md", "status": "ready",
            "summary": title, "markdown_content": markdown or doc_id,
        })
        db.update_document_embedding(doc_id=doc_id, embedding=enriched["embedding"], embedding_model=enriched["embedding_model"], embedding_dim=enriched["embedding_dim"])
        db.update_document_status(doc_id, "ready")
        stats["documents"] += 1
        stats["chunks_total"] += len(chunks)
        stats["retrievable_chunks"] += sum(1 for chunk in chunks if chunk["chunk_type"] != "parent")

    return stats


def _copy_sqlite_db(source: Path, target: Path) -> None:
    """Copy a SQLite DB (including WAL contents) without writing to the source."""
    source_conn = sqlite3.connect(f"file:{Path(source).as_posix()}?mode=ro", uri=True)
    try:
        target_conn = sqlite3.connect(str(target))
        try:
            source_conn.backup(target_conn)
        finally:
            target_conn.close()
    finally:
        source_conn.close()


def _score_query(pipeline: Any, item: Dict[str, Any], top_k: int, options: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    principal = item.get("principal") if isinstance(item.get("principal"), dict) else {}
    response = pipeline.retrieve(item["query"], principal, top_k=top_k, options=dict(options or {}))
    results = response.get("results") or []
    trace = response.get("trace") or {}
    gate = trace.get("answerability") if isinstance(trace.get("answerability"), dict) else None
    if gate is not None and gate.get("enabled"):
        max_rrf = float(gate.get("max_rrf_score") or 0.0)
        candidate_count = gate.get("candidate_count", len(results))
    else:
        max_rrf = max((float(result.get("rrf_score") or 0.0) for result in results), default=0.0)
        candidate_count = len(results)
    answer = (response.get("answer") or "").strip()
    answer_is_not_found = answer.upper() == "NOT_FOUND"
    refused = bool(response.get("no_answer")) or answer_is_not_found
    top_results = [
        {
            "chunk_id": result.get("citation_chunk_id") or result.get("citation_image_id"),
            "chunk_type": result.get("chunk_type"),
            "document_id": result.get("document_id"),
            "rrf_score": result.get("rrf_score", 0.0),
            "bm25_score": result.get("bm25_score", 0.0),
            "vector_score": result.get("vector_score", 0.0),
            "retrieval_sources": result.get("retrieval_sources", []),
        }
        for result in results
    ]
    return {
        "id": item["id"],
        "category": item.get("category", ""),
        "negative_case": bool(item.get("negative_case")),
        "query": item["query"],
        "expected_answer": item.get("expected_answer", ""),
        "no_answer": bool(response.get("no_answer")),
        "answer_is_not_found": answer_is_not_found,
        "refused": refused,
        "refused_by_answerability": bool(gate and gate.get("enabled") and gate.get("refused")),
        "answerability": {
            "answerable": gate.get("answerable"),
            "reasons": gate.get("reasons", []),
            "term_coverage": gate.get("term_coverage"),
            "missing_entities": gate.get("missing_entities", []),
            "missing_terms": gate.get("missing_terms", []) if "missing_terms" in gate else [],
            "missing_qualifiers": gate.get("missing_qualifiers", []),
            "requery_attempts": gate.get("requery_attempts", 0),
            "requery_log": gate.get("requery_log", []),
        } if gate is not None and gate.get("enabled") else None,
        "requery_attempts": int(gate.get("requery_attempts", 0)) if gate is not None and gate.get("enabled") else 0,
        "result_count": len(results),
        "candidate_count": candidate_count,
        "has_results": bool(results),
        "has_candidates": candidate_count > 0,
        "max_rrf_score": round(max_rrf, 6),
        "documents_considered": response.get("documents_considered", 0),
        "answer_excerpt": answer[:160],
        "top_results": top_results,
        "latency_ms": trace.get("latency_ms"),
    }


def _percentile(sorted_values: List[float], fraction: float) -> float:
    if not sorted_values:
        return 0.0
    index = min(len(sorted_values) - 1, max(0, int(round(fraction * (len(sorted_values) - 1)))))
    return sorted_values[index]


def _threshold_sweep(negatives: List[Dict[str, Any]], positives: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Recompute the pure-RRF threshold gate analytically from recorded candidate scores.

    Refusal is `not candidates or max_rrf_score < threshold`. Candidate scores are recorded
    even when the answerability gate later refuses the query, so this sweep isolates the
    `RAG_NO_ANSWER_THRESHOLD` gate from the answerability gate.
    """
    def refused(entry: Dict[str, Any], threshold: float) -> bool:
        return (not entry.get("has_candidates")) or entry["max_rrf_score"] < threshold

    grid = [
        {
            "threshold": threshold,
            "negative_refused": sum(1 for entry in negatives if refused(entry, threshold)),
            "negative_total": len(negatives),
            "positive_false_refusal": sum(1 for entry in positives if refused(entry, threshold)),
            "positive_total": len(positives),
        }
        for threshold in THRESHOLD_GRID
    ]

    zero_false_refusal = {"threshold": None, "negative_refused": 0}
    if positives:
        # Strict `<` means threshold == min positive score still keeps every positive answered.
        candidate = min(entry["max_rrf_score"] for entry in positives)
        zero_false_refusal = {
            "threshold": candidate,
            "negative_refused": sum(1 for entry in negatives if refused(entry, candidate)),
        }

    all_negative_refused = {"threshold": None, "positive_false_refusal": None}
    if negatives:
        # Smallest threshold above every negative score that still answers the most positives.
        header = max(entry["max_rrf_score"] for entry in negatives)
        threshold = round(header + 1e-6, 6)
        all_negative_refused = {
            "threshold": threshold,
            "positive_false_refusal": sum(1 for entry in positives if refused(entry, threshold)),
        }
    return {
        "note": "Recomputed from recorded max_rrf_score; non-empty results always carry citations, so RAG_NO_ANSWER_THRESHOLD is the deciding gate.",
        "grid": grid,
        "highest_threshold_with_zero_positive_false_refusal": zero_false_refusal,
        "lowest_threshold_refusing_all_negatives": all_negative_refused,
    }


def _latency_stats(results: List[Dict[str, Any]]) -> Dict[str, Any]:
    values = sorted(float(result.get("latency_ms") or 0.0) for result in results)
    if not values:
        return {"samples": 0, "p50_ms": 0.0, "p95_ms": 0.0, "max_ms": 0.0}
    return {
        "samples": len(values),
        "p50_ms": round(_percentile(values, 0.50), 1),
        "p95_ms": round(_percentile(values, 0.95), 1),
        "max_ms": round(values[-1], 1),
    }


def _summarize(negative_results: List[Dict[str, Any]], positive_results: List[Dict[str, Any]]) -> Dict[str, Any]:
    positive_scores = sorted(result["max_rrf_score"] for result in positive_results)
    requery_attempts = [result.get("requery_attempts", 0) for result in negative_results + positive_results]
    requery_recovered = sum(
        1 for result in negative_results
        if result.get("requery_attempts") and not result["refused"]
    )
    summary: Dict[str, Any] = {
        "negative_queries": len(negative_results),
        "negative_refused": sum(1 for result in negative_results if result["refused"]),
        "negative_refusal_rate": round(sum(1 for result in negative_results if result["refused"]) / len(negative_results), 4) if negative_results else None,
        "negative_refused_by_answerability": sum(1 for result in negative_results if result.get("refused_by_answerability")),
        "negative_max_rrf_scores": {result["id"]: result["max_rrf_score"] for result in negative_results},
        "negative_answerability": {
            result["id"]: {
                "answerable": (result.get("answerability") or {}).get("answerable"),
                "reasons": (result.get("answerability") or {}).get("reasons", []),
                "term_coverage": (result.get("answerability") or {}).get("term_coverage"),
                "missing_entities": (result.get("answerability") or {}).get("missing_entities", []),
                "missing_qualifiers": (result.get("answerability") or {}).get("missing_qualifiers", []),
                "requery_attempts": result.get("requery_attempts", 0),
                "requery_log": (result.get("answerability") or {}).get("requery_log", []),
            }
            for result in negative_results
        },
        "positive_queries": len(positive_results),
        "positive_refused": sum(1 for result in positive_results if result["refused"]),
        "positive_false_refusal_rate": round(sum(1 for result in positive_results if result["refused"]) / len(positive_results), 4) if positive_results else None,
        "positive_refused_by_answerability": sum(1 for result in positive_results if result.get("refused_by_answerability")),
        "requery_attempts": {
            "total": sum(requery_attempts),
            "mean": round(sum(requery_attempts) / len(requery_attempts), 3) if requery_attempts else 0.0,
            "max": max(requery_attempts, default=0),
            "recovered_negatives": requery_recovered,
        },
        "negative_latency": _latency_stats(negative_results),
        "positive_latency": _latency_stats(positive_results),
    }
    if positive_scores:
        summary["positive_max_rrf"] = {
            "min": positive_scores[0],
            "p5": _percentile(positive_scores, 0.05),
            "p10": _percentile(positive_scores, 0.10),
            "median": _percentile(positive_scores, 0.50),
            "p95": _percentile(positive_scores, 0.95),
            "max": positive_scores[-1],
        }
        summary["positive_fixture_chunk_hit_rate"] = round(sum(1 for result in positive_results if result["gold_chunk_hit"]) / len(positive_results), 4)
    summary["threshold_sweep"] = _threshold_sweep(negative_results, positive_results)
    return summary


def evaluate_refusal(
    queries: List[Dict[str, Any]],
    pipeline: Any,
    *,
    top_k: int = 5,
    include_positives: bool = True,
    threshold: float = DEFAULT_THRESHOLD,
    options: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    previous = os.environ.get("RAG_NO_ANSWER_THRESHOLD")
    os.environ["RAG_NO_ANSWER_THRESHOLD"] = str(threshold)
    try:
        negative_results = [_score_query(pipeline, item, top_k, options) for item in queries if item.get("negative_case")]
        positive_results: List[Dict[str, Any]] = []
        if include_positives:
            for item in queries:
                if item.get("negative_case"):
                    continue
                result = _score_query(pipeline, item, top_k, options)
                result["top_chunk_ids"] = [entry["chunk_id"] for entry in result.pop("top_results")]
                relevant = set(item.get("relevant_chunk_ids") or [])
                result["gold_chunk_hit"] = bool(relevant.intersection(result["top_chunk_ids"]))
                positive_results.append(result)
    finally:
        if previous is None:
            os.environ.pop("RAG_NO_ANSWER_THRESHOLD", None)
        else:
            os.environ["RAG_NO_ANSWER_THRESHOLD"] = previous

    summary = {"threshold": threshold, "top_k": top_k, **_summarize(negative_results, positive_results)}
    return {"summary": summary, "negative_results": negative_results, "positive_results": positive_results}


def run_refusal_eval(
    query_path: Path = DEFAULT_QUERIES,
    *,
    manifest_path: Path = DEFAULT_MANIFEST,
    eval_dir: Path = EVAL_DIR,
    db_path: Optional[Path] = None,
    top_k: int = 5,
    include_positives: bool = True,
    threshold: Optional[float] = None,
    answerability: Optional[bool] = None,
    requery_attempts: Optional[int] = None,
    mode: str = "full",
) -> Dict[str, Any]:
    """Run the refusal evaluation against the real pipeline.

    `mode`: `full` evaluates with the pipeline's default gate settings (answerability gate
    on unless `answerability=False` is passed); `threshold_only` disables the answerability
    gate to measure the pure `RAG_NO_ANSWER_THRESHOLD` behavior (experiment A baseline).
    `answerability` / `requery_attempts` map to the `answerability` / `answerability_requery_attempts`
    retrieve() options when not None.
    """
    from services import database_service as database_module
    from services.retrieval_pipeline_service import RetrievalPipelineService

    with offline_environment():
        effective_threshold = float(threshold) if threshold is not None else float(os.getenv("RAG_NO_ANSWER_THRESHOLD", str(DEFAULT_THRESHOLD)))
        if mode == "threshold_only":
            answerability = False
        retrieve_options: Dict[str, Any] = {}
        if answerability is not None:
            retrieve_options["answerability"] = bool(answerability)
        if requery_attempts is not None:
            retrieve_options["answerability_requery_attempts"] = int(requery_attempts)
        temp_dir = Path(tempfile.mkdtemp(prefix="rag_refusal_eval_"))
        previous_db_service = database_module._db_service
        try:
            if db_path is not None:
                target = temp_dir / "corpus_copy.db"
                _copy_sqlite_db(db_path, target)
                db = database_module.DatabaseService(db_path=str(target))
                fixture_provenance: Dict[str, Any] = {"source": "db_path_copy", "source_db": str(db_path)}
            else:
                db = database_module.DatabaseService(db_path=str(temp_dir / "refusal_fixture.db"))
                fixture_provenance = {"source": "manifest+ragas_contexts", **build_fixture(db, manifest_path, eval_dir)}
            database_module._db_service = db

            documents = db.list_ready_documents_for_retrieval()
            retrievable_chunks = sum(
                1 for chunk in db.get_chunks_by_documents([document["id"] for document in documents]) if chunk.get("chunk_type") != "parent"
            )
            fixture_provenance.update({"ready_documents": len(documents), "retrievable_chunks_in_db": retrievable_chunks})

            queries = _load_queries(query_path)
            pipeline = RetrievalPipelineService()
            started = time.perf_counter()
            report = evaluate_refusal(
                queries, pipeline, top_k=top_k, include_positives=include_positives,
                threshold=effective_threshold, options=retrieve_options,
            )
            report["summary"]["elapsed_seconds"] = round(time.perf_counter() - started, 2)
            report["summary"]["mode"] = mode
            report["summary"]["retrieve_options"] = retrieve_options
            report["environment"] = {
                "db_backend": os.getenv("DB_BACKEND"),
                "embedding_provider": os.getenv("DOCUMENT_EMBEDDING_PROVIDER"),
                "vector_store": os.getenv("DOCUMENT_VECTOR_STORE"),
                "elasticsearch_enabled": bool(os.getenv("ELASTICSEARCH_URL")),
                "cross_encoder_rerank_enabled": os.getenv("CROSS_ENCODER_RERANK_ENABLED"),
                "generation_default_enabled": os.getenv("RAG_GENERATION_DEFAULT_ENABLED"),
                "query_rewrite_enabled": os.getenv("RAG_QUERY_REWRITE_ENABLED", "true"),
                "no_answer_threshold": effective_threshold,
                "answerability_default": os.getenv("RAG_ANSWERABILITY_DEFAULT_ENABLED", "true"),
                "answerability_min_coverage": os.getenv("RAG_ANSWERABILITY_MIN_COVERAGE", "0.5"),
                "answerability_requery_attempts": os.getenv("RAG_ANSWERABILITY_REQUERY_ATTEMPTS", "1"),
            }
            report["fixture"] = fixture_provenance
            report["queries_path"] = str(query_path)
            return report
        finally:
            database_module._db_service = previous_db_service


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--queries", type=Path, default=DEFAULT_QUERIES)
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--ragas-dir", type=Path, default=EVAL_DIR, help="Directory containing ragas_eval*.json used to recover full chunk texts")
    parser.add_argument("--db-path", type=Path, default=None, help="Use an already imported eval corpus SQLite DB (copied to a temp file) instead of rebuilding the fixture")
    parser.add_argument("--top-k", type=int, default=5)
    parser.add_argument("--threshold", type=float, default=None, help="Override RAG_NO_ANSWER_THRESHOLD (default: env or 0.008)")
    parser.add_argument("--mode", choices=["full", "threshold_only"], default="full", help="full: default gate settings (answerability on); threshold_only: disable the answerability gate (experiment A baseline)")
    parser.add_argument("--no-answerability", action="store_true", help="Shortcut for --mode threshold_only")
    parser.add_argument("--requery-attempts", type=int, default=None, help="Override RAG_ANSWERABILITY_REQUERY_ATTEMPTS for this run")
    parser.add_argument("--negatives-only", action="store_true", help="Skip the positive control queries")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args()

    report = run_refusal_eval(
        args.queries, manifest_path=args.manifest, eval_dir=args.ragas_dir, db_path=args.db_path,
        top_k=args.top_k, include_positives=not args.negatives_only, threshold=args.threshold,
        requery_attempts=args.requery_attempts, mode="threshold_only" if args.no_answerability else args.mode,
    )
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    summary = {key: value for key, value in report["summary"].items() if key not in {"threshold_sweep", "negative_answerability"}}
    print(json.dumps(summary, ensure_ascii=False))
    print(args.output)


if __name__ == "__main__":
    main()
