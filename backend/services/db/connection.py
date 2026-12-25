"""
统一数据库连接层 —— SQLite（默认）与 MySQL 两种后端共用一套调用方式。

- SQLite：`sqlite3` + `Row`，文件库启用 WAL 与 busy_timeout 以提高并发写容忍度；
- MySQL：`pymysql`（DictCursor）+ `DBUtils.PooledDB` 连接池，行对象兼容索引/键访问；
- 读写值的归一化：ISO 时间字符串 ↔ MySQL DATETIME、Decimal → int/float、datetime → ISO 字符串，
  使上层代码（原本按 SQLite 文本时间写的）无需感知后端差异。

配置只来自环境变量（见 docs/plans/2026-12-23-mysql-redis-concurrency.md §2.1）：
  DB_BACKEND=sqlite|mysql
  DATABASE_URL=mysql+pymysql://user:pass@host:3306/dbname?charset=utf8mb4
  DB_POOL_SIZE=10
"""
from __future__ import annotations

import logging
import os
import re
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Iterable, Iterator, List, Optional, Sequence, Tuple
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from .dialect import (
    MYSQL,
    MYSQL_DIALECT,
    SQLITE,
    SQLITE_DIALECT,
    SqlDialect,
    apply_ddl,
    get_dialect,
    normalize_backend,
    rewrite_dml_for_mysql,
    translate_ddl_statement_for_mysql,
)

logger = logging.getLogger(__name__)

_ENV_BACKEND = "DB_BACKEND"
_ENV_DATABASE_URL = "DATABASE_URL"
_ENV_POOL_SIZE = "DB_POOL_SIZE"

_ISO_DATETIME_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2}):(\d{2})(?:\.(\d{1,6}))?(Z|[+-]\d{2}:?\d{2})?$"
)


# ══════════════════════════ 配置 ══════════════════════════


@dataclass
class DbConfig:
    backend: str = SQLITE
    database_url: str = ""
    pool_size: int = 10


def resolve_db_config() -> DbConfig:
    backend = normalize_backend(os.getenv(_ENV_BACKEND, SQLITE))
    try:
        pool_size = max(1, int(os.getenv(_ENV_POOL_SIZE, "10")))
    except ValueError:
        pool_size = 10
    return DbConfig(
        backend=backend,
        database_url=os.getenv(_ENV_DATABASE_URL, "").strip(),
        pool_size=pool_size,
    )


def is_mysql_backend() -> bool:
    return resolve_db_config().backend == MYSQL


def get_backend_dialect() -> SqlDialect:
    return get_dialect(resolve_db_config().backend)


@dataclass
class MysqlDsn:
    host: str
    port: int
    user: str
    password: str
    database: str
    charset: str = "utf8mb4"

    @property
    def key(self) -> Tuple[str, int, str, str, str, str]:
        return (self.host, self.port, self.user, self.password, self.database, self.charset)


def parse_database_url(url: str) -> MysqlDsn:
    """解析 `mysql+pymysql://user:pass@host:3306/db?charset=utf8mb4`（也接受 `mysql://`）。"""
    if not url:
        raise ValueError(f"MySQL 后端需要配置 {_ENV_DATABASE_URL}")
    parsed = urlparse(url)
    if parsed.scheme.split("+")[0] not in ("mysql", "mariadb"):
        raise ValueError(f"{_ENV_DATABASE_URL} 必须是 mysql:// 或 mysql+pymysql:// 开头: {url!r}")
    query = parse_qs(parsed.query)
    charset = (query.get("charset") or ["utf8mb4"])[0] or "utf8mb4"
    return MysqlDsn(
        host=parsed.hostname or "127.0.0.1",
        port=parsed.port or 3306,
        user=unquote(parsed.username or ""),
        password=unquote(parsed.password or ""),
        database=(parsed.path or "").lstrip("/"),
        charset=charset,
    )


# ══════════════════════════ 行/值归一化 ══════════════════════════


class DictRow(dict):
    """兼容 sqlite3.Row 访问方式的字典行：`row["col"]` 与 `row[0]` 都可用。"""

    __slots__ = ("_columns",)

    def __init__(self, data: dict, columns: Sequence[str]):
        super().__init__(data)
        self._columns = tuple(columns)

    def __getitem__(self, key):
        if isinstance(key, int):
            return super().__getitem__(self._columns[key])
        return super().__getitem__(key)

    def get(self, key, default=None):
        return super().get(key, default)


def _adapt_param(value: Any) -> Any:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            value = value.astimezone(timezone.utc).replace(tzinfo=None)
        return value.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, str):
        match = _ISO_DATETIME_RE.match(value)
        if match:
            return _normalize_iso_for_mysql(value, match)
    return value


def _normalize_iso_for_mysql(value: str, match: re.Match) -> str:
    year, month, day, hour, minute, second, _frac, tz = match.groups()
    base = f"{year}-{month}-{day} {hour}:{minute}:{second}"
    if not tz:
        return base
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return base
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _adapt_params(params: Any) -> Any:
    if params is None:
        return None
    if isinstance(params, dict):
        return {k: _adapt_param(v) for k, v in params.items()}
    if isinstance(params, (list, tuple)):
        return tuple(_adapt_param(v) for v in params)
    return params


def _convert_value(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        integer = int(value)
        return integer if value == integer else float(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value)
    return value


def _convert_row(data: dict, columns: Sequence[str]) -> DictRow:
    converted = {k: _convert_value(v) for k, v in data.items()}
    return DictRow(converted, columns)


# ══════════════════════════ 游标/连接封装 ══════════════════════════


class SqliteCursor:
    """sqlite3 游标的薄包装，接口与 MysqlCursor 对齐。"""

    def __init__(self, cursor: sqlite3.Cursor):
        self._cursor = cursor

    def fetchone(self):
        return self._cursor.fetchone()

    def fetchall(self):
        return self._cursor.fetchall()

    def __iter__(self):
        return iter(self._cursor)

    @property
    def rowcount(self) -> int:
        return self._cursor.rowcount

    @property
    def lastrowid(self) -> int:
        return self._cursor.lastrowid

    @property
    def description(self):
        return self._cursor.description


class MysqlCursor:
    """让 pymysql 游标呈现 sqlite3 风格的结果对象。"""

    def __init__(self, cursor, columns: Sequence[str]):
        self._cursor = cursor
        self._columns = columns
        self._rows = None

    def _wrap(self, row):
        if row is None:
            return None
        if isinstance(row, dict):
            return _convert_row(row, self._columns)
        return row

    def fetchone(self):
        row = self._cursor.fetchone()
        return self._wrap(row)

    def fetchall(self):
        rows = self._cursor.fetchall() or []
        return [self._wrap(r) for r in rows]

    def __iter__(self):
        for row in self._cursor:
            yield self._wrap(row)

    @property
    def rowcount(self) -> int:
        return self._cursor.rowcount

    @property
    def lastrowid(self) -> int:
        return self._cursor.lastrowid

    @property
    def description(self):
        return self._cursor.description


class DbConnection:
    """连接基类：提供 `execute/executemany/executescript/commit/rollback/close`。"""

    dialect: SqlDialect
    backend: str = SQLITE

    # -- 子类实现 -- //
    def execute(self, sql: str, params: Any = ()):
        raise NotImplementedError

    def executemany(self, sql: str, seq: Iterable[Sequence[Any]]):
        raise NotImplementedError

    def executescript(self, script: str):
        raise NotImplementedError

    def commit(self):
        raise NotImplementedError

    def rollback(self):
        raise NotImplementedError

    def close(self):
        raise NotImplementedError

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            if exc_type is None:
                self.commit()
            else:
                self.rollback()
        finally:
            self.close()
        return False


class SqliteConnection(DbConnection):
    dialect = SQLITE_DIALECT
    backend = SQLITE

    def __init__(self, path: str = ":memory:", shared: bool = False):
        self.path = path or ":memory:"
        self._shared = shared
        self._raw = sqlite3.connect(
            self.path,
            check_same_thread=False if shared else False,
            timeout=30.0,
        )
        self._raw.row_factory = sqlite3.Row
        if self.path != ":memory:" and not self.path.startswith("file::memory"):
            try:
                self._raw.execute("PRAGMA journal_mode=WAL")
                self._raw.execute("PRAGMA busy_timeout=30000")
            except sqlite3.Error:
                logger.debug("启用 SQLite WAL 失败: %s", self.path, exc_info=True)

    def execute(self, sql: str, params: Any = ()):
        if params is None:
            return SqliteCursor(self._raw.execute(sql))
        return SqliteCursor(self._raw.execute(sql, params))

    def executemany(self, sql: str, seq: Iterable[Sequence[Any]]):
        return SqliteCursor(self._raw.executemany(sql, seq))

    def executescript(self, script: str):
        self._raw.executescript(script)
        self._raw.commit()

    def commit(self):
        self._raw.commit()

    def rollback(self):
        self._raw.rollback()

    def close(self):
        if self._shared:
            return
        try:
            self._raw.close()
        except sqlite3.Error:
            logger.debug("关闭 SQLite 连接失败", exc_info=True)


class MysqlConnection(DbConnection):
    dialect = MYSQL_DIALECT
    backend = MYSQL

    def __init__(self, raw_conn, pool=None):
        self._raw = raw_conn
        self._pool = pool
        self._closed = False

    @property
    def raw(self):
        return self._raw

    def execute(self, sql: str, params: Any = ()):
        has_args = bool(params)
        sql = translate_ddl_statement_for_mysql(sql)
        sql = rewrite_dml_for_mysql(sql)
        converted = self.dialect.convert_sql(sql, has_args=has_args)
        cursor = self._raw.cursor()
        if has_args:
            adapted = _adapt_params(params)
            if isinstance(adapted, dict):
                cursor.execute(converted, adapted)
            else:
                cursor.execute(converted, adapted)
        else:
            cursor.execute(converted)
        columns = [desc[0] for desc in (cursor.description or [])]
        return MysqlCursor(cursor, columns)

    def executemany(self, sql: str, seq: Iterable[Sequence[Any]]):
        rows = list(seq)
        has_args = bool(rows)
        sql = rewrite_dml_for_mysql(sql)
        converted = self.dialect.convert_sql(sql, has_args=has_args)
        cursor = self._raw.cursor()
        if has_args:
            adapted = [_adapt_params(r) for r in rows]
            cursor.executemany(converted, adapted)
        columns = [desc[0] for desc in (cursor.description or [])]
        return MysqlCursor(cursor, columns)

    def executescript(self, script: str):
        apply_ddl(self, script, self.dialect)
        self._raw.commit()

    def commit(self):
        self._raw.commit()

    def rollback(self):
        try:
            self._raw.rollback()
        except Exception:  # pragma: no cover - 连接已断开时 rollback 可能失败
            logger.debug("MySQL rollback 失败", exc_info=True)

    def close(self):
        if self._closed:
            return
        self._closed = True
        try:
            if self._pool is not None:
                # PooledDB 的连接 close() 实际是归还连接池
                self._raw.close()
            else:
                self._raw.close()
        except Exception:  # pragma: no cover
            logger.debug("关闭 MySQL 连接失败", exc_info=True)


# ══════════════════════════ 连接池 ══════════════════════════


_pool_lock = threading.Lock()
_pools: dict = {}


def _get_pool(dsn: MysqlDsn, pool_size: int):
    """按 DSN 缓存 PooledDB 连接池。"""
    key = (dsn.key, pool_size)
    with _pool_lock:
        pool = _pools.get(key)
        if pool is not None:
            return pool
        try:
            import pymysql
            from dbutils.pooled_db import PooledDB
        except ImportError as exc:  # pragma: no cover - 依赖缺失时给出明确提示
            raise RuntimeError(
                "MySQL 后端需要 pymysql 与 DBUtils：pip install pymysql DBUtils"
            ) from exc
        pool = PooledDB(
            creator=pymysql,
            mincached=0,
            maxcached=pool_size,
            maxconnections=max(pool_size * 2, 8),
            blocking=True,
            ping=1,
            host=dsn.host,
            port=dsn.port,
            user=dsn.user,
            password=dsn.password,
            database=dsn.database,
            charset=dsn.charset,
            autocommit=False,
            cursorclass=pymysql.cursors.DictCursor,
        )
        _pools[key] = pool
        logger.info(
            "MySQL 连接池已创建: %s:%s/%s (pool_size=%s)",
            dsn.host, dsn.port, dsn.database, pool_size,
        )
        return pool


def reset_pools() -> None:
    """测试用：清空缓存的连接池引用。"""
    with _pool_lock:
        _pools.clear()


def connect_mysql(config: Optional[DbConfig] = None) -> MysqlConnection:
    cfg = config or resolve_db_config()
    dsn = parse_database_url(cfg.database_url)
    pool = _get_pool(dsn, cfg.pool_size)
    raw = pool.connection()
    return MysqlConnection(raw, pool=pool)


def default_sqlite_path() -> str:
    """SQLite 默认库文件：backend/data/banana_blog.db（与 DatabaseService 默认一致）。"""
    return str(Path(__file__).resolve().parents[2] / "data" / "banana_blog.db")


def connect(db_path: Optional[str] = None) -> DbConnection:
    """创建一条未提交的连接；调用方负责 commit/rollback/close。

    SQLite 且未指定路径时使用默认库文件（不是 :memory:），确保 ToolCallStore /
    NotificationOutbox 等「默认连接」写到与 DatabaseService 同一个库。
    """
    cfg = resolve_db_config()
    if cfg.backend == MYSQL:
        return connect_mysql(cfg)
    if db_path is None:
        db_path = default_sqlite_path()
    # 显式路径同样确保父目录存在（干净检出 backend/data/ 不存在时 sqlite3 报 unable to open database file）
    if db_path and db_path != ":memory:" and not str(db_path).startswith("file:"):
        try:
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            if db_path == default_sqlite_path():
                db_path = ":memory:"
    return SqliteConnection(db_path)


@contextmanager
def connection_scope(db_path: Optional[str] = None) -> Iterator[DbConnection]:
    """事务作用域：正常退出提交，异常回滚，最后归还/关闭连接。"""
    conn = connect(db_path)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


@contextmanager
def get_connection(db_path: Optional[str] = None) -> Iterator[DbConnection]:
    """`DatabaseService.get_connection()` 等处的实现基础。"""
    with connection_scope(db_path) as conn:
        yield conn


@contextmanager
def shared_connection(db_path: Optional[str] = None) -> Iterator[DbConnection]:
    """
    长生命周期连接（仅用于 `:memory:` SQLite 这类必须保持同一连接的场景）。
    MySQL / 文件 SQLite 走连接池或每次新建。
    """
    cfg = resolve_db_config()
    if cfg.backend == SQLITE and (db_path in (None, "", ":memory:")):
        conn = SqliteConnection(":memory:", shared=True)
        try:
            conn.__enter__()
            yield conn
        finally:
            conn.close()
        return
    with connection_scope(db_path) as conn:
        yield conn


def ping(db_path: Optional[str] = None) -> bool:
    """健康检查：能执行 `SELECT 1` 即视为可用。"""
    try:
        with connection_scope(db_path) as conn:
            row = conn.execute("SELECT 1 AS ok").fetchone()
            return bool(row and row[0] == 1)
    except Exception as exc:
        logger.warning("数据库健康检查失败: %s", exc)
        return False