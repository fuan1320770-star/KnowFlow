"""Shared document ingestion for frontend uploads and chat integrations."""

import logging
import os
import threading
import uuid
import hashlib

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


def create_document_from_path(file_path: str, filename: str, app=None, parse_async: bool = True, metadata: dict = None) -> str:
    """Create a document record and parse it with the existing parser pipeline."""
    if not is_supported_document(filename):
        ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
        raise ValueError(f"不支持的文件类型: {ext}")

    from services.database_service import get_db_service
    from services.file_parser_service import FileParserService, get_file_parser

    doc_id = f"doc_{uuid.uuid4().hex[:12]}"
    file_size = os.path.getsize(file_path)
    file_type = normalize_document_extension(filename)

    if file_type == "pdf":
        file_parser = get_file_parser()
        if file_parser:
            page_count = file_parser._get_pdf_page_count(file_path)
            if page_count > file_parser.pdf_max_pages:
                raise ValueError(
                    f"PDF 页数超过限制：{page_count} 页（最大支持 {file_parser.pdf_max_pages} 页）"
                )

    metadata = metadata or {}
    with open(file_path, 'rb') as source_file:
        checksum = metadata.get('checksum') or hashlib.sha256(source_file.read()).hexdigest()
    db_service = get_db_service()
    owner_id = metadata.get('owner_id') or metadata.get('user_id') or 'anonymous'
    user_id = metadata.get('user_id') or (owner_id if owner_id != 'anonymous' else None)
    db_service.create_document(
        doc_id=doc_id,
        filename=filename,
        file_path=file_path,
        file_size=file_size,
        file_type=file_type,
        source=metadata.get('source', 'upload'),
        source_id=metadata.get('source_id'),
        checksum=checksum,
        tenant_id=metadata.get('tenant_id', 'default'),
        owner_id=owner_id,
        visibility=metadata.get('visibility', 'tenant'),
        allowed_user_ids=metadata.get('allowed_user_ids'),
        allowed_role_ids=metadata.get('allowed_role_ids'),
        allowed_group_ids=metadata.get('allowed_group_ids'),
        user_id=user_id,
    )

    def parse_document():
        ctx = app.app_context() if app else None
        if ctx:
            ctx.push()
        try:
            _parse_document(doc_id, file_path, filename)
        finally:
            if ctx:
                ctx.pop()

    if parse_async:
        threading.Thread(target=parse_document, daemon=True).start()
    else:
        parse_document()

    return doc_id


def _parse_document(doc_id: str, file_path: str, filename: str):
    from services import get_llm_service
    from services.database_service import get_db_service
    from services.file_parser_service import FileParserService, get_file_parser

    db_service = get_db_service()
    try:
        db_service.update_document_status(doc_id, "parsing")

        file_parser = get_file_parser() or FileParserService(mineru_token="", upload_folder=os.path.join(os.path.dirname(file_path), '.kb_assets'))
        if not file_parser:
            db_service.update_document_status(doc_id, "error", "文件解析服务不可用")
            return

        result = file_parser.parse_file(file_path, filename)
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
            from services.unified_document_service import StructureAwareChunker
            chunks = StructureAwareChunker(
                max_tokens=int(os.getenv("KNOWLEDGE_CHUNK_TOKEN_SIZE", "450")),
                overlap_tokens=int(os.getenv("KNOWLEDGE_CHUNK_TOKEN_OVERLAP", "50")),
            ).chunk(unified_document)
        else:
            chunks = file_parser.chunk_markdown(markdown, chunk_size, chunk_overlap, images=images)
        try:
            from services.document_embedding_service import get_document_embedding_service
            chunks = get_document_embedding_service().enrich_chunks(chunks)
            logger.info("文档分块 embedding 已生成: %s, chunks=%s", doc_id, len(chunks))
        except Exception as exc:
            logger.warning("文档分块 embedding 生成失败，保存无向量分块: %s", exc)
        db_service.save_chunks(doc_id, chunks)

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

        summary = ""
        if llm_service:
            summary = file_parser.generate_document_summary(markdown, llm_service)
            if summary:
                db_service.update_document_summary(doc_id, summary)

        try:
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
            db_service.update_document_embedding(
                doc_id=doc_id,
                embedding=enriched_doc["embedding"],
                embedding_model=enriched_doc["embedding_model"],
                embedding_dim=enriched_doc["embedding_dim"],
            )
            from services.document_vector_store_service import get_document_vector_store_service
            get_document_vector_store_service().upsert_documents([enriched_doc])
        except Exception as exc:
            logger.warning("Document-level embedding generation failed: %s", exc)

        if images:
            db_service.save_images(doc_id, images)
            try:
                saved_images = db_service.get_images_by_document(doc_id)
                from services.document_vector_store_service import get_document_vector_store_service
                get_document_vector_store_service().upsert_images(saved_images)
            except Exception as exc:
                logger.warning("Chroma 图片向量索引更新失败: %s", exc)

        logger.info("文档解析完成: %s, chunks=%s, images=%s", doc_id, len(chunks), len(images))

    except Exception as exc:
        logger.error("文档解析异常: %s, %s", doc_id, exc, exc_info=True)
        db_service.update_document_status(doc_id, "error", str(exc))
