import os
import logging
from flask import Flask
from flask_cors import CORS

from config import get_config

logger = logging.getLogger(__name__)


def build_health_payload() -> tuple:
    """返回 (payload, http_status)。database 始终探活；redis 仅在 Redis 相关后端启用时探活。"""
    from services.db.connection import ping as db_ping
    from services.redis_client import ping as redis_ping

    db_ok = db_ping()
    db_backend = os.environ.get('DB_BACKEND', 'sqlite').lower() or 'sqlite'
    components = {
        'database': {'backend': db_backend, 'ok': db_ok},
    }
    configured = os.environ.get('QUEUE_BACKEND', 'local').lower() == 'redis' or \
        os.environ.get('RATE_LIMIT_BACKEND', 'local').lower() == 'redis'

    redis_ok = True
    if configured:
        redis_ok = redis_ping()
        components['redis'] = {'ok': redis_ok}
        components['mysql'] = {'ok': db_ok}
    else:
        components['redis'] = {'ok': True, 'skipped': True}
        components['mysql'] = {'ok': db_ok}

    healthy = db_ok and redis_ok
    # 阶段 2 端到端监控：Temporal 链路启用时才探活 TS 控制面（未启用为 skipped，不阻断健康检查）
    try:
        from services.workflow_engine.observability import workflow_components

        wf_components = workflow_components()
        components.update(wf_components)
        workflow_ts_ok = bool((wf_components.get('workflow_ts') or {}).get('ok', True))
        if (wf_components.get('workflow_engine') or {}).get('enabled') and not workflow_ts_ok:
            healthy = False
    except Exception as exc:  # 观测失败不影响健康检查主路径
        components['workflow_engine'] = {'ok': True, 'error': str(exc)[:120]}
    strict = os.environ.get('HEALTH_STRICT', 'false').lower() == 'true'
    payload = {
        'status': 'ok' if healthy else 'degraded',
        'service': 'enterprise-knowledge-base',
        'components': components,
        'mysql': components['mysql'],
        'redis': components['redis'],
    }
    status_code = 200 if (healthy or not strict) else 503
    return payload, status_code


def build_health_response():
    from flask import jsonify

    payload, status_code = build_health_payload()
    return jsonify(payload), status_code


def create_app(config_class=None):
    """创建 Flask 应用"""
    app = Flask(__name__, 
                static_folder=os.path.join(os.path.dirname(os.path.dirname(__file__)), 'static'))
    
    # 加载配置
    if config_class is None:
        config_class = get_config()
    app.config.from_object(config_class)
    
    # 设置日志级别
    log_level = getattr(logging, app.config.get('LOG_LEVEL', 'INFO'))
    logging.getLogger().setLevel(log_level)
    
    # CORS
    CORS(app, origins=app.config.get('CORS_ORIGINS', ['*']))
    
    # 确保目录存在
    try:
        os.makedirs(app.config.get('OUTPUT_FOLDER', 'outputs'), exist_ok=True)
        os.makedirs(os.path.join(app.config.get('OUTPUT_FOLDER', 'outputs'), 'images'), exist_ok=True)
        os.makedirs(os.path.join(app.config.get('OUTPUT_FOLDER', 'outputs'), 'videos'), exist_ok=True)
    except (OSError, IOError):
        pass
    
    # 初始化各种服务
    init_services(app)

    # 注册 Blueprints
    register_blueprints(app)

    # 阶段 H：请求级用户身份解析（Bearer token / X-User-Id / user_id）与归属上下文
    try:
        from services.auth.context import install_user_context
        install_user_context(app)
    except Exception as exc:  # pragma: no cover - 不应阻断启动
        logger.warning("用户上下文钩子注册失败: %s", exc)

    # 健康检查（§2.5：数据库 / Redis 探活；HEALTH_STRICT=true 时任一不可用返回 503）
    @app.route('/health')
    def health_check():
        return build_health_response()

    @app.route('/api/workflow/metrics')
    def workflow_metrics():
        """阶段 2 观测指标快照：积压/待审批/终态同步延迟/事件补发/审批补投/LLM 成本（内部/运维用，非管理员 403）。"""
        from flask import jsonify
        from services.auth.context import current_user_context
        from services.workflow_engine.observability import metrics_snapshot

        user = current_user_context()
        if not bool(getattr(user, 'is_admin', False)):
            return jsonify({'success': False, 'error': '仅管理员可访问'}), 403
        return jsonify({'success': True, 'metrics': metrics_snapshot()})

    @app.route('/api/workflow/tasks/<task_id>/trace')
    def workflow_task_trace(task_id: str):
        """按任务 ID 的故障定位聚合（映射/审批/事件/模型调用/节点审计/成本）；本人或管理员。"""
        from flask import jsonify
        from services.auth.context import current_user_context
        from services.workflow_engine.observability import task_trace
        from services.workflow_engine.store import WorkflowStore

        user = current_user_context()
        mapping = WorkflowStore().get_map(task_id) or {}
        owner = str(mapping.get('owner_id') or '')
        if not bool(getattr(user, 'is_admin', False)) and owner and owner != user.user_id:
            return jsonify({'success': False, 'error': '任务不存在'}), 404
        return jsonify({'success': True, 'trace': task_trace(task_id)})

    @app.route('/ready')
    def readiness_check():
        """Lightweight readiness endpoint for local and container deployment."""
        from services.database_service import get_db_service
        try:
            get_db_service().list_documents(limit=1)
        except Exception as exc:
            return {'status': 'not_ready', 'error': str(exc)}, 503
        return {'status': 'ready', 'service': 'enterprise-knowledge-base'}

    logger.info("Vibe Blog 后端应用已启动")
    return app

def init_services(app):
    """初始化应用服务"""
    from services import (
        init_llm_service,
        init_image_service,
        get_search_service,
        get_llm_service,
    )
    from services.oss_service import init_oss_service, get_oss_service
    from services.video_service import init_video_service, get_video_service
    from services.database_service import init_db_service
    from services.file_parser_service import init_file_parser
    from services.knowledge_service import init_knowledge_service
    from services.enterprise_workflow import init_workflow_store
    from routes.blog_routes import init_blog_services

    # 1. LLM
    init_llm_service(app.config)
    
    # 2. Image
    app.config['IMAGE_OUTPUT_FOLDER'] = os.path.join(app.config.get('OUTPUT_FOLDER', 'outputs'), 'images')
    init_image_service(app.config)
    
    # 3. OSS
    init_oss_service(app.config)
    oss_service = get_oss_service()
    if oss_service and oss_service.is_available:
        logger.info("OSS 服务已初始化")
    else:
        logger.warning("OSS 服务不可用，封面动画功能将受限")
        
    # 4. Video
    init_video_service(app.config)
    video_service = get_video_service()
    if video_service and video_service.is_available():
        logger.info("视频生成服务已初始化")
    else:
        logger.warning("视频生成服务不可用")
        
    # 5. DB & Knowledge
    init_db_service()
    init_knowledge_service(
        max_content_length=app.config.get('KNOWLEDGE_MAX_CONTENT_LENGTH', 8000)
    )
    init_workflow_store()
    
    # 6. Search & Blog
    # 兼容旧初始化流程：这里会额外初始化 Serper / 搜狗，并保留旧日志语义。
    init_blog_services(app.config)
        
    # 7. File Parser
    # 始终初始化：未配置 MINERU_TOKEN 时 PDF 走本地 pypdf 提取，DOCX/PPTX/MD/TXT 不依赖 MinerU
    mineru_token = app.config.get('MINERU_TOKEN', '')
    upload_folder = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'uploads')
    try:
        os.makedirs(upload_folder, exist_ok=True)
    except (OSError, IOError):
        # Vercel fallback
        import tempfile
        upload_folder = tempfile.gettempdir()
        logger.warning(f"无法创建 uploads 目录，使用临时目录: {upload_folder}")

    init_file_parser(
        mineru_token=mineru_token,
        mineru_api_base=app.config.get('MINERU_API_BASE', 'https://mineru.net'),
        upload_folder=upload_folder,
        pdf_max_pages=int(os.getenv('PDF_MAX_PAGES', '15')),
        docling_enabled=app.config.get('DOCLING_ENABLED', False),
        docling_max_pages=app.config.get('DOCLING_MAX_PAGES', 100),
    )
    if mineru_token or app.config.get('DOCLING_ENABLED', False):
        logger.info("文件解析服务已初始化（MinerU/Docling）")
    else:
        logger.info("文件解析服务已初始化（MINERU_TOKEN 未配置，PDF 使用本地 pypdf 提取，扫描件需配置 MINERU_TOKEN 启用 OCR）")

    try:
        from services.connector_schedule_service import init_connector_schedule_service
        app.connector_schedule_service = init_connector_schedule_service(app)
    except Exception as exc:
        logger.warning("Connector scheduler unavailable: %s", exc)

    # 8. TaskQueue + CronScheduler (Optional)
    try:
        from utils.async_runtime import run_coroutine_sync
        from services.task_queue import TaskQueueManager
        from services.task_queue.cron_scheduler import CronScheduler
        from routes.queue_routes import init_queue_routes
        from routes.scheduler_routes import init_scheduler_routes

        backend_dir = os.path.dirname(os.path.dirname(__file__))
        db_path = os.path.join(backend_dir, 'data', 'task_queue.db')
        queue_manager = TaskQueueManager(db_path=db_path, max_concurrent=2)
        run_coroutine_sync(queue_manager.init(), timeout=30)

        init_queue_routes(queue_manager)
        app.queue_manager = queue_manager

        cron_scheduler = CronScheduler(queue_manager, db_path=db_path)
        run_coroutine_sync(cron_scheduler.start(), timeout=30)
        init_scheduler_routes(cron_scheduler)

        logger.info("任务排队系统已初始化 (TaskQueueManager + CronScheduler)")
    except Exception as e:
        logger.warning(f"任务排队系统初始化失败 (可选模块): {e}")

    # 9. Chat / Writing Session (Optional)
    try:
        from services.chat.writing_session import WritingSessionManager
        from services.chat.agent_dispatcher import AgentDispatcher
        from routes.chat_routes import init_chat_service

        backend_dir = os.path.dirname(os.path.dirname(__file__))
        chat_db_path = os.path.join(backend_dir, 'data', 'writing_sessions.db')
        os.makedirs(os.path.dirname(chat_db_path), exist_ok=True)
        chat_session_mgr = WritingSessionManager(db_path=chat_db_path)
        from services.knowledge_service import get_knowledge_service
        chat_dispatcher = AgentDispatcher(
            llm_client=get_llm_service(),
            search_service=get_search_service(),
            knowledge_service=get_knowledge_service(),
        )
        init_chat_service(chat_session_mgr, chat_dispatcher)
        logger.info("对话式写作服务已初始化")
    except Exception as e:
        logger.warning(f"对话式写作服务初始化失败 (可选模块): {e}")

    # 10. Reviewer (Optional)
    if os.environ.get('REVIEWER_ENABLED', 'false').lower() == 'true':
        try:
            from vibe_reviewer import init_reviewer_service

            reviewer_search_service = None
            try:
                reviewer_search_service = get_search_service()
            except Exception:
                pass

            init_reviewer_service(
                llm_service=get_llm_service(),
                search_service=reviewer_search_service,
            )
            logger.info("vibe-reviewer 模块已初始化")
        except Exception as e:
            logger.warning(f"vibe-reviewer 模块初始化失败: {e}")

def register_blueprints(app):
    """注册路由蓝图"""
    from routes import register_all_blueprints

    register_all_blueprints(app)
    
    # Reviewer Routes (External module)
    if os.environ.get('REVIEWER_ENABLED', 'false').lower() == 'true':
        try:
            from vibe_reviewer.api import register_reviewer_routes
            register_reviewer_routes(app)
        except ImportError:
            pass
