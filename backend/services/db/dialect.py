"""
SQL 方言适配层 —— 让同一套手写 SQL 同时跑在 SQLite（默认）与 MySQL 上。

设计原则（对应 docs/plans/2026-12-23-mysql-redis-concurrency.md §2.1）：
- 业务代码继续写 SQLite 风格 SQL：`?` 占位符、`INSERT OR REPLACE`、`INSERT OR IGNORE`、
  `PRAGMA table_info` 语义；
- 本模块集中处理方言差异：占位符/`%` 转义、upsert 语句生成、表列查询、DDL 语法翻译
  （类型映射、`AUTO_INCREMENT`、索引与视图的守护创建）。

不引入 ORM：只为驱动层提供一个可测试的、显式的方言对象。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable, List, Optional, Sequence

SQLITE = "sqlite"
MYSQL = "mysql"

_SUPPORTED = (SQLITE, MYSQL)


def normalize_backend(value: Optional[str]) -> str:
    """把环境变量/入参统一成方言名；未知值抛错（避免静默走错后端）。"""
    backend = (value or SQLITE).strip().lower()
    if backend in ("", ):
        return SQLITE
    if backend not in _SUPPORTED:
        raise ValueError(f"不支持的数据库后端: {value!r}（可选 {SQLITE}/{MYSQL}）")
    return backend


@dataclass
class DdlStatement:
    """一条可执行的 DDL；`guard_index` 非空时先检查该索引是否存在再执行。"""
    sql: str
    guard_index: Optional[str] = None


class SqlDialect:
    """SQLite 方言：保持现有语句原样执行。"""

    name = SQLITE
    placeholder = "?"

    # ── 占位符与转义 ──

    def convert_sql(self, sql: str, has_args: bool = True) -> str:
        return sql

    def upsert_sql(self, table: str, columns: Sequence[str], key: str = "id") -> str:
        cols = ", ".join(columns)
        holders = ", ".join(self.placeholder for _ in columns)
        return f"INSERT OR REPLACE INTO {table} ({cols}) VALUES ({holders})"

    def insert_ignore_sql(self, table: str, columns: Sequence[str]) -> str:
        cols = ", ".join(columns)
        holders = ", ".join(self.placeholder for _ in columns)
        return f"INSERT OR IGNORE INTO {table} ({cols}) VALUES ({holders})"

    # ── 查询辅助 ──

    def table_columns(self, conn, table: str) -> List[str]:
        cursor = conn.execute(f"PRAGMA table_info({table})")
        return [row[1] for row in cursor.fetchall()]

    def today_condition(self, column: str) -> str:
        return f"date({column}) = date('now')"

    def now_function(self) -> str:
        return "CURRENT_TIMESTAMP"

    def short_text_type(self) -> str:
        return "TEXT"

    # ── DDL ──

    def translate_ddl(self, script: str) -> List[DdlStatement]:
        return [DdlStatement(sql=stmt) for stmt in split_sql_statements(script)]


class MysqlDialect(SqlDialect):
    """MySQL 方言：占位符 `%s`、`ON DUPLICATE KEY UPDATE`、DDL 翻译。"""

    name = MYSQL
    placeholder = "%s"

    def convert_sql(self, sql: str, has_args: bool = True) -> str:
        out: List[str] = []
        i, n = 0, len(sql)
        while i < n:
            ch = sql[i]
            if ch in ("'", '"', "`"):
                quote = ch
                out.append(ch)
                i += 1
                while i < n:
                    c = sql[i]
                    if c == "\\" and quote in ("'", '"') and i + 1 < n:
                        out.append(c)
                        out.append(sql[i + 1])
                        i += 2
                        continue
                    if c == quote:
                        out.append(c)
                        i += 1
                        if i < n and sql[i] == quote:  # '' 转义
                            out.append(sql[i])
                            i += 1
                            continue
                        break
                    out.append("%%" if (has_args and c == "%") else c)
                    i += 1
                continue
            if ch == "?":
                out.append("%s")
            elif ch == "%" and has_args:
                # pymysql 用 `query % args` 格式化，字面 % 必须写成 %%
                out.append("%%")
            else:
                out.append(ch)
            i += 1
        return "".join(out)

    def upsert_sql(self, table: str, columns: Sequence[str], key: str = "id") -> str:
        cols = ", ".join(columns)
        holders = ", ".join(self.placeholder for _ in columns)
        updates = ", ".join(
            f"{col}=VALUES({col})" for col in columns if col != key
        )
        if not updates:
            updates = f"{key}=VALUES({key})"
        return (
            f"INSERT INTO {table} ({cols}) VALUES ({holders}) "
            f"ON DUPLICATE KEY UPDATE {updates}"
        )

    def insert_ignore_sql(self, table: str, columns: Sequence[str]) -> str:
        cols = ", ".join(columns)
        holders = ", ".join(self.placeholder for _ in columns)
        return f"INSERT IGNORE INTO {table} ({cols}) VALUES ({holders})"

    def table_columns(self, conn, table: str) -> List[str]:
        cursor = conn.execute(
            "SELECT COLUMN_NAME AS column_name FROM information_schema.columns "
            "WHERE table_schema = DATABASE() AND table_name = ?",
            (table,),
        )
        return [row["column_name"] for row in cursor.fetchall()]

    def today_condition(self, column: str) -> str:
        return f"DATE({column}) = CURDATE()"

    def short_text_type(self) -> str:
        return "VARCHAR(64)"

    def translate_ddl(self, script: str) -> List[DdlStatement]:
        statements: List[DdlStatement] = []
        raw_statements = [
            s.strip() for s in split_sql_statements(script) if s.strip()
        ]
        # 第一遍：收集被索引引用的列 —— MySQL 不允许在 LONGTEXT 上建普通索引，
        # 这些列在翻译 CREATE TABLE 时降级为 VARCHAR。
        indexed_columns: dict[str, set[str]] = {}
        # 同时记录每个索引/唯一约束的列组，用于计算组合索引的字符宽度上限
        # （utf8mb4 下 InnoDB 键长上限 3072 字节 = 768 字符）。
        index_groups: dict[str, list[list[str]]] = {}
        table_column_types: dict[str, dict[str, str]] = {}
        for statement in raw_statements:
            match = re.match(
                r"CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:IF\s+NOT\s+EXISTS\s+)?`?\w+`?\s+ON\s+`?(\w+)`?\s*\(([^)]*)\)",
                statement,
                re.IGNORECASE | re.S,
            )
            if match:
                table = match.group(1).lower()
                cols = indexed_columns.setdefault(table, set())
                group: list[str] = []
                for part in match.group(2).split(","):
                    col = part.strip().split()[0].strip("`").lower() if part.strip() else ""
                    if col:
                        cols.add(col)
                        group.append(col)
                if group:
                    index_groups.setdefault(table, []).append(group)
                continue
            # 表级 UNIQUE(...) / PRIMARY KEY(...) 约束同样会建索引：MySQL 不允许
            # TEXT/LONGTEXT 参与索引（没有前缀长度），这些列必须在 CREATE TABLE
            # 翻译时降级为 VARCHAR。
            if statement.lstrip().upper().startswith("CREATE TABLE"):
                table = _table_name_of(statement)
                table_column_types[table] = _table_declared_columns(statement)
                cols = indexed_columns.setdefault(table, set())
                for group in _table_constraint_groups(statement):
                    cols.update(group)
                    index_groups.setdefault(table, []).append(group)
        index_widths = _indexed_column_widths(index_groups, table_column_types)
        for statement in raw_statements:
            head = statement.lstrip().upper()
            if head.startswith("CREATE TABLE"):
                table_name = _table_name_of(statement)
                statements.append(
                    DdlStatement(
                        sql=_translate_create_table(
                            statement,
                            indexed_columns.get(table_name, set()),
                            index_widths.get(table_name),
                        )
                    )
                )
            elif head.startswith("CREATE VIEW"):
                statements.append(DdlStatement(sql=_translate_view(statement)))
            elif head.startswith("CREATE INDEX"):
                name = _index_name(statement)
                statements.append(
                    DdlStatement(sql=_translate_index(statement), guard_index=name)
                )
            elif head.startswith("CREATE UNIQUE INDEX"):
                name = _index_name(statement)
                statements.append(
                    DdlStatement(sql=_translate_index(statement), guard_index=name)
                )
            else:
                statements.append(DdlStatement(sql=statement))
        return statements


SQLITE_DIALECT = SqlDialect()
MYSQL_DIALECT = MysqlDialect()


def get_dialect(backend: Optional[str] = None) -> SqlDialect:
    name = normalize_backend(backend)
    return MYSQL_DIALECT if name == MYSQL else SQLITE_DIALECT


# ══════════════════════════ 通用工具 ══════════════════════════


def split_sql_statements(script: str) -> List[str]:
    """按顶层 `;` 切分 SQL 脚本（忽略引号内与 `--`/`#` 行注释）。"""
    statements: List[str] = []
    buf: List[str] = []
    quote: Optional[str] = None
    i, n = 0, len(script)
    while i < n:
        ch = script[i]
        if quote is not None:
            buf.append(ch)
            if ch == "\\" and quote in ("'", '"') and i + 1 < n:
                buf.append(script[i + 1])
                i += 2
                continue
            if ch == quote:
                if i + 1 < n and script[i + 1] == quote:
                    buf.append(script[i + 1])
                    i += 2
                    continue
                quote = None
            i += 1
            continue
        if ch in ("'", '"', "`"):
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch == "-" and i + 1 < n and script[i + 1] == "-":
            while i < n and script[i] != "\n":
                i += 1
            continue
        if ch == "#":
            while i < n and script[i] != "\n":
                i += 1
            continue
        if ch == ";":
            statement = "".join(buf).strip()
            if statement:
                statements.append(statement)
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    statement = "".join(buf).strip()
    if statement:
        statements.append(statement)
    return statements


def _index_name(statement: str) -> Optional[str]:
    match = re.match(
        r"\s*CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:IF\s+NOT\s+EXISTS\s+)?`?(\w+)`?",
        statement,
        re.IGNORECASE,
    )
    return match.group(1) if match else None


def _translate_index(statement: str) -> str:
    return re.sub(
        r"CREATE\s+(UNIQUE\s+)?INDEX\s+IF\s+NOT\s+EXISTS",
        lambda m: f"CREATE {m.group(1) or ''}INDEX",
        statement,
        flags=re.IGNORECASE,
    )


def _translate_view(statement: str) -> str:
    sql = re.sub(
        r"CREATE\s+VIEW\s+IF\s+NOT\s+EXISTS",
        "CREATE OR REPLACE VIEW",
        statement,
        flags=re.IGNORECASE,
    )
    # SQLite 里 Boolean 字面量可写成 FALSE/TRUE；MySQL/MariaDB 用 0/1 最稳。
    sql = re.sub(r"=\s*FALSE\b", "= 0", sql, flags=re.IGNORECASE)
    sql = re.sub(r"=\s*TRUE\b", "= 1", sql, flags=re.IGNORECASE)
    sql = re.sub(r"IS\s+FALSE\b", "= 0", sql, flags=re.IGNORECASE)
    sql = re.sub(r"IS\s+TRUE\b", "= 1", sql, flags=re.IGNORECASE)
    return sql


_COLUMN_START = re.compile(r"^\s*(`?[A-Za-z_][A-Za-z0-9_$]*`?)\s+(.*)$", re.S)
_FK_CHILD = re.compile(r"FOREIGN\s+KEY\s*\(\s*`?(\w+)`?\s*\)", re.IGNORECASE)
_DEFAULT_LITERAL = re.compile(r"DEFAULT\s+(['\"])(.*?)\1", re.IGNORECASE | re.S)
# 约束行必须以完整关键字开头（例如列名 checksum 以 check 开头，不能被误判为 CHECK 约束）
_CONSTRAINT_HEAD = re.compile(
    r"^(?:FOREIGN\s+KEY\b|PRIMARY\s+KEY\s*\(|CONSTRAINT\b|CHECK\s*\(|UNIQUE\s*\()",
    re.IGNORECASE,
)


def _split_top_level(body: str) -> List[str]:
    parts: List[str] = []
    buf: List[str] = []
    depth = 0
    quote: Optional[str] = None
    i, n = 0, len(body)
    while i < n:
        ch = body[i]
        if quote is not None:
            buf.append(ch)
            if ch == quote:
                if i + 1 < n and body[i + 1] == quote:
                    buf.append(body[i + 1])
                    i += 2
                    continue
                quote = None
            i += 1
            continue
        if ch in ("'", '"', "`"):
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append("".join(buf))
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    if "".join(buf).strip():
        parts.append("".join(buf))
    return parts


def _table_name_of(statement: str) -> str:
    match = re.match(
        r"\s*CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?`?(\w+)`?",
        statement,
        re.IGNORECASE,
    )
    return match.group(1).lower() if match else ""


def _table_constraint_groups(statement: str) -> List[List[str]]:
    """收集 CREATE TABLE 的表级 `UNIQUE (a, b)` / `PRIMARY KEY (a, b)` 列组。"""
    open_paren = statement.find("(")
    close_paren = statement.rfind(")")
    if open_paren == -1 or close_paren == -1 or close_paren < open_paren:
        return []
    groups: List[List[str]] = []
    for part in _split_top_level(statement[open_paren + 1:close_paren]):
        stripped = part.strip()
        match = re.match(r"(?:UNIQUE|PRIMARY\s+KEY)\s*\(([^)]*)\)", stripped, re.IGNORECASE)
        if not match:
            continue
        cols = [
            item.strip().split()[0].strip("`").lower()
            for item in match.group(1).split(",")
            if item.strip()
        ]
        cols = [c for c in cols if c]
        if cols:
            groups.append(cols)
    return groups


# InnoDB（utf8mb4）单索引键长度上限：3072 字节 = 768 字符
MYSQL_INDEX_KEY_BYTES = 3072
MYSQL_INDEX_KEY_CHARS = 768
_VARCHAR_KEY_OVERHEAD_BYTES = 2  # VARCHAR 键长度前缀
_MYSQL_TINYINT_BYTES = 1
_MYSQL_INTEGER_BYTES = 8


def _table_declared_columns(statement: str) -> dict[str, str]:
    """收集 CREATE TABLE 中每列的声明类型（大写类型关键字，用于估算索引键长度）。"""
    open_paren = statement.find("(")
    close_paren = statement.rfind(")")
    if open_paren == -1 or close_paren == -1 or close_paren < open_paren:
        return {}
    declared: dict[str, str] = {}
    for part in _split_top_level(statement[open_paren + 1:close_paren]):
        stripped = part.strip()
        if not stripped or _CONSTRAINT_HEAD.match(stripped):
            continue
        match = _COLUMN_START.match(stripped)
        if not match:
            continue
        name = match.group(1).strip("`").lower()
        type_match = re.match(r"(\w+)", match.group(2).lstrip())
        if type_match:
            declared[name] = type_match.group(1).upper()
    return declared


def _mysql_type_bytes(type_sql: str) -> int:
    """估算一个列类型在 InnoDB 索引键里的字节数（utf8mb4 下 VARCHAR(n) 占 4n）。"""
    t = (type_sql or "").strip().upper()
    varchar = re.match(r"VARCHAR\((\d+)\)", t)
    if varchar:
        return int(varchar.group(1)) * 4
    if t in ("TINYINT", "TINYINT(1)", "BOOLEAN"):
        return _MYSQL_TINYINT_BYTES
    if t in ("INTEGER", "INT", "DOUBLE", "REAL", "DATETIME", "TIMESTAMP", "BIGINT"):
        return _MYSQL_INTEGER_BYTES
    if t == "TEXT":
        return MYSQL_INDEX_KEY_CHARS * 4
    return 0


def _indexed_column_widths(
    index_groups: dict[str, list[list[str]]],
    declared_types: Optional[dict[str, dict[str, str]]] = None,
) -> dict[str, dict[str, int]]:
    """为会被索引引用的 TEXT 列计算可用的 VARCHAR 字符宽度。

    MySQL 单索引键上限 3072 字节（utf8mb4 下 VARCHAR(n) 占 4n+2 字节，最多 768 字符）。
    列单独被索引时常规是 VARCHAR(255)（1020 字节）；若某个组合索引的所有列都取
    VARCHAR(255) 会超限（如 tool_calls(task_id, step, tool, args_hash)
    4×1020 = 4080 > 3072），则把该索引涉及的 TEXT 列按「总字节预算 3072 均分」收窄
    （至少 64 字符、至多 255 字符），保证组合索引能建出来；整型等非文本列按其
    实际字节数从预算中扣减。
    """
    declared_types = declared_types or {}
    widths: dict[str, dict[str, int]] = {}
    for table, groups in index_groups.items():
        table_widths: dict[str, int] = {}
        table_types = declared_types.get(table, {})
        for group in groups:
            text_cols = [c for c in group if c not in table_widths]
            if not text_cols:
                continue
            used_bytes = 0
            for col in group:
                if col in table_widths:
                    used_bytes += table_widths[col] * 4 + _VARCHAR_KEY_OVERHEAD_BYTES
                elif col not in text_cols:
                    used_bytes += _mysql_type_bytes(table_types.get(col, ""))
            per_col_bytes = (MYSQL_INDEX_KEY_BYTES - used_bytes) // max(1, len(text_cols))
            budget_chars = (per_col_bytes - _VARCHAR_KEY_OVERHEAD_BYTES) // 4
            width = max(64, min(255, budget_chars))
            for col in text_cols:
                table_widths[col] = width
        if table_widths:
            widths[table] = table_widths
    return widths


def _translate_create_table(
    statement: str,
    indexed_columns: Optional[set] = None,
    indexed_widths: Optional[dict[str, int]] = None,
) -> str:
    open_paren = statement.find("(")
    close_paren = statement.rfind(")")
    if open_paren == -1 or close_paren == -1 or close_paren < open_paren:
        return statement
    head = statement[:open_paren]
    body = statement[open_paren + 1:close_paren]
    tail = statement[close_paren + 1:]

    parts = _split_top_level(body)
    fk_children = set()
    for part in parts:
        for match in _FK_CHILD.finditer(part):
            fk_children.add(match.group(1).lower())
    indexed = set(indexed_columns or set())
    widths = dict(indexed_widths or {})

    translated: List[str] = []
    for part in parts:
        stripped = part.strip()
        if not stripped:
            continue
        # 约束行必须以完整关键字开头：列名 checksum 以 check 开头，只按前缀匹配会被
        # 误当作 CHECK 约束原样保留成 TEXT。
        if _CONSTRAINT_HEAD.match(stripped):
            translated.append("  " + stripped)
            continue
        translated.append("  " + _translate_column(stripped, fk_children, indexed, widths))

    return f"{head}(\n" + ",\n".join(translated) + f"\n){tail}"


def _translate_column(
    part: str,
    fk_children: set,
    indexed_columns: set = frozenset(),
    indexed_widths: Optional[dict[str, int]] = None,
) -> str:
    match = _COLUMN_START.match(part)
    if not match:
        return part
    name, rest = match.group(1), match.group(2)
    stripped_name = name.strip("`")
    rest = rest.lstrip()

    auto = re.match(r"INTEGER\s+PRIMARY\s+KEY\s+AUTOINCREMENT\b", rest, re.IGNORECASE)
    if auto:
        return f"{name} INTEGER PRIMARY KEY AUTO_INCREMENT{rest[auto.end():]}"
    head = re.match(r"(\w+)(.*)$", rest, re.S)
    if not head:
        return part
    type_tok = head.group(1).upper()
    tail = head.group(2)

    # 只翻译类型关键字本身（后续 DEFAULT 字面量里出现的 'text' 等不能被误替换）
    if type_tok == "TEXT":
        upper_tail = tail.upper()
        if "PRIMARY KEY" in upper_tail:
            new_type = "VARCHAR(64)"
        elif "UNIQUE" in upper_tail:
            new_type = "VARCHAR(255)"
        elif stripped_name.lower() in fk_children:
            new_type = "VARCHAR(64)"
        elif stripped_name.lower() in indexed_columns:
            # MySQL 不允许在 LONGTEXT 上建普通索引：被索引的文本列降级为 VARCHAR，
            # 组合索引超键长上限时按预算收窄列宽（默认 255）。
            width = (indexed_widths or {}).get(stripped_name.lower(), 255)
            new_type = f"VARCHAR({width})"
        elif _DEFAULT_LITERAL.search(tail):
            # MySQL 8 的 TEXT 只允许表达式默认值，统一退到 VARCHAR 保留字面默认
            new_type = "VARCHAR(255)"
        else:
            new_type = "LONGTEXT"
    elif type_tok == "REAL":
        new_type = "DOUBLE"
    elif type_tok == "BOOLEAN":
        new_type = "TINYINT(1)"
    elif type_tok == "TIMESTAMP":
        new_type = "DATETIME"
    else:
        new_type = type_tok

    tail = re.sub(r"\bDEFAULT\s+TRUE\b", "DEFAULT 1", tail, flags=re.IGNORECASE)
    tail = re.sub(r"\bDEFAULT\s+FALSE\b", "DEFAULT 0", tail, flags=re.IGNORECASE)
    if new_type == "LONGTEXT" and _DEFAULT_LITERAL.search(tail):
        tail = _DEFAULT_LITERAL.sub("DEFAULT NULL", tail)
    return f"{name} {new_type}{tail}"


def rewrite_dml_for_mysql(sql: str) -> str:
    """
    把 SQLite 风格的写入语句改写为 MySQL 等价语句：
      - `INSERT OR IGNORE INTO t (cols) VALUES (...)` -> `INSERT IGNORE INTO ...`
      - `INSERT OR REPLACE INTO t (cols) VALUES (...)` -> `INSERT INTO ... ON DUPLICATE KEY UPDATE col=VALUES(col), ...`
      - `INSERT INTO t (...) VALUES (...) ON CONFLICT(a, b) DO UPDATE SET x=excluded.x, ...`
        -> `INSERT INTO t (...) VALUES (...) AS _new ON DUPLICATE KEY UPDATE x=_new.x, ...`
        （MySQL 8.0.19+ 支持行别名；用别名替代 VALUES() 避免 8.0.20 弃用告警）
    """
    match = re.match(
        r"(\s*)INSERT\s+OR\s+IGNORE\s+INTO\s+([`\w]+)\s*\(([^)]*)\)",
        sql,
        re.IGNORECASE | re.S,
    )
    if match:
        return (
            sql[: match.start()]
            + f"{match.group(1)}INSERT IGNORE INTO {match.group(2)} ({match.group(3)})"
            + sql[match.end():]
        )
    match = re.match(
        r"(\s*)INSERT\s+OR\s+REPLACE\s+INTO\s+([`\w]+)\s*\(([^)]*)\)",
        sql,
        re.IGNORECASE | re.S,
    )
    if match:
        table = match.group(2)
        cols = [
            c.strip().strip("`")
            for c in match.group(3).split(",")
            if c.strip()
        ]
        updates = ", ".join(f"{c}=VALUES({c})" for c in cols if c.lower() != "id")
        if not updates:
            updates = "id=VALUES(id)"
        return (
            sql[: match.start()]
            + f"{match.group(1)}INSERT INTO {table} ({match.group(3)})"
            + sql[match.end():].rstrip()
            + f" ON DUPLICATE KEY UPDATE {updates}"
        )
    conflict = re.search(
        r"ON\s+CONFLICT\s*\([^)]*\)\s+DO\s+UPDATE\s+SET\s+(.*)$",
        sql,
        re.IGNORECASE | re.S,
    )
    if conflict:
        set_clause = conflict.group(1)
        # excluded.col -> _new.col（MySQL 8.0.19+ INSERT ... AS _new 行别名）
        rewritten = re.sub(r"\bexcluded\.", "_new.", set_clause)
        head = sql[: conflict.start()].rstrip()
        return f"{head} AS _new ON DUPLICATE KEY UPDATE {rewritten.strip()}"
    return sql


def translate_sqlite_ddl_to_mysql(script: str) -> str:
    """把整段 SQLite DDL 翻译成 MySQL DDL 文本（脚本/文档用途）。"""
    lines = []
    for statement in MYSQL_DIALECT.translate_ddl(script):
        lines.append(statement.sql + ";")
    return "\n\n".join(lines) + "\n"


def apply_ddl(conn, script: str, dialect: SqlDialect) -> None:
    """在连接上执行 DDL 脚本（SQLite 走 executescript，MySQL 逐条翻译后执行）。"""
    if dialect.name == SQLITE:
        conn.executescript(script)
        return
    for statement in dialect.translate_ddl(script):
        if statement.guard_index:
            if _mysql_index_exists(conn, statement.guard_index):
                continue
        conn.execute(statement.sql)


def translate_ddl_statement_for_mysql(statement_sql: str) -> str:
    """把单条 CREATE TABLE / INDEX / VIEW 语句翻成 MySQL 可执行 SQL；非 DDL 原样返回。

    供 `MysqlConnection.execute()` 兜底处理「直接 execute SQLite 风格建表语句」的调用方。
    多语句脚本（含分号分隔）会拆成多条翻译后仍以分号连接，但通常只期望单语句。
    """
    head = statement_sql.lstrip()
    while head.startswith("--") or head.startswith("#"):
        newline = head.find("\n")
        if newline == -1:
            return statement_sql
        head = head[newline + 1:].lstrip()
    if not re.match(r"CREATE\s+(?:TABLE|(?:UNIQUE\s+)?INDEX|VIEW)\b", head, re.IGNORECASE):
        return statement_sql
    translated = MYSQL_DIALECT.translate_ddl(statement_sql)
    if len(translated) == 1:
        return translated[0].sql
    return ";\n".join(stmt.sql for stmt in translated)


def mysql_column_decl(sqlite_decl: str) -> str:
    """把 SQLite 列声明转成 MySQL 可用的 ALTER TABLE ADD COLUMN 声明。

    MySQL 不允许 TEXT/LONGTEXT 带字面 DEFAULT，也不允许无前缀长度的索引：
    带 DEFAULT 的 TEXT 统一降级为 VARCHAR(255)，TIMESTAMP 降级为 DATETIME。
    """
    decl = (sqlite_decl or "").strip()
    decl = re.sub(r"\bTIMESTAMP\b", "DATETIME", decl, flags=re.IGNORECASE)
    match = re.match(r"TEXT\b(.*)$", decl, re.IGNORECASE | re.S)
    if match:
        tail = match.group(1)
        if re.search(r"\bDEFAULT\b", tail, re.IGNORECASE):
            decl = "VARCHAR(255)" + tail
        else:
            decl = "LONGTEXT" + tail
    return decl


def _mysql_index_exists(conn, index_name: str) -> bool:
    cursor = conn.execute(
        "SELECT COUNT(*) AS count FROM information_schema.statistics "
        "WHERE table_schema = DATABASE() AND index_name = ?",
        (index_name,),
    )
    row = cursor.fetchone()
    if row is None:
        return False
    try:
        return int(row["count"]) > 0
    except (KeyError, TypeError, ValueError):
        return False


def ensure_column(conn, table: str, column: str, decl: str, dialect: SqlDialect) -> bool:
    """幂等地给表加列；返回是否新增。"""
    columns = dialect.table_columns(conn, table)
    if column in columns:
        return False
    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
    return True


def ensure_index(
    conn,
    index_name: str,
    table: str,
    columns: str,
    dialect: SqlDialect,
) -> None:
    """幂等地创建索引（SQLite 支持 IF NOT EXISTS，MySQL 先查 information_schema）。"""
    if dialect.name == MYSQL:
        if _mysql_index_exists(conn, index_name):
            return
        conn.execute(f"CREATE INDEX {index_name} ON {table}({columns})")
        return
    conn.execute(f"CREATE INDEX IF NOT EXISTS {index_name} ON {table}({columns})")


def iter_columns_placeholder(count: int, dialect: SqlDialect) -> str:
    return ",".join(dialect.placeholder for _ in range(count))
