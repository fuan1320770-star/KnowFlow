"""
博客生成路由
/api/blog/upload, /api/blog/generate, /api/blog/documents, etc.
"""
import os
import uuid
import logging
import threading
from pathlib import Path

from flask import Blueprint, jsonify, request, current_app

from services import (
    get_llm_service, get_blog_service,
    get_task_manager, init_blog_service,
    init_search_service, get_search_service,
)
from services.database_service import get_db_service
from services.file_parser_service import get_file_parser
from services.knowledge_service import get_knowledge_service
from utils.atomic_write import atomic_write

logger = logging.getLogger(__name__)

blog_bp = Blueprint('blog', __name__)


def _build_document_retrieval_query(
    topic: str,
    article_type: str,
    target_audience: str,
) -> str:
    """Build the coarse query used before chunk-level document retrieval."""
    return " ".join(
        part for part in (topic, article_type, target_audience) if part
    )


def _auto_select_document_ids(
    topic: str,
    article_type: str,
    target_audience: str,
) -> list:
    """Select relevant documents from the full corpus when none were provided."""
    if os.environ.get('DOCUMENT_AUTO_RETRIEVAL_ENABLED', 'true').lower() != 'true':
        return []

    db_service = get_db_service()
    documents = db_service.list_ready_documents_for_retrieval()
    if not documents:
        return []

    retrieval_query = _build_document_retrieval_query(
        topic=topic,
        article_type=article_type,
        target_audience=target_audience,
    )
    top_n = max(1, int(os.environ.get('DOCUMENT_AUTO_RETRIEVAL_TOP_N', '3')))

    from services.document_embedding_service import get_document_embedding_service
    from services.document_vector_store_service import get_document_vector_store_service

    embedding_service = get_document_embedding_service()
    vector_store = get_document_vector_store_service()
    ranked_documents = vector_store.query_documents(
        retrieval_query,
        documents,
        embedding_service,
        top_k=top_n,
    )
    if not ranked_documents:
        ranked_documents = embedding_service.rank_documents(
            retrieval_query,
            documents,
            top_k=top_n,
        )
    selected_ids = [doc.get('id') for doc in ranked_documents if doc.get('id')]
    logger.info(
        "Auto document retrieval finished: selected=%s, corpus=%s, top_n=%s, query=%s",
        selected_ids,
        len(documents),
        top_n,
        retrieval_query[:120],
    )
    return selected_ids


def _task_id_for_queue() -> str:
    """生成与前端约定一致的 task_id（8 位短 ID）。"""
    return uuid.uuid4().hex[:8]


def _enqueue_blog_task(payload: dict, task_id: str = None):
    """Redis 队列模式：写 task_queue 行 + XADD；返回 (task_id, error_response|None)。"""
    from services.task_dispatcher import submit_task

    tid = task_id or _task_id_for_queue()
    try:
        submit_task(tid, "blog", payload, user_id=payload.get("user_id"))
    except Exception as exc:
        logger.error(f"任务入队失败: {exc}")
        return None, (jsonify({'success': False, 'error': f'任务队列不可用: {exc}'}), 503)
    try:
        from services.auth.quotas import get_user_quota_service
        if payload.get("user_id"):
            get_user_quota_service().record_submit(payload.get("user_id"))
    except Exception:
        pass
    return tid, None


def _use_redis_queue() -> bool:
    from services.task_dispatcher import is_redis_queue_mode
    return is_redis_queue_mode()


def _current_user():
    """解析当前请求用户（Bearer token > X-User-Id > body/query user_id > default）。"""
    from services.auth.context import current_user_context
    return current_user_context()


def _resolve_workspace(user, data: dict):
    """阶段 3：解析新任务所属空间（显式 workspace_id > 会话当前空间 > 空）；非法返回 (None, 响应)。"""
    from services.workspace_service import resolve_workspace_for_request

    requested = str((data or {}).get('workspace_id') or '').strip()
    workspace_id, error_code = resolve_workspace_for_request(user, requested, permission='task:create')
    if error_code:
        status = 404 if error_code in ('workspace_not_found', 'workspace_denied') else (403 if error_code in ('tenant_denied', 'permission_denied') else 400)
        msg = {
            'workspace_not_found': '空间不存在',
            'workspace_denied': '空间不存在或你不是该空间成员',
            'tenant_denied': '跨租户空间访问被拒绝',
            'permission_denied': '空间权限不足（需要 task:create）',
        }.get(error_code, error_code)
        return None, (jsonify({'success': False, 'error': msg, 'code': error_code}), status)
    return workspace_id, None


def _quota_rejection(user):
    """配额/每用户限流检查；不通过时返回 429 响应，通过返回 None。"""
    from services.auth.quotas import get_user_quota_service

    quota_svc = get_user_quota_service()
    decision = quota_svc.check_can_submit(user.user_id, is_admin=user.is_admin)
    if not decision.allowed:
        resp = jsonify({
            'success': False,
            'error': '已超过配额限制',
            'reason': decision.reason,
            'limit': decision.limit,
            'used': decision.used,
        })
        resp.status_code = 429
        resp.headers['Retry-After'] = str(max(1, decision.retry_after or 30))
        return resp
    if not quota_svc.acquire_user_token(user.user_id, domain='generate'):
        resp = jsonify({'success': False, 'error': '请求过于频繁，请稍后再试', 'reason': 'rate_limit'})
        resp.status_code = 429
        resp.headers['Retry-After'] = '30'
        return resp
    return None


def _record_task_to_queue(task_id: str, topic: str, article_type: str,
                          target_length: str, image_style: str = ""):
    """将任务记录到 TaskQueueManager（Dashboard 统计用）"""
    try:
        app = current_app._get_current_object()
        queue_manager = getattr(app, 'queue_manager', None)
        if not queue_manager:
            return
        from services.task_queue.models import (
            BlogTask, BlogGenerationConfig, QueueStatus,
        )
        from services.auth.context import current_user_id
        task = BlogTask(
            id=task_id,
            name=f"博客: {topic[:30]}",
            generation=BlogGenerationConfig(
                topic=topic,
                article_type=article_type,
                target_length=target_length,
                image_style=image_style or None,
            ),
            status=QueueStatus.RUNNING,
            user_id=current_user_id(),
        )
        task.started_at = task.created_at
        from utils.async_runtime import run_coroutine_sync
        run_coroutine_sync(queue_manager.db.save_task(task))
    except Exception as e:
        logger.debug(f"记录任务到排队系统失败 (非关键): {e}")


def init_blog_services(app_config):
    """初始化搜索服务和博客生成服务（在 create_app 中调用）"""
    try:
        init_search_service(app_config)
        search_service = get_search_service()
        if search_service and search_service.is_available():
            logger.info("智谱搜索服务已初始化")
        else:
            logger.warning("智谱搜索服务不可用，Researcher Agent 将跳过联网搜索")

        # 75.02 Serper Google 搜索
        try:
            from services.blog_generator.services.serper_search_service import init_serper_service
            serper = init_serper_service(app_config)
            if serper and serper.is_available():
                logger.info("Serper Google 搜索服务已初始化")
        except Exception as e:
            logger.warning(f"Serper 服务初始化跳过: {e}")

        # 75.07 搜狗搜索（腾讯云 SearchPro）
        try:
            from services.blog_generator.services.sogou_search_service import init_sogou_service
            sogou = init_sogou_service(app_config)
            if sogou:
                logger.info("搜狗搜索服务已初始化")
        except Exception as e:
            logger.warning(f"搜狗服务初始化跳过: {e}")

        llm_service = get_llm_service()
        knowledge_service = get_knowledge_service()
        if llm_service and llm_service.is_available():
            init_blog_service(llm_service, search_service, knowledge_service)
            logger.info("博客生成服务已初始化（含知识融合支持）")
    except Exception as e:
        logger.warning(f"博客生成服务初始化失败: {e}")


@blog_bp.route('/api/blog/upload', methods=['POST'])
def upload_document():
    """上传知识文档"""
    try:
        if 'file' not in request.files:
            return jsonify({'success': False, 'error': '请上传文件'}), 400

        file = request.files['file']
        if not file.filename:
            return jsonify({'success': False, 'error': '文件名为空'}), 400

        filename = file.filename
        ext = filename.rsplit('.', 1)[-1].lower() if '.' in filename else ''
        if ext not in ['pdf', 'md', 'txt', 'markdown']:
            return jsonify({'success': False, 'error': f'不支持的文件类型: {ext}'}), 400

        doc_id = f"doc_{uuid.uuid4().hex[:12]}"

        upload_folder = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'uploads')
        os.makedirs(upload_folder, exist_ok=True)
        file_path = os.path.join(upload_folder, f"{doc_id}_{filename}")
        file.save(file_path)

        file_size = os.path.getsize(file_path)
        file_type = ext if ext != 'markdown' else 'md'

        if ext == 'pdf':
            file_parser = get_file_parser()
            if file_parser:
                page_count = file_parser._get_pdf_page_count(file_path)
                if page_count > file_parser.pdf_max_pages:
                    os.remove(file_path)
                    return jsonify({
                        'success': False,
                        'error': f'PDF 页数超过限制：{page_count} 页（最大支持 {file_parser.pdf_max_pages} 页）'
                    }), 400

        db_service = get_db_service()
        db_service.create_document(
            doc_id=doc_id,
            filename=filename,
            file_path=file_path,
            file_size=file_size,
            file_type=file_type,
            user_id=_current_user().user_id,
        )

        app = current_app._get_current_object()

        def parse_async():
            with app.app_context():
                try:
                    db_service.update_document_status(doc_id, 'parsing')

                    file_parser = get_file_parser()
                    if not file_parser:
                        db_service.update_document_status(doc_id, 'error', '文件解析服务不可用')
                        return

                    result = file_parser.parse_file(file_path, filename)

                    if not result.get('success'):
                        db_service.update_document_status(doc_id, 'error', result.get('error', '解析失败'))
                        return

                    markdown = result.get('markdown', '')
                    images = result.get('images', [])
                    mineru_folder = result.get('mineru_folder')

                    db_service.save_parse_result(doc_id, markdown, mineru_folder)

                    llm_service = get_llm_service()
                    if images and llm_service:
                        images = file_parser.generate_image_captions(images, llm_service)
                    if images:
                        try:
                            from services.document_multimodal_embedding_service import (
                                get_document_multimodal_embedding_service,
                            )
                            images = get_document_multimodal_embedding_service().enrich_images(images)
                        except Exception as e:
                            logger.warning(f"图片多模态 embedding 生成失败，继续使用文本检索: {e}")

                    chunk_size = app.config.get('KNOWLEDGE_CHUNK_SIZE', 2000)
                    chunk_overlap = app.config.get('KNOWLEDGE_CHUNK_OVERLAP', 200)
                    chunks = file_parser.chunk_markdown(
                        markdown,
                        chunk_size,
                        chunk_overlap,
                        images=images,
                    )
                    try:
                        from services.document_embedding_service import get_document_embedding_service
                        chunks = get_document_embedding_service().enrich_chunks(chunks)
                        logger.info(f"文档分块 embedding 已生成: {doc_id}, chunks={len(chunks)}")
                    except Exception as e:
                        logger.warning(f"文档分块 embedding 生成失败，保存无向量分块: {e}")
                    db_service.save_chunks(doc_id, chunks)
                    try:
                        saved_chunks = db_service.get_chunks_by_document(doc_id)
                        from services.document_vector_store_service import get_document_vector_store_service
                        get_document_vector_store_service().upsert_chunks(saved_chunks)
                    except Exception as e:
                        logger.warning(f"Chroma 文档向量索引更新失败，跳过索引写入: {e}")

                    summary = ''
                    if llm_service:
                        summary = file_parser.generate_document_summary(markdown, llm_service)
                        if summary:
                            db_service.update_document_summary(doc_id, summary)

                    try:
                        from services.document_embedding_service import get_document_embedding_service
                        enriched_doc = get_document_embedding_service().enrich_document({
                            'id': doc_id,
                            'filename': filename,
                            'file_type': file_type,
                            'status': 'ready',
                            'summary': summary,
                            'markdown_content': markdown,
                        })
                        db_service.update_document_embedding(
                            doc_id=doc_id,
                            embedding=enriched_doc['embedding'],
                            embedding_model=enriched_doc['embedding_model'],
                            embedding_dim=enriched_doc['embedding_dim'],
                        )
                        from services.document_vector_store_service import get_document_vector_store_service
                        get_document_vector_store_service().upsert_documents([enriched_doc])
                    except Exception as e:
                        logger.warning(f"Document-level embedding generation failed: {e}")

                    if images:
                        db_service.save_images(doc_id, images)
                        try:
                            saved_images = db_service.get_images_by_document(doc_id)
                            from services.document_vector_store_service import get_document_vector_store_service
                            get_document_vector_store_service().upsert_images(saved_images)
                        except Exception as e:
                            logger.warning(f"Chroma 图片向量索引更新失败: {e}")

                    logger.info(f"文档解析完成: {doc_id}, chunks={len(chunks)}, images={len(images)}")

                except Exception as e:
                    logger.error(f"文档解析异常: {doc_id}, {e}", exc_info=True)
                    db_service.update_document_status(doc_id, 'error', str(e))

        thread = threading.Thread(target=parse_async, daemon=True)
        thread.start()

        return jsonify({
            'success': True,
            'document_id': doc_id,
            'filename': filename,
            'status': 'pending'
        })

    except Exception as e:
        logger.error(f"文档上传失败: {e}", exc_info=True)
        return jsonify({'success': False, 'error': str(e)}), 500


@blog_bp.route('/api/blog/upload/<document_id>/status', methods=['GET'])
def get_document_status(document_id):
    """获取文档解析状态"""
    db_service = get_db_service()
    doc = db_service.get_document(document_id)

    if not doc:
        return jsonify({'success': False, 'error': '文档不存在'}), 404

    chunks = db_service.get_chunks_by_document(document_id)
    images = db_service.get_images_by_document(document_id)

    return jsonify({
        'success': True,
        'document_id': document_id,
        'filename': doc.get('filename'),
        'status': doc.get('status'),
        'summary': doc.get('summary'),
        'markdown_length': doc.get('markdown_length', 0),
        'chunks_count': len(chunks),
        'images_count': len(images),
        'error_message': doc.get('error_message'),
        'created_at': doc.get('created_at'),
        'parsed_at': doc.get('parsed_at')
    })


@blog_bp.route('/api/blog/upload/<document_id>', methods=['DELETE'])
def delete_document(document_id):
    """删除文档"""
    db_service = get_db_service()
    doc = db_service.get_document(document_id)

    if not doc:
        return jsonify({'success': False, 'error': '文档不存在'}), 404

    file_path = doc.get('file_path')
    if file_path and os.path.exists(file_path):
        os.remove(file_path)

    db_service.delete_document(document_id)

    return jsonify({'success': True, 'message': '文档已删除'})


@blog_bp.route('/api/blog/documents', methods=['GET'])
def list_documents():
    """列出所有文档"""
    db_service = get_db_service()
    status = request.args.get('status')
    docs = db_service.list_documents(status=status)

    return jsonify({
        'success': True,
        'documents': docs,
        'count': len(docs)
    })


@blog_bp.route('/api/blog/generate', methods=['POST'])
def generate_blog():
    """创建长文博客生成任务"""
    try:
        data = request.get_json()

        if not data:
            return jsonify({'success': False, 'error': '请提供 JSON 数据'}), 400

        topic = data.get('topic', '')
        if not topic:
            return jsonify({'success': False, 'error': '请提供 topic 参数'}), 400

        article_type = data.get('article_type', 'tutorial')
        target_audience = data.get('target_audience', 'intermediate')
        audience_adaptation = data.get('audience_adaptation', 'default')
        target_length = data.get('target_length', 'medium')
        source_material = data.get('source_material', None)
        document_ids = data.get('document_ids', [])
        image_style = data.get('image_style', '')
        generate_cover_video = data.get('generate_cover_video', False)
        video_aspect_ratio = data.get('video_aspect_ratio', '16:9')
        custom_config = data.get('custom_config', None)
        deep_thinking = data.get('deep_thinking', False)
        background_investigation = data.get('background_investigation', True)
        interactive = data.get('interactive', False)

        if target_length == 'custom':
            if not custom_config:
                return jsonify({'success': False, 'error': '自定义模式需要提供 custom_config 参数'}), 400
            try:
                from config import validate_custom_config
                validate_custom_config(custom_config)
            except ValueError as e:
                return jsonify({'success': False, 'error': f'自定义配置验证失败: {str(e)}'}), 400

        auto_selected_document_ids = []
        if not document_ids:
            try:
                auto_selected_document_ids = _auto_select_document_ids(
                    topic=topic,
                    article_type=article_type,
                    target_audience=target_audience,
                )
                document_ids = auto_selected_document_ids
            except Exception as e:
                logger.warning(f"Automatic document retrieval failed, continue without documents: {e}")

        logger.info(f"📝 博客生成请求: topic={topic}, article_type={article_type}, target_audience={target_audience}, audience_adaptation={audience_adaptation}, target_length={target_length}, document_ids={document_ids}, auto_selected_document_ids={auto_selected_document_ids}, image_style={image_style}, generate_cover_video={generate_cover_video}, video_aspect_ratio={video_aspect_ratio}, custom_config={custom_config}")

        blog_service = get_blog_service()
        if not blog_service:
            return jsonify({'success': False, 'error': '博客生成服务不可用'}), 500

        document_knowledge = []
        if document_ids:
            logger.info(f"📄 接收到文档 ID 列表: {document_ids}")
            db_service = get_db_service()
            docs = db_service.get_documents_by_ids(document_ids)
            logger.info(f"📄 从数据库查询到 {len(docs)} 个已就绪的文档")
            for doc in docs:
                markdown = doc.get('markdown_content', '')
                logger.info(f"📄 文档 {doc.get('filename', '')}: status={doc.get('status')}, markdown_length={len(markdown)}")
                if markdown:
                    doc_id = doc.get('id', '')
                    chunks = db_service.get_chunks_by_document(doc_id) if doc_id else []
                    images = db_service.get_images_by_document(doc_id) if doc_id else []
                    document_knowledge.append({
                        'id': doc_id,
                        'file_name': doc.get('filename', ''),
                        'content': markdown,
                        'summary': doc.get('summary', ''),
                        'source_type': 'document',
                        'chunks': chunks,
                        'images': images,
                    })
                    logger.info(
                        f"Document {doc.get('filename', '')}: chunks={len(chunks)}, images={len(images)}"
                    )
            logger.info(f"✅ 加载文档知识: {len(document_knowledge)} 条")

        user = _current_user()
        workspace_id, ws_err = _resolve_workspace(user, data)
        if ws_err is not None:
            return ws_err
        rejected = _quota_rejection(user)
        if rejected is not None:
            return rejected

        payload = {
            'topic': topic,
            'article_type': article_type,
            'target_audience': target_audience,
            'audience_adaptation': audience_adaptation,
            'target_length': target_length,
            'source_material': source_material,
            'document_ids': document_ids,
            'document_knowledge': document_knowledge,
            'image_style': image_style,
            'generate_cover_video': generate_cover_video,
            'video_aspect_ratio': video_aspect_ratio,
            'custom_config': custom_config,
            'deep_thinking': deep_thinking,
            'background_investigation': background_investigation,
            'interactive': interactive,
            'user_id': user.user_id,
            'workspace_id': workspace_id,
            'tenant_id': str(getattr(user, 'tenant_id', None) or 'default'),
        }

        if _use_redis_queue():
            task_id, err = _enqueue_blog_task(payload)
            if err:
                return err
        else:
            task_manager = get_task_manager()
            task_id = task_manager.create_task()

            _record_task_to_queue(task_id, topic, article_type, target_length, image_style)

            blog_service.generate_async(
                task_id=task_id,
                task_manager=task_manager,
                app=current_app._get_current_object(),
                **payload,
            )

        return jsonify({
            'success': True,
            'task_id': task_id,
            'message': '博客生成任务已创建，请订阅 /api/tasks/{task_id}/stream 获取进度',
            'document_count': len(document_knowledge),
            'document_ids': document_ids,
            'auto_selected_document_ids': auto_selected_document_ids,
        }), 202

    except Exception as e:
        logger.error(f"创建博客生成任务失败: {e}", exc_info=True)
        return jsonify({'success': False, 'error': str(e)}), 500


@blog_bp.route('/api/blog/generate/mini', methods=['POST'])
def generate_blog_mini():
    """创建 Mini 版博客生成任务（1个章节，完整流程）"""
    try:
        data = request.get_json()

        if not data:
            return jsonify({'success': False, 'error': '请提供 JSON 数据'}), 400

        topic = data.get('topic', '')
        if not topic:
            return jsonify({'success': False, 'error': '请提供 topic 参数'}), 400

        article_type = data.get('article_type', 'tutorial')
        audience_adaptation = data.get('audience_adaptation', 'default')
        image_style = data.get('image_style', '')
        generate_cover_video = data.get('generate_cover_video', False)
        video_aspect_ratio = data.get('video_aspect_ratio', '16:9')

        logger.info(f"📝 Mini 博客生成请求: topic={topic}, article_type={article_type}, audience_adaptation={audience_adaptation}, image_style={image_style}, generate_cover_video={generate_cover_video}, video_aspect_ratio={video_aspect_ratio}")

        blog_service = get_blog_service()
        if not blog_service:
            return jsonify({'success': False, 'error': '博客生成服务不可用'}), 500

        user = _current_user()
        workspace_id, ws_err = _resolve_workspace(user, data)
        if ws_err is not None:
            return ws_err
        rejected = _quota_rejection(user)
        if rejected is not None:
            return rejected

        payload = {
            'topic': topic,
            'article_type': article_type,
            'target_audience': 'intermediate',
            'audience_adaptation': audience_adaptation,
            'target_length': 'mini',
            'source_material': None,
            'document_ids': [],
            'document_knowledge': [],
            'image_style': image_style,
            'generate_cover_video': generate_cover_video,
            'video_aspect_ratio': video_aspect_ratio,
            'custom_config': None,
            'user_id': user.user_id,
            'workspace_id': workspace_id,
            'tenant_id': str(getattr(user, 'tenant_id', None) or 'default'),
        }

        if _use_redis_queue():
            task_id, err = _enqueue_blog_task(payload)
            if err:
                return err
        else:
            task_manager = get_task_manager()
            task_id = task_manager.create_task()

            _record_task_to_queue(task_id, topic, article_type, 'mini', image_style)

            blog_service.generate_async(
                task_id=task_id,
                task_manager=task_manager,
                app=current_app._get_current_object(),
                **payload,
            )

        return jsonify({
            'success': True,
            'task_id': task_id,
            'message': 'Mini 博客生成任务已创建（1个章节完整流程），请订阅 /api/tasks/{task_id}/stream 获取进度'
        }), 202

    except Exception as e:
        logger.error(f"创建 Mini 博客生成任务失败: {e}", exc_info=True)
        return jsonify({'success': False, 'error': str(e)}), 500


@blog_bp.route('/api/blog/generate/sync', methods=['POST'])
def generate_blog_sync():
    """同步生成长文博客 (适用于短文章或测试)"""
    try:
        data = request.get_json()

        if not data:
            return jsonify({'success': False, 'error': '请提供 JSON 数据'}), 400

        topic = data.get('topic', '')
        if not topic:
            return jsonify({'success': False, 'error': '请提供 topic 参数'}), 400

        article_type = data.get('article_type', 'tutorial')
        target_audience = data.get('target_audience', 'intermediate')
        target_length = data.get('target_length', 'medium')
        source_material = data.get('source_material', None)

        blog_service = get_blog_service()
        if not blog_service:
            return jsonify({'success': False, 'error': '博客生成服务不可用'}), 500

        result = blog_service.generate_sync(
            topic=topic,
            article_type=article_type,
            target_audience=target_audience,
            target_length=target_length,
            source_material=source_material
        )

        return jsonify(result)

    except Exception as e:
        logger.error(f"博客生成失败: {e}", exc_info=True)
        return jsonify({'success': False, 'error': str(e)}), 500


@blog_bp.route('/api/blog/enhance-topic', methods=['POST'])
def enhance_topic():
    """优化用户输入的主题（Prompt 增强）"""
    try:
        data = request.get_json()
        if not data:
            return jsonify({'success': False, 'error': '请提供 JSON 数据'}), 400

        topic = data.get('topic', '').strip()
        if not topic:
            return jsonify({'success': False, 'error': '请提供 topic 参数'}), 400

        blog_service = get_blog_service()
        if not blog_service:
            return jsonify({'success': False, 'error': '博客生成服务不可用'}), 500

        enhanced = blog_service.enhance_topic(topic)

        return jsonify({
            'success': True,
            'enhanced_topic': enhanced or topic,
            'original': topic,
        })

    except Exception as e:
        logger.error(f"主题优化失败: {e}", exc_info=True)
        return jsonify({'success': False, 'error': str(e)}), 500


@blog_bp.route('/api/blog/polish-selection', methods=['POST'])
def polish_selection():
    """对选中的局部文本进行润色"""
    try:
        data = request.get_json()
        if not data:
            return jsonify({'success': False, 'error': '请提供 JSON 数据'}), 400
        selected_text = (data.get('selected_text') or '').strip()
        instruction = (data.get('instruction') or '').strip()

        if not selected_text:
            return jsonify({'success': False, 'error': '请提供 selected_text 参数'}), 400

        blog_service = get_blog_service()
        if not blog_service:
            return jsonify({'success': False, 'error': '博客生成服务不可用'}), 500

        polished_text = blog_service.polish_selection(selected_text, instruction=instruction)

        return jsonify({
            'success': True,
            'polished_text': polished_text or selected_text,
        })

    except Exception as e:
        logger.error(f"文本润色失败: {e}", exc_info=True)
        return jsonify({'success': False, 'error': str(e)}), 500


def _check_task_ownership(task_id: str, permission: str = "task:approve"):
    """任务访问校验（阶段 3）：优先工作流映射的空间成员/角色（如 approver 可审批同空间任务）；
    回落到 task_queue.user_id 归属校验（本人/admin；不存在或无归属信息放行给后续 404 逻辑）。"""
    from services.auth.context import current_user_context
    from services.db.connection import connection_scope, resolve_db_config
    from services.task_access import decide_access

    user = current_user_context()
    decision, _ = decide_access(user, task_id, permission)
    if decision == "deny":
        return jsonify({'success': False, 'error': '任务不存在'}), 404
    if decision == "allow":
        return None
    try:
        db_path = None if resolve_db_config().backend == "mysql" else os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "task_queue.db"
        )
        with connection_scope(db_path) as conn:
            row = conn.execute("SELECT user_id FROM task_queue WHERE id = ?", (task_id,)).fetchone()
    except Exception:
        return None
    if row is None:
        return None
    owner = (row["user_id"] or "").strip()
    if owner and not user.is_admin and owner != user.user_id:
        return jsonify({'success': False, 'error': '任务不存在'}), 404
    return None


@blog_bp.route('/api/tasks/<task_id>/resume', methods=['POST'])
def resume_task(task_id):
    """恢复中断的任务（101.113 LangGraph interrupt 方案）"""
    try:
        data = request.get_json() or {}
        action = data.get('action', 'accept')
        outline = data.get('outline', None)

        if action not in ('accept', 'edit'):
            return jsonify({'success': False, 'error': 'action 必须是 accept 或 edit'}), 400

        if action == 'edit' and not outline:
            return jsonify({'success': False, 'error': 'edit 操作需要提供 outline'}), 400

        blog_service = get_blog_service()
        if not blog_service:
            return jsonify({'success': False, 'error': '博客生成服务不可用'}), 500

        denied = _check_task_ownership(task_id)
        if denied is not None:
            return denied

        # 按持久化引擎归属分派：Temporal 任务走审批 Signal（round + request_id 去重）；
        # 旧任务（无映射 / engine=python）走原 Worker 恢复通道
        temporal_resp = _resume_via_temporal(task_id, action, outline, data)
        if temporal_resp is not None:
            return temporal_resp

        if _use_redis_queue():
            return _resume_via_worker(task_id, action, outline)

        success = blog_service.resume_generation(task_id, action=action, outline=outline)
        if not success:
            return jsonify({'success': False, 'error': '任务不存在或未在等待确认'}), 404

        return jsonify({'success': True, 'message': '任务已恢复'})

    except Exception as e:
        logger.error(f"任务恢复失败: {e}", exc_info=True)
        return jsonify({'success': False, 'error': str(e)}), 500


def _resume_via_temporal(task_id: str, action: str, outline, data=None):
    """Temporal 路径审批转发；任务不属于 Temporal 引擎时返回 None（回落旧路径）。"""
    try:
        from services.auth.context import current_user_context
        from services.workflow_engine.approval import get_approval_handler

        handler = get_approval_handler()
        if not handler.is_temporal_task(task_id):
            return None
        data = data or {}
        user = current_user_context()
        request_id = str(data.get('request_id') or request.headers.get('X-Request-Id') or '')
        round_no = data.get('round')
        status, body = handler.submit_approval(
            task_id,
            action,
            outline,
            request_id=request_id,
            actor=user.user_id,
            round_no=int(round_no) if round_no is not None else None,
            tenant_id=str(getattr(user, 'tenant_id', None) or ''),
            is_admin=bool(getattr(user, 'is_admin', False)),
        )
        if body.get('duplicate'):
            body['message'] = '审批请求已处理（幂等）'
        return jsonify(body), status
    except Exception as exc:
        logger.warning(f"Temporal 审批转发失败: {exc}", exc_info=True)
        return jsonify({'success': False, 'error': '审批服务暂不可用'}), 503


def _resume_via_worker(task_id: str, action: str, outline):
    """Redis 模式：按 task_queue.interrupt_worker 把 resume 指令发到持有中断任务的 Worker。"""
    from services.queue_redis import RedisTaskQueue, stream_key
    from services.task_queue.db import TaskDB
    from utils.async_runtime import run_coroutine_sync

    task = run_coroutine_sync(TaskDB().get_task(task_id))
    if task is None:
        return jsonify({'success': False, 'error': '任务不存在'}), 404
    if not task.interrupt_worker:
        return jsonify({'success': False, 'error': '任务不存在或未在等待确认'}), 404
    from datetime import datetime

    if task.interrupt_expires_at and task.interrupt_expires_at < datetime.now():
        return jsonify({'success': False, 'error': '任务已中断超时，请重新发起'}), 409
    if task.interrupt_worker == "__local__":
        # 降级：中断发生在本进程（未配置 Worker）时直接本地 resume
        blog_service = get_blog_service()
        if blog_service and blog_service.resume_generation(task_id, action=action, outline=outline):
            return jsonify({'success': True, 'message': '任务已恢复'})
        return jsonify({'success': False, 'error': '任务不存在或未在等待确认'}), 404

    RedisTaskQueue().publish_resume(task.interrupt_worker, {
        'task_id': task_id,
        'action': action,
        'outline': outline,
    })
    # 事件流告知客户端已确认
    try:
        from services.queue_redis import RedisEventStream
        RedisEventStream().publish(task_id, 'progress', {
            'stage': 'outline_confirmed',
            'message': '大纲已确认，等待 Worker 恢复执行' if action == 'accept' else '大纲已修改，等待 Worker 恢复执行',
        })
    except Exception:
        pass
    return jsonify({'success': True, 'message': '任务已恢复'})


@blog_bp.route('/api/tasks/<task_id>/confirm-outline', methods=['POST'])
def confirm_outline(task_id):
    """确认大纲 — 兼容旧接口，内部转发到 resume"""
    return resume_task(task_id)


@blog_bp.route('/api/blog/<blog_id>/evaluate', methods=['POST'])
def evaluate_article(blog_id):
    """评估文章质量"""
    try:
        db_service = get_db_service()
        blog = db_service.get_history(blog_id)
        if not blog:
            return jsonify({'success': False, 'error': '文章不存在'}), 404

        blog_service = get_blog_service()
        if not blog_service:
            return jsonify({'success': False, 'error': '博客生成服务不可用'}), 500

        content = blog.get('markdown_content', '') or blog.get('content', '')
        title = blog.get('topic', '') or blog.get('title', '')
        article_type = blog.get('article_type', '')

        evaluation = blog_service.evaluate_article(content, title=title, article_type=article_type)

        return jsonify({
            'success': True,
            'evaluation': evaluation,
        })

    except Exception as e:
        logger.error(f"文章评估失败: {e}", exc_info=True)
        return jsonify({'success': False, 'error': str(e)}), 500


@blog_bp.route('/api/blog/<blog_id>/content', methods=['PUT'])
def update_blog_content(blog_id):
    """更新博客正文，并在可用时同步回写原始 outputs Markdown 文件"""
    try:
        data = request.get_json()
        if not data:
            return jsonify({'success': False, 'error': '请提供 JSON 数据'}), 400

        markdown = data.get('markdown', '')
        saved_path = data.get('saved_path', '')

        if not isinstance(markdown, str) or not markdown.strip():
            return jsonify({'success': False, 'error': 'markdown 不能为空'}), 400

        db_service = get_db_service()
        blog = db_service.get_history(blog_id)
        if not blog:
            return jsonify({'success': False, 'error': '文章不存在'}), 404

        updated = db_service.update_history_markdown(blog_id, markdown)
        if not updated:
            return jsonify({'success': False, 'error': '更新正文失败'}), 500

        file_updated = False
        if isinstance(saved_path, str) and saved_path.strip():
            requested_path = Path(saved_path).resolve()
            outputs_dir = Path(os.path.dirname(os.path.dirname(__file__))) / 'outputs'
            outputs_dir = outputs_dir.resolve()

            try:
                if os.path.commonpath([str(requested_path), str(outputs_dir)]) != str(outputs_dir):
                    return jsonify({'success': False, 'error': '保存路径不合法'}), 400
            except ValueError:
                return jsonify({'success': False, 'error': '保存路径不合法'}), 400

            if not requested_path.exists():
                return jsonify({'success': False, 'error': '原始 Markdown 文件不存在'}), 404

            # 确保目标是常规 Markdown 文件，而不是目录或特殊文件
            if not requested_path.is_file():
                return jsonify({'success': False, 'error': '原始 Markdown 文件不是常规文件'}), 400

            if requested_path.suffix.lower() not in {'.md', '.markdown'}:
                return jsonify({'success': False, 'error': '仅支持 .md 或 .markdown 文件'}), 400

            try:
                atomic_write(str(requested_path), markdown, encoding='utf-8')
            except (OSError, IOError) as e:
                logger.error(f"写入 Markdown 文件失败: {e}", exc_info=True)
                return jsonify({'success': False, 'error': '写入原始 Markdown 文件失败'}), 500
            file_updated = True

        return jsonify({
            'success': True,
            'blog_id': blog_id,
            'file_updated': file_updated,
        })

    except Exception as e:
        logger.error(f"更新博客正文失败: {e}", exc_info=True)
        return jsonify({'success': False, 'error': str(e)}), 500
