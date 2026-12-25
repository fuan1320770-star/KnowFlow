"""Faithfulness / citation-accuracy evaluation for the RAG answer path.

Two levels are reported:

1. `extractive` (the pipeline's default when LLM generation is off): the answer is the
   verbatim concatenation of the top-3 cited chunk contents, so a deterministic
   substring check tells us whether every claim line is grounded in the chunk it cites
   (this is 100% by construction, but the check also verifies the pipeline does not
   add/alter text and that every cited id is legal and aligns with the answer body).
2. `llm` (requires a configured LLM): the LLM is asked to answer only from evidence and
   reply NOT_FOUND when insufficient. Claims are checked against the cited chunks with
   the same deterministic checks plus a token-overlap proxy.

An LLM-judge / NLI judge (RAGAS Faithfulness style: split claims, check entailment)
needs `ragas` + an evaluator LLM or a local NLI model. When neither is installed the
script records `nli_judge: SKIP` instead of silently passing.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from dotenv import load_dotenv

BACKEND_DIR = Path(__file__).resolve().parents[1]
EVAL_DIR = Path(__file__).resolve().parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))
load_dotenv(BACKEND_DIR / ".env")

from eval.run_refusal_eval import (  # noqa: E402
    DEFAULT_MANIFEST,
    DEFAULT_QUERIES,
    _load_queries,
    build_fixture,
    offline_environment,
)

DEFAULT_OUTPUT = EVAL_DIR / "faithfulness_eval_results.json"
_SOURCES_SPLIT = "\n\nSources: "
_TOKEN_RE = re.compile(r"[a-z0-9_+\-./#]{2,}|[\u4e00-\u9fff]")


def _load_query_path(path: Path) -> List[Dict[str, Any]]:
    return _load_queries(path)


def split_sources(answer: str) -> Tuple[str, List[str]]:
    """Return (body, cited ids) of an answer with the `\\n\\nSources: [id] ...` suffix."""
    answer = answer or ""
    if _SOURCES_SPLIT in answer:
        body, sources = answer.rsplit(_SOURCES_SPLIT, 1)
        return body, re.findall(r"\[([^\[\]]+)\]", sources)
    return answer, []


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def _tokens(text: str) -> List[str]:
    return _TOKEN_RE.findall((text or "").lower())


def _token_recall(claim: str, evidence: str) -> float:
    claim_tokens = set(_tokens(claim))
    if not claim_tokens:
        return 1.0
    evidence_tokens = set(_tokens(evidence))
    return len(claim_tokens & evidence_tokens) / len(claim_tokens)


def evaluate_answers(queries: List[Dict[str, Any]], pipeline: Any, *, top_k: int = 5, options: Optional[Dict[str, Any]] = None, include_negatives: bool = True) -> Dict[str, Any]:
    """Score faithfulness and citation accuracy of answers returned by `pipeline.retrieve`."""
    claim_records: List[Dict[str, Any]] = []
    answer_records: List[Dict[str, Any]] = []
    skipped_negatives = 0
    for item in queries:
        if item.get("negative_case") and not include_negatives:
            skipped_negatives += 1
            continue
        principal = item.get("principal") if isinstance(item.get("principal"), dict) else {}
        response = pipeline.retrieve(item["query"], principal, top_k=top_k, options=dict(options or {}))
        answer = (response.get("answer") or "").strip()
        results = response.get("results") or []
        by_id = {
            str(result.get("citation_chunk_id") or result.get("citation_image_id")): result
            for result in results
        }
        refused = bool(response.get("no_answer")) or answer.upper() == "NOT_FOUND"
        body, cited_ids = split_sources(answer)
        legal_ids = [cid for cid in cited_ids if cid in by_id]
        illegal_ids = [cid for cid in cited_ids if cid not in by_id]
        cited_contents = [by_id[cid].get("parent_content") or by_id[cid].get("content") or "" for cid in legal_ids]
        cited_text = "\n".join(cited_contents)
        result_contents = [str(result.get("content") or "") + "\n" + str(result.get("parent_content") or "") for result in results]
        claims = [line.strip() for line in body.split("\n") if line.strip()] if not refused else []
        supported_cited = 0
        supported_any = 0
        token_supported_cited = 0
        for claim in claims:
            normalized_claim = _norm(claim)
            in_cited = any(normalized_claim and normalized_claim in _norm(content) for content in cited_contents)
            in_any = any(normalized_claim and normalized_claim in _norm(content) for content in result_contents)
            recall = _token_recall(claim, cited_text)
            supported_cited += int(in_cited)
            supported_any += int(in_any)
            token_supported_cited += int(recall >= 0.8)
            claim_records.append({
                "id": item["id"], "claim": claim[:200], "supported_by_cited": in_cited,
                "supported_by_any_result": in_any, "cited_token_recall": round(recall, 4),
            })
        aligned_ids = [cid for cid in legal_ids if _norm(by_id[cid].get("content") or "") in _norm(answer) or not _norm(by_id[cid].get("content") or "")]
        answer_records.append({
            "id": item["id"],
            "category": item.get("category", ""),
            "negative_case": bool(item.get("negative_case")),
            "refused": refused,
            "answer_length": len(answer),
            "claims": len(claims),
            "claims_supported_by_cited": supported_cited,
            "claims_supported_by_any_result": supported_any,
            "claims_token_recall_ge_08": token_supported_cited,
            "cited_ids": cited_ids,
            "legal_ids": len(legal_ids),
            "illegal_ids": illegal_ids,
            "cited_content_aligned_with_body": len(aligned_ids),
            "has_sources_suffix": bool(cited_ids),
        })

    answered = [record for record in answer_records if not record["refused"]]
    claims_total = len(claim_records)
    claims_supported_cited = sum(1 for record in claim_records if record["supported_by_cited"])
    claims_supported_any = sum(1 for record in claim_records if record["supported_by_any_result"])
    claims_token = sum(1 for record in claim_records if record["cited_token_recall"] >= 0.8)
    legal_total = sum(record["legal_ids"] for record in answer_records)
    illegal_total = sum(len(record["illegal_ids"]) for record in answer_records)
    cited_total = sum(len(record["cited_ids"]) for record in answer_records)
    aligned_total = sum(record["cited_content_aligned_with_body"] for record in answer_records)
    summary = {
        "top_k": top_k,
        "queries": len(answer_records),
        "answers_evaluated": len(answered),
        "refused": len(answer_records) - len(answered),
        "skipped_negatives": skipped_negatives,
        "answers_with_sources_suffix": sum(1 for record in answered if record["has_sources_suffix"]),
        "answers_missing_sources_suffix": sum(1 for record in answered if not record["has_sources_suffix"]),
        "claims_total": claims_total,
        "claims_supported_by_cited_chunk": claims_supported_cited,
        "claims_supported_by_any_result": claims_supported_any,
        "claims_token_recall_ge_08": claims_token,
        "faithfulness_substring": round(claims_supported_cited / claims_total, 4) if claims_total else None,
        "faithfulness_substring_any_result": round(claims_supported_any / claims_total, 4) if claims_total else None,
        "faithfulness_token_overlap_proxy": round(claims_token / claims_total, 4) if claims_total else None,
        "citation_ids_total": cited_total,
        "citation_ids_legal": legal_total,
        "citation_ids_illegal": illegal_total,
        "citation_id_accuracy": round(legal_total / cited_total, 4) if cited_total else None,
        "cited_content_aligned": aligned_total,
        "citation_content_alignment": round(aligned_total / legal_total, 4) if legal_total else None,
    }
    return {"summary": summary, "answers": answer_records, "claims": claim_records[:200]}


def _nli_judge_status() -> Dict[str, Any]:
    """Report whether an LLM/NLI judge could run in this environment."""
    reasons = []
    try:
        from services import get_llm_service  # noqa: F401
        from services.llm_service import get_llm_service as _get_llm
        llm = _get_llm() if callable(_get_llm) else None
        llm_ok = bool(llm and getattr(llm, "is_available", lambda: False)())
    except Exception:
        llm_ok = False
    if not llm_ok:
        reasons.append("no LLM available (OPENAI_API_KEY / GOOGLE_API_KEY not configured)")
    try:
        import importlib.util
        has_ragas = importlib.util.find_spec("ragas") is not None
    except Exception:
        has_ragas = False
    if not has_ragas:
        reasons.append("ragas not installed")
    try:
        import importlib.util
        has_transformers = importlib.util.find_spec("transformers") is not None and importlib.util.find_spec("torch") is not None
    except Exception:
        has_transformers = False
    if not has_transformers:
        reasons.append("transformers/torch not installed (no local NLI model)")
    return {
        "status": "SKIP" if reasons else "AVAILABLE",
        "reasons": reasons,
        "note": "Faithfulness reported here is deterministic substring/token-overlap against cited chunks; RAGAS-style LLM/NLI entailment judge did not run.",
    }


def run_faithfulness_eval(
    query_path: Path = DEFAULT_QUERIES,
    *,
    manifest_path: Path = DEFAULT_MANIFEST,
    eval_dir: Path = EVAL_DIR,
    db_path: Optional[Path] = None,
    top_k: int = 5,
    generation: str = "extractive",
    include_negatives: bool = True,
    answerability: Optional[bool] = None,
) -> Dict[str, Any]:
    from services import database_service as database_module
    from services.retrieval_pipeline_service import RetrievalPipelineService

    with offline_environment():
        if generation == "llm":
            os.environ["RAG_GENERATION_DEFAULT_ENABLED"] = "true"
        temp_dir = Path(tempfile.mkdtemp(prefix="rag_faithfulness_eval_"))
        previous_db_service = database_module._db_service
        try:
            if db_path is not None:
                from eval.run_refusal_eval import _copy_sqlite_db
                target = temp_dir / "corpus_copy.db"
                _copy_sqlite_db(db_path, target)
                db = database_module.DatabaseService(db_path=str(target))
                fixture_provenance: Dict[str, Any] = {"source": "db_path_copy", "source_db": str(db_path)}
            else:
                db = database_module.DatabaseService(db_path=str(temp_dir / "faithfulness_fixture.db"))
                fixture_provenance = {"source": "manifest+ragas_contexts", **build_fixture(db, manifest_path, eval_dir)}
            database_module._db_service = db
            fixtures_documents = db.list_ready_documents_for_retrieval()
            fixture_provenance.update({
                "ready_documents": len(fixtures_documents),
                "retrievable_chunks_in_db": sum(
                    1 for chunk in db.get_chunks_by_documents([document["id"] for document in fixtures_documents])
                    if chunk.get("chunk_type") != "parent"
                ),
            })

            options: Dict[str, Any] = {"generate_answer": generation == "llm"}
            if answerability is not None:
                options["answerability"] = bool(answerability)
            queries = _load_queries(query_path)
            pipeline = RetrievalPipelineService()
            started = time.perf_counter()
            report = evaluate_answers(
                queries, pipeline, top_k=top_k, options=options, include_negatives=include_negatives,
            )
            report["summary"]["elapsed_seconds"] = round(time.perf_counter() - started, 2)
            report["summary"]["generation"] = generation
            report["summary"]["answerability_option"] = answerability
            llm_available = generation == "llm"
            if generation == "llm":
                try:
                    from services.llm_service import get_llm_service
                    llm = get_llm_service()
                    llm_available = bool(llm and llm.is_available())
                except Exception:
                    llm_available = False
            report["nli_judge"] = _nli_judge_status()
            report["generation_backend"] = {
                "mode": generation,
                "llm_available": llm_available,
            }
            report["environment"] = {
                "db_backend": os.getenv("DB_BACKEND"),
                "embedding_provider": os.getenv("DOCUMENT_EMBEDDING_PROVIDER"),
                "vector_store": os.getenv("DOCUMENT_VECTOR_STORE"),
                "generation_default_enabled": os.getenv("RAG_GENERATION_DEFAULT_ENABLED"),
                "answerability_default": os.getenv("RAG_ANSWERABILITY_DEFAULT_ENABLED", "true"),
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
    parser.add_argument("--ragas-dir", type=Path, default=EVAL_DIR)
    parser.add_argument("--db-path", type=Path, default=None)
    parser.add_argument("--top-k", type=int, default=5)
    parser.add_argument("--generation", choices=["extractive", "llm"], default="extractive",
                        help="extractive: default pipeline answer (top-3 chunk text); llm: enable generate_answer (needs a configured LLM)")
    parser.add_argument("--skip-negatives", action="store_true", help="Do not run the 5 negative queries")
    parser.add_argument("--no-answerability", action="store_true", help="Disable the answerability gate to see answers for negatives too")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args()

    report = run_faithfulness_eval(
        args.queries, manifest_path=args.manifest, eval_dir=args.ragas_dir, db_path=args.db_path,
        top_k=args.top_k, generation=args.generation, include_negatives=not args.skip_negatives,
        answerability=False if args.no_answerability else None,
    )
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report["summary"], ensure_ascii=False))
    print(json.dumps(report["nli_judge"], ensure_ascii=False))
    print(args.output)


if __name__ == "__main__":
    main()
