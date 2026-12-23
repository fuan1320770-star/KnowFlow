"""Smoke-test the configured document embedding provider.

This script is intentionally tiny: it loads backend/.env, embeds one short
Chinese sentence, and prints provider/model/vector dimension without exposing
API keys. Use it after changing DOCUMENT_EMBEDDING_MODEL.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from dotenv import load_dotenv

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))
load_dotenv(BACKEND_DIR / ".env")

from services.document_embedding_service import get_document_embedding_service


def main() -> None:
    service = get_document_embedding_service()
    vector = service.embed_texts(["用于验证 RAG 文档检索的中文 embedding smoke test。"])[0]
    non_zero = sum(1 for value in vector if value)
    print(json.dumps({
        "provider": service.provider,
        "model": service.model_name,
        "dimension": len(vector),
        "non_zero": non_zero,
    }, ensure_ascii=False))


if __name__ == "__main__":
    main()
