"""
数据库服务 - 管理文档元数据和知识块
存储后端由环境变量 DB_BACKEND 决定：sqlite（默认）/ mysql
"""
import os
import json
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Optional, List, Dict, Any
from datetime import datetime
import logging

from services.db.connection import (
    SqliteConnection,
    connect_mysql,
    is_mysql_backend,
    resolve_db_config,
)
from services.db.dialect import ensure_column, ensure_index, get_dialect, mysql_column_decl
from services.db.schema import (
    ARCHIVE_COLUMNS,
    OWNERSHIP_COLUMNS,
    apply_infra_schema,
    ensure_columns,
)

logger = logging.getLogger(__name__)


class DatabaseService:
    """数据库服务（SQLite / MySQL 双后端）"""

    def __init__(self, db_path: str = None):
        """
        初始化数据库服务

        Args:
            db_path: 数据库文件路径，默认为 backend/data/banana_blog.db
                    在 Vercel 等只读环境中，自动使用内存数据库
        """
        if db_path is None:
            # 默认路径: backend/data/banana_blog.db
            base_dir = Path(__file__).parent.parent
            db_path = str(base_dir / "data" / "banana_blog.db")

        self.db_path = db_path
        self._mysql = is_mysql_backend()
        self._dialect = get_dialect(resolve_db_config().backend)

        if not self._mysql:
            # 尝试创建目录，如果失败则使用内存数据库
            try:
                Path(db_path).parent.mkdir(parents=True, exist_ok=True)
            except (OSError, IOError):
                # Vercel 环境是只读的，使用内存数据库
                logger.warning(f"无法创建数据库目录，使用内存数据库")
                self.db_path = ":memory:"

        # 初始化表
        self._init_tables()
        logger.info(f"数据库服务已初始化: {self.db_path if not self._mysql else 'mysql'}")

    @contextmanager
    def get_connection(self):
        """获取数据库连接的上下文管理器"""
        if self._mysql:
            conn = connect_mysql()
        else:
            conn = SqliteConnection(self.db_path)
        try:
            yield conn
            conn.commit()
        except Exception as e:
            conn.rollback()
            raise e
        finally:
            conn.close()

    def _table_columns(self, conn, table: str) -> List[str]:
        return self._dialect.table_columns(conn, table)

    def _migrate_add_column(self, conn, table: str, column: str, decl: str) -> bool:
        """幂等补列；MySQL 下把 SQLite 声明翻译成可执行声明（TEXT DEFAULT -> VARCHAR，TIMESTAMP -> DATETIME）。"""
        target = mysql_column_decl(decl) if self._mysql else decl
        return ensure_column(conn, table, column, target, self._dialect)

    def _migrate_ensure_index(self, conn, index_name: str, table: str, columns: str) -> None:
        ensure_index(conn, index_name, table, columns, self._dialect)

    def _init_tables(self):
        """初始化数据库表"""
        from services.db.dialect import apply_ddl
        with self.get_connection() as conn:
            apply_ddl(conn, '''
                -- 文档表：存储上传的文档元数据
                CREATE TABLE IF NOT EXISTS documents (
                    id TEXT PRIMARY KEY,
                    filename TEXT NOT NULL,
                    file_path TEXT NOT NULL,
                    file_size INTEGER NOT NULL,
                    file_type TEXT NOT NULL,
                    status TEXT DEFAULT 'pending',
                    markdown_content TEXT,
                    unified_document TEXT,
                    markdown_length INTEGER DEFAULT 0,
                    summary TEXT,
                    embedding TEXT,
                    embedding_model TEXT,
                    embedding_dim INTEGER,
                    mineru_folder TEXT,
                    source TEXT DEFAULT 'upload',
                    source_id TEXT,
                    checksum TEXT,
                    tenant_id TEXT DEFAULT 'default',
                    owner_id TEXT DEFAULT 'anonymous',
                    visibility TEXT DEFAULT 'tenant',
                    allowed_user_ids TEXT DEFAULT '[]',
                    allowed_role_ids TEXT DEFAULT '[]',
                    allowed_group_ids TEXT DEFAULT '[]',
                    deleted_at TIMESTAMP,
                    error_message TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    parsed_at TIMESTAMP,
                    storage_uri TEXT,
                    storage_backend TEXT DEFAULT 'local',
                    category TEXT DEFAULT '',
                    version INTEGER DEFAULT 1,
                    ai_overview TEXT,
                    overview_generated_at TIMESTAMP
                );

                CREATE TABLE IF NOT EXISTS document_versions (
                    id TEXT PRIMARY KEY,
                    document_id TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    filename TEXT,
                    markdown_content TEXT,
                    summary TEXT,
                    storage_uri TEXT,
                    file_size INTEGER DEFAULT 0,
                    created_by TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (document_id) REFERENCES documents(id) ON DELETE CASCADE
                );
                
                -- 知识分块表：存储文档的分块内容（二期新增）
                CREATE TABLE IF NOT EXISTS knowledge_chunks (
                    id TEXT PRIMARY KEY,
                    document_id TEXT NOT NULL,
                    chunk_index INTEGER NOT NULL,
                    chunk_type TEXT DEFAULT 'text',
                    parent_id TEXT,
                    heading_path TEXT,
                    title TEXT,
                    content TEXT NOT NULL,
                    search_text TEXT,
                    image_index INTEGER,
                    page_num INTEGER,
                    slide_num INTEGER,
                    token_count INTEGER,
                    start_pos INTEGER,
                    end_pos INTEGER,
                    embedding TEXT,
                    embedding_model TEXT,
                    embedding_dim INTEGER,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (document_id) REFERENCES documents(id) ON DELETE CASCADE
                );
                
                -- 文档图片表：存储 PDF 中提取的图片及摘要（二期新增）
                CREATE TABLE IF NOT EXISTS document_images (
                    id TEXT PRIMARY KEY,
                    document_id TEXT NOT NULL,
                    image_index INTEGER NOT NULL,
                    image_path TEXT NOT NULL,
                    caption TEXT,
                    ocr_text TEXT,
                    image_embedding TEXT,
                    image_embedding_model TEXT,
                    image_embedding_dim INTEGER,
                    page_num INTEGER,
                    slide_num INTEGER,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (document_id) REFERENCES documents(id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS connector_sync_records (
                    id TEXT PRIMARY KEY,
                    connector_id TEXT NOT NULL,
                    source_id TEXT NOT NULL,
                    document_id TEXT,
                    tenant_id TEXT DEFAULT 'default',
                    owner_id TEXT DEFAULT 'anonymous',
                    checksum TEXT,
                    revision TEXT,
                    sync_status TEXT NOT NULL,
                    change_type TEXT,
                    sync_duration_ms INTEGER,
                    error_message TEXT,
                    last_synced_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(connector_id, source_id)
                );

                CREATE TABLE IF NOT EXISTS connector_sync_jobs (
                    id TEXT PRIMARY KEY,
                    connector_id TEXT NOT NULL,
                    tenant_id TEXT DEFAULT 'default',
                    owner_id TEXT DEFAULT 'anonymous',
                    payload TEXT NOT NULL,
                    status TEXT NOT NULL,
                    progress INTEGER NOT NULL DEFAULT 0,
                    attempt_count INTEGER NOT NULL DEFAULT 0,
                    result_json TEXT,
                    error_message TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );

                CREATE TABLE IF NOT EXISTS connector_sync_schedules (
                    id TEXT PRIMARY KEY,
                    connector_id TEXT NOT NULL,
                    tenant_id TEXT DEFAULT 'default',
                    owner_id TEXT DEFAULT 'anonymous',
                    payload TEXT NOT NULL,
                    interval_seconds INTEGER NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    next_run_at TIMESTAMP NOT NULL,
                    last_run_at TIMESTAMP,
                    last_job_id TEXT,
                    consecutive_failures INTEGER NOT NULL DEFAULT 0,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );

                CREATE TABLE IF NOT EXISTS connector_sync_dead_letters (
                    id TEXT PRIMARY KEY,
                    job_id TEXT NOT NULL,
                    connector_id TEXT NOT NULL,
                    tenant_id TEXT DEFAULT 'default',
                    owner_id TEXT DEFAULT 'anonymous',
                    payload TEXT NOT NULL,
                    error_message TEXT NOT NULL,
                    attempt_count INTEGER NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );

                CREATE TABLE IF NOT EXISTS retrieval_audit_logs (
                    id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    query TEXT NOT NULL,
                    result_count INTEGER NOT NULL DEFAULT 0,
                    latency_ms INTEGER NOT NULL DEFAULT 0,
                    no_answer INTEGER NOT NULL DEFAULT 0,
                    trace_json TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
                
                -- 历史记录表：存储问答历史快照
                CREATE TABLE IF NOT EXISTS history_records (
                    id TEXT PRIMARY KEY,
                    topic TEXT NOT NULL,
                    article_type TEXT DEFAULT 'tutorial',
                    target_length TEXT DEFAULT 'medium',
                    markdown_content TEXT,
                    outline TEXT,
                    sections_count INTEGER DEFAULT 0,
                    code_blocks_count INTEGER DEFAULT 0,
                    images_count INTEGER DEFAULT 0,
                    review_score INTEGER DEFAULT 0,
                    cover_image TEXT,
                    cover_video TEXT,
                    target_sections_count INTEGER,
                    target_images_count INTEGER,
                    target_code_blocks_count INTEGER,
                    target_word_count INTEGER,
                    citations TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
                
                -- 书籍表：存储聚合的教程书籍
                CREATE TABLE IF NOT EXISTS books (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    description TEXT,
                    theme TEXT DEFAULT 'general',
                    cover_image TEXT,
                    outline TEXT,
                    chapters_count INTEGER DEFAULT 0,
                    total_word_count INTEGER DEFAULT 0,
                    blogs_count INTEGER DEFAULT 0,
                    status TEXT DEFAULT 'active',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
                
                -- 书籍章节表：存储书籍的章节结构
                CREATE TABLE IF NOT EXISTS book_chapters (
                    id TEXT PRIMARY KEY,
                    book_id TEXT NOT NULL,
                    chapter_index INTEGER NOT NULL,
                    chapter_title TEXT NOT NULL,
                    section_index TEXT,
                    section_title TEXT,
                    blog_id TEXT,
                    has_content INTEGER DEFAULT 0,
                    word_count INTEGER DEFAULT 0,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (book_id) REFERENCES books(id) ON DELETE CASCADE,
                    FOREIGN KEY (blog_id) REFERENCES history_records(id) ON DELETE SET NULL
                );
                
                -- 创建索引
                CREATE INDEX IF NOT EXISTS idx_documents_status ON documents(status);
                CREATE INDEX IF NOT EXISTS idx_documents_created_at ON documents(created_at);
                CREATE INDEX IF NOT EXISTS idx_chunks_document_id ON knowledge_chunks(document_id);
                CREATE INDEX IF NOT EXISTS idx_chunks_type ON knowledge_chunks(chunk_type);
                CREATE INDEX IF NOT EXISTS idx_images_document_id ON document_images(document_id);
                CREATE INDEX IF NOT EXISTS idx_connector_sync_jobs_status ON connector_sync_jobs(status, updated_at);
                CREATE INDEX IF NOT EXISTS idx_retrieval_audit_created_at ON retrieval_audit_logs(created_at);
                CREATE INDEX IF NOT EXISTS idx_history_created_at ON history_records(created_at);
                CREATE INDEX IF NOT EXISTS idx_books_status ON books(status);
                CREATE INDEX IF NOT EXISTS idx_books_theme ON books(theme);
                CREATE INDEX IF NOT EXISTS idx_book_chapters_book_id ON book_chapters(book_id);
                CREATE INDEX IF NOT EXISTS idx_book_chapters_blog_id ON book_chapters(blog_id);
            ''', self._dialect)
        logger.info("数据库表初始化完成")

        # 执行数据库迁移
        self._migrate_tables()
        # 基础设施表（工具调用/通知/记忆/归档）+ 业务表归属/归档列
        with self.get_connection() as conn:
            apply_infra_schema(conn, self._dialect)
            from services.auth.quotas import USER_SCHEMA_SQL
            apply_ddl(conn, USER_SCHEMA_SQL, self._dialect)
            ensure_columns(conn, self._dialect, OWNERSHIP_COLUMNS)
            ensure_columns(conn, self._dialect, ARCHIVE_COLUMNS)
    
    def _migrate_tables(self):
        """数据库迁移：检查并添加新字段（SQLite / MySQL 同一路径，列名查询走方言层）"""
        with self.get_connection() as conn:
            # 迁移 history_records 表
            new_columns = {
                'target_sections_count': 'INTEGER',
                'target_images_count': 'INTEGER',
                'target_code_blocks_count': 'INTEGER',
                'target_word_count': 'INTEGER',
                # book_id / source_id 会在下方建索引：MySQL 不允许 LONGTEXT 建索引（1170），
                # 必须限定为 VARCHAR（SQLite 下 VARCHAR 与 TEXT 等价）。
                'book_id': 'VARCHAR(255)',
                'summary': 'TEXT',  # 博客摘要
                'citations': 'TEXT',  # 引用来源（JSON）
                # ========== 小红书支持迁移 ==========
                'content_type': "TEXT DEFAULT 'blog'",      # 'blog' | 'xhs'
                'source_id': 'VARCHAR(255)',                # 来源记录ID（小红书来源于哪个博客）
                'derived_ids': 'TEXT',                      # 衍生记录ID（JSON数组）
                'xhs_style': 'TEXT',                        # hand_drawn | claymation
                'xhs_layout_type': 'TEXT',                  # 布局类型
                'xhs_image_urls': 'TEXT',                   # 图片URL列表（JSON）
                'xhs_copy_text': 'TEXT',                    # 小红书文案
                'xhs_hashtags': 'TEXT',                     # 话题标签（JSON）
                'xhs_publish_url': 'TEXT',                  # 小红书发布链接
                'publish_platforms': 'TEXT',                # JSON格式
            }
            for col_name, col_type in new_columns.items():
                if self._migrate_add_column(conn, "history_records", col_name, col_type):
                    logger.info(f"迁移数据库：添加 history_records.{col_name} 列")

            # 迁移 books 表 - 添加首页相关字段
            book_new_columns = {
                'homepage_content': 'TEXT',   # 首页完整内容（JSON 格式）
                'full_outline': 'TEXT',       # 完整大纲（包含待建设章节）
                'highlights': 'TEXT',         # 项目亮点（JSON 格式）
                'target_audience': 'TEXT',    # 目标受众（JSON 格式）
                'prerequisites': 'TEXT',      # 前置要求（JSON 格式）
            }
            for col_name, col_type in book_new_columns.items():
                if self._migrate_add_column(conn, "books", col_name, col_type):
                    logger.info(f"迁移数据库：添加 books.{col_name} 列")

            # 迁移后创建依赖新字段的索引
            self._migrate_ensure_index(conn, 'idx_history_book_id', 'history_records', 'book_id')
            self._migrate_ensure_index(conn, 'idx_history_content_type', 'history_records', 'content_type')
            self._migrate_ensure_index(conn, 'idx_history_source_id', 'history_records', 'source_id')

            # ========== 知识分块 embedding 字段迁移 ==========
            chunk_new_columns = {
                'parent_id': 'TEXT',
                'heading_path': 'TEXT',
                'image_index': 'INTEGER',
                'page_num': 'INTEGER',
                'slide_num': 'INTEGER',
                'token_count': 'INTEGER',
                'search_text': 'TEXT',
                'embedding': 'TEXT',
                'embedding_model': 'TEXT',
                'embedding_dim': 'INTEGER',
                'unified_document': 'TEXT',
            }
            for col_name, col_type in chunk_new_columns.items():
                if self._migrate_add_column(conn, "knowledge_chunks", col_name, col_type):
                    logger.info(f"迁移数据库：添加 knowledge_chunks.{col_name} 列")

            image_new_columns = {
                'ocr_text': 'TEXT',
                'image_embedding': 'TEXT',
                'image_embedding_model': 'TEXT',
                'image_embedding_dim': 'INTEGER',
                'slide_num': 'INTEGER',
            }
            for col_name, col_type in image_new_columns.items():
                if self._migrate_add_column(conn, "document_images", col_name, col_type):
                    logger.info(f"迁移数据库：添加 document_images.{col_name} 列")

            # ========== 文档级 embedding 迁移 ==========
            document_new_columns = {
                'embedding': 'TEXT',
                'embedding_model': 'TEXT',
                'embedding_dim': 'INTEGER',
                'source': "TEXT DEFAULT 'upload'",
                'source_id': 'TEXT',
                'checksum': 'TEXT',
                'tenant_id': "TEXT DEFAULT 'default'",
                'owner_id': "TEXT DEFAULT 'anonymous'",
                'visibility': "TEXT DEFAULT 'tenant'",
                'allowed_user_ids': "TEXT DEFAULT '[]'",
                'allowed_role_ids': "TEXT DEFAULT '[]'",
                'allowed_group_ids': "TEXT DEFAULT '[]'",
                'deleted_at': 'TIMESTAMP',
                'storage_uri': 'TEXT',
                'storage_backend': "TEXT DEFAULT 'local'",
                'category': "TEXT DEFAULT ''",
                'version': 'INTEGER DEFAULT 1',
                'ai_overview': 'TEXT',
                'overview_generated_at': 'TIMESTAMP',
            }
            for col_name, col_type in document_new_columns.items():
                if self._migrate_add_column(conn, "documents", col_name, col_type):
                    logger.info(f"迁移数据库：添加 documents.{col_name} 列")

            for table_name in (
                'connector_sync_records',
                'connector_sync_jobs',
                'connector_sync_schedules',
                'connector_sync_dead_letters',
            ):
                self._migrate_add_column(conn, table_name, 'tenant_id', "TEXT DEFAULT 'default'")
                self._migrate_add_column(conn, table_name, 'owner_id', "TEXT DEFAULT 'anonymous'")

            for column, column_type in {'change_type': 'TEXT', 'sync_duration_ms': 'INTEGER'}.items():
                self._migrate_add_column(conn, 'connector_sync_records', column, column_type)

            self._migrate_ensure_index(conn, 'idx_documents_tenant_status', 'documents', 'tenant_id, status')
            self._migrate_ensure_index(conn, 'idx_connector_sync_connector', 'connector_sync_records', 'connector_id')

    # ========== 文档操作 ==========
    
    def create_document(
        self, 
        doc_id: str, 
        filename: str, 
        file_path: str, 
        file_size: int, 
        file_type: str,
        source: str = 'upload',
        source_id: str = None,
        checksum: str = None,
        tenant_id: str = 'default',
        owner_id: str = 'anonymous',
        visibility: str = 'tenant',
        allowed_user_ids: Optional[List[str]] = None,
        allowed_role_ids: Optional[List[str]] = None,
        allowed_group_ids: Optional[List[str]] = None,
        user_id: str = None,
        storage_uri: str = None,
        storage_backend: str = None,
        category: str = '',
    ) -> Dict[str, Any]:
        """
        创建文档记录
        
        Args:
            doc_id: 文档 ID
            filename: 原始文件名
            file_path: 存储路径
            file_size: 文件大小（字节）
            file_type: 文件类型 (pdf/md/txt)
        
        Returns:
            创建的文档记录
        """
        effective_user_id = user_id or (owner_id if owner_id and owner_id != 'anonymous' else 'legacy')
        effective_owner_id = owner_id if (owner_id and owner_id != 'anonymous') else (user_id or 'anonymous')
        effective_backend = storage_backend or (
            'oss' if storage_uri and storage_uri.startswith('oss://') else (
                'local' if storage_uri and storage_uri.startswith('file://') else 'legacy'
            )
        )
        with self.get_connection() as conn:
            conn.execute('''
                INSERT INTO documents
                (id, filename, file_path, file_size, file_type, status, source, source_id, checksum,
                 tenant_id, owner_id, visibility, allowed_user_ids, allowed_role_ids, allowed_group_ids, user_id,
                 storage_uri, storage_backend, category)
                VALUES (?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''', (doc_id, filename, file_path, file_size, file_type, source, source_id, checksum,
                  tenant_id, effective_owner_id, visibility, json.dumps(allowed_user_ids or [], ensure_ascii=False),
                  json.dumps(allowed_role_ids or [], ensure_ascii=False),
                  json.dumps(allowed_group_ids or [], ensure_ascii=False),
                  effective_user_id, storage_uri, effective_backend, category or ''))

        logger.info(f"创建文档记录: {doc_id}, {filename}")
        return self.get_document(doc_id, bypass_owner_check=True)
    
    def get_document(
        self,
        doc_id: str,
        user_id: str = None,
        bypass_owner_check: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """
        获取文档记录
        
        Args:
            doc_id: 文档 ID
            user_id: 可选用户 ID
            bypass_owner_check: 仅限后台解析/系统内部任务跳过请求级归属校验
        
        Returns:
            文档记录字典，不存在返回 None
        """
        if bypass_owner_check:
            with self.get_connection() as conn:
                cursor = conn.execute('SELECT * FROM documents WHERE id = ?', (doc_id,))
                row = cursor.fetchone()
                return dict(row) if row else None

        from services.auth.context import can_see_owner, scope_owner_filter

        suffix, params = scope_owner_filter(user_id)
        with self.get_connection() as conn:
            cursor = conn.execute(
                'SELECT * FROM documents WHERE id = ?' + (suffix or ""),
                (doc_id, *params)
            )
            row = cursor.fetchone()
            if row:
                record = dict(row)
                if user_id is None and not can_see_owner(record.get("user_id")):
                    return None
                return record
        return None
    
    def update_document_status(
        self, 
        doc_id: str, 
        status: str, 
        error_message: str = None
    ):
        """
        更新文档状态
        
        Args:
            doc_id: 文档 ID
            status: 新状态 (pending/parsing/ready/error)
            error_message: 错误信息（可选）
        """
        with self.get_connection() as conn:
            conn.execute('''
                UPDATE documents 
                SET status = ?, error_message = ?, updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
            ''', (status, error_message, doc_id))
        
        logger.info(f"更新文档状态: {doc_id} -> {status}")
    
    def save_parse_result(
        self, 
        doc_id: str, 
        markdown: str, 
        mineru_folder: str = None
    ):
        """
        保存解析结果
        
        Args:
            doc_id: 文档 ID
            markdown: 解析后的 Markdown 内容
            mineru_folder: MinerU 解析结果目录（PDF 专用）
        """
        with self.get_connection() as conn:
            conn.execute('''
                UPDATE documents 
                SET status = 'ready', 
                    markdown_content = ?, 
                    markdown_length = ?,
                    mineru_folder = ?, 
                    parsed_at = CURRENT_TIMESTAMP,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
            ''', (markdown, len(markdown), mineru_folder, doc_id))
        
        logger.info(f"保存解析结果: {doc_id}, 长度={len(markdown)}")
    
    def save_unified_document(self, doc_id: str, document: Dict[str, Any]):
        """Persist the canonical parser output for re-chunking and debugging."""
        with self.get_connection() as conn:
            conn.execute(
                'UPDATE documents SET unified_document = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?',
                (json.dumps(document, ensure_ascii=False), doc_id),
            )

    def get_documents_by_ids(self, doc_ids: List[str], user_id: str = None) -> List[Dict[str, Any]]:
        """
        批量获取文档
        
        Args:
            doc_ids: 文档 ID 列表
        
        Returns:
            文档记录列表
        """
        if not doc_ids:
            return []
        
        from services.auth.context import scope_owner_filter

        suffix, owner_params = scope_owner_filter(user_id, allow_legacy=True)
        placeholders = ','.join(['?' for _ in doc_ids])
        with self.get_connection() as conn:
            cursor = conn.execute(
                f"SELECT * FROM documents WHERE id IN ({placeholders}) AND status = 'ready' AND deleted_at IS NULL{suffix or ''}",
                tuple(doc_ids) + owner_params
            )
            return [dict(row) for row in cursor.fetchall()]
    
    def delete_document(self, doc_id: str, user_id: str = None) -> bool:
        """
        删除文档记录
        
        Args:
            doc_id: 文档 ID
        
        Returns:
            是否删除成功
        """
        from services.auth.context import scope_owner_filter

        suffix, params = scope_owner_filter(user_id, allow_legacy=True)
        with self.get_connection() as conn:
            cursor = conn.execute(
                'DELETE FROM documents WHERE id = ?' + (suffix or ""),
                (doc_id, *params)
            )
            deleted = cursor.rowcount > 0
        
        if deleted:
            logger.info(f"删除文档: {doc_id}")
        return deleted
    
    def list_documents(
        self, 
        status: str = None, 
        limit: int = 50,
        user_id: str = None,
        allow_legacy: bool = True,
    ) -> List[Dict[str, Any]]:
        """
        列出文档
        
        Args:
            status: 筛选状态（可选）
            limit: 返回数量限制
        
        Returns:
            文档记录列表
        """
        from services.auth.context import scope_owner_filter

        suffix, owner_params = scope_owner_filter(user_id, allow_legacy=allow_legacy)
        clauses = ["deleted_at IS NULL"]
        args: List[Any] = []
        if status:
            clauses.append("status = ?")
            args.append(status)
        sql = (
            "SELECT * FROM documents WHERE " + " AND ".join(clauses)
            + (suffix or "") + " ORDER BY created_at DESC LIMIT ?"
        )
        args.extend(owner_params)
        args.append(limit)
        with self.get_connection() as conn:
            cursor = conn.execute(sql, tuple(args))
            return [dict(row) for row in cursor.fetchall()]

    def list_ready_documents_for_retrieval(self) -> List[Dict[str, Any]]:
        """返回可参与文档级召回的已解析文档。"""
        with self.get_connection() as conn:
            cursor = conn.execute('''
                SELECT * FROM documents
                WHERE status = 'ready'
                  AND deleted_at IS NULL
                  AND markdown_content IS NOT NULL
                  AND markdown_content != ''
                ORDER BY created_at DESC
            ''')
            return [dict(row) for row in cursor.fetchall()]
    
    def update_document_summary(self, doc_id: str, summary: str, ai_overview: str = None, overview_generated_at: bool = False):
        """
        更新文档摘要（二期新增），可选同步写入 AI 概览。

        Args:
            doc_id: 文档 ID
            summary: 文档摘要
            ai_overview: AI 概览（可选，结构化文本/JSON）
            overview_generated_at: 是否刷新概览生成时间
        """
        with self.get_connection() as conn:
            fields = ['summary = ?', 'updated_at = CURRENT_TIMESTAMP']
            args: List[Any] = [summary]
            if ai_overview is not None:
                fields.append('ai_overview = ?')
                args.append(ai_overview)
            if overview_generated_at:
                fields.append('overview_generated_at = CURRENT_TIMESTAMP')
            args.append(doc_id)
            conn.execute(f"UPDATE documents SET {', '.join(fields)} WHERE id = ?", args)
        logger.info(f"更新文档摘要: {doc_id}")

    def update_document_embedding(
        self,
        doc_id: str,
        embedding: str,
        embedding_model: str,
        embedding_dim: int,
    ):
        """更新文档级 embedding 元数据。"""
        with self.get_connection() as conn:
            conn.execute('''
                UPDATE documents
                SET embedding = ?,
                    embedding_model = ?,
                    embedding_dim = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
            ''', (embedding, embedding_model, embedding_dim, doc_id))
        logger.info(f"更新文档级 embedding: {doc_id}, dim={embedding_dim}")
    
    # ========== 知识分块操作（二期新增） ==========
    
    def save_chunks(self, doc_id: str, chunks: List[Dict[str, Any]]):
        """
        保存文档的知识分块
        
        Args:
            doc_id: 文档 ID
            chunks: 分块列表，每个分块包含 {chunk_type, title, content, start_pos, end_pos}
        """
        with self.get_connection() as conn:
            # 先删除旧分块
            conn.execute('DELETE FROM knowledge_chunks WHERE document_id = ?', (doc_id,))
            
            # 插入新分块
            for idx, chunk in enumerate(chunks):
                chunk_id = f"chunk_{doc_id}_{idx}"
                conn.execute('''
                    INSERT INTO knowledge_chunks 
                    (id, document_id, chunk_index, chunk_type, parent_id, heading_path, title, content, search_text,
                    image_index, token_count, start_pos, end_pos,
                     page_num, slide_num, embedding, embedding_model, embedding_dim)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ''', (
                    chunk_id,
                    doc_id,
                    idx,
                    chunk.get('chunk_type', 'text'),
                    chunk.get('parent_id', ''),
                    json.dumps(chunk.get('heading_path', []), ensure_ascii=False)
                    if not isinstance(chunk.get('heading_path'), str)
                    else chunk.get('heading_path', ''),
                    chunk.get('title', ''),
                    chunk.get('content', ''),
                    chunk.get('search_text', ''),
                    chunk.get('image_index'),
                    chunk.get('token_count', 0),
                    chunk.get('start_pos', 0),
                    chunk.get('end_pos', 0),
                    chunk.get('page_num'),
                    chunk.get('slide_num'),
                    chunk.get('embedding'),
                    chunk.get('embedding_model'),
                    chunk.get('embedding_dim')
                ))
        
        logger.info(f"保存知识分块: {doc_id}, 共 {len(chunks)} 块")
    
    def get_chunks_by_document(self, doc_id: str) -> List[Dict[str, Any]]:
        """
        获取文档的所有分块
        
        Args:
            doc_id: 文档 ID
        
        Returns:
            分块列表
        """
        with self.get_connection() as conn:
            cursor = conn.execute(
                '''SELECT knowledge_chunks.*, documents.tenant_id, documents.visibility,
                   documents.owner_id, documents.allowed_user_ids, documents.allowed_role_ids, documents.allowed_group_ids
                   FROM knowledge_chunks JOIN documents ON documents.id = knowledge_chunks.document_id
                   WHERE knowledge_chunks.document_id = ? ORDER BY chunk_index''',
                (doc_id,)
            )
            return [dict(row) for row in cursor.fetchall()]
    
    def get_chunks_by_documents(self, doc_ids: List[str]) -> List[Dict[str, Any]]:
        """
        批量获取多个文档的分块
        
        Args:
            doc_ids: 文档 ID 列表
        
        Returns:
            分块列表
        """
        if not doc_ids:
            return []
        
        placeholders = ','.join(['?' for _ in doc_ids])
        with self.get_connection() as conn:
            cursor = conn.execute(
                f'''SELECT knowledge_chunks.*, documents.tenant_id, documents.visibility,
                    documents.owner_id, documents.allowed_user_ids, documents.allowed_role_ids, documents.allowed_group_ids
                    FROM knowledge_chunks JOIN documents ON documents.id = knowledge_chunks.document_id
                    WHERE knowledge_chunks.document_id IN ({placeholders}) ORDER BY knowledge_chunks.document_id, chunk_index''',
                doc_ids
            )
            return [dict(row) for row in cursor.fetchall()]

    def find_document_by_source(self, source: str, source_id: str) -> Optional[Dict[str, Any]]:
        with self.get_connection() as conn:
            row = conn.execute(
                'SELECT * FROM documents WHERE source = ? AND source_id = ? AND deleted_at IS NULL ORDER BY updated_at DESC LIMIT 1',
                (source, source_id),
            ).fetchone()
            return dict(row) if row else None

    def soft_delete_document(self, doc_id: str) -> bool:
        with self.get_connection() as conn:
            row = conn.execute('SELECT storage_uri FROM documents WHERE id = ?', (doc_id,)).fetchone()
            cursor = conn.execute(
                "UPDATE documents SET status = 'deleted', deleted_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (doc_id,),
            )
        storage_uri = row['storage_uri'] if row else None
        if storage_uri:
            try:
                from services.kb_object_storage import delete_object_best_effort
                delete_object_best_effort(storage_uri)
            except Exception:
                pass
        return cursor.rowcount > 0

    def list_documents_for_listing(self) -> List[Dict[str, Any]]:
        """返回全部未删除文档（含 pending/parsing/error），供知识库目录展示。"""
        with self.get_connection() as conn:
            cursor = conn.execute(
                '''SELECT id, filename, file_path, file_size, file_type, status, summary, source, source_id, checksum,
                          tenant_id, owner_id, visibility, allowed_user_ids, allowed_role_ids, allowed_group_ids,
                          user_id, storage_uri, storage_backend, category, version, ai_overview, overview_generated_at,
                          error_message, mineru_folder, markdown_length, created_at, updated_at, parsed_at
                   FROM documents
                   WHERE deleted_at IS NULL
                   ORDER BY created_at DESC'''
            )
            return [dict(row) for row in cursor.fetchall()]

    def is_document_accessible(self, document: Dict[str, Any], tenant_id: str, user_id: str, role_ids: List[str], group_ids: Optional[List[str]] = None) -> bool:
        """单文档 ACL 判定（与 list_accessible_documents 同一口径）。"""
        if not document:
            return False
        if document.get('tenant_id') not in (tenant_id, None, ''):
            return False
        admin_bypass = (
            os.getenv('KB_ADMIN_BYPASS_ACL', 'false').strip().lower() == 'true'
            and 'admin' in (role_ids or [])
        )
        if admin_bypass:
            return True
        visibility = document.get('visibility') or 'tenant'
        if visibility in ('tenant', 'public'):
            return True
        owner_id = document.get('owner_id') or document.get('user_id')
        if visibility == 'private':
            return owner_id == user_id
        try:
            users = set(json.loads(document.get('allowed_user_ids') or '[]'))
            roles = set(json.loads(document.get('allowed_role_ids') or '[]'))
            groups = set(json.loads(document.get('allowed_group_ids') or '[]'))
        except (TypeError, ValueError):
            users, roles, groups = set(), set(), set()
        return owner_id == user_id or user_id in users or bool(roles.intersection(role_ids)) or bool(groups.intersection(group_ids or []))

    def list_accessible_documents_for_browse(self, tenant_id: str, user_id: str, role_ids: List[str], group_ids: Optional[List[str]] = None) -> List[Dict[str, Any]]:
        """知识库目录/详情可见文档：包含所有状态，ACL 与检索口径一致，但不返回 markdown/unified 大字段。"""
        candidates = self.list_documents_for_listing()
        return [doc for doc in candidates if self.is_document_accessible(doc, tenant_id, user_id, role_ids, group_ids)]

    def update_document_metadata(self, doc_id: str, *, category: str = None, visibility: str = None,
                                 allowed_user_ids: List[str] = None, allowed_role_ids: List[str] = None,
                                 allowed_group_ids: List[str] = None) -> Optional[Dict[str, Any]]:
        fields: List[str] = []
        args: List[Any] = []
        if category is not None:
            fields.append('category = ?')
            args.append(category)
        if visibility is not None:
            fields.append('visibility = ?')
            args.append(visibility)
        for col, value in (('allowed_user_ids', allowed_user_ids), ('allowed_role_ids', allowed_role_ids), ('allowed_group_ids', allowed_group_ids)):
            if value is not None:
                fields.append(f'{col} = ?')
                args.append(json.dumps(value, ensure_ascii=False))
        if not fields:
            return self.get_document(doc_id, bypass_owner_check=True)
        args.append(doc_id)
        with self.get_connection() as conn:
            conn.execute(f"UPDATE documents SET {', '.join(fields)}, updated_at = CURRENT_TIMESTAMP WHERE id = ?", args)
        return self.get_document(doc_id, bypass_owner_check=True)

    def update_document_storage(self, doc_id: str, storage_uri: str, storage_backend: str, file_size: int = None) -> None:
        with self.get_connection() as conn:
            if file_size is not None:
                conn.execute(
                    'UPDATE documents SET storage_uri = ?, storage_backend = ?, file_size = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?',
                    (storage_uri, storage_backend, file_size, doc_id),
                )
            else:
                conn.execute(
                    'UPDATE documents SET storage_uri = ?, storage_backend = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?',
                    (storage_uri, storage_backend, doc_id),
                )

    def update_document_content(self, doc_id: str, filename: str, markdown: str, file_size: int) -> None:
        """在线编辑/改文件名后更新解析正文与元数据。"""
        with self.get_connection() as conn:
            conn.execute(
                '''UPDATE documents SET filename = ?, markdown_content = ?, markdown_length = ?, file_size = ?,
                          version = COALESCE(version, 1) + 1, updated_at = CURRENT_TIMESTAMP WHERE id = ?''',
                (filename, markdown, len(markdown), file_size, doc_id),
            )

    def save_document_version(self, doc_id: str, markdown: str, filename: str = None, summary: str = None,
                              storage_uri: str = None, created_by: str = None) -> int:
        """保存当前版本快照，返回版本号。"""
        current = self.get_document(doc_id, bypass_owner_check=True) or {}
        version = int(current.get('version') or 1)
        record_id = f"ver_{doc_id}_{version}_{uuid.uuid4().hex[:6]}"
        record = {
            'id': record_id,
            'document_id': doc_id,
            'version': version,
            'filename': filename or current.get('filename'),
            'markdown_content': markdown,
            'summary': summary if summary is not None else current.get('summary'),
            'storage_uri': storage_uri if storage_uri is not None else current.get('storage_uri'),
            'file_size': current.get('file_size') or 0,
            'created_by': created_by or current.get('owner_id'),
        }
        with self.get_connection() as conn:
            exists = conn.execute(
                'SELECT id FROM document_versions WHERE document_id = ? AND version = ?', (doc_id, version)
            ).fetchone()
            if not exists:
                conn.execute(
                    '''INSERT INTO document_versions (id, document_id, version, filename, markdown_content, summary, storage_uri, file_size, created_by, created_at)
                       VALUES (:id, :document_id, :version, :filename, :markdown_content, :summary, :storage_uri, :file_size, :created_by, CURRENT_TIMESTAMP)''',
                    record,
                )
        return version

    def list_document_versions(self, doc_id: str) -> List[Dict[str, Any]]:
        with self.get_connection() as conn:
            cursor = conn.execute(
                '''SELECT id, document_id, version, filename, summary, storage_uri, file_size, created_by, created_at,
                          LENGTH(markdown_content) AS markdown_length
                   FROM document_versions WHERE document_id = ? ORDER BY version DESC''',
                (doc_id,),
            )
            return [dict(row) for row in cursor.fetchall()]

    def get_document_version(self, doc_id: str, version: int) -> Optional[Dict[str, Any]]:
        with self.get_connection() as conn:
            row = conn.execute(
                'SELECT * FROM document_versions WHERE document_id = ? AND version = ?', (doc_id, version)
            ).fetchone()
            return dict(row) if row else None

    def list_accessible_documents(self, tenant_id: str, user_id: str, role_ids: List[str], group_ids: Optional[List[str]] = None) -> List[Dict[str, Any]]:
        candidates = self.list_ready_documents_for_retrieval()
        allowed = []
        admin_bypass = (
            os.getenv('KB_ADMIN_BYPASS_ACL', 'false').strip().lower() == 'true'
            and 'admin' in (role_ids or [])
        )
        for document in candidates:
            if document.get('tenant_id') not in (tenant_id, None, ''):
                continue
            if admin_bypass:
                allowed.append(document)
                continue
            visibility = document.get('visibility') or 'tenant'
            if visibility in ('tenant', 'public'):
                allowed.append(document)
                continue
            owner_id = document.get('owner_id') or document.get('user_id')
            if visibility == 'private':
                if owner_id == user_id:
                    allowed.append(document)
                continue
            users = set(json.loads(document.get('allowed_user_ids') or '[]'))
            roles = set(json.loads(document.get('allowed_role_ids') or '[]'))
            groups = set(json.loads(document.get('allowed_group_ids') or '[]'))
            if owner_id == user_id or user_id in users or roles.intersection(role_ids) or groups.intersection(group_ids or []):
                allowed.append(document)
        return allowed

    def get_user_kb_usage(self, user_id: str) -> Dict[str, int]:
        """统计指定用户在知识库中的文档总数、总存储字节数与今日上传次数。"""
        uid = (user_id or '').strip()
        if not uid:
            return {'document_count': 0, 'total_bytes': 0, 'daily_uploads': 0}
        today_prefix = datetime.now().strftime('%Y-%m-%d')
        with self.get_connection() as conn:
            row = conn.execute(
                '''SELECT COUNT(*) AS cnt, COALESCE(SUM(file_size), 0) AS total_bytes
                   FROM documents
                   WHERE deleted_at IS NULL AND (owner_id = ? OR user_id = ?)''',
                (uid, uid),
            ).fetchone()
            daily_row = conn.execute(
                '''SELECT COUNT(*) AS cnt
                   FROM documents
                   WHERE (owner_id = ? OR user_id = ?) AND created_at >= ?''',
                (uid, uid, today_prefix),
            ).fetchone()
        return {
            'document_count': int((row['cnt'] if row else 0) or 0),
            'total_bytes': int((row['total_bytes'] if row else 0) or 0),
            'daily_uploads': int((daily_row['cnt'] if daily_row else 0) or 0),
        }

    def upsert_sync_record(self, connector_id: str, source_id: str, **values) -> Dict[str, Any]:
        record_id = f"sync_{uuid.uuid4().hex[:12]}"
        tenant_id = values.get('tenant_id') or 'default'
        owner_id = values.get('owner_id') or 'anonymous'
        with self.get_connection() as conn:
            conn.execute('''
                INSERT INTO connector_sync_records
                (id, connector_id, source_id, document_id, tenant_id, owner_id, checksum, revision, sync_status, change_type, sync_duration_ms, error_message, last_synced_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(connector_id, source_id) DO UPDATE SET
                    document_id=excluded.document_id, tenant_id=excluded.tenant_id, owner_id=excluded.owner_id,
                    checksum=excluded.checksum, revision=excluded.revision,
                    sync_status=excluded.sync_status, change_type=excluded.change_type,
                    sync_duration_ms=excluded.sync_duration_ms, error_message=excluded.error_message,
                    last_synced_at=CURRENT_TIMESTAMP
            ''', (record_id, connector_id, source_id, values.get('document_id'), tenant_id, owner_id,
                  values.get('checksum'), values.get('revision'), values.get('sync_status', 'success'),
                  values.get('change_type'), values.get('sync_duration_ms'), values.get('error_message')))
        return self.get_sync_record(connector_id, source_id) or {}

    def get_sync_record(self, connector_id: str, source_id: str) -> Optional[Dict[str, Any]]:
        with self.get_connection() as conn:
            row = conn.execute('SELECT * FROM connector_sync_records WHERE connector_id = ? AND source_id = ?', (connector_id, source_id)).fetchone()
            return dict(row) if row else None

    def list_sync_records(
        self,
        connector_id: str = None,
        tenant_id: str = None,
        owner_id: str = None,
        is_admin: bool = False,
    ) -> List[Dict[str, Any]]:
        with self.get_connection() as conn:
            clauses = ['1=1']
            args: List[Any] = []
            if connector_id:
                clauses.append('connector_id = ?')
                args.append(connector_id)
            if tenant_id:
                clauses.append("(tenant_id = ? OR tenant_id IS NULL OR tenant_id = '')")
                args.append(tenant_id)
            if owner_id and owner_id != 'anonymous' and not is_admin:
                clauses.append('owner_id = ?')
                args.append(owner_id)
            sql = 'SELECT * FROM connector_sync_records WHERE ' + ' AND '.join(clauses) + ' ORDER BY last_synced_at DESC'
            return [dict(row) for row in conn.execute(sql, args).fetchall()]

    def create_sync_job(self, connector_id: str, payload: Dict[str, Any], tenant_id: str = None, owner_id: str = None) -> Dict[str, Any]:
        job_id = f'connector_job_{uuid.uuid4().hex[:16]}'
        eff_tenant = tenant_id or (payload or {}).get('tenant_id') or 'default'
        eff_owner = owner_id or (payload or {}).get('owner_id') or 'anonymous'
        with self.get_connection() as conn:
            conn.execute('''INSERT INTO connector_sync_jobs
                (id, connector_id, tenant_id, owner_id, payload, status, progress)
                VALUES (?, ?, ?, ?, ?, 'queued', 0)''', (job_id, connector_id, eff_tenant, eff_owner, json.dumps(payload, ensure_ascii=False)))
        return self.get_sync_job(job_id) or {}

    def update_sync_job(self, job_id: str, *, status: str, progress: int, result: Dict[str, Any] = None, error_message: str = None, increment_attempt: bool = False) -> None:
        with self.get_connection() as conn:
            conn.execute('''UPDATE connector_sync_jobs SET status = ?, progress = ?, result_json = ?, error_message = ?,
                attempt_count = attempt_count + ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?''',
                (status, max(0, min(progress, 100)), json.dumps(result, ensure_ascii=False) if result is not None else None,
                 error_message, 1 if increment_attempt else 0, job_id))

    def get_sync_job(self, job_id: str) -> Optional[Dict[str, Any]]:
        with self.get_connection() as conn:
            row = conn.execute('SELECT * FROM connector_sync_jobs WHERE id = ?', (job_id,)).fetchone()
            if not row:
                return None
            job = dict(row)
            job['payload'] = json.loads(job['payload'] or '{}')
            job['result'] = json.loads(job.pop('result_json') or 'null')
            return job

    def list_sync_jobs(
        self,
        limit: int = 50,
        tenant_id: str = None,
        owner_id: str = None,
        is_admin: bool = False,
    ) -> List[Dict[str, Any]]:
        clauses = ['1=1']
        args: List[Any] = []
        if tenant_id:
            clauses.append("(tenant_id = ? OR tenant_id IS NULL OR tenant_id = '')")
            args.append(tenant_id)
        if owner_id and owner_id != 'anonymous' and not is_admin:
            clauses.append('owner_id = ?')
            args.append(owner_id)
        args.append(limit)
        with self.get_connection() as conn:
            rows = conn.execute(
                'SELECT id FROM connector_sync_jobs WHERE ' + ' AND '.join(clauses) + ' ORDER BY updated_at DESC LIMIT ?',
                args,
            ).fetchall()
        return [self.get_sync_job(row['id']) for row in rows]

    def create_sync_schedule(self, connector_id: str, payload: Dict[str, Any], interval_seconds: int, tenant_id: str = None, owner_id: str = None) -> Dict[str, Any]:
        schedule_id = f'connector_schedule_{uuid.uuid4().hex[:16]}'
        interval_seconds = max(60, int(interval_seconds))
        eff_tenant = tenant_id or (payload or {}).get('tenant_id') or 'default'
        eff_owner = owner_id or (payload or {}).get('owner_id') or 'anonymous'
        with self.get_connection() as conn:
            conn.execute('''INSERT INTO connector_sync_schedules
                (id, connector_id, tenant_id, owner_id, payload, interval_seconds, next_run_at)
                VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)''',
                (schedule_id, connector_id, eff_tenant, eff_owner, json.dumps(payload, ensure_ascii=False), interval_seconds))
        return self.get_sync_schedule(schedule_id) or {}

    def get_sync_schedule(self, schedule_id: str) -> Optional[Dict[str, Any]]:
        with self.get_connection() as conn:
            row = conn.execute('SELECT * FROM connector_sync_schedules WHERE id = ?', (schedule_id,)).fetchone()
        if not row:
            return None
        schedule = dict(row)
        schedule['payload'] = json.loads(schedule['payload'] or '{}')
        schedule['enabled'] = bool(schedule['enabled'])
        return schedule

    def list_sync_schedules(
        self,
        tenant_id: str = None,
        owner_id: str = None,
        is_admin: bool = False,
    ) -> List[Dict[str, Any]]:
        clauses = ['1=1']
        args: List[Any] = []
        if tenant_id:
            clauses.append("(tenant_id = ? OR tenant_id IS NULL OR tenant_id = '')")
            args.append(tenant_id)
        if owner_id and owner_id != 'anonymous' and not is_admin:
            clauses.append('owner_id = ?')
            args.append(owner_id)
        with self.get_connection() as conn:
            rows = conn.execute(
                'SELECT id FROM connector_sync_schedules WHERE ' + ' AND '.join(clauses) + ' ORDER BY created_at DESC',
                args,
            ).fetchall()
        return [self.get_sync_schedule(row['id']) for row in rows]

    def list_due_sync_schedules(self) -> List[Dict[str, Any]]:
        with self.get_connection() as conn:
            rows = conn.execute('''SELECT id FROM connector_sync_schedules
                WHERE enabled = 1 AND next_run_at <= CURRENT_TIMESTAMP''').fetchall()
        return [self.get_sync_schedule(row['id']) for row in rows]

    def mark_sync_schedule_started(self, schedule_id: str, job_id: str) -> None:
        with self.get_connection() as conn:
            conn.execute('''UPDATE connector_sync_schedules SET last_run_at = CURRENT_TIMESTAMP, last_job_id = ?,
                next_run_at = datetime(CURRENT_TIMESTAMP, '+' || interval_seconds || ' seconds'), updated_at = CURRENT_TIMESTAMP
                WHERE id = ?''', (job_id, schedule_id))

    def record_sync_schedule_result(self, schedule_id: str, success: bool) -> None:
        with self.get_connection() as conn:
            conn.execute('''UPDATE connector_sync_schedules SET consecutive_failures = CASE WHEN ? THEN 0 ELSE consecutive_failures + 1 END,
                updated_at = CURRENT_TIMESTAMP WHERE id = ?''', (1 if success else 0, schedule_id))

    def set_sync_schedule_enabled(self, schedule_id: str, enabled: bool) -> bool:
        with self.get_connection() as conn:
            cursor = conn.execute('UPDATE connector_sync_schedules SET enabled = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?',
                                  (1 if enabled else 0, schedule_id))
        return bool(cursor.rowcount)

    def create_sync_dead_letter(self, job: Dict[str, Any], error_message: str) -> Dict[str, Any]:
        dead_letter_id = f'connector_dlq_{uuid.uuid4().hex[:16]}'
        payload = job.get('payload', {})
        eff_tenant = job.get('tenant_id') or payload.get('tenant_id') or 'default'
        eff_owner = job.get('owner_id') or payload.get('owner_id') or 'anonymous'
        with self.get_connection() as conn:
            conn.execute('''INSERT INTO connector_sync_dead_letters
                (id, job_id, connector_id, tenant_id, owner_id, payload, error_message, attempt_count)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)''',
                (dead_letter_id, job['id'], job['connector_id'], eff_tenant, eff_owner,
                 json.dumps(payload, ensure_ascii=False), error_message, job.get('attempt_count', 0)))
        return {'id': dead_letter_id, 'job_id': job['id']}

    def list_sync_dead_letters(
        self,
        limit: int = 50,
        tenant_id: str = None,
        owner_id: str = None,
        is_admin: bool = False,
    ) -> List[Dict[str, Any]]:
        clauses = ['1=1']
        args: List[Any] = []
        if tenant_id:
            clauses.append("(tenant_id = ? OR tenant_id IS NULL OR tenant_id = '')")
            args.append(tenant_id)
        if owner_id and owner_id != 'anonymous' and not is_admin:
            clauses.append('owner_id = ?')
            args.append(owner_id)
        args.append(limit)
        with self.get_connection() as conn:
            rows = conn.execute(
                'SELECT * FROM connector_sync_dead_letters WHERE ' + ' AND '.join(clauses) + ' ORDER BY created_at DESC LIMIT ?',
                args,
            ).fetchall()
        results = []
        for row in rows:
            item = dict(row)
            item['payload'] = json.loads(item['payload'] or '{}')
            results.append(item)
        return results
    
    # ========== 文档图片操作（二期新增） ==========
    
    def save_images(self, doc_id: str, images: List[Dict[str, Any]]):
        """
        保存文档的图片信息
        
        Args:
            doc_id: 文档 ID
            images: 图片列表，每个图片包含 {image_path, caption, page_num}
        """
        with self.get_connection() as conn:
            # 先删除旧图片记录
            conn.execute('DELETE FROM document_images WHERE document_id = ?', (doc_id,))
            
            # 插入新图片
            for idx, img in enumerate(images):
                img_id = f"img_{doc_id}_{idx}"
                conn.execute('''
                    INSERT INTO document_images 
                    (id, document_id, image_index, image_path, caption, ocr_text,
                     image_embedding, image_embedding_model, image_embedding_dim, page_num, slide_num)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ''', (
                    img_id,
                    doc_id,
                    idx,
                    img.get('image_path') or img.get('path', ''),
                    img.get('caption', ''),
                    img.get('ocr_text', ''),
                    img.get('image_embedding'),
                    img.get('image_embedding_model'),
                    img.get('image_embedding_dim'),
                    img.get('page_num'),
                    img.get('slide_num')
                ))
        
        logger.info(f"保存文档图片: {doc_id}, 共 {len(images)} 张")
    
    def get_images_by_document(self, doc_id: str) -> List[Dict[str, Any]]:
        """
        获取文档的所有图片
        
        Args:
            doc_id: 文档 ID
        
        Returns:
            图片列表
        """
        with self.get_connection() as conn:
            cursor = conn.execute(
                '''SELECT document_images.*, documents.tenant_id, documents.visibility, documents.owner_id, documents.user_id
                   FROM document_images JOIN documents ON documents.id = document_images.document_id
                   WHERE document_images.document_id = ? ORDER BY image_index''',
                (doc_id,)
            )
            return [dict(row) for row in cursor.fetchall()]

    def get_images_by_documents(self, doc_ids: List[str]) -> List[Dict[str, Any]]:
        if not doc_ids:
            return []
        placeholders = ','.join(['?' for _ in doc_ids])
        with self.get_connection() as conn:
            cursor = conn.execute(
                f'''SELECT document_images.*, documents.tenant_id, documents.visibility, documents.owner_id, documents.user_id
                    FROM document_images JOIN documents ON documents.id = document_images.document_id
                    WHERE document_images.document_id IN ({placeholders}) ORDER BY document_images.document_id, image_index''',
                doc_ids,
            )
            return [dict(row) for row in cursor.fetchall()]

    def save_retrieval_audit(self, tenant_id: str, user_id: str, query: str, result_count: int, latency_ms: int, no_answer: bool, trace: Dict[str, Any]) -> None:
        with self.get_connection() as conn:
            conn.execute(
                '''INSERT INTO retrieval_audit_logs
                (id, tenant_id, user_id, query, result_count, latency_ms, no_answer, trace_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)''',
                (f'audit_{uuid.uuid4().hex[:16]}', tenant_id, user_id, query, result_count, latency_ms, int(no_answer), json.dumps(trace, ensure_ascii=False)),
            )

    def list_retrieval_audits(
        self,
        limit: int = 50,
        tenant_id: str = None,
        user_id: str = None,
        is_admin: bool = False,
    ) -> List[Dict[str, Any]]:
        clauses = ['1=1']
        args: List[Any] = []
        if tenant_id:
            clauses.append('tenant_id = ?')
            args.append(tenant_id)
        if user_id and user_id != 'anonymous' and not is_admin:
            clauses.append('user_id = ?')
            args.append(user_id)
        args.append(limit)
        with self.get_connection() as conn:
            cursor = conn.execute(
                'SELECT * FROM retrieval_audit_logs WHERE ' + ' AND '.join(clauses) + ' ORDER BY created_at DESC LIMIT ?',
                args,
            )
            records = []
            for row in cursor.fetchall():
                item = dict(row)
                item['trace'] = json.loads(item.pop('trace_json') or '{}')
                records.append(item)
            return records
    
    # ========== 历史记录操作 ==========
    
    def save_history(
        self,
        history_id: str,
        topic: str,
        article_type: str,
        target_length: str,
        markdown_content: str,
        outline: str,
        sections_count: int = 0,
        code_blocks_count: int = 0,
        images_count: int = 0,
        review_score: int = 0,
        cover_image: str = None,
        cover_video: str = None,
        target_sections_count: int = None,
        target_images_count: int = None,
        target_code_blocks_count: int = None,
        target_word_count: int = None,
        citations: str = None,
        user_id: str = None,
    ) -> Dict[str, Any]:
        """保存历史记录（user_id 缺省取请求上下文用户，再退 legacy）"""
        from services.auth.context import current_user_id, LEGACY_USER_ID

        owner = user_id or current_user_id() or LEGACY_USER_ID
        with self.get_connection() as conn:
            conn.execute('''
                INSERT INTO history_records 
                (id, topic, article_type, target_length, markdown_content, outline, 
                 sections_count, code_blocks_count, images_count, review_score, cover_image, cover_video,
                 target_sections_count, target_images_count, target_code_blocks_count, target_word_count, citations, user_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''', (
                history_id, topic, article_type, target_length, markdown_content, outline,
                sections_count, code_blocks_count, images_count, review_score, cover_image, cover_video,
                target_sections_count, target_images_count, target_code_blocks_count, target_word_count, citations,
                owner,
            ))
        
        logger.info(f"保存历史记录: {history_id}, 主题: {topic}")
        return self.get_history(history_id)
    
    _ARCHIVE_BLOB_COLUMNS = (
        "markdown_content", "outline", "citations",
        "xhs_image_urls", "xhs_copy_text", "xhs_hashtags",
    )

    def _hydrate_archived_row(self, record: Dict[str, Any]) -> Dict[str, Any]:
        """阶段 E：已归档记录（大字段置空 + archive_uri）按需回读完整正文；失败降级返回轻列。"""
        if not record or not record.get("archived_at"):
            return record
        if any(record.get(col) for col in self._ARCHIVE_BLOB_COLUMNS):
            return record
        uri = record.get("archive_uri")
        if not uri:
            return record
        try:
            from services.archive import get_archive_service

            svc = get_archive_service()
            if svc is None:
                return record
            full = svc.read_history(record.get("id"))
            if full:
                merged = dict(record)
                merged.update(full)
                return merged
        except Exception as exc:
            logger.warning("归档回读失败 %s: %s", record.get("id"), exc)
        return record

    def _hydrate_archived_rows(self, rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        return [self._hydrate_archived_row(r) for r in rows]

    def get_history(self, history_id: str, user_id: str = None) -> Optional[Dict[str, Any]]:
        """获取单条历史记录（按请求用户做归属过滤；已归档记录自动回读大字段）"""
        from services.auth.context import can_see_owner

        with self.get_connection() as conn:
            cursor = conn.execute(
                'SELECT * FROM history_records WHERE id = ?',
                (history_id,)
            )
            row = cursor.fetchone()
            if row:
                record = dict(row)
                if user_id is not None and (record.get("user_id") or "") != user_id:
                    return None
                if not can_see_owner(record.get("user_id")):
                    return None
                return self._hydrate_archived_row(record)
        return None
    
    def list_history(self, limit: int = 20, offset: int = 0, user_id: str = None) -> List[Dict[str, Any]]:
        """列出历史记录（按时间倒序，支持分页，包含归属书籍信息；按请求用户过滤）"""
        from services.auth.context import scope_owner_filter

        suffix, owner_params = scope_owner_filter(user_id, column="hr.user_id", allow_legacy=True)
        with self.get_connection() as conn:
            cursor = conn.execute(
                '''SELECT hr.id, hr.topic, hr.article_type, hr.target_length, hr.sections_count, 
                   hr.code_blocks_count, hr.images_count, hr.review_score, hr.cover_image, hr.cover_video,
                   hr.target_sections_count, hr.target_images_count, hr.target_code_blocks_count, hr.target_word_count,
                   hr.created_at, hr.user_id,
                   b.id as book_id,
                   b.title as book_title
                   FROM history_records hr
                   LEFT JOIN book_chapters bc ON hr.id = bc.blog_id
                   LEFT JOIN books b ON bc.book_id = b.id
                   WHERE 1=1''' + (suffix or '') + '''
                   ORDER BY hr.created_at DESC LIMIT ? OFFSET ?''',
                tuple(owner_params) + (limit, offset)
            )
            return [dict(row) for row in cursor.fetchall()]
    
    def count_history(self, user_id: str = None) -> int:
        """获取历史记录总数（按请求用户过滤）"""
        from services.auth.context import scope_owner_filter

        suffix, owner_params = scope_owner_filter(user_id, allow_legacy=True)
        with self.get_connection() as conn:
            cursor = conn.execute(
                'SELECT COUNT(*) FROM history_records WHERE 1=1' + (suffix or ''),
                tuple(owner_params)
            )
            return cursor.fetchone()[0]
    
    def update_history_video(self, history_id: str, cover_video: str) -> bool:
        """更新历史记录的封面动画"""
        with self.get_connection() as conn:
            cursor = conn.execute('''
                UPDATE history_records 
                SET cover_video = ?
                WHERE id = ?
            ''', (cover_video, history_id))
            updated = cursor.rowcount > 0
        
        if updated:
            logger.info(f"更新历史记录封面动画: {history_id}")
        return updated
    
    def delete_history(self, history_id: str, user_id: str = None) -> bool:
        """删除历史记录（带归属过滤）"""
        from services.auth.context import can_see_owner

        record = self.get_history(history_id)
        if record is None:
            return False
        if user_id is not None and (record.get("user_id") or "") != user_id:
            return False
        if not can_see_owner(record.get("user_id")):
            return False
        # 阶段 E：先删归档对象再删行
        try:
            from services.archive import get_archive_service

            archive_svc = get_archive_service()
            if archive_svc is not None and record.get("archive_uri"):
                archive_svc.delete_history_archive(history_id)
        except Exception as exc:
            logger.debug("清理归档对象失败（继续删行）: %s", exc)
        with self.get_connection() as conn:
            cursor = conn.execute(
                'DELETE FROM history_records WHERE id = ?',
                (history_id,)
            )
            deleted = cursor.rowcount > 0
        
        if deleted:
            logger.info(f"删除历史记录: {history_id}")
        return deleted
    
    # ========== 小红书记录操作 ==========
    
    def list_history_by_type(
        self, 
        content_type: str = None, 
        limit: int = 20, 
        offset: int = 0,
        user_id: str = None,
    ) -> List[Dict[str, Any]]:
        """
        按类型列出历史记录（按请求用户做归属过滤）
        
        Args:
            content_type: 内容类型 ('blog' | 'xhs' | None表示全部)
            limit: 每页数量
            offset: 偏移量
            user_id: 显式归属用户（可选）
        
        Returns:
            历史记录列表
        """
        from services.auth.context import scope_owner_filter

        suffix, owner_params = scope_owner_filter(user_id, column="hr.user_id", allow_legacy=True)
        suffix = suffix or ""
        select_cols = """hr.id, hr.topic, hr.article_type, hr.target_length, hr.sections_count, 
                       hr.code_blocks_count, hr.images_count, hr.review_score, hr.cover_image, hr.cover_video,
                       hr.target_sections_count, hr.target_images_count, hr.target_code_blocks_count, hr.target_word_count,
                       hr.created_at, hr.content_type, hr.source_id, hr.derived_ids,
                       hr.xhs_style, hr.xhs_image_urls, hr.xhs_copy_text, hr.xhs_hashtags, hr.xhs_publish_url,
                       hr.publish_platforms, hr.user_id,
                       hr.storage_tier, hr.archived_at,
                       b.id as book_id,
                       b.title as book_title"""
        joins = """FROM history_records hr
                       LEFT JOIN book_chapters bc ON hr.id = bc.blog_id
                       LEFT JOIN books b ON bc.book_id = b.id"""
        with self.get_connection() as conn:
            if content_type and content_type != 'all':
                sql = (
                    f"SELECT {select_cols} {joins} "
                    "WHERE (hr.content_type = ? OR (hr.content_type IS NULL AND ? = 'blog'))"
                    f"{suffix} ORDER BY hr.created_at DESC LIMIT ? OFFSET ?"
                )
                cursor = conn.execute(sql, (content_type, content_type, *owner_params, limit, offset))
            else:
                sql = (
                    f"SELECT {select_cols} {joins} WHERE 1=1{suffix} "
                    "ORDER BY hr.created_at DESC LIMIT ? OFFSET ?"
                )
                cursor = conn.execute(sql, (*owner_params, limit, offset))
            return [dict(row) for row in cursor.fetchall()]
    
    def count_history_by_type(self, content_type: str = None, user_id: str = None) -> int:
        """
        按类型统计历史记录数量（按请求用户做归属过滤）
        
        Args:
            content_type: 内容类型 ('blog' | 'xhs' | None表示全部)
            user_id: 显式归属用户（可选）
        
        Returns:
            记录数量
        """
        from services.auth.context import scope_owner_filter

        suffix, owner_params = scope_owner_filter(user_id, allow_legacy=True)
        suffix = suffix or ""
        with self.get_connection() as conn:
            if content_type and content_type != 'all':
                cursor = conn.execute(
                    "SELECT COUNT(*) FROM history_records "
                    f"WHERE (content_type = ? OR (content_type IS NULL AND ? = 'blog')){suffix}",
                    (content_type, content_type, *owner_params)
                )
            else:
                cursor = conn.execute(
                    f"SELECT COUNT(*) FROM history_records WHERE 1=1{suffix}", owner_params
                )
            return cursor.fetchone()[0]
    
    def save_xhs_record(
        self,
        history_id: str,
        topic: str,
        style: str = "hand_drawn",
        layout_type: str = "list",
        image_urls: list = None,
        copy_text: str = "",
        hashtags: list = None,
        cover_image: str = None,
        cover_video: str = None,
        source_id: str = None,
        user_id: str = None,
    ) -> Dict[str, Any]:
        """
        保存小红书记录
        
        Args:
            history_id: 记录ID
            topic: 主题
            style: 风格 (hand_drawn | claymation)
            layout_type: 布局类型
            image_urls: 图片URL列表
            copy_text: 小红书文案
            hashtags: 话题标签列表
            cover_image: 封面图
            cover_video: 封面视频
            source_id: 来源博客ID（如果是从博客转换的）
        
        Returns:
            创建的记录
        """
        import json
        from services.auth.context import current_user_id, LEGACY_USER_ID

        owner = user_id or current_user_id() or LEGACY_USER_ID
        with self.get_connection() as conn:
            conn.execute('''
                INSERT INTO history_records 
                (id, topic, content_type, xhs_style, xhs_layout_type, 
                 xhs_image_urls, xhs_copy_text, xhs_hashtags, 
                 cover_image, cover_video, source_id, images_count, user_id)
                VALUES (?, ?, 'xhs', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''', (
                history_id, topic, style, layout_type,
                json.dumps(image_urls or [], ensure_ascii=False),
                copy_text,
                json.dumps(hashtags or [], ensure_ascii=False),
                cover_image, cover_video, source_id,
                len(image_urls or []), owner,
            ))
        
        # 如果有来源记录，更新其 derived_ids
        if source_id:
            self._add_derived_id(source_id, history_id)
        
        logger.info(f"保存小红书记录: {history_id}, 主题: {topic}")
        return self.get_history(history_id)
    
    def _add_derived_id(self, source_id: str, derived_id: str):
        """添加衍生记录ID到来源记录"""
        import json
        record = self.get_history(source_id)
        if record:
            derived_ids = json.loads(record.get('derived_ids') or '[]')
            if derived_id not in derived_ids:
                derived_ids.append(derived_id)
                with self.get_connection() as conn:
                    conn.execute('''
                        UPDATE history_records 
                        SET derived_ids = ?
                        WHERE id = ?
                    ''', (json.dumps(derived_ids), source_id))
    
    def update_publish_platforms(self, history_id: str, platform: str, status: dict) -> bool:
        """
        更新多平台发布状态
        
        Args:
            history_id: 记录ID
            platform: 平台名称 (csdn | zhihu | juejin | xiaohongshu)
            status: 状态信息 {status, url, published_at}
        
        Returns:
            是否更新成功
        """
        import json
        record = self.get_history(history_id)
        if record:
            platforms = json.loads(record.get('publish_platforms') or '{}')
            platforms[platform] = status
            with self.get_connection() as conn:
                cursor = conn.execute('''
                    UPDATE history_records 
                    SET publish_platforms = ?
                    WHERE id = ?
                ''', (json.dumps(platforms, ensure_ascii=False), history_id))
                return cursor.rowcount > 0
        return False
    
    def update_xhs_publish_url(self, history_id: str, publish_url: str) -> bool:
        """更新小红书发布链接"""
        with self.get_connection() as conn:
            cursor = conn.execute('''
                UPDATE history_records 
                SET xhs_publish_url = ?
                WHERE id = ?
            ''', (publish_url, history_id))
            return cursor.rowcount > 0
    
    def update_history_summary(self, history_id: str, summary: str) -> bool:
        """
        更新博客摘要
        
        Args:
            history_id: 博客 ID
            summary: 博客摘要
        """
        with self.get_connection() as conn:
            cursor = conn.execute('''
                UPDATE history_records 
                SET summary = ?
                WHERE id = ?
            ''', (summary, history_id))
            updated = cursor.rowcount > 0
        
        if updated:
            logger.info(f"更新博客摘要: {history_id}")
        return updated

    def update_history_markdown(self, history_id: str, markdown_content: str) -> bool:
        """
        更新博客正文 Markdown

        Args:
            history_id: 博客 ID
            markdown_content: 最新 Markdown 内容
        """
        with self.get_connection() as conn:
            cursor = conn.execute('''
                UPDATE history_records
                SET markdown_content = ?
                WHERE id = ?
            ''', (markdown_content, history_id))
            updated = cursor.rowcount > 0

        if updated:
            logger.info(f"更新博客正文: {history_id}, 长度={len(markdown_content)}")
        return updated
    
    def update_history_book_id(self, history_id: str, book_id: str) -> bool:
        """
        更新博客所属书籍
        
        Args:
            history_id: 博客 ID
            book_id: 书籍 ID
        """
        with self.get_connection() as conn:
            cursor = conn.execute('''
                UPDATE history_records 
                SET book_id = ?
                WHERE id = ?
            ''', (book_id, history_id))
            return cursor.rowcount > 0
    
    # ========== 书籍操作 ==========
    
    def create_book(
        self,
        book_id: str,
        title: str,
        theme: str = 'general',
        description: str = None,
        user_id: str = None,
    ) -> Dict[str, Any]:
        """
        创建书籍记录
        
        Args:
            book_id: 书籍 ID
            title: 书籍标题
            theme: 主题分类
            description: 书籍描述
        
        Returns:
            创建的书籍记录
        """
        from services.auth.context import current_user_id, LEGACY_USER_ID

        owner = user_id or current_user_id() or LEGACY_USER_ID
        with self.get_connection() as conn:
            conn.execute('''
                INSERT INTO books (id, title, theme, description, user_id)
                VALUES (?, ?, ?, ?, ?)
            ''', (book_id, title, theme, description, owner))
        
        logger.info(f"创建书籍: {book_id}, {title}")
        return self.get_book(book_id)
    
    def get_book(self, book_id: str, user_id: str = None) -> Optional[Dict[str, Any]]:
        """获取书籍记录（按请求用户做归属过滤）"""
        from services.auth.context import can_see_owner

        with self.get_connection() as conn:
            cursor = conn.execute(
                'SELECT * FROM books WHERE id = ?',
                (book_id,)
            )
            row = cursor.fetchone()
            if row:
                record = dict(row)
                if user_id is not None and (record.get("user_id") or "") != user_id:
                    return None
                if not can_see_owner(record.get("user_id")):
                    return None
                return record
        return None
    
    def list_books(self, status: str = 'active', limit: int = 50, user_id: str = None) -> List[Dict[str, Any]]:
        """列出书籍（按请求用户做归属过滤）"""
        from services.auth.context import scope_owner_filter

        suffix, owner_params = scope_owner_filter(user_id, allow_legacy=True)
        suffix = suffix or ""
        with self.get_connection() as conn:
            if status:
                cursor = conn.execute(
                    f'SELECT * FROM books WHERE status = ?{suffix} ORDER BY updated_at DESC LIMIT ?',
                    (status, *owner_params, limit)
                )
            else:
                cursor = conn.execute(
                    f'SELECT * FROM books WHERE 1=1{suffix} ORDER BY updated_at DESC LIMIT ?',
                    (*owner_params, limit)
                )
            return [dict(row) for row in cursor.fetchall()]
    
    def update_book(
        self,
        book_id: str,
        title: str = None,
        description: str = None,
        theme: str = None,
        cover_image: str = None,
        outline: str = None,
        chapters_count: int = None,
        total_word_count: int = None,
        blogs_count: int = None,
        status: str = None
    ) -> bool:
        """更新书籍信息"""
        updates = []
        params = []
        
        if title is not None:
            updates.append("title = ?")
            params.append(title)
        if description is not None:
            updates.append("description = ?")
            params.append(description)
        if theme is not None:
            updates.append("theme = ?")
            params.append(theme)
        if cover_image is not None:
            updates.append("cover_image = ?")
            params.append(cover_image)
        if outline is not None:
            updates.append("outline = ?")
            params.append(outline)
        if chapters_count is not None:
            updates.append("chapters_count = ?")
            params.append(chapters_count)
        if total_word_count is not None:
            updates.append("total_word_count = ?")
            params.append(total_word_count)
        if blogs_count is not None:
            updates.append("blogs_count = ?")
            params.append(blogs_count)
        if status is not None:
            updates.append("status = ?")
            params.append(status)
        
        if not updates:
            return False
        
        updates.append("updated_at = CURRENT_TIMESTAMP")
        params.append(book_id)
        
        with self.get_connection() as conn:
            cursor = conn.execute(
                f"UPDATE books SET {', '.join(updates)} WHERE id = ?",
                params
            )
            updated = cursor.rowcount > 0
        
        if updated:
            logger.info(f"更新书籍: {book_id}")
        return updated
    
    def delete_book(self, book_id: str, user_id: str = None) -> bool:
        """删除书籍（带归属过滤）"""
        from services.auth.context import can_see_owner

        record = self.get_book(book_id)
        if record is None:
            return False
        if user_id is not None and (record.get("user_id") or "") != user_id:
            return False
        if not can_see_owner(record.get("user_id")):
            return False
        with self.get_connection() as conn:
            cursor = conn.execute(
                'DELETE FROM books WHERE id = ?',
                (book_id,)
            )
            deleted = cursor.rowcount > 0
        
        if deleted:
            logger.info(f"删除书籍: {book_id}")
        return deleted
    
    def update_book_homepage(self, book_id: str, homepage_content: dict) -> bool:
        """
        更新书籍首页内容
        
        Args:
            book_id: 书籍 ID
            homepage_content: 首页内容字典，包含 slogan, introduction, highlights, target_audience, prerequisites
        """
        import json
        
        with self.get_connection() as conn:
            cursor = conn.execute(
                '''UPDATE books SET 
                    homepage_content = ?,
                    highlights = ?,
                    target_audience = ?,
                    prerequisites = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?''',
                (
                    json.dumps(homepage_content, ensure_ascii=False),
                    json.dumps(homepage_content.get('highlights', []), ensure_ascii=False),
                    json.dumps(homepage_content.get('target_audience', []), ensure_ascii=False),
                    json.dumps(homepage_content.get('prerequisites', []), ensure_ascii=False),
                    book_id
                )
            )
            updated = cursor.rowcount > 0
        
        if updated:
            logger.info(f"更新书籍首页: {book_id}")
        return updated
    
    def update_book_full_outline(self, book_id: str, full_outline: dict) -> bool:
        """
        更新书籍完整大纲（包含待建设章节）
        
        Args:
            book_id: 书籍 ID
            full_outline: 完整大纲字典
        """
        import json
        
        with self.get_connection() as conn:
            cursor = conn.execute(
                '''UPDATE books SET 
                    full_outline = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?''',
                (json.dumps(full_outline, ensure_ascii=False), book_id)
            )
            updated = cursor.rowcount > 0
        
        if updated:
            logger.info(f"更新书籍完整大纲: {book_id}")
        return updated
    
    # ========== 书籍章节操作 ==========
    
    def save_book_chapters(self, book_id: str, chapters: List[Dict[str, Any]]):
        """
        保存书籍章节结构
        
        Args:
            book_id: 书籍 ID
            chapters: 章节列表，每个章节包含 {chapter_index, chapter_title, section_index, section_title, blog_id, has_content, word_count}
        """
        with self.get_connection() as conn:
            # 先删除旧章节
            conn.execute('DELETE FROM book_chapters WHERE book_id = ?', (book_id,))
            
            # 插入新章节
            for idx, chapter in enumerate(chapters):
                chapter_id = f"chapter_{book_id}_{idx}"
                conn.execute('''
                    INSERT INTO book_chapters 
                    (id, book_id, chapter_index, chapter_title, section_index, section_title, blog_id, has_content, word_count)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ''', (
                    chapter_id,
                    book_id,
                    chapter.get('chapter_index', 0),
                    chapter.get('chapter_title', ''),
                    chapter.get('section_index', ''),
                    chapter.get('section_title', ''),
                    chapter.get('blog_id'),
                    1 if chapter.get('blog_id') else 0,
                    chapter.get('word_count', 0)
                ))
        
        logger.info(f"保存书籍章节: {book_id}, 共 {len(chapters)} 个章节")
    
    def get_book_chapters(self, book_id: str) -> List[Dict[str, Any]]:
        """获取书籍的所有章节"""
        with self.get_connection() as conn:
            cursor = conn.execute(
                'SELECT * FROM book_chapters WHERE book_id = ? ORDER BY chapter_index, section_index',
                (book_id,)
            )
            return [dict(row) for row in cursor.fetchall()]
    
    def get_chapter_with_content(self, book_id: str, chapter_id: str) -> Optional[Dict[str, Any]]:
        """获取章节及其关联的博客内容"""
        with self.get_connection() as conn:
            cursor = conn.execute('''
                SELECT bc.*, hr.markdown_content, hr.topic as blog_topic,
                       hr.archived_at, hr.archive_uri
                FROM book_chapters bc
                LEFT JOIN history_records hr ON bc.blog_id = hr.id
                WHERE bc.book_id = ? AND bc.id = ?
            ''', (book_id, chapter_id))
            row = cursor.fetchone()
            if row:
                chapter = dict(row)
                if chapter.get("archived_at") and not chapter.get("markdown_content") and chapter.get("blog_id"):
                    full = self._hydrate_archived_row({
                        "id": chapter.get("blog_id"),
                        "archived_at": chapter.get("archived_at"),
                        "archive_uri": chapter.get("archive_uri"),
                    })
                    if full.get("markdown_content") is not None:
                        chapter["markdown_content"] = full.get("markdown_content")
                chapter.pop("archive_uri", None)
                return chapter
        return None
    
    def get_blogs_by_book(self, book_id: str) -> List[Dict[str, Any]]:
        """获取书籍关联的所有博客"""
        with self.get_connection() as conn:
            cursor = conn.execute('''
                SELECT hr.* FROM history_records hr
                INNER JOIN book_chapters bc ON hr.id = bc.blog_id
                WHERE bc.book_id = ?
                ORDER BY bc.chapter_index, bc.section_index
            ''', (book_id,))
            return self._hydrate_archived_rows([dict(row) for row in cursor.fetchall()])
    
    def get_unassigned_blogs(self) -> List[Dict[str, Any]]:
        """获取未分配到任何书籍的博客"""
        with self.get_connection() as conn:
            cursor = conn.execute('''
                SELECT hr.* FROM history_records hr
                WHERE hr.book_id IS NULL
                ORDER BY hr.created_at DESC
            ''')
            return self._hydrate_archived_rows([dict(row) for row in cursor.fetchall()])
    
    def get_all_blogs_with_book_info(self, limit: int = 50, offset: int = 0) -> List[Dict[str, Any]]:
        """获取所有博客及其所属书籍信息"""
        with self.get_connection() as conn:
            cursor = conn.execute('''
                SELECT hr.*, 
                       bc.book_id,
                       bc.chapter_index,
                       bc.chapter_title,
                       bc.section_index,
                       bc.section_title,
                       b.title as book_title
                FROM history_records hr
                LEFT JOIN book_chapters bc ON hr.id = bc.blog_id
                LEFT JOIN books b ON bc.book_id = b.id
                ORDER BY hr.created_at DESC
                LIMIT ? OFFSET ?
            ''', (limit, offset))
            return self._hydrate_archived_rows([dict(row) for row in cursor.fetchall()])


    def clear_all_books(self):
        """
        清空所有书籍数据（用于重新生成）
        
        删除 books 和 book_chapters 表的所有数据
        """
        with self.get_connection() as conn:
            conn.execute('DELETE FROM book_chapters')
            conn.execute('DELETE FROM books')
        logger.info("已清空所有书籍数据")
    
    def reset_all_blog_book_ids(self):
        """
        重置所有博客的 book_id 为 NULL（用于重新生成）
        """
        with self.get_connection() as conn:
            conn.execute('UPDATE history_records SET book_id = NULL')
        logger.info("已重置所有博客的 book_id")


# 全局单例
_db_service: Optional[DatabaseService] = None


def get_db_service() -> DatabaseService:
    """获取数据库服务单例"""
    global _db_service
    if _db_service is None:
        _db_service = DatabaseService()
    return _db_service


def init_db_service(db_path: str = None) -> DatabaseService:
    """初始化数据库服务"""
    global _db_service
    _db_service = DatabaseService(db_path)
    return _db_service
