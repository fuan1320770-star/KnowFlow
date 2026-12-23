"""Export a human-readable report for retrieval miss cases.

The JSON benchmark result is precise but hard to inspect manually. This script
hydrates failed queries with gold chunks and returned chunks from SQLite, then
writes a Markdown report that can be opened directly in the editor.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, List

BACKEND_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_DIR.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

DEFAULT_DB = BACKEND_DIR / "data" / "banana_blog.db"
DEFAULT_RESULTS = Path(__file__).with_name("gold_retrieval_eval_results.json")
DEFAULT_QUERIES = Path(__file__).with_name("gold_queries_aligned.jsonl")
DEFAULT_OUTPUT = Path(__file__).with_name("retrieval_miss_report.md")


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


def _load_chunks(db_path: Path, chunk_ids: Iterable[str]) -> Dict[str, Dict[str, Any]]:
    ids = [chunk_id for chunk_id in dict.fromkeys(chunk_ids) if chunk_id]
    if not ids:
        return {}

    placeholders = ",".join("?" for _ in ids)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            f"""
            SELECT id, document_id, chunk_index, chunk_type, parent_id,
                   heading_path, title, content
            FROM knowledge_chunks
            WHERE id IN ({placeholders})
            """,
            ids,
        ).fetchall()
    finally:
        conn.close()
    return {row["id"]: dict(row) for row in rows}


def _preview(text: str | None, limit: int = 420) -> str:
    value = " ".join((text or "").split())
    if len(value) <= limit:
        return value
    return value[:limit].rstrip() + "..."


def _chunk_block(chunk_id: str, chunks: Dict[str, Dict[str, Any]]) -> str:
    chunk = chunks.get(chunk_id)
    if not chunk:
        return f"- `{chunk_id}`：数据库中未找到"
    title = chunk.get("title") or "(无标题)"
    content = _preview(chunk.get("content"))
    return (
        f"- `{chunk_id}` | doc=`{chunk.get('document_id')}` | "
        f"type=`{chunk.get('chunk_type')}` | title={title}\n"
        f"  - 内容预览：{content}"
    )


def export_report(
    results_path: Path,
    queries_path: Path,
    db_path: Path,
    output_path: Path,
    limit: int,
) -> int:
    result_data = _load_json(results_path)
    query_by_id = _load_jsonl(queries_path)
    misses = [
        item
        for item in result_data.get("results", [])
        if not item.get("negative_case") and not item.get("chunk_hit")
    ]
    if limit > 0:
        misses = misses[:limit]

    all_chunk_ids: List[str] = []
    for miss in misses:
        query = query_by_id.get(miss["id"], {})
        all_chunk_ids.extend(query.get("relevant_chunk_ids", []))
        all_chunk_ids.extend(miss.get("top_chunks", []))
    chunks = _load_chunks(db_path, all_chunk_ids)

    summary = result_data.get("summary", {})
    lines = [
        "# RAG 检索未命中分析报告",
        "",
        "## 评测摘要",
        "",
        f"- Queries：{summary.get('queries')}",
        f"- Positive queries：{summary.get('positive_queries')}",
        f"- Documents：{summary.get('documents')}",
        f"- Chunks：{summary.get('chunks')}",
        f"- Document Hit@5：{summary.get('document_hit@5')}",
        f"- Chunk Hit@5：{summary.get('chunk_hit@5')}",
        f"- MRR：{summary.get('mrr')}",
        "",
        "## 未命中样本",
        "",
    ]

    for idx, miss in enumerate(misses, 1):
        query = query_by_id.get(miss["id"], {})
        lines.extend(
            [
                f"### {idx}. {miss['id']} / {miss.get('category')}",
                "",
                f"Query：{query.get('query', '')}",
                "",
                f"Expected：{_preview(query.get('expected_answer'), 260)}",
                "",
                f"Document hit：`{miss.get('document_hit')}`",
                "",
                "Gold chunks：",
                "",
            ]
        )
        lines.extend(_chunk_block(chunk_id, chunks) for chunk_id in query.get("relevant_chunk_ids", []))
        lines.extend(["", "Returned top chunks：", ""])
        lines.extend(_chunk_block(chunk_id, chunks) for chunk_id in miss.get("top_chunks", []))
        lines.append("")

    output_path.write_text("\n".join(lines), encoding="utf-8")
    return len(misses)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results", type=Path, default=DEFAULT_RESULTS)
    parser.add_argument("--queries", type=Path, default=DEFAULT_QUERIES)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--limit", type=int, default=0, help="0 means export all misses")
    args = parser.parse_args()

    count = export_report(args.results, args.queries, args.db, args.output, args.limit)
    print(json.dumps({"misses": count, "output": str(args.output)}, ensure_ascii=False))


if __name__ == "__main__":
    main()
