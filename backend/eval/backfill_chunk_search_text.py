"""Backfill retrieval-friendly search_text for existing table/image chunks."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any, Dict, List

from dotenv import load_dotenv

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))
load_dotenv(BACKEND_DIR / ".env")

from services.database_service import get_db_service
from services.document_embedding_service import get_document_embedding_service
from services.file_parser_service import get_file_parser, init_file_parser

DEFAULT_DB = BACKEND_DIR / "data" / "banana_blog.db"


def _parse_heading_path(raw: Any) -> List[str]:
    if isinstance(raw, list):
        return [str(item) for item in raw]
    if isinstance(raw, str) and raw.strip():
        try:
            value = json.loads(raw)
            if isinstance(value, list):
                return [str(item) for item in value]
        except Exception:
            return [raw]
    return []


def _ensure_schema() -> None:
    get_db_service()


def backfill(db_path: Path = DEFAULT_DB) -> Dict[str, int]:
    _ensure_schema()

    os.environ.setdefault("DOCUMENT_EMBEDDING_PROVIDER", "local_hash")
    os.environ.setdefault("DOCUMENT_VECTOR_STORE", "sqlite")

    parser = get_file_parser() or init_file_parser(mineru_token="")
    embedding_service = get_document_embedding_service()

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            """
            SELECT id, chunk_type, title, content, heading_path
            FROM knowledge_chunks
            WHERE chunk_type IN ('table', 'image')
            """
        ).fetchall()

        updated = 0
        skipped = 0
        for row in rows:
            chunk = dict(row)
            chunk_type = chunk.get("chunk_type")
            title = chunk.get("title") or ""
            content = chunk.get("content") or ""
            heading_path = _parse_heading_path(chunk.get("heading_path"))

            if chunk_type == "table":
                search_text = parser._build_table_search_text(
                    title=title,
                    content=content,
                    heading_path=heading_path,
                )
            elif chunk_type == "image":
                search_text = parser._build_image_search_text(
                    title=title,
                    heading_path=heading_path,
                    alt_text=_extract_labeled_value(content, "Alt text"),
                    caption=_extract_labeled_value(content, "Caption"),
                    ocr_text=_extract_labeled_value(content, "OCR"),
                )
            else:
                skipped += 1
                continue

            enriched = embedding_service.enrich_chunks([
                {
                    "chunk_type": chunk_type,
                    "title": title,
                    "content": content,
                    "heading_path": heading_path,
                    "search_text": search_text,
                }
            ])[0]
            conn.execute(
                """
                UPDATE knowledge_chunks
                SET search_text = ?,
                    embedding = ?,
                    embedding_model = ?,
                    embedding_dim = ?
                WHERE id = ?
                """,
                (
                    search_text,
                    enriched.get("embedding"),
                    enriched.get("embedding_model"),
                    enriched.get("embedding_dim"),
                    chunk["id"],
                ),
            )
            updated += 1
        conn.commit()
    finally:
        conn.close()

    return {"updated": updated, "skipped": skipped}


def _extract_labeled_value(content: str, label: str) -> str:
    prefix = f"{label}:"
    values = []
    for line in (content or "").splitlines():
        if line.startswith(prefix):
            values.append(line[len(prefix):].strip())
    return "\n".join(values)


def main() -> None:
    result = backfill()
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
