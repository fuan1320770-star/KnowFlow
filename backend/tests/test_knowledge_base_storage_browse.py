"""知识库对象存储入库、多租户 ACL 浏览、详情/概览/版本/删除接口测试。"""
from __future__ import annotations

import io
import time
from pathlib import Path

import pytest

SYNC_MD = "# 安全云服务项\n\n## 问题与来源\n\n安全云服务覆盖 7 类服务项，包含终端与网络侧防护。\n\n## 服务清单\n\n- 终端安全\n- 网络边界防护\n- 漏洞管理\n"


@pytest.fixture
def kb_env(tmp_path, monkeypatch):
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

    db = DatabaseService(db_path=str(tmp_path / "kb_browse.db"))
    app = create_app({"TESTING": True})
    monkeypatch.setattr("services.database_service._db_service", db)
    app.config["UPLOAD_FOLDER"] = str(tmp_path / "uploads")
    client = app.test_client()
    yield client, db, tmp_path
    storage_module.reset_kb_object_store()


def _wait_ready(db, doc_id, timeout=30.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        record = db.get_document(doc_id, bypass_owner_check=True)
        if record and record.get("status") in ("ready", "error") and (record.get("status") == "error" or record.get("ai_overview")):
            return record
        time.sleep(0.2)
    raise AssertionError(f"document {doc_id} did not finish parsing")


def test_upload_lands_in_object_storage_then_parses(kb_env):
    client, db, tmp_path = kb_env
    res = client.post(
        "/api/knowledge-base/documents",
        headers={"X-Tenant-Id": "tenant_a", "X-User-Id": "alice"},
        data={"file": (io.BytesIO(SYNC_MD.encode("utf-8")), "安全云服务项.md"), "visibility": "restricted", "allowed_role_ids": "security", "category": "安全资料"},
        content_type="multipart/form-data",
    )
    assert res.status_code == 202
    payload = res.get_json()
    doc_id = payload["document_id"]
    assert payload["storage_backend"] == "local"
    assert payload["storage_uri"].startswith("file://")
    # 租户/归属/文档分层 key
    assert "tenant_a" in payload["storage_uri"]
    assert "alice" in payload["storage_uri"]
    assert doc_id in payload["storage_uri"]
    stored_path = Path(payload["storage_uri"][len("file://"):])
    assert stored_path.exists()
    assert stored_path.read_bytes() == SYNC_MD.encode("utf-8")
    assert stored_path.name == "安全云服务项.md"

    record = _wait_ready(db, doc_id)
    assert record["status"] == "ready"
    assert record["storage_uri"] == payload["storage_uri"]
    assert record["storage_backend"] == "local"
    assert record["category"] == "安全资料"
    assert "安全云服务" in (record["markdown_content"] or "")
    assert record["ai_overview"], "overview should be generated after parsing"


def test_catalog_and_acl_filtering_across_tenants_and_roles(kb_env):
    client, db, tmp_path = kb_env
    headers = {"X-Tenant-Id": "tenant_a", "X-User-Id": "alice"}
    res = client.post(
        "/api/knowledge-base/documents",
        headers={**headers, "X-Role-Ids": "security"},
        data={"file": (io.BytesIO(SYNC_MD.encode("utf-8")), "salary.md"), "visibility": "restricted", "allowed_role_ids": "hr"},
        content_type="multipart/form-data",
    )
    doc_id = res.get_json()["document_id"]
    _wait_ready(db, doc_id)

    # 同租户、有 hr 角色可见
    hr_list = client.get("/api/knowledge-base/documents", headers={"X-Tenant-Id": "tenant_a", "X-User-Id": "bob", "X-Role-Ids": "hr"})
    assert doc_id in [d["id"] for d in hr_list.get_json()["documents"]]
    # 同租户、无角色不可见；详情/正文/下载 403
    anon_list = client.get("/api/knowledge-base/documents", headers={"X-Tenant-Id": "tenant_a", "X-User-Id": "bob"})
    assert doc_id not in [d["id"] for d in anon_list.get_json()["documents"]]
    assert client.get(f"/api/knowledge-base/documents/{doc_id}/text", headers={"X-Tenant-Id": "tenant_a", "X-User-Id": "bob"}).status_code == 403
    assert client.get(f"/api/knowledge-base/documents/{doc_id}/download", headers={"X-Tenant-Id": "tenant_a", "X-User-Id": "bob"}).status_code == 403
    # 其他租户不可见，即使带 hr 角色
    other_tenant = client.get("/api/knowledge-base/documents", headers={"X-Tenant-Id": "tenant_b", "X-User-Id": "bob", "X-Role-Ids": "hr"})
    assert doc_id not in [d["id"] for d in other_tenant.get_json()["documents"]]
    assert client.get(f"/api/knowledge-base/documents/{doc_id}", headers={"X-Tenant-Id": "tenant_b", "X-User-Id": "bob", "X-Role-Ids": "hr"}).status_code == 403

    # 有权限时详情返回 AI 概览、结论出处、版本与分块数
    detail = client.get(f"/api/knowledge-base/documents/{doc_id}", headers={"X-Tenant-Id": "tenant_a", "X-User-Id": "bob", "X-Role-Ids": "hr"})
    assert detail.status_code == 200
    body = detail.get_json()
    assert body["chunks_count"] >= 1
    assert body["document"]["filename"] == "salary.md"
    assert body["overview"] and body["overview"].get("sections")
    assert isinstance(body["citations"], list) and len(body["citations"]) >= 1
    assert body["citations"][0]["excerpt"]
    assert body["citations"][0]["paragraph"] >= 1

    # 下载走对象存储回读
    download = client.get(f"/api/knowledge-base/documents/{doc_id}/download", headers={"X-Tenant-Id": "tenant_a", "X-User-Id": "bob", "X-Role-Ids": "hr"})
    assert download.status_code == 200
    assert download.data == SYNC_MD.encode("utf-8")

    # 非所有者不能改可见性；所有者可以改分类
    patch_forbidden = client.patch(f"/api/knowledge-base/documents/{doc_id}", headers={"X-Tenant-Id": "tenant_a", "X-User-Id": "bob", "X-Role-Ids": "hr"}, json={"visibility": "tenant"})
    assert patch_forbidden.status_code == 403
    patch_ok = client.patch(f"/api/knowledge-base/documents/{doc_id}", headers=headers, json={"category": "归档", "visibility": "private"})
    assert patch_ok.status_code == 200
    assert patch_ok.get_json()["document"]["category"] == "归档"
    assert patch_ok.get_json()["document"]["visibility"] == "private"


def test_catalog_shows_pending_and_error_documents(kb_env):
    client, db, tmp_path = kb_env
    db.create_document("doc_pending", "pending.md", str(tmp_path / "p.md"), 10, "md", tenant_id="tenant_a", owner_id="alice", visibility="tenant")
    db.create_document("doc_error", "broken.pdf", str(tmp_path / "b.pdf"), 10, "pdf", tenant_id="tenant_a", owner_id="alice", visibility="tenant")
    db.update_document_status("doc_error", "error", "解析失败")
    listed = client.get("/api/knowledge-base/documents", headers={"X-Tenant-Id": "tenant_a", "X-User-Id": "alice"}).get_json()["documents"]
    by_id = {d["id"]: d for d in listed}
    assert by_id["doc_pending"]["status"] == "pending"
    assert by_id["doc_error"]["status"] == "error"
    assert by_id["doc_error"]["error_message"] == "解析失败"
    # error 文档详情仍可访问，但无分块/概览
    detail = client.get("/api/knowledge-base/documents/doc_error", headers={"X-Tenant-Id": "tenant_a", "X-User-Id": "alice"}).get_json()
    assert detail["document"]["status"] == "error"
    assert detail["chunks_count"] == 0
    assert detail["overview"] is None


def test_edit_content_creates_version_and_regenerate_overview(kb_env):
    client, db, tmp_path = kb_env
    headers = {"X-Tenant-Id": "tenant_a", "X-User-Id": "alice"}
    doc_id = client.post(
        "/api/knowledge-base/documents",
        headers=headers,
        data={"file": (io.BytesIO(SYNC_MD.encode("utf-8")), "handbook.md"), "visibility": "tenant"},
        content_type="multipart/form-data",
    ).get_json()["document_id"]
    _wait_ready(db, doc_id)

    edited = "# 手册\n\n## 新章节\n\n编辑后的内容包含云安全审计要点。\n"
    res = client.put(f"/api/knowledge-base/documents/{doc_id}/content", headers=headers, json={"markdown": edited, "filename": "handbook.md"})
    assert res.status_code == 200
    body = res.get_json()
    assert body["document"]["version"] == 2
    assert "编辑后的内容" in body["markdown"]
    assert any(sec["title"] == "新章节" for sec in body["overview"]["sections"])
    versions = client.get(f"/api/knowledge-base/documents/{doc_id}/versions", headers=headers).get_json()
    assert versions["current_version"] == 2
    assert [v["version"] for v in versions["versions"]] == [1]
    v1 = client.get(f"/api/knowledge-base/documents/{doc_id}/versions/1", headers=headers).get_json()
    assert "安全云服务" in v1["version"]["markdown_content"]

    regenerated = client.post(f"/api/knowledge-base/documents/{doc_id}/overview", headers=headers)
    assert regenerated.status_code == 200
    assert regenerated.get_json()["overview"]["sections"]

    # 删除后对象文件与记录一并清理
    storage_uri = (db.get_document(doc_id, bypass_owner_check=True) or {})["storage_uri"]
    deleted = client.delete(f"/api/knowledge-base/documents/{doc_id}", headers=headers)
    assert deleted.status_code == 200
    assert not Path(storage_uri[len("file://"):]).exists()
    assert client.get(f"/api/knowledge-base/documents/{doc_id}", headers=headers).status_code == 404


def test_connector_path_ingest_also_writes_object_storage(kb_env, monkeypatch):
    client, db, tmp_path = kb_env
    source = tmp_path / "connector_source.md"
    source.write_text(SYNC_MD, encoding="utf-8")
    from services.document_ingest_service import create_document_from_path

    doc_id = create_document_from_path(
        str(source), "connector_source.md", app=None, parse_async=False,
        metadata={"source": "local_files", "source_id": str(source), "tenant_id": "tenant_c", "owner_id": "connector"},
    )
    record = db.get_document(doc_id, bypass_owner_check=True)
    assert record["status"] == "ready"
    assert record["storage_uri"].startswith("file://")
    assert "tenant_c" in record["storage_uri"]
    stored_path = Path(record["storage_uri"][len("file://"):])
    assert stored_path.exists()
    # 源文件保持不变，对象存储内是独立副本
    assert stored_path != source
    assert source.exists()
    # 连接器入库文档在多租户目录中可见、跨租户不可见
    listed = client.get("/api/knowledge-base/documents", headers={"X-Tenant-Id": "tenant_c", "X-User-Id": "connector"}).get_json()["documents"]
    assert doc_id in [d["id"] for d in listed]
    cross = client.get("/api/knowledge-base/documents", headers={"X-Tenant-Id": "tenant_d", "X-User-Id": "x"}).get_json()["documents"]
    assert doc_id not in [d["id"] for d in cross]


def test_object_key_builder_and_scheme_guard(tmp_path):
    from services.kb_object_storage import LocalKBObjectStore, KBObjectStoreError, build_kb_object_key

    key = build_kb_object_key("tenant/a", "../evil", "doc_1", "../../x.md", prefix="kb")
    assert ".." not in key.split("/")
    assert key.startswith("kb/")
    store = LocalKBObjectStore(str(tmp_path / "store"))
    uri = store.put("kb/t/u/d/file.md", b"hello", content_type="text/markdown", metadata={"tenant_id": "t"})
    assert uri.startswith("file://")
    assert store.get(uri) == b"hello"
    assert store.exists(uri)
    assert store.get_metadata(uri) == {"tenant_id": "t"}
    assert store.delete(uri) is True
    assert not store.exists(uri)
    with pytest.raises(KBObjectStoreError):
        store.get("file:///C:/Windows/win.ini")
    with pytest.raises(KBObjectStoreError):
        store.put("../escape.md", b"x")
