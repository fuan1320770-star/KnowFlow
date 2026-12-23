"""Re-embed existing documents and chunks with the current .env configuration.

Use this after changing DOCUMENT_EMBEDDING_MODEL or DOCUMENT_EMBEDDING_DIMENSIONS.
It updates SQLite embeddings first, then attempts to upsert Chroma indexes when
DOCUMENT_VECTOR_STORE=chroma and chromadb is installed.
"""

from __future__ import annotations

import argparse
import json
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
from services.document_vector_store_service import get_document_vector_store_service

DEFAULT_DB = BACKEND_DIR / "data" / "banana_blog.db"


def _connect(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


def _load_ready_documents(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    return [
        dict(row)
        for row in conn.execute("SELECT * FROM documents WHERE status = 'ready' ORDER BY created_at")
    ]


def _load_chunks(conn: sqlite3.Connection, doc_ids: List[str]) -> List[Dict[str, Any]]:
    if not doc_ids:
        return []
    placeholders = ",".join("?" for _ in doc_ids)
    return [
        dict(row)
        for row in conn.execute(
            f"""
            SELECT *
            FROM knowledge_chunks
            WHERE document_id IN ({placeholders})
            ORDER BY document_id, chunk_index
            """,
            doc_ids,
        )
    ]


def reembed(db_path: Path = DEFAULT_DB, *, upsert_chroma: bool = True) -> Dict[str, Any]:
    get_db_service()
    embedding_service = get_document_embedding_service()
    vector_store = get_document_vector_store_service()

    conn = _connect(db_path)
    try:
        documents = _load_ready_documents(conn)
        chunks = _load_chunks(conn, [doc["id"] for doc in documents])

        enriched_chunks = embedding_service.enrich_chunks(chunks)
        updated_chunks = 0
        for chunk in enriched_chunks:
            if chunk.get("chunk_type") == "parent":
                continue
            conn.execute(
                """
                UPDATE knowledge_chunks
                SET embedding = ?,
                    embedding_model = ?,
                    embedding_dim = ?
                WHERE id = ?
                """,
                (
                    chunk.get("embedding"),
                    chunk.get("embedding_model"),
                    chunk.get("embedding_dim"),
                    chunk.get("id"),
                ),
            )
            updated_chunks += 1

        enriched_documents = []
        for document in documents:
            enriched_document = embedding_service.enrich_document(document)
            conn.execute(
                """
                UPDATE documents
                SET embedding = ?,
                    embedding_model = ?,
                    embedding_dim = ?
                WHERE id = ?
                """,
                (
                    enriched_document.get("embedding"),
                    enriched_document.get("embedding_model"),
                    enriched_document.get("embedding_dim"),
                    enriched_document.get("id"),
                ),
            )
            enriched_documents.append(enriched_document)
        conn.commit()
    finally:
        conn.close()

    chroma_chunks = False
    chroma_documents = False
    if upsert_chroma:
        # Reload rows so upsert uses the exact persisted state.
        conn = _connect(db_path)
        try:
            persisted_documents = _load_ready_documents(conn)
            persisted_chunks = _load_chunks(conn, [doc["id"] for doc in persisted_documents])
        finally:
            conn.close()
        chroma_chunks = vector_store.upsert_chunks(persisted_chunks)
        chroma_documents = vector_store.upsert_documents(persisted_documents)

    return {
        "provider": embedding_service.provider,
        "model": embedding_service.model_name,
        "documents": len(documents),
        "chunks": updated_chunks,
        "chroma_chunks": chroma_chunks,
        "chroma_documents": chroma_documents,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--no-chroma", action="store_true", help="Only update SQLite embeddings")
    args = parser.parse_args()

    result = reembed(args.db, upsert_chroma=not args.no_chroma)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
