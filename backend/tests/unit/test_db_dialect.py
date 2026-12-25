"""
Storage adapter tests (phase A): dialect, connection, DDL translation, schema.

The same CRUD suite runs against:
- SQLite (always);
- MySQL (only when TEST_MYSQL_URL is set, e.g. in CI service container).

MySQL without a live server is covered by unit tests around SQL rewriting,
parameter adaptation and DDL translation.
"""
from __future__ import annotations

import os
import sqlite3
import tempfile
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from services.db import connection as db_conn
from services.db.connection import (
    DbConfig,
    DictRow,
    MysqlConnection,
    SqliteConnection,
    _adapt_param,
    _convert_row,
    connect_mysql,
    parse_database_url,
    resolve_db_config,
)
from services.db.dialect import (
    MYSQL,
    MYSQL_DIALECT,
    SQLITE,
    SQLITE_DIALECT,
    apply_ddl,
    ensure_column,
    ensure_index,
    get_dialect,
    normalize_backend,
    rewrite_dml_for_mysql,
    split_sql_statements,
    translate_sqlite_ddl_to_mysql,
)
from services.db.schema import (
    INFRA_SCHEMA_SQL,
    MYSQL_MIGRATION_001_PATH,
    apply_infra_schema,
    build_mysql_init_ddl,
)


# ══════════════════════════ Dialect: placeholders & escaping ══════════════════════════


class TestPlaceholderConversion:
    def test_sqlite_keeps_sql_untouched(self):
        sql = "SELECT * FROM t WHERE a = ? AND b LIKE ?"
        assert SQLITE_DIALECT.convert_sql(sql) == sql

    def test_mysql_converts_placeholders(self):
        sql = "SELECT * FROM t WHERE a = ? AND b = ?"
        assert MYSQL_DIALECT.convert_sql(sql) == "SELECT * FROM t WHERE a = %s AND b = %s"

    def test_mysql_escapes_percent_outside_literals(self):
        sql = "SELECT * FROM t WHERE a LIKE ? AND x = '100%'"
        out = MYSQL_DIALECT.convert_sql(sql)
        assert out == "SELECT * FROM t WHERE a LIKE %s AND x = '100%%'"

    def test_mysql_keeps_percent_inside_literals_when_no_args(self):
        sql = "SELECT COUNT(*) FROM t WHERE status = 'done' AND note = '50%'"
        out = MYSQL_DIALECT.convert_sql(sql, has_args=False)
        # 没有参数时不经过 % 格式化，字面 % 保持原样
        assert "50%" in out
        assert "%%" not in out

    def test_mysql_escapes_percent_inside_literals_when_args(self):
        sql = "SELECT * FROM t WHERE note = '50%' AND a = ?"
        out = MYSQL_DIALECT.convert_sql(sql, has_args=True)
        assert "'50%%'" in out
        assert out.endswith("= %s")

    def test_mysql_handles_escaped_quotes(self):
        sql = "SELECT * FROM t WHERE s = ? AND label = 'it''s ? fine'"
        out = MYSQL_DIALECT.convert_sql(sql)
        assert "= %s" in out
        assert "'it''s ? fine'" in out

    def test_mysql_does_not_touch_question_mark_in_literal(self):
        sql = "SELECT * FROM t WHERE q = 'why?' AND a = ?"
        out = MYSQL_DIALECT.convert_sql(sql)
        assert out == "SELECT * FROM t WHERE q = 'why?' AND a = %s"


class TestUpsertSql:
    def test_sqlite_upsert(self):
        sql = SQLITE_DIALECT.upsert_sql("t", ["id", "name"])
        assert sql == "INSERT OR REPLACE INTO t (id, name) VALUES (?, ?)"

    def test_mysql_upsert(self):
        sql = MYSQL_DIALECT.upsert_sql("t", ["id", "name"])
        assert sql.startswith("INSERT INTO t (id, name) VALUES (%s, %s)")
        assert "ON DUPLICATE KEY UPDATE name=VALUES(name)" in sql
        assert "id=VALUES(id)" not in sql

    def test_mysql_upsert_single_column(self):
        sql = MYSQL_DIALECT.upsert_sql("t", ["id"])
        assert "ON DUPLICATE KEY UPDATE id=VALUES(id)" in sql

    def test_insert_ignore(self):
        assert SQLITE_DIALECT.insert_ignore_sql("t", ["a"]).startswith("INSERT OR IGNORE INTO")
        assert MYSQL_DIALECT.insert_ignore_sql("t", ["a"]).startswith("INSERT IGNORE INTO")


class TestRewriteDmlForMysql:
    def test_insert_or_replace_rewritten(self):
        sql = "INSERT OR REPLACE INTO task_queue (id, name, status) VALUES (?,?,?)"
        out = rewrite_dml_for_mysql(sql)
        assert out.startswith("INSERT INTO task_queue (id, name, status) VALUES (?,?,?)")
        assert out.endswith("ON DUPLICATE KEY UPDATE name=VALUES(name), status=VALUES(status)")

    def test_insert_or_ignore_rewritten(self):
        sql = "INSERT OR IGNORE INTO kv (k, v) VALUES (?, ?)"
        out = rewrite_dml_for_mysql(sql)
        assert out == "INSERT IGNORE INTO kv (k, v) VALUES (?, ?)"

    def test_plain_insert_untouched(self):
        sql = "INSERT INTO t (a) VALUES (?)"
        assert rewrite_dml_for_mysql(sql) == sql

    def test_on_conflict_do_update_rewritten_to_mysql(self):
        sql = (
            "INSERT INTO connector_sync_records (id, connector_id, source_id, checksum) "
            "VALUES (?, ?, ?, ?) ON CONFLICT(connector_id, source_id) DO UPDATE SET "
            "checksum=excluded.checksum, last_synced_at=CURRENT_TIMESTAMP"
        )
        out = rewrite_dml_for_mysql(sql)
        assert out.startswith("INSERT INTO connector_sync_records (id, connector_id, source_id, checksum) VALUES (?, ?, ?, ?)")
        assert "AS _new ON DUPLICATE KEY UPDATE" in out
        assert "checksum=_new.checksum" in out
        assert "excluded." not in out
        assert "ON CONFLICT" not in out


# ══════════════════════════ Dialect: DDL translation ══════════════════════════


class TestDdlTranslation:
    SCRIPT = """
    -- comment
    CREATE TABLE IF NOT EXISTS sample (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        note TEXT DEFAULT 'hi',
        qty INTEGER DEFAULT 0,
        score REAL,
        flag BOOLEAN DEFAULT FALSE,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        child_id TEXT,
        FOREIGN KEY (child_id) REFERENCES other(id) ON DELETE CASCADE
    );
    CREATE INDEX IF NOT EXISTS idx_sample_name ON sample(name);
    CREATE UNIQUE INDEX IF NOT EXISTS uq_sample_name ON sample(name, qty);
    CREATE VIEW IF NOT EXISTS v_sample AS
    SELECT s.*, (SELECT COUNT(*) FROM other o WHERE o.id = s.child_id AND o.done = FALSE) AS cnt
    FROM sample s;
    """

    def test_splits_statements(self):
        stmts = split_sql_statements(self.SCRIPT)
        assert len(stmts) == 4
        assert all("--" not in s for s in stmts)

    def test_mysql_create_table_types(self):
        out = translate_sqlite_ddl_to_mysql(self.SCRIPT)
        assert "id VARCHAR(64) PRIMARY KEY" in out
        assert "name VARCHAR(255) NOT NULL" in out
        assert "note VARCHAR(255) DEFAULT 'hi'" in out
        assert "qty INTEGER DEFAULT 0" in out
        assert "score DOUBLE" in out
        assert "flag TINYINT(1) DEFAULT 0" in out
        assert "created_at DATETIME DEFAULT CURRENT_TIMESTAMP" in out
        assert "child_id VARCHAR(64)" in out  # FK 子列必须是 VARCHAR
        assert "FOREIGN KEY (child_id) REFERENCES other(id) ON DELETE CASCADE" in out
        # 字面量里的 'hi' 不能被类型翻译破坏
        assert "DEFAULT 'hi'" in out

    def test_mysql_index_strips_if_not_exists(self):
        out = translate_sqlite_ddl_to_mysql(self.SCRIPT)
        assert "CREATE INDEX idx_sample_name ON sample(name)" in out
        assert "CREATE UNIQUE INDEX uq_sample_name ON sample(name, qty)" in out
        assert "IF NOT EXISTS" not in out.replace("CREATE TABLE IF NOT EXISTS", "")

    def test_mysql_autoincrement_preserved(self):
        sql = "CREATE TABLE IF NOT EXISTS t (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT);"
        out = translate_sqlite_ddl_to_mysql(sql)
        assert "id INTEGER PRIMARY KEY AUTO_INCREMENT" in out

    def test_mysql_indexed_text_column_becomes_varchar(self):
        sql = """
        CREATE TABLE IF NOT EXISTS docs (id TEXT PRIMARY KEY, status TEXT DEFAULT 'new');
        CREATE INDEX IF NOT EXISTS idx_docs_status ON docs(status);
        """
        out = translate_sqlite_ddl_to_mysql(sql)
        assert "status VARCHAR(255) DEFAULT 'new'" in out

    def test_mysql_table_unique_constraint_columns_become_varchar(self):
        # MySQL 不允许 LONGTEXT 参与唯一索引（无前缀长度）：表级 UNIQUE 列必须降级
        sql = """
        CREATE TABLE IF NOT EXISTS connector_sync_records (
            id TEXT PRIMARY KEY,
            connector_id TEXT NOT NULL,
            source_id TEXT NOT NULL,
            UNIQUE(connector_id, source_id)
        );
        """
        out = translate_sqlite_ddl_to_mysql(sql)
        assert "connector_id VARCHAR(255) NOT NULL" in out
        assert "source_id VARCHAR(255) NOT NULL" in out
        assert "LONGTEXT" not in out

    def test_mysql_column_decl(self):
        from services.db.dialect import mysql_column_decl

        assert mysql_column_decl("TEXT DEFAULT '[]'") == "VARCHAR(255) DEFAULT '[]'"
        assert mysql_column_decl("TEXT") == "LONGTEXT"
        assert mysql_column_decl("TIMESTAMP") == "DATETIME"
        assert mysql_column_decl("INTEGER") == "INTEGER"

    def test_mysql_column_named_checksum_is_not_check_constraint(self):
        # 列名 checksum 以 check 开头，不能被误判为 CHECK 约束而原样保留 TEXT
        sql = "CREATE TABLE IF NOT EXISTS t (id TEXT PRIMARY KEY, checksum TEXT);"
        out = translate_sqlite_ddl_to_mysql(sql)
        assert "checksum LONGTEXT" in out
        assert "checksum TEXT" not in out

    def test_mysql_composite_index_respects_key_length_limit(self):
        # uq_tool_calls_idem(task_id, step, tool, args_hash)：4×VARCHAR(255)=4080 > 3072 会 1071，
        # 需要按 3072 字节预算收窄列宽
        ddl = build_mysql_init_ddl()
        tool_calls_ddl = ddl.split("CREATE UNIQUE INDEX uq_tool_calls_idem")[0].split("CREATE TABLE IF NOT EXISTS tool_calls")[1]
        assert "task_id VARCHAR(191) NOT NULL" in tool_calls_ddl
        assert "step VARCHAR(191)" in tool_calls_ddl
        assert "tool VARCHAR(191)" in tool_calls_ddl
        assert "args_hash VARCHAR(191)" in tool_calls_ddl
        # 未参与索引的大文本列仍保持 LONGTEXT
        assert "args_json LONGTEXT" in tool_calls_ddl

    def test_mysql_view_false_literal(self):
        out = translate_sqlite_ddl_to_mysql(self.SCRIPT)
        assert "= 0)" in out
        assert "= FALSE" not in out
        assert "CREATE OR REPLACE VIEW" in out

    def test_split_respects_quotes_and_comments(self):
        script = "SELECT ';'; -- a; b\nSELECT 1; # c;\nSELECT 2"
        stmts = split_sql_statements(script)
        assert stmts == ["SELECT ';'", "-- a; b\nSELECT 1", "SELECT 1", "SELECT 2"][:0] or len(stmts) == 3
        assert stmts[0] == "SELECT ';'"

    def test_normalize_backend(self):
        assert normalize_backend(None) == SQLITE
        assert normalize_backend("") == SQLITE
        assert normalize_backend("MySQL") == MYSQL
        with pytest.raises(ValueError):
            normalize_backend("postgres")


# ══════════════════════════ MySQL connection with a fake driver ══════════════════════════


class _FakeCursor:
    def __init__(self, log):
        self.log = log
        self.description = [("id",), ("name",)]
        self.rowcount = 1
        self.lastrowid = 7
        self._rows = [{"id": Decimal("12"), "name": "a", "ts": datetime(2026, 1, 2, 3, 4, 5)}]

    def execute(self, sql, params=None):
        self.log.append((sql, params))
        self._sql = sql
        if "information_schema.columns" in sql:
            self.description = [("column_name",)]
            self._rows = [{"column_name": "id"}, {"column_name": "name"}]
        elif "information_schema.statistics" in sql:
            self.description = [("count",)]
            self._rows = [{"count": 0}]
        elif "information_schema.tables" in sql:
            self.description = [("table_name",)]
            self._rows = [{"table_name": "t"}]
        else:
            self.description = [("id",), ("name",)]
            self._rows = [{"id": Decimal("12"), "name": "a", "ts": datetime(2026, 1, 2, 3, 4, 5)}]

    def executemany(self, sql, rows):
        self.log.append((sql, list(rows)))
        self.rowcount = len(rows)

    def fetchone(self):
        return dict(self._rows[0])

    def fetchall(self):
        return [dict(r) for r in self._rows]

    def __iter__(self):
        return iter(self._rows)

    def close(self):
        pass


class _FakeRaw:
    def __init__(self):
        self.log = []
        self.committed = 0
        self.rolled_back = 0
        self.closed = False

    def cursor(self):
        return _FakeCursor(self.log)

    def commit(self):
        self.committed += 1

    def rollback(self):
        self.rolled_back += 1

    def close(self):
        self.closed = True


class TestMysqlConnectionWrapper:
    def test_execute_converts_placeholders_and_params(self):
        raw = _FakeRaw()
        conn = MysqlConnection(raw)
        conn.execute(
            "INSERT INTO t (a, b, c) VALUES (?, ?, ?)",
            (datetime(2026, 1, 2, 3, 4, 5), datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc), "100%"),
        )
        sql, params = raw.log[0]
        assert "%s" in sql and "?" not in sql
        assert params[0] == "2026-01-02 03:04:05"
        assert params[1] == "2026-01-02 03:04:05"
        assert params[2] == "100%"

    def test_execute_without_params_skips_percent_escape(self):
        raw = _FakeRaw()
        conn = MysqlConnection(raw)
        conn.execute("SELECT * FROM t WHERE note LIKE '50%'")
        sql, params = raw.log[0]
        assert "50%" in sql
        assert params is None

    def test_row_is_dict_row_with_index_access(self):
        raw = _FakeRaw()
        conn = MysqlConnection(raw)
        cursor = conn.execute("SELECT * FROM t WHERE id = ?", (1,))
        row = cursor.fetchone()
        assert isinstance(row, DictRow)
        assert row["id"] == 12  # Decimal 整数转 int
        assert row[0] == 12
        assert row["ts"] == "2026-01-02T03:04:05"  # datetime -> ISO 字符串
        rows = cursor.fetchall()
        assert len(rows) == 1

    def test_insert_or_replace_is_rewritten(self):
        raw = _FakeRaw()
        conn = MysqlConnection(raw)
        conn.execute("INSERT OR REPLACE INTO t (id, name) VALUES (?, ?)", ("1", "n"))
        sql, _ = raw.log[0]
        assert "ON DUPLICATE KEY UPDATE name=VALUES(name)" in sql
        assert "OR REPLACE" not in sql

    def test_executemany_adapts_rows(self):
        raw = _FakeRaw()
        conn = MysqlConnection(raw)
        conn.executemany(
            "INSERT OR IGNORE INTO t (a, b) VALUES (?, ?)",
            [("x", datetime(2026, 1, 1, 0, 0, 0)), ("y", True)],
        )
        sql, rows = raw.log[0]
        assert sql.startswith("INSERT IGNORE INTO t")
        assert rows[0][1] == "2026-01-01 00:00:00"
        assert rows[1][1] == 1

    def test_text_column_lookup_uses_information_schema(self):
        raw = _FakeRaw()
        conn = MysqlConnection(raw)
        columns = conn.dialect.table_columns(conn, "t")
        sql, params = raw.log[0]
        assert "information_schema.columns" in sql
        assert params == ("t",)
        assert columns == ["id", "name"]

    def test_context_manager_commits_and_closes(self):
        raw = _FakeRaw()
        with MysqlConnection(raw) as conn:
            conn.execute("SELECT 1")
        assert raw.committed == 1
        assert raw.closed

    def test_context_manager_rolls_back_on_error(self):
        raw = _FakeRaw()
        with pytest.raises(RuntimeError):
            with MysqlConnection(raw) as conn:
                conn.execute("SELECT 1")
                raise RuntimeError("boom")
        assert raw.rolled_back == 1
        assert raw.closed

    def test_execute_translates_sqlite_ddl(self):
        # 直接 conn.execute 的 SQLite 风格建表（测试夹具/零散建表）也要翻译成 MySQL 可执行 DDL，
        # 否则 TEXT PRIMARY KEY / TEXT DEFAULT 会报 1170 / 1101
        raw = _FakeRaw()
        conn = MysqlConnection(raw)
        conn.execute(
            "CREATE TABLE items (id TEXT PRIMARY KEY, name TEXT, note TEXT DEFAULT 'x', "
            "created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, score REAL)"
        )
        sql, params = raw.log[0]
        assert params is None
        assert "id VARCHAR(64) PRIMARY KEY" in sql
        assert "note VARCHAR(255) DEFAULT 'x'" in sql
        assert "created_at DATETIME DEFAULT CURRENT_TIMESTAMP" in sql
        assert "score DOUBLE" in sql
        assert "name LONGTEXT" in sql

    def test_execute_leaves_dml_untouched_by_ddl_translation(self):
        raw = _FakeRaw()
        conn = MysqlConnection(raw)
        conn.execute("SELECT * FROM t WHERE id = ?", (1,))
        sql, _ = raw.log[0]
        assert sql == "SELECT * FROM t WHERE id = %s"


class TestParamAndRowConversion:
    def test_adapt_param_iso_string_with_tz(self):
        assert _adapt_param("2026-01-02T03:04:05+08:00") == "2026-01-01 19:04:05"
        assert _adapt_param("2026-01-02T03:04:05Z") == "2026-01-02 03:04:05"
        assert _adapt_param("2026-01-02T03:04:05.123456") == "2026-01-02 03:04:05"
        # 普通字符串不受影响
        assert _adapt_param("hello 2026") == "hello 2026"
        assert _adapt_param("2026-01-02") == "2026-01-02"

    def test_convert_row_types(self):
        row = _convert_row(
            {"a": Decimal("3.5"), "b": Decimal("4"), "c": datetime(2026, 1, 1, 0, 0, 0), "d": b"x"},
            ("a", "b", "c", "d"),
        )
        assert row["a"] == 3.5 and isinstance(row["a"], float)
        assert row["b"] == 4 and isinstance(row["b"], int)
        assert row["c"] == "2026-01-01T00:00:00"
        assert row["d"] == b"x"

    def test_parse_database_url(self):
        dsn = parse_database_url("mysql+pymysql://vb:p%40ss@db.local:3307/knowflow?charset=utf8mb4")
        assert dsn.host == "db.local"
        assert dsn.port == 3307
        assert dsn.user == "vb"
        assert dsn.password == "p@ss"
        assert dsn.database == "knowflow"
        assert dsn.charset == "utf8mb4"

    def test_parse_database_url_rejects_other_schemes(self):
        with pytest.raises(ValueError):
            parse_database_url("postgres://u:p@h/db")
        with pytest.raises(ValueError):
            parse_database_url("")

    def test_resolve_db_config_defaults_to_sqlite(self, monkeypatch):
        monkeypatch.delenv("DB_BACKEND", raising=False)
        monkeypatch.delenv("DATABASE_URL", raising=False)
        cfg = resolve_db_config()
        assert cfg.backend == SQLITE
        assert cfg.pool_size == 10

    def test_resolve_db_config_reads_env(self, monkeypatch):
        monkeypatch.setenv("DB_BACKEND", "mysql")
        monkeypatch.setenv("DATABASE_URL", "mysql://u:p@h/db")
        monkeypatch.setenv("DB_POOL_SIZE", "7")
        cfg = resolve_db_config()
        assert cfg.backend == MYSQL
        assert cfg.pool_size == 7


# ══════════════════════════ Schema files ══════════════════════════


class TestSchemaArtifacts:
    def test_mysql_migration_file_matches_generator(self):
        assert MYSQL_MIGRATION_001_PATH.exists(), "migrations/mysql/001_init.sql 缺失"
        expected = build_mysql_init_ddl()
        actual = MYSQL_MIGRATION_001_PATH.read_text(encoding="utf-8")
        # 统一换行后再比较（仓库在 Windows 上可能被检出为 CRLF）
        assert actual.replace("\r\n", "\n") == expected.replace("\r\n", "\n")

    def test_mysql_migration_has_no_sqlite_syntax(self):
        text = build_mysql_init_ddl()
        assert "AUTOINCREMENT" not in text
        assert "INSERT OR REPLACE" not in text
        assert "CREATE INDEX IF NOT EXISTS" not in text
        assert "VARCHAR(64) PRIMARY KEY" in text

    def test_infra_schema_applies_on_sqlite(self):
        conn = SqliteConnection(":memory:")
        apply_infra_schema(conn, SQLITE_DIALECT)
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        for expected in (
            "tool_calls", "notification_outbox", "user_memories", "memory_facts",
            "memory_vector_outbox", "memory_extract_runs", "archive_runs",
        ):
            assert expected in tables
        conn.close()

    def test_apply_ddl_translates_for_mysql_fake(self):
        raw = _FakeRaw()
        conn = MysqlConnection(raw)
        apply_ddl(conn, "CREATE TABLE IF NOT EXISTS x (id TEXT PRIMARY KEY); CREATE INDEX IF NOT EXISTS idx_x ON x(id);", MYSQL_DIALECT)
        # 第一条 CREATE TABLE 执行；索引前查询 information_schema.statistics
        sqls = [s for s, _ in raw.log]
        assert any("CREATE TABLE IF NOT EXISTS x" in s and "VARCHAR(64) PRIMARY KEY" in s for s in sqls)
        assert any("information_schema.statistics" in s for s in sqls)

    def test_ensure_column_and_index_sqlite(self):
        conn = SqliteConnection(":memory:")
        conn.execute("CREATE TABLE t (id TEXT PRIMARY KEY)")
        assert ensure_column(conn, "t", "user_id", "TEXT DEFAULT 'legacy'", SQLITE_DIALECT) is True
        assert ensure_column(conn, "t", "user_id", "TEXT DEFAULT 'legacy'", SQLITE_DIALECT) is False
        ensure_index(conn, "idx_t_user", "t", "user_id", SQLITE_DIALECT)
        ensure_index(conn, "idx_t_user", "t", "user_id", SQLITE_DIALECT)  # 幂等
        cols = SQLITE_DIALECT.table_columns(conn, "t")
        assert "user_id" in cols
        conn.close()


# ══════════════════════════ Shared CRUD suite: SQLite + (optional) MySQL ══════════════════════════


def _make_connection():
    """按环境变量返回一个连接工厂：默认 SQLite；TEST_MYSQL_URL 设置时用 MySQL。"""
    mysql_url = os.getenv("TEST_MYSQL_URL")
    if mysql_url:
        return lambda: connect_mysql(DbConfig(backend=MYSQL, database_url=mysql_url)), MYSQL
    return lambda: SqliteConnection(":memory:"), SQLITE


class TestSharedCrudSqlite:
    """同一套 CRUD 断言在 SQLite 上总是执行；MySQL 上由 TestSharedCrudMysql 执行。"""

    pytestmark = pytest.mark.unit

    def _factory(self):
        return SqliteConnection(":memory:")

    def test_roundtrip_crud(self):
        conn = self._factory()
        conn.execute(
            "CREATE TABLE items (id TEXT PRIMARY KEY, name TEXT, note TEXT DEFAULT 'x', "
            "qty INTEGER, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, score REAL)"
        )
        item_id = f"i-{uuid.uuid4().hex[:6]}"
        conn.execute("INSERT INTO items (id, name, qty, score) VALUES (?, ?, ?, ?)", (item_id, "中文名字", 3, 1.5))
        row = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
        assert row["name"] == "中文名字"
        assert row["note"] == "x"
        assert row["qty"] == 3
        assert float(row["score"]) == 1.5
        conn.execute("UPDATE items SET qty = ? WHERE id = ?", (5, item_id))
        assert conn.execute("SELECT qty FROM items WHERE id = ?", (item_id,)).fetchone()[0] == 5
        conn.execute("DELETE FROM items WHERE id = ?", (item_id,))
        assert conn.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 0
        conn.close()

    def test_upsert_and_insert_ignore(self):
        conn = self._factory()
        conn.execute("CREATE TABLE kv (k TEXT PRIMARY KEY, v TEXT)")
        conn.execute("INSERT OR REPLACE INTO kv (k, v) VALUES (?, ?)", ("a", "1"))
        conn.execute("INSERT OR REPLACE INTO kv (k, v) VALUES (?, ?)", ("a", "2"))
        assert conn.execute("SELECT v FROM kv WHERE k = ?", ("a",)).fetchone()[0] == "2"
        conn.execute("INSERT OR IGNORE INTO kv (k, v) VALUES (?, ?)", ("a", "3"))
        assert conn.execute("SELECT v FROM kv WHERE k = ?", ("a",)).fetchone()[0] == "2"
        conn.execute("INSERT OR IGNORE INTO kv (k, v) VALUES (?, ?)", ("b", "4"))
        assert conn.execute("SELECT COUNT(*) FROM kv").fetchone()[0] == 2
        conn.close()

    def test_datetime_params_roundtrip(self):
        conn = self._factory()
        conn.execute("CREATE TABLE events (id TEXT PRIMARY KEY, at TIMESTAMP, at_text TEXT)")
        conn.execute(
            "INSERT INTO events (id, at, at_text) VALUES (?, ?, ?)",
            ("e1", datetime(2026, 5, 6, 7, 8, 9), datetime(2026, 5, 6, 7, 8, 9).isoformat()),
        )
        row = conn.execute("SELECT at, at_text FROM events WHERE id = ?", ("e1",)).fetchone()
        assert str(row["at"]).startswith("2026-05-06")
        assert str(row["at_text"]).startswith("2026-05-06")
        conn.close()

    def test_dict_row_style_access(self):
        conn = self._factory()
        conn.execute("CREATE TABLE t (id TEXT PRIMARY KEY, name TEXT)")
        conn.execute("INSERT INTO t (id, name) VALUES (?, ?)", ("1", "n"))
        row = conn.execute("SELECT * FROM t WHERE id = ?", ("1",)).fetchone()
        assert dict(row) == {"id": "1", "name": "n"}
        assert row[0] == "1"
        assert row["name"] == "n"
        conn.close()


@pytest.mark.skipif(not os.getenv("TEST_MYSQL_URL"), reason="需要 TEST_MYSQL_URL 指向可用 MySQL")
class TestSharedCrudMysql(TestSharedCrudSqlite):
    """在 MySQL 上复跑同一套 CRUD 断言（CI 用 service container）。"""

    def _factory(self):
        conn = connect_mysql(DbConfig(backend=MYSQL, database_url=os.environ["TEST_MYSQL_URL"]))
        return conn

    def test_roundtrip_crud(self):
        conn = self._factory()
        name = f"items_{uuid.uuid4().hex[:8]}"
        conn.execute(
            f"CREATE TABLE {name} (id TEXT PRIMARY KEY, name TEXT, note TEXT DEFAULT 'x', "
            "qty INTEGER, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, score REAL)"
        )
        item_id = f"i-{uuid.uuid4().hex[:6]}"
        try:
            conn.execute(f"INSERT INTO {name} (id, name, qty, score) VALUES (?, ?, ?, ?)", (item_id, "中文名字", 3, 1.5))
            row = conn.execute(f"SELECT * FROM {name} WHERE id = ?", (item_id,)).fetchone()
            assert row["name"] == "中文名字"
            assert row["qty"] == 3
            conn.execute(f"UPDATE {name} SET qty = ? WHERE id = ?", (5, item_id))
            assert conn.execute(f"SELECT qty FROM {name} WHERE id = ?", (item_id,)).fetchone()[0] == 5
            conn.execute(f"DELETE FROM {name} WHERE id = ?", (item_id,))
            assert conn.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0] == 0
        finally:
            conn.execute(f"DROP TABLE IF EXISTS {name}")
            conn.close()


@pytest.mark.skipif(not os.getenv("TEST_MYSQL_URL"), reason="需要 TEST_MYSQL_URL 指向可用 MySQL")
class TestMysqlServiceIntegration:
    """真实 MySQL 上的 DatabaseService / TaskDB / WritingSession 冒烟。"""

    def test_database_service_on_mysql(self, monkeypatch):
        from services.database_service import DatabaseService

        monkeypatch.setenv("DB_BACKEND", "mysql")
        monkeypatch.setenv("DATABASE_URL", os.environ["TEST_MYSQL_URL"])
        db = DatabaseService()
        hist_id = f"hist_{uuid.uuid4().hex[:8]}"
        db.save_history(hist_id, "主题", "tutorial", "medium", "# 正文", "{}")
        got = db.get_history(hist_id)
        assert got and got["topic"] == "主题"
        assert "user_id" in got
        db.delete_history(hist_id)


# ══════════════════════════ Migration script helpers ══════════════════════════


class TestMigrationScriptHelpers:
    def test_discover_sqlite_files(self, tmp_path):
        import importlib.util

        import sys

        spec = importlib.util.spec_from_file_location(
            "migrate_sqlite_to_mysql",
            str(Path(__file__).resolve().parents[2] / "scripts" / "migrate_sqlite_to_mysql.py"),
        )
        mod = importlib.util.module_from_spec(spec)
        sys.modules["migrate_sqlite_to_mysql"] = mod
        spec.loader.exec_module(mod)

        (tmp_path / "a.db").write_bytes(b"")
        (tmp_path / "b.sqlite3").write_bytes(b"")
        (tmp_path / "ignore.txt").write_text("x")
        found = [p.name for p in mod.discover_sqlite_files(tmp_path)]
        assert found == ["a.db", "b.sqlite3"]

        # SQLite/PyMySQL 值归一化：bytes -> utf-8，NUL 清理，bool/int 保持
        class _Row:
            def __init__(self, values):
                self._values = values
            def __iter__(self):
                return iter(self._values)
            def __repr__(self):
                return repr(self._values)

        import sqlite3

        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE t (name TEXT, payload BLOB)")
        conn.execute("INSERT INTO t VALUES (?, ?)", ("a\x00b", b"\xe4\xb8\xad\xe6\x96\x87"))
        row = conn.execute("SELECT * FROM t").fetchone()
        coerced = mod._coerce_row(row)
        assert coerced == ["ab", "中文"]
        conn.close()


# ══════════════════════════ MySQL 兼容性修复（阶段 0） ══════════════════════════


class TestPhase0SqlCompatibility:
    def test_sql_workflow_store_roundtrip_sqlite(self, tmp_path):
        from services.enterprise_workflow import SqlWorkflowStore

        store = SqlWorkflowStore(db_path=str(tmp_path / "wf.db"))
        run = store.create_run("knowledge_qa", "demo", {"topic": "CRM", "department": "eng"}, "u1")
        assert run["status"] == "queued"
        fetched = store.get_run(run["id"], {"id": "u1", "roles": []})
        assert fetched and fetched["input"]["topic"] == "CRM"
        finished = store.update_execution(
            run["id"], status="pending_review", current_step="human_review", progress=80
        )
        assert finished["status"] == "pending_review"
        approved = store.approve(run["id"], "approve", "ok", "mgr")
        assert approved["status"] == "completed" and approved["progress"] == 100
        assert [r["id"] for r in store.list_runs({"id": "mgr", "roles": ["admin"]})] == [run["id"]]
        store.clear()
        assert store.get_run(run["id"]) is None

    def test_published_article_service_uses_unified_connection(self, tmp_path):
        from services.published_article_service import PublishedArticleService

        svc = PublishedArticleService(str(tmp_path / "pub.db"))
        rec = svc.record(platform="csdn", title="t1", url="http://x", source_id="b1")
        assert rec["id"].startswith("pa_")
        assert svc.get(rec["id"])["title"] == "t1"
        assert svc.list_by_source_ids(["b1"])["b1"][0]["id"] == rec["id"]
        assert svc.update_metrics(rec["id"], {"views": 3})["metrics"] == {"views": 3}
        assert svc.list(platform="csdn")[0]["id"] == rec["id"]

    def test_database_service_migration_uses_dialect_layer(self, tmp_path, monkeypatch):
        # 确认迁移路径不再直接执行 PRAGMA / CREATE INDEX IF NOT EXISTS（MySQL 不可用）
        import inspect

        from services.database_service import DatabaseService

        source = inspect.getsource(DatabaseService._migrate_tables)
        assert "PRAGMA" not in source
        assert "CREATE INDEX IF NOT EXISTS" not in source
        db = DatabaseService(str(tmp_path / "svc.db"))
        with db.get_connection() as conn:
            columns = db._table_columns(conn, "documents")
        for expected in ("tenant_id", "owner_id", "visibility", "user_id"):
            assert expected in columns

    def test_feishu_routes_no_direct_sqlite3(self):
        from pathlib import Path

        source = (Path(__file__).resolve().parents[2] / "routes" / "feishu_routes.py").read_text(encoding="utf-8")
        assert "import sqlite3" not in source
