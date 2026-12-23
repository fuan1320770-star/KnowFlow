"""Run reproducible retrieval ablations and write JSON plus Markdown reports."""
from __future__ import annotations

import argparse
import json
import os
from datetime import datetime, timezone
from pathlib import Path

from run_gold_retrieval_eval import DEFAULT_QUERIES, run_eval


VARIANTS = (
    ("vector_only", {"rrf_weights": {"vector": 1.0, "bm25": 0.0}, "use_cross_encoder": False}),
    ("bm25_only", {"rrf_weights": {"vector": 0.0, "bm25": 1.0}, "use_cross_encoder": False}),
    ("bm25_vector_rrf", {"rrf_weights": {"vector": 1.0, "bm25": 1.4}, "use_cross_encoder": False}),
    ("rrf_cross_encoder", {"rrf_weights": {"vector": 1.0, "bm25": 1.4}, "use_cross_encoder": True}),
    ("rrf_cross_encoder_parent_child", {"rrf_weights": {"vector": 1.0, "bm25": 1.4}, "use_cross_encoder": True, "parent_child_context": True}),
    ("multimodal_enabled", {"rrf_weights": {"vector": 1.0, "bm25": 1.4}, "use_cross_encoder": True, "parent_child_context": True, "multimodal_enabled": True}),
)


def _markdown(report: dict, top_k: int) -> str:
    lines = ["# Hybrid RAG Ablation Report", "", f"Queries: {report['query_path']}", "", f"| Variant | Recall@{top_k} | MRR | nDCG@{top_k} | Context Precision | Context Recall | No-answer Accuracy |", "| --- | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for item in report["variants"]:
        summary = item["summary"]
        lines.append(f"| {item['name']} | {summary.get(f'chunk_recall@{top_k}', 0):.4f} | {summary.get('mrr', 0):.4f} | {summary.get(f'ndcg@{top_k}', 0):.4f} | {summary.get('context_precision', 0):.4f} | {summary.get('context_recall', 0):.4f} | {summary.get('no_answer_label_accuracy')} |")
    lines.extend(["", "## Failure Cases", ""])
    for item in report["variants"]:
        misses = [result for result in item["results"] if not result["negative_case"] and not result["chunk_hit"]][:5]
        lines.append(f"### {item['name']}")
        lines.extend([f"- {miss['id']}: {miss['category']}" for miss in misses] or ["- No sampled misses."])
        lines.append("")
    return "\n".join(lines)


def main() -> None:
    # Offline ablations must not inherit an online embedding model or a stale
    # Chroma collection with a different vector dimension from .env.
    os.environ["DOCUMENT_EMBEDDING_PROVIDER"] = "local_hash"
    os.environ["DOCUMENT_VECTOR_STORE"] = "sqlite"
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--queries", type=Path, default=DEFAULT_QUERIES)
    parser.add_argument("--top-k", type=int, default=10)
    parser.add_argument("--candidate-k", type=int, default=30)
    parser.add_argument("--output-dir", type=Path, default=Path(__file__).parent / "reports")
    parser.add_argument("--limit", type=int, default=None, help="Run only the first N gold queries for a smoke report")
    parser.add_argument("--enable-cross-encoder", action="store_true", help="Use the configured local Cross-Encoder model when it is already available")
    args = parser.parse_args()
    if not args.enable_cross_encoder:
        os.environ["CROSS_ENCODER_RERANK_ENABLED"] = "false"
    variants = []
    for name, config in VARIANTS:
        requested_rerank = config["use_cross_encoder"]
        result = run_eval(
            args.queries,
            args.top_k,
            requested_rerank and args.enable_cross_encoder,
            args.candidate_k,
            rrf_weights=config["rrf_weights"],
            limit=args.limit,
            parent_child_context=config.get("parent_child_context", False),
            multimodal_enabled=config.get("multimodal_enabled", False),
        )
        variants.append({
            "name": name,
            "cross_encoder_requested": requested_rerank,
            "cross_encoder_enabled": requested_rerank and args.enable_cross_encoder,
            **result,
        })
    generated_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    report = {"run_id": run_id, "generated_at": generated_at, "query_path": str(args.queries), "top_k": args.top_k, "variants": variants, "cross_encoder_enabled": args.enable_cross_encoder}
    args.output_dir.mkdir(parents=True, exist_ok=True)
    (args.output_dir / "ablation_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    (args.output_dir / "ablation_report.md").write_text(_markdown(report, args.top_k), encoding="utf-8")
    history_dir = args.output_dir / "history"
    history_dir.mkdir(exist_ok=True)
    (history_dir / f"{run_id}.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    (history_dir / f"{run_id}.md").write_text(_markdown(report, args.top_k), encoding="utf-8")
    print(args.output_dir / "ablation_report.json")
    print(args.output_dir / "ablation_report.md")


if __name__ == "__main__":
    main()
