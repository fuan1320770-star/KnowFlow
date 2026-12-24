"""Shared document ingestion: object-storage-first, then parse from object storage.

Upload endpoints and connectors all funnel through `create_document_from_bytes` /
`create_document_from_path`. The file is written to the knowledge-base object store
under a tenant/owner/document-scoped key first, and the parse thread reads it back
from the object store. This keeps raw files in one place with ACL metadata alongside.
"""

import logging
import os
import shutil
import tempfile
import threading
import uuid
import hashlib
from pathlib import Path

logger = logging.getLogger(__name__)

SUPPORTED_DOCUMENT_EXTENSIONS = {"pdf", "docx", "pptx", "md", "txt", "markdown"}


def normalize_document_extension(filename: str) -> str:
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    return "md" if ext == "markdown" else ext


def is_supported_document(filename: str) -> bool:
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    return ext in SUPPORTED_DOCUMENT_EXTENSIONS


def remove_document_indexes(document_id: str) -> None:
    """Best-effort physical index cleanup for connector delete/update reconciliation."""
    from services.document_vector_store_service import get_document_vector_store_service
    from services.elasticsearch_retrieval_service import get_elasticsearch_retrieval_service

    get_document_vector_store_service().delete_document(document_id)
    get_elasticsearch_retrieval_service().delete_document(document_id)


def _upload_folder() -> Path:
    return Path(os.getenv("UPLOAD_FOLDER") or Path(__file__).resolve().parents[1] / "uploads")


def _staging_path(doc_id: str, filename: str) -> Path:
    """Per-document staging dir for files fetched back from object storage before parsing."""
    safe_name = Path(filename).name or "document"
    staging = _upload_folder() / ".kb_staging" / doc_id
    staging.mkdir(parents=True, exist_ok=True)
    return staging / safe_name


def _validate_pdf_pages(file_path: str) -> None:
    from services.file_parser_service import get_file_parser
    file_parser = get_file_parser()
    if not file_parser:
        return
    page_count = file_parser._get_pdf_page_count(file_path)
    if page_count > file_parser.pdf_max_pages:
        raise ValueError(
            f"PDF 页数超过限制：{page_count} 页（最大支持 {file_parser.pdf_max_pages} 页）"
        )


def create_document_from_bytes(
    data: bytes,
    filename: str,
    app=None,
    parse_async: bool = True,
    metadata: dict = None,
    doc_id: str = None,
) -> str:
    """Store bytes in object storage first, then create the document record and parse from it."""
    if not is_supported_document(filename):
        ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
        raise ValueError(f"不支持的文件类型: {ext}")

    from services.database_service import get_db_service
    from services.kb_object_storage import build_kb_object_key, get_kb_object_store, guess_content_type

    metadata = dict(metadata or {})
    doc_id = doc_id or f"doc_{uuid.uuid4().hex[:12]}"
    file_type = normalize_document_extension(filename)
    file_size = len(data)

    owner_id = metadata.get("owner_id") or metadata.get("user_id") or "anonymous"
    user_id = metadata.get("user_id") or (owner_id if owner_id != "anonymous" else None)
    tenant_id = metadata.get("tenant_id", "default")
    checksum = metadata.get("checksum") or hashlib.sha256(data).hexdigest()

    store = get_kb_object_store()
    key = build_kb_object_key(
        tenant_id, owner_id, doc_id, filename, prefix=os.getenv("KB_OBJECT_STORAGE_PREFIX", "kb").strip() if store.name == "oss" else ""
    )
    acl_metadata = {
        "tenant_id": tenant_id,
        "owner_id": owner_id,
        "visibility": metadata.get("visibility", "tenant"),
        "allowed_user_ids": metadata.get("allowed_user_ids") or [],
        "allowed_role_ids": metadata.get("allowed_role_ids") or [],
        "allowed_group_ids": metadata.get("allowed_group_ids") or [],
        "source": metadata.get("source", "upload"),
        "filename": filename,
        "checksum": checksum,
    }
    storage_uri = store.put(key, data, content_type=guess_content_type(filename), metadata=acl_metadata)

    db_service = get_db_service()
    db_service.create_document(
        doc_id=doc_id,
        filename=filename,
        file_path=storage_uri,
        file_size=file_size,
        file_type=file_type,
        source=metadata.get("source", "upload"),
        source_id=metadata.get("source_id"),
        checksum=checksum,
        tenant_id=tenant_id,
        owner_id=owner_id,
        visibility=metadata.get("visibility", "tenant"),
        allowed_user_ids=metadata.get("allowed_user_ids"),
        allowed_role_ids=metadata.get("allowed_role_ids"),
        allowed_group_ids=metadata.get("allowed_group_ids"),
        user_id=user_id,
        storage_uri=storage_uri,
        storage_backend=store.name,
        category=metadata.get("category") or "",
    )

    def parse_document():
        ctx = app.app_context() if app else None
        if ctx:
            ctx.push()
        try:
            _parse_document(doc_id, filename)
        finally:
            if ctx:
                ctx.pop()

    if parse_async:
        threading.Thread(target=parse_document, daemon=True).start()
    else:
        parse_document()

    return doc_id


def create_document_from_path(file_path: str, filename: str, app=None, parse_async: bool = True, metadata: dict = None) -> str:
    """Read a source file, store it in object storage, then parse from object storage.

    Used by connectors (local files, Feishu, Confluence, SharePoint/OneDrive) and any
    legacy callers that still hand over a local path. The original source file is left
    untouched; the object-storage copy becomes the document's canonical raw file.
    """
    if not is_supported_document(filename):
        ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
        raise ValueError(f"不支持的文件类型: {ext}")

    file_type = normalize_document_extension(filename)
    if file_type == "pdf":
        _validate_pdf_pages(file_path)

    metadata = dict(metadata or {})
    with open(file_path, "rb") as source_file:
        data = source_file.read()
    if not metadata.get("checksum"):
        metadata["checksum"] = hashlib.sha256(data).hexdigest()
    return create_document_from_bytes(data, filename, app=app, parse_async=parse_async, metadata=metadata)


def _load_raw_bytes(storage_uri: str) -> bytes:
    from services.kb_object_storage import KBObjectStoreError, get_kb_object_store

    if storage_uri and (storage_uri.startswith("file://") or storage_uri.startswith("oss://")):
        return get_kb_object_store().get(storage_uri)
    if storage_uri and os.path.exists(storage_uri):
        with open(storage_uri, "rb") as fh:
            return fh.read()
    raise KBObjectStoreError(f"对象不存在: {storage_uri}")


def read_document_raw_bytes(document: dict) -> bytes:
    """Read the original raw file of a document back from object storage (or legacy local path)."""
    uri = document.get("storage_uri") or document.get("file_path")
    return _load_raw_bytes(uri)


def store_document_version_object(document: dict, data: bytes, version: int, filename: str = None) -> str:
    """Write an edited/new version of the raw file to object storage and return its URI."""
    from services.kb_object_storage import build_kb_object_key, get_kb_object_store, guess_content_type

    store = get_kb_object_store()
    name = filename or document.get("filename") or "document"
    key = build_kb_object_key(
        document.get("tenant_id", "default"),
        document.get("owner_id", "anonymous"),
        f"{document.get('id')}/v{version}",
        name,
        prefix=os.getenv("KB_OBJECT_STORAGE_PREFIX", "kb").strip() if store.name == "oss" else "",
    )
    metadata = {
        "tenant_id": document.get("tenant_id", "default"),
        "owner_id": document.get("owner_id", "anonymous"),
        "visibility": document.get("visibility", "tenant"),
        "allowed_user_ids": document.get("allowed_user_ids") or "[]",
        "allowed_role_ids": document.get("allowed_role_ids") or "[]",
        "allowed_group_ids": document.get("allowed_group_ids") or "[]",
        "version": version,
    }
    return store.put(key, data, content_type=guess_content_type(name), metadata=metadata)


def _parse_document(doc_id: str, filename: str):
    from services import get_llm_service
    from services.database_service import get_db_service
    from services.file_parser_service import FileParserService, get_file_parser

    db_service = get_db_service()
    staged_path = None
    try:
        db_service.update_document_status(doc_id, "parsing")

        record = db_service.get_document(doc_id, bypass_owner_check=True) or {}
        storage_uri = record.get("storage_uri") or record.get("file_path")
        try:
            raw_bytes = _load_raw_bytes(storage_uri)
        except Exception as exc:
            db_service.update_document_status(doc_id, "error", f"对象存储读取失败: {exc}")
            return

        staged_path = _staging_path(doc_id, filename)
        with open(staged_path, "wb") as fh:
            fh.write(raw_bytes)

        file_parser = get_file_parser() or FileParserService(mineru_token="", upload_folder=str(staged_path.parent / ".kb_assets"))
        if not file_parser:
            db_service.update_document_status(doc_id, "error", "文件解析服务不可用")
            return

        result = file_parser.parse_file(str(staged_path), filename)
        if not result.get("success"):
            db_service.update_document_status(doc_id, "error", result.get("error", "解析失败"))
            return

        markdown = result.get("markdown", "")
        images = result.get("images", [])
        mineru_folder = result.get("mineru_folder")
        db_service.save_parse_result(doc_id, markdown, mineru_folder)

        document_record = db_service.get_document(doc_id, bypass_owner_check=True) or {}
        unified_document = result.get("unified_document")
        if not unified_document:
            from services.unified_document_service import DoclingNormalizer
            unified_document = DoclingNormalizer().normalize(
                markdown,
                filename,
                document_id=doc_id,
                metadata={"parser": result.get("parser_metadata", {}).get("parser", "markdown_fallback")},
            )
        if unified_document:
            unified_document["document_id"] = doc_id
            unified_document.setdefault("metadata", {}).update({
                "source": document_record.get("source", "upload"),
                "source_id": document_record.get("source_id"),
            })
            unified_document["acl"] = {
                "tenant_id": document_record.get("tenant_id", "default"),
                "owner_id": document_record.get("owner_id", "anonymous"),
                "visibility": document_record.get("visibility", "tenant"),
                "allowed_user_ids": document_record.get("allowed_user_ids", "[]"),
                "allowed_role_ids": document_record.get("allowed_role_ids", "[]"),
                "allowed_group_ids": document_record.get("allowed_group_ids", "[]"),
            }
            db_service.save_unified_document(doc_id, unified_document)

        llm_service = get_llm_service()
        if images and llm_service:
            images = file_parser.generate_image_captions(images, llm_service)
        if images:
            try:
                from services.document_multimodal_embedding_service import (
                    get_document_multimodal_embedding_service,
                )
                images = get_document_multimodal_embedding_service().enrich_images(images)
            except Exception as exc:
                logger.warning("图片多模态 embedding 生成失败，继续使用文本检索: %s", exc)

        chunk_size = int(os.getenv("KNOWLEDGE_CHUNK_SIZE", "2000"))
        chunk_overlap = int(os.getenv("KNOWLEDGE_CHUNK_OVERLAP", "200"))
        if unified_document:
            chunks = _chunk_unified_document(unified_document)
        else:
            chunks = file_parser.chunk_markdown(markdown, chunk_size, chunk_overlap, images=images)
        _enrich_chunks_safe(doc_id, chunks)
        db_service.save_chunks(doc_id, chunks)
        _sync_chunk_indexes(doc_id)

        summary = ""
        if llm_service:
            summary = file_parser.generate_document_summary(markdown, llm_service)
            if summary:
                db_service.update_document_summary(doc_id, summary)

        _update_document_embedding_safe(doc_id, filename, summary, markdown)

        if images:
            db_service.save_images(doc_id, images)
            try:
                saved_images = db_service.get_images_by_document(doc_id)
                from services.document_vector_store_service import get_document_vector_store_service
                get_document_vector_store_service().upsert_images(saved_images)
            except Exception as exc:
                logger.warning("Chroma 图片向量索引更新失败: %s", exc)

        try:
            from services.kb_overview_service import generate_document_overview
            generate_document_overview(doc_id, llm_service=llm_service, markdown=markdown, filename=filename)
        except Exception as exc:
            logger.warning("AI 概览生成失败，跳过: %s", exc)

        logger.info("文档解析完成: %s, chunks=%s, images=%s", doc_id, len(chunks), len(images))

    except Exception as exc:
        logger.error("文档解析异常: %s, %s", doc_id, exc, exc_info=True)
        db_service.update_document_status(doc_id, "error", str(exc))
    finally:
        if staged_path is not None:
            try:
                if os.path.exists(staged_path):
                    os.remove(staged_path)
            except OSError:
                pass


def _chunk_unified_document(unified_document: dict) -> list:
    from services.unified_document_service import StructureAwareChunker
    return StructureAwareChunker(
        max_tokens=int(os.getenv("KNOWLEDGE_CHUNK_TOKEN_SIZE", "450")),
        overlap_tokens=int(os.getenv("KNOWLEDGE_CHUNK_TOKEN_OVERLAP", "50")),
    ).chunk(unified_document)


def _enrich_chunks_safe(doc_id: str, chunks: list) -> None:
    try:
        from services.document_embedding_service import get_document_embedding_service
        enriched = get_document_embedding_service().enrich_chunks(chunks)
        chunks[:] = enriched
        logger.info("文档分块 embedding 已生成: %s, chunks=%s", doc_id, len(chunks))
    except Exception as exc:
        logger.warning("文档分块 embedding 生成失败，保存无向量分块: %s", exc)


def _sync_chunk_indexes(doc_id: str) -> None:
    from services.database_service import get_db_service
    db_service = get_db_service()
    try:
        saved_chunks = db_service.get_chunks_by_document(doc_id)
        from services.document_vector_store_service import get_document_vector_store_service
        get_document_vector_store_service().upsert_chunks(saved_chunks)
    except Exception as exc:
        logger.warning("Chroma 文档向量索引更新失败，跳过索引写入: %s", exc)
    try:
        saved_chunks = db_service.get_chunks_by_document(doc_id)
        from services.elasticsearch_retrieval_service import get_elasticsearch_retrieval_service
        get_elasticsearch_retrieval_service().upsert_chunks(saved_chunks)
    except Exception as exc:
        logger.warning("Elasticsearch BM25 index update failed: %s", exc)


def _update_document_embedding_safe(doc_id: str, filename: str, summary: str, markdown: str) -> None:
    try:
        from services.database_service import get_db_service
        from services.document_embedding_service import get_document_embedding_service
        file_type = normalize_document_extension(filename)
        enriched_doc = get_document_embedding_service().enrich_document({
            "id": doc_id,
            "filename": filename,
            "file_type": file_type,
            "status": "ready",
            "summary": summary,
            "markdown_content": markdown,
        })
        get_db_service().update_document_embedding(
            doc_id=doc_id,
            embedding=enriched_doc["embedding"],
            embedding_model=enriched_doc["embedding_model"],
            embedding_dim=enriched_doc["embedding_dim"],
        )
        from services.document_vector_store_service import get_document_vector_store_service
        get_document_vector_store_service().upsert_documents([enriched_doc])
    except Exception as exc:
        logger.warning("Document-level embedding generation failed: %s", exc)


def rebuild_document_content(doc_id: str, markdown: str, filename: str = None, created_by: str = None) -> None:
    """Re-chunk and re-index a document whose markdown content was edited in place.

    Saves a version snapshot of the previous content (and raw object version), updates the
    document row, rebuilds unified document + chunks + vector/ES indexes and regenerates
    the AI overview.
    """
    from services import get_llm_service
    from services.database_service import get_db_service
    from services.document_vector_store_service import get_document_vector_store_service
    from services.unified_document_service import DoclingNormalizer

    db_service = get_db_service()
    record = db_service.get_document(doc_id, bypass_owner_check=True)
    if not record:
        raise ValueError(f"document not found: {doc_id}")
    filename = filename or record.get("filename") or "document.md"
    previous_version = int(record.get("version") or 1)

    db_service.save_document_version(
        doc_id,
        record.get("markdown_content") or "",
        filename=record.get("filename"),
        summary=record.get("summary"),
        storage_uri=record.get("storage_uri"),
        created_by=created_by,
    )
    new_version = previous_version + 1
    new_uri = store_document_version_object(record, markdown.encode("utf-8"), new_version, filename)

    db_service.update_document_content(doc_id, filename, markdown, len(markdown.encode("utf-8")))
    db_service.update_document_storage(doc_id, new_uri, record.get("storage_backend") or "local")

    unified_document = DoclingNormalizer().normalize(
        markdown, filename, document_id=doc_id, metadata={"parser": "markdown_edit"},
    )
    unified_document["document_id"] = doc_id
    unified_document["acl"] = {
        "tenant_id": record.get("tenant_id", "default"),
        "owner_id": record.get("owner_id", "anonymous"),
        "visibility": record.get("visibility", "tenant"),
        "allowed_user_ids": record.get("allowed_user_ids", "[]"),
        "allowed_role_ids": record.get("allowed_role_ids", "[]"),
        "allowed_group_ids": record.get("allowed_group_ids", "[]"),
    }
    db_service.save_unified_document(doc_id, unified_document)

    chunks = _chunk_unified_document(unified_document)
    _enrich_chunks_safe(doc_id, chunks)
    db_service.save_chunks(doc_id, chunks)
    _sync_chunk_indexes(doc_id)

    llm_service = get_llm_service()
    summary = ""
    try:
        from services.file_parser_service import get_file_parser
        parser = get_file_parser()
        if llm_service and parser:
            summary = parser.generate_document_summary(markdown, llm_service) or ""
    except Exception as exc:
        logger.warning("文档摘要重新生成失败: %s", exc)
    if summary:
        db_service.update_document_summary(doc_id, summary)
    _update_document_embedding_safe(doc_id, filename, summary or record.get("summary") or "", markdown)

    try:
        from services.kb_overview_service import generate_document_overview
        generate_document_overview(doc_id, llm_service=llm_service, markdown=markdown, filename=filename)
    except Exception as exc:
        logger.warning("AI 概览重新生成失败: %s", exc)

    try:
        from services.retrieval_pipeline_service import get_retrieval_pipeline_service
        get_retrieval_pipeline_service().invalidate_cache(record.get("tenant_id", "default"))
    except Exception:
        pass


def retry_document_parse(doc_id: str, app=None, parse_async: bool = True) -> bool:
    """重新从对象存储读取原始文件并解析（用于 error 文档修复配置后重试）。"""
    from services.database_service import get_db_service

    db_service = get_db_service()
    record = db_service.get_document(doc_id, bypass_owner_check=True)
    if not record or record.get("deleted_at"):
        return False
    if not is_supported_document(record.get("filename") or ""):
        raise ValueError("unsupported document type")
    db_service.update_document_status(doc_id, "pending", None)

    def parse_document():
        ctx = app.app_context() if app else None
        if ctx:
            ctx.push()
        try:
            _parse_document(doc_id, record.get("filename") or "document")
        finally:
            if ctx:
                ctx.pop()

    if parse_async:
        threading.Thread(target=parse_document, daemon=True).start()
    else:
        parse_document()
    return True


def purge_document(doc_id: str) -> None:
    """Remove a document from indexes, object storage and soft-delete its row."""
    from services.database_service import get_db_service
    from services.kb_object_storage import delete_object_best_effort

    db_service = get_db_service()
    record = db_service.get_document(doc_id, bypass_owner_check=True)
    remove_document_indexes(doc_id)
    if record:
        delete_object_best_effort(record.get("storage_uri"))
        legacy_path = record.get("file_path")
        if legacy_path and not str(legacy_path).startswith(("file://", "oss://")) and os.path.exists(legacy_path):
            try:
                os.remove(legacy_path)
            except OSError:
                pass
    db_service.soft_delete_document(doc_id)
