"""Evaluate the local RAG retrieval outputs with RAGAS.

This script converts the existing gold retrieval benchmark files into a RAGAS
dataset. By default it uses ID-based context precision/recall, which is the
best fit for this project because the gold set already contains chunk ids.

Examples:

    python backend/eval/run_ragas_eval.py --mode id
    python backend/eval/run_ragas_eval.py --mode nonllm

LLM metrics such as faithfulness can be added later once the pipeline stores
real generated answers for each query. Do not use `expected_answer` as the
generated answer when reporting faithfulness; that would evaluate the gold
answer rather than the system output.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import types
from pathlib import Path
from typing import Any, Dict, Iterable, List

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

DEFAULT_DB = BACKEND_DIR / "data" / "banana_blog.db"
DEFAULT_QUERIES = Path(__file__).with_name("gold_queries_aligned.jsonl")
DEFAULT_RESULTS = Path(__file__).with_name("gold_retrieval_eval_results.json")
DEFAULT_OUTPUT = Path(__file__).with_name("ragas_eval_results.json")


def _install_ragas_langchain_compat_shim() -> None:
    """Patch optional legacy LangChain imports used by some RAGAS releases.

    RAGAS 0.4.x imports ``langchain_community.chat_models.vertexai.ChatVertexAI``
    at module import time. Newer ``langchain-community`` releases removed that
    legacy module path in favor of provider-specific packages. The ID-based
    metrics used by this script do not need VertexAI at all, but the eager import
    still breaks evaluation. A tiny placeholder keeps import-time compatibility
    without changing site-packages or the application runtime.
    """

    try:
        import importlib.util

        if importlib.util.find_spec("langchain_community.chat_models.vertexai"):
            return
    except Exception:
        pass

    module_name = "langchain_community.chat_models.vertexai"
    if module_name in sys.modules:
        return

    class ChatVertexAI:  # pragma: no cover - compatibility placeholder only
        pass

    module = types.ModuleType(module_name)
    module.ChatVertexAI = ChatVertexAI
    sys.modules[module_name] = module


def _require_ragas() -> None:
    _install_ragas_langchain_compat_shim()
    try:
        import ragas  # noqa: F401
    except ImportError as exc:
        raise SystemExit(
            "RAGAS is not installed in the current Python environment.\n"
            "Install dependencies first:\n"
            "  .\\.venv\\Scripts\\python.exe -m pip install ragas datasets rapidfuzz\n"
            "or reinstall backend requirements:\n"
            "  .\\.venv\\Scripts\\python.exe -m pip install -r backend\\requirements.txt"
        ) from exc


def _load_json(path: Path) -> Dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _load_jsonl(path: Path) -> Dict[str, Dict[str, Any]]:
    rows: Dict[str, Dict[str, Any]] = {}
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        if not line.strip():
            continue
        item = json.loads(line)
        rows[item["id"]] = item
    return rows


def _load_chunk_texts(db_path: Path, chunk_ids: Iterable[str]) -> Dict[str, str]:
    ids = [chunk_id for chunk_id in dict.fromkeys(chunk_ids) if chunk_id]
    if not ids:
        return {}

    placeholders = ",".join("?" for _ in ids)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            f"""
            SELECT id, document_id, chunk_type, title, heading_path, content
            FROM knowledge_chunks
            WHERE id IN ({placeholders})
            """,
            ids,
        ).fetchall()
    finally:
        conn.close()

    chunk_texts: Dict[str, str] = {}
    for row in rows:
        title = row["title"] or ""
        heading_path = row["heading_path"] or ""
        content = row["content"] or ""
        prefix = f"doc_id={row['document_id']} type={row['chunk_type']}"
        chunk_texts[row["id"]] = "\n".join(
            part for part in [prefix, heading_path, title, content] if part
        )
    return chunk_texts


def build_ragas_rows(
    queries_path: Path,
    results_path: Path,
    db_path: Path,
    top_k: int,
) -> List[Dict[str, Any]]:
    query_by_id = _load_jsonl(queries_path)
    results = _load_json(results_path).get("results", [])

    all_chunk_ids: List[str] = []
    for result in results:
        query = query_by_id.get(result["id"], {})
        all_chunk_ids.extend(result.get("top_chunks", [])[:top_k])
        all_chunk_ids.extend(query.get("relevant_chunk_ids", []))
    chunk_texts = _load_chunk_texts(db_path, all_chunk_ids)

    rows: List[Dict[str, Any]] = []
    for result in results:
        query = query_by_id.get(result["id"])
        if not query or query.get("negative_case"):
            continue

        retrieved_ids = result.get("top_chunks", [])[:top_k]
        reference_ids = query.get("relevant_chunk_ids", [])

        rows.append(
            {
                "user_input": query.get("query", ""),
                "response": query.get("expected_answer", ""),
                "reference": query.get("expected_answer", ""),
                "retrieved_contexts": [chunk_texts.get(chunk_id, chunk_id) for chunk_id in retrieved_ids],
                "reference_contexts": [chunk_texts.get(chunk_id, chunk_id) for chunk_id in reference_ids],
                "retrieved_context_ids": retrieved_ids,
                "reference_context_ids": reference_ids,
                "question": query.get("query", ""),
                "answer": query.get("expected_answer", ""),
                "contexts": [chunk_texts.get(chunk_id, chunk_id) for chunk_id in retrieved_ids],
                "ground_truth": query.get("expected_answer", ""),
                "sample_id": result["id"],
                "category": result.get("category", query.get("category", "")),
            }
        )
    return rows


def _make_dataset(rows: List[Dict[str, Any]]) -> Any:
    try:
        from ragas import EvaluationDataset

        return EvaluationDataset.from_list(rows)
    except Exception:
        from datasets import Dataset

        return Dataset.from_list(rows)


def _select_metrics(mode: str) -> List[Any]:
    if mode == "id":
        try:
            from ragas.metrics.collections import IDBasedContextPrecision, IDBasedContextRecall
        except ImportError:
            from ragas.metrics import IDBasedContextPrecision, IDBasedContextRecall

        return [IDBasedContextPrecision(), IDBasedContextRecall()]

    if mode == "nonllm":
        from ragas.metrics import NonLLMContextPrecisionWithReference, NonLLMContextRecall

        return [NonLLMContextPrecisionWithReference(), NonLLMContextRecall()]

    if mode == "llm":
        from ragas.metrics import Faithfulness, LLMContextPrecisionWithReference, LLMContextRecall

        return [LLMContextPrecisionWithReference(), LLMContextRecall(), Faithfulness()]

    raise ValueError(f"Unsupported mode: {mode}")


def _result_to_jsonable(result: Any) -> Dict[str, Any]:
    payload: Dict[str, Any] = {}
    try:
        payload["scores"] = dict(result)
    except Exception:
        payload["scores"] = str(result)

    try:
        frame = result.to_pandas()
        payload["rows"] = json.loads(frame.to_json(orient="records", force_ascii=False))
    except Exception:
        payload["rows"] = []
    return payload


def run_ragas_eval(
    queries_path: Path,
    results_path: Path,
    db_path: Path,
    output_path: Path,
    mode: str,
    top_k: int,
) -> Dict[str, Any]:
    _require_ragas()

    from ragas import evaluate

    rows = build_ragas_rows(queries_path, results_path, db_path, top_k)
    dataset = _make_dataset(rows)
    metrics = _select_metrics(mode)

    result = evaluate(dataset, metrics=metrics)
    payload = _result_to_jsonable(result)
    payload["meta"] = {
        "mode": mode,
        "top_k": top_k,
        "samples": len(rows),
        "queries": str(queries_path),
        "results": str(results_path),
    }
    output_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return payload


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--queries", type=Path, default=DEFAULT_QUERIES)
    parser.add_argument("--results", type=Path, default=DEFAULT_RESULTS)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--top-k", type=int, default=5)
    parser.add_argument(
        "--mode",
        choices=["id", "nonllm", "llm"],
        default="id",
        help=(
            "id: no LLM, compares retrieved/reference chunk ids; "
            "nonllm: no LLM, compares retrieved/reference context text; "
            "llm: uses evaluator LLM metrics."
        ),
    )
    args = parser.parse_args()

    payload = run_ragas_eval(
        queries_path=args.queries,
        results_path=args.results,
        db_path=args.db,
        output_path=args.output,
        mode=args.mode,
        top_k=args.top_k,
    )
    print(json.dumps({"meta": payload["meta"], "scores": payload["scores"]}, ensure_ascii=False))
    print(args.output)


if __name__ == "__main__":
    main()
