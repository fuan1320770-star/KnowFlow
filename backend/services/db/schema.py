"""
基础设施表结构（SQLite 方言书写，运行时按后端翻译/执行）。

包含：
- tool_calls：工具调用审计 + 幂等缓存（唯一键 task/step/tool/args_hash）
- notification_outbox：通知 Outbox（与任务终态同事务写入）
- memory_facts / user_memories / memory_vector_outbox / memory_extract_runs：长期记忆
- archive_runs：会话归档审计

MySQL 专用初始化脚本由 `build_mysql_init_ddl()` 生成并落到
`backend/migrations/mysql/001_init.sql`（测试中校验两者一致）。
"""
from __future__ import annotations

from pathlib import Path
from typing import Iterable, List, Sequence, Tuple

from .dialect import (
    MYSQL_DIALECT,
    SqlDialect,
    apply_ddl,
    ensure_column,
    ensure_index,
    split_sql_statements,
    translate_sqlite_ddl_to_mysql,
)

MYSQL_MIGRATION_001_PATH = (
    Path(__file__).resolve().parents[2] / "migrations" / "mysql" / "001_init.sql"
)

INFRA_SCHEMA_SQL = """
-- 工具调用审计 + 幂等缓存
CREATE TABLE IF NOT EXISTS tool_calls (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    user_id TEXT DEFAULT 'legacy',
    step TEXT NOT NULL DEFAULT '',
    tool TEXT NOT NULL,
    args_json TEXT,
    args_hash TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER DEFAULT 0,
    latency_ms INTEGER,
    result_ref TEXT,
    error TEXT,
    started_at TIMESTAMP,
    finished_at TIMESTAMP,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_tool_calls_idem ON tool_calls(task_id, step, tool, args_hash);
CREATE INDEX IF NOT EXISTS idx_tool_calls_task ON tool_calls(task_id);

-- 通知 Outbox
CREATE TABLE IF NOT EXISTS notification_outbox (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    target TEXT,
    template TEXT,
    payload_json TEXT,
    task_id TEXT,
    user_id TEXT DEFAULT 'legacy',
    channel TEXT,
    dedupe_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER DEFAULT 0,
    max_attempts INTEGER DEFAULT 5,
    next_retry_at TIMESTAMP,
    lease_owner TEXT,
    lease_expires_at TIMESTAMP,
    last_error TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    sent_at TIMESTAMP
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_notification_outbox_dedupe ON notification_outbox(dedupe_key);
CREATE INDEX IF NOT EXISTS idx_notification_outbox_status ON notification_outbox(status, next_retry_at);
CREATE INDEX IF NOT EXISTS idx_notification_outbox_task ON notification_outbox(task_id);

-- 用户画像（权威）
CREATE TABLE IF NOT EXISTS user_memories (
    user_id TEXT PRIMARY KEY,
    version INTEGER NOT NULL DEFAULT 1,
    writing_profile TEXT,
    topic_history TEXT,
    quality_preferences TEXT,
    last_updated TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- 长期记忆事实（权威原文）
CREATE TABLE IF NOT EXISTS memory_facts (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    scope TEXT NOT NULL DEFAULT 'user',
    category TEXT NOT NULL DEFAULT 'behavior',
    subject TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    confidence DOUBLE NOT NULL DEFAULT 0.0,
    status TEXT NOT NULL DEFAULT 'active',
    superseded_by TEXT,
    source_task_id TEXT,
    source TEXT,
    evidence TEXT,
    recall_count INTEGER NOT NULL DEFAULT 0,
    last_recalled_at TIMESTAMP,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_memory_facts_hash ON memory_facts(user_id, content_hash);
CREATE INDEX IF NOT EXISTS idx_memory_facts_user_status ON memory_facts(user_id, status, category);
CREATE INDEX IF NOT EXISTS idx_memory_facts_subject ON memory_facts(user_id, subject);

-- 记忆向量索引 Outbox（MySQL 事务 -> Chroma）
CREATE TABLE IF NOT EXISTS memory_vector_outbox (
    id TEXT PRIMARY KEY,
    fact_id TEXT NOT NULL,
    op TEXT NOT NULL DEFAULT 'upsert',
    dedupe_key TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER DEFAULT 0,
    max_attempts INTEGER DEFAULT 5,
    next_retry_at TIMESTAMP,
    lease_owner TEXT,
    lease_expires_at TIMESTAMP,
    last_error TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    sent_at TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_memory_vector_outbox_status ON memory_vector_outbox(status, next_retry_at);
CREATE INDEX IF NOT EXISTS idx_memory_vector_outbox_fact ON memory_vector_outbox(fact_id);

-- 记忆抽取审计
CREATE TABLE IF NOT EXISTS memory_extract_runs (
    id TEXT PRIMARY KEY,
    task_id TEXT,
    user_id TEXT,
    model TEXT,
    prompt_version TEXT,
    candidates INTEGER DEFAULT 0,
    accepted INTEGER DEFAULT 0,
    merged INTEGER DEFAULT 0,
    rejected INTEGER DEFAULT 0,
    cost REAL DEFAULT 0,
    raw_response TEXT,
    error TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_memory_extract_runs_task ON memory_extract_runs(task_id);

-- 会话归档审计
CREATE TABLE IF NOT EXISTS archive_runs (
    id TEXT PRIMARY KEY,
    run_id TEXT,
    window_start TIMESTAMP,
    window_end TIMESTAMP,
    exported_count INTEGER DEFAULT 0,
    uri TEXT,
    checksum TEXT,
    status TEXT DEFAULT 'running',
    error TEXT,
    started_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    finished_at TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_archive_runs_run ON archive_runs(run_id);
"""

# 业务表补列：(表, 列, SQLite 列声明, MySQL 列声明)
# 用 ensure_column 幂等添加；SQLite 与 MySQL 声明一致（TEXT/INTEGER 在 MySQL DDL 翻译里可用）。
OWNERSHIP_COLUMNS: List[Tuple[str, str, str]] = [
    ("documents", "user_id", "TEXT DEFAULT 'legacy'"),
    ("knowledge_chunks", "user_id", "TEXT DEFAULT 'legacy'"),
    ("document_images", "user_id", "TEXT DEFAULT 'legacy'"),
    ("history_records", "user_id", "TEXT DEFAULT 'legacy'"),
    ("books", "user_id", "TEXT DEFAULT 'legacy'"),
    ("execution_history", "user_id", "TEXT DEFAULT 'legacy'"),
    ("scheduled_tasks", "user_id", "TEXT DEFAULT 'legacy'"),
    ("writing_sessions", "user_id", "TEXT DEFAULT ''"),
]

ARCHIVE_COLUMNS: List[Tuple[str, str, str]] = [
    ("history_records", "archived_at", "TIMESTAMP"),
    ("history_records", "archive_uri", "TEXT"),
    ("history_records", "storage_tier", "TEXT DEFAULT 'hot'"),
    ("documents", "vector_archived", "INTEGER DEFAULT 0"),
    ("documents", "last_retrieved_at", "TIMESTAMP"),
    ("writing_sessions", "task_id", "TEXT"),
]

# task_queue 扩展列（§2.7 权威状态）：
# attempts / worker_id / lease_expires_at / heartbeat_at / cancel_requested_at /
# idempotency_key / session_id / kind / error / interrupt_worker / interrupt_expires_at
TASK_QUEUE_EXTRA_COLUMNS: List[Tuple[str, str]] = [
    ("attempts", "INTEGER DEFAULT 0"),
    ("worker_id", "TEXT"),
    ("lease_expires_at", "TIMESTAMP"),
    ("heartbeat_at", "TIMESTAMP"),
    ("cancel_requested_at", "TIMESTAMP"),
    ("idempotency_key", "TEXT"),
    ("session_id", "TEXT"),
    ("kind", "TEXT DEFAULT 'blog'"),
    ("error", "TEXT"),
    ("interrupt_worker", "TEXT"),
    ("interrupt_expires_at", "TIMESTAMP"),
]

OWNERSHIP_INDEXES: List[Tuple[str, str, str]] = [
    ("idx_history_user", "history_records", "user_id"),
    ("idx_documents_user", "documents", "user_id"),
    ("idx_books_user", "books", "user_id"),
    ("idx_tq_user", "task_queue", "user_id"),
    ("idx_eh_user", "execution_history", "user_id"),
]


def _mysql_decl(sqlite_decl: str) -> str:
    """把 SQLite 列声明转成 MySQL 可用声明（TEXT -> VARCHAR，TIMESTAMP -> DATETIME）。"""
    decl = sqlite_decl
    decl = decl.replace("TIMESTAMP", "DATETIME")
    if decl.startswith("TEXT"):
        if "DEFAULT" in decl:
            return decl.replace("TEXT", "VARCHAR(255)", 1)
        return decl.replace("TEXT", "LONGTEXT", 1)
    return decl


def ensure_columns(
    conn,
    dialect: SqlDialect,
    columns: Iterable[Tuple[str, str, str]],
    tables: Sequence[str] = None,
) -> List[Tuple[str, str]]:
    """按需给存在的表补列（表不存在时跳过，由调用方各自建表后调用）。"""
    added: List[Tuple[str, str]] = []
    existing_tables = set()
    for table, column, decl in columns:
        if table not in existing_tables:
            if tables is not None and table not in tables:
                continue
            if not _table_exists(conn, table, dialect):
                continue
            existing_tables.add(table)
        target_decl = _mysql_decl(decl) if dialect.name == "mysql" else decl
        if ensure_column(conn, table, column, target_decl, dialect):
            added.append((table, column))
    return added


def _table_exists(conn, table: str, dialect: SqlDialect) -> bool:
    if dialect.name == "mysql":
        row = conn.execute(
            "SELECT COUNT(*) AS count FROM information_schema.tables "
            "WHERE table_schema = DATABASE() AND table_name = ?",
            (table,),
        ).fetchone()
        return bool(row and row[0] > 0)
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name = ?", (table,)
    ).fetchone()
    return row is not None


def apply_infra_schema(conn, dialect: SqlDialect) -> None:
    """创建基础设施表（幂等）。"""
    apply_ddl(conn, INFRA_SCHEMA_SQL, dialect)


def apply_business_columns(conn, dialect: SqlDialect) -> None:
    """给业务表补归属/归档列并建索引（幂等；表不存在则跳过）。"""
    ensure_columns(conn, dialect, OWNERSHIP_COLUMNS)
    ensure_columns(conn, dialect, ARCHIVE_COLUMNS)
    for index_name, table, column in OWNERSHIP_INDEXES:
        if _table_exists(conn, table, dialect):
            # 索引列在 MySQL 上必须是 VARCHAR：先确认列已存在（上面 ensure_columns 已处理）
            try:
                ensure_index(conn, index_name, table, column, dialect)
            except Exception:
                # 索引已存在或列类型不兼容（如历史 LONGTEXT）时跳过，不阻断启动
                pass


def build_mysql_init_ddl() -> str:
    """生成 MySQL 初始化脚本内容（与 SQLite 方言脚本同源）。"""
    body = translate_sqlite_ddl_to_mysql(INFRA_SCHEMA_SQL)
    header = (
        "-- vibe-blog MySQL 基础设施表初始化脚本（由 services/db/schema.py 生成，请勿手改）\n"
        "-- 生成方式: python -c \"from services.db.schema import build_mysql_init_ddl; print(build_mysql_init_ddl())\"\n"
        "-- 业务表由 DatabaseService / TaskDB / WritingSessionManager 启动时自建并迁移。\n\n"
    )
    return header + body
