"""PDF 解析兜底测试：未配置 MinerU Token 时本地 pypdf 提取，以及失败文档重新解析接口。"""
from __future__ import annotations

import time
from pathlib import Path

import pytest


def _minimal_pdf(text: str = "Fault detection of lithium-ion battery packs") -> bytes:
    objs = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
        None,
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET"
    objs[3] = f"<< /Length {len(stream)} >>\nstream\n{stream}\nendstream"
    out = "%PDF-1.4\n"
    offsets = []
    for i, body in enumerate(objs, start=1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n{body}\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n"
    for off in offsets:
        out += f"{off:010d} 00000 n \n"
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n"
    return out.encode("latin-1")


def test_pdf_uses_local_pypdf_when_mineru_token_missing(tmp_path):
    from services.file_parser_service import FileParserService

    pdf_path = tmp_path / "sample.pdf"
    pdf_path.write_bytes(_minimal_pdf("Lithium battery fault detection"))
    parser = FileParserService(mineru_token="")
    result = parser.parse_file(str(pdf_path), "sample.pdf")
    assert result["success"] is True
    assert result["parser_metadata"]["parser"] == "pypdf"
    assert "Lithium battery fault detection" in result["markdown"]
    assert result["mineru_folder"] is None


def test_pdf_falls_back_to_local_when_mineru_fails(tmp_path, monkeypatch):
    from services.file_parser_service import FileParserService

    pdf_path = tmp_path / "sample.pdf"
    pdf_path.write_bytes(_minimal_pdf("Fallback extraction covers the whole page text"))
    parser = FileParserService(mineru_token="fake-token")
    monkeypatch.setattr(parser, "_parse_with_mineru", lambda *a, **k: {"success": False, "error": "401 Unauthorized"})
    result = parser.parse_file(str(pdf_path), "sample.pdf")
    assert result["success"] is True
    assert result["parser_metadata"]["parser"] == "pypdf"
    assert "Fallback extraction covers" in result["markdown"]


def test_pdf_error_surfaces_mineru_error_when_both_fail(tmp_path, monkeypatch):
    from services.file_parser_service import FileParserService

    # 空字节 PDF 无法被 pypdf 解析，应保留 MinerU 的错误信息
    pdf_path = tmp_path / "broken.pdf"
    pdf_path.write_bytes(b"not a real pdf file at all")
    parser = FileParserService(mineru_token="fake-token")
    monkeypatch.setattr(parser, "_parse_with_mineru", lambda *a, **k: {"success": False, "error": "网络请求失败: 401"})
    result = parser.parse_file(str(pdf_path), "broken.pdf")
    assert result["success"] is False
    assert "401" in result["error"]


@pytest.fixture
def kb_client(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_BACKEND", "sqlite")
    monkeypatch.setenv("USER_TOKEN_SECRET", "test-secret-key")
    monkeypatch.setenv("DOCUMENT_EMBEDDING_PROVIDER", "local_hash")
    monkeypatch.setenv("DOCUMENT_VECTOR_STORE", "sqlite")
    monkeypatch.setenv("RAG_QUERY_REWRITE_ENABLED", "false")
    monkeypatch.setenv("RAG_GENERATION_DEFAULT_ENABLED", "false")
    monkeypatch.setenv("KB_OBJECT_STORAGE_DIR", str(tmp_path / "kb_objects"))
    monkeypatch.setenv("KB_STORAGE_BACKEND", "local")
    monkeypatch.delenv("OSS_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("OSS_ACCESS_KEY_SECRET", raising=False)
    monkeypatch.delenv("OSS_BUCKET_NAME", raising=False)

    import services.document_embedding_service as embedding_module
    import services.document_vector_store_service as vector_module
    import services.kb_object_storage as storage_module

    embedding_module._document_embedding_service = None
    vector_module._document_vector_store_service = None
    storage_module.reset_kb_object_store()

    from api import create_app
    from services.database_service import DatabaseService
    from services.file_parser_service import get_file_parser

    db = DatabaseService(db_path=str(tmp_path / "pdf_retry.db"))
    app = create_app({"TESTING": True})
    monkeypatch.setattr("services.database_service._db_service", db)
    app.config["UPLOAD_FOLDER"] = str(tmp_path / "uploads")
    parser = get_file_parser()
    assert parser is not None, "create_app should always initialize the parser"
    yield app.test_client(), db
    storage_module.reset_kb_object_store()


def test_reparse_failed_pdf_document_recovers(kb_client):
    client, db = kb_client
    headers = {"X-Tenant-Id": "default", "X-User-Id": "alice"}
    res = client.post(
        "/api/knowledge-base/documents",
        headers=headers,
        data={"file": (__import__("io").BytesIO(_minimal_pdf("Recoverable PDF content")), "paper.pdf"), "visibility": "tenant"},
        content_type="multipart/form-data",
    )
    assert res.status_code == 202
    doc_id = res.get_json()["document_id"]

    deadline = time.time() + 30
    record = None
    while time.time() < deadline:
        record = db.get_document(doc_id, bypass_owner_check=True)
        if record and record.get("status") in ("ready", "error") and record.get("ai_overview"):
            break
        time.sleep(0.2)
    assert record["status"] == "ready", record.get("error_message")
    assert "Recoverable PDF content" in (record.get("markdown_content") or "")

    # 模拟一个因 MinerU 401 失败的历史文档，再调用 reparse 重新从对象存储读取并解析
    payload = record["file_path"]
    db.update_document_status(doc_id, "error", "网络请求失败: 401 Client Error: Unauthorized")
    db.save_chunks(doc_id, [])
    retry = client.post(f"/api/knowledge-base/documents/{doc_id}/reparse", headers=headers)
    assert retry.status_code == 202
    assert retry.get_json()["status"] == "pending"

    deadline = time.time() + 30
    record = None
    while time.time() < deadline:
        record = db.get_document(doc_id, bypass_owner_check=True)
        if record and record.get("status") == "ready" and db.get_chunks_by_document(doc_id):
            break
        time.sleep(0.2)
    assert record["status"] == "ready", record.get("error_message")
    assert record.get("error_message") in (None, "")
    assert record["file_path"] == payload
    assert client.post(f"/api/knowledge-base/documents/{doc_id}/reparse", headers={"X-Tenant-Id": "other", "X-User-Id": "bob"}).status_code == 403


def test_page_marker_markdown_builds_bucketed_overview():
    from services.kb_overview_service import build_overview

    md = "# Paper Title\n\n## 第 1 页\n\nHeader line repeated on every page of the paper.\nThe first page introduces the battery fault detection problem clearly.\n\n## 第 2 页\n\nHeader line repeated on every page of the paper.\nThe second page describes the graph-based autoencoder method in detail.\n"
    overview = build_overview(md, "paper.pdf")
    titles = [section["title"] for section in overview["sections"]]
    assert titles == ["第 1 页", "第 2 页"]
    joined = " ".join(p for s in overview["sections"] for p in s["points"])
    assert "Header line repeated" not in joined
    assert "battery fault detection" in joined

