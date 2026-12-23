"""Summarize failed retrieval cases from an ablation JSON report without model calls."""
from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path


def analyze(report: dict, variant_name: str) -> dict:
    variant = next((item for item in report.get("variants", []) if item.get("name") == variant_name), None)
    if not variant:
        raise ValueError(f"variant not found: {variant_name}")
    failures = [item for item in variant.get("results", []) if not item.get("negative_case") and not item.get("chunk_hit")]
    categories = Counter(item.get("category", "unknown") for item in failures)
    return {"run_id": report.get("run_id"), "variant": variant_name, "queries": variant.get("summary", {}).get("queries"), "failure_count": len(failures), "failure_rate": round(len(failures) / max(1, variant.get("summary", {}).get("positive_queries", 0)), 4), "by_category": dict(sorted(categories.items())), "samples": [{"id": item.get("id"), "category": item.get("category"), "query": item.get("retrieval_query"), "expected_document_ids": item.get("expected_document_ids", []), "expected_terms": item.get("expected_terms", []), "expected_chunks": item.get("expected_chunk_ids", item.get("relevant_chunk_ids", [])), "returned_chunks": item.get("top_chunks", [])} for item in failures[:20]]}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    parser.add_argument("--variant", default="bm25_vector_rrf")
    parser.add_argument("--output", type=Path, default=None)
    args = parser.parse_args()
    summary = analyze(json.loads(args.report.read_text(encoding="utf-8")), args.variant)
    output = args.output or args.report.with_name(f"{args.variant}_failure_analysis.json")
    output.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(output)


if __name__ == "__main__":
    main()
