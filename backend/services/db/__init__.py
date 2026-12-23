"""数据库适配层包：方言、连接、schema 基础设施。"""
from .connection import (
    DbConfig,
    DbConnection,
    DictRow,
    MysqlConnection,
    SqliteConnection,
    connect,
    connection_scope,
    get_backend_dialect,
    get_connection,
    is_mysql_backend,
    ping,
    reset_pools,
    resolve_db_config,
)
from .dialect import (
    MYSQL,
    SQLITE,
    SqlDialect,
    apply_ddl,
    ensure_column,
    ensure_index,
    get_dialect,
    normalize_backend,
    rewrite_dml_for_mysql,
    split_sql_statements,
    translate_sqlite_ddl_to_mysql,
)
from .schema import (
    INFRA_SCHEMA_SQL,
    MYSQL_MIGRATION_001_PATH,
    apply_infra_schema,
    build_mysql_init_ddl,
)

__all__ = [
    "DbConfig", "DbConnection", "DictRow", "MysqlConnection", "SqliteConnection",
    "connect", "connection_scope", "get_connection", "get_backend_dialect",
    "is_mysql_backend", "ping", "reset_pools", "resolve_db_config",
    "MYSQL", "SQLITE", "SqlDialect", "apply_ddl", "ensure_column", "ensure_index",
    "get_dialect", "normalize_backend", "rewrite_dml_for_mysql", "split_sql_statements",
    "translate_sqlite_ddl_to_mysql",
    "INFRA_SCHEMA_SQL", "MYSQL_MIGRATION_001_PATH", "build_mysql_init_ddl",
]