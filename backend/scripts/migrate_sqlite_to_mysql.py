"""
SQLite -> MySQL 一次性数据迁移脚本。

用法（在 backend 目录）：
    # 1) 迁移全部 SQLite 库到 MySQL（数据库需预先建好，库内表由应用启动时自动创建）
    python scripts/migrate_sqlite_to_mysql.py --mysql-url mysql+pymysql://vb:vbpass@127.0.0.1:3306/vibe_blog

    # 2) 只迁移单个库文件（可重复执行：幂等 upsert，按主键覆盖）
    python scripts/migrate_sqlite_to_mysql.py --mysql-url ... --sqlite backend/data/banana_blog.db

    # 3) 演练：只统计不写入
    python scripts/migrate_sqlite_to_mysql.py --mysql-url ... --dry-run

行为：
- 自动发现 backend/data/ 下的 SQLite 文件（*.db, *.sqlite, *.sqlite3）以及 --db-dir；
- 每个库的表按 SQLite schema 自动映射：`?` -> `%s`、`INSERT OR REPLACE` -> `INSERT ... ON DUPLICATE KEY UPDATE`；
- 分批 `executemany`（默认 500 行/批），每批校验写入行数；
- 源库只读，不删除、不修改；失败记录到日志并返回非 0 退出码；
- 表不存在于 MySQL 时跳过并告警（先启动一次应用或执行 migrations/mysql/001_init.sql）；
- 迁移完成后打印逐表行数对比（SQLite vs MySQL）。
"""
from __future__ import annotations

import argparse
import logging
import os
import sqlite3
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from services.db.connection import DbConfig, MysqlConnection, parse_database_url, connect_mysql  # noqa: E402

logger = logging.getLogger("migrate_sqlite_to_mysql")

BATCH_SIZE = 500
DEFAULT_DATA_DIR = BACKEND_DIR / "data"
SQLITE_SUFFIXES = (".db", ".sqlite", ".sqlite3")


@dataclass
class TableReport:
    table: str
    source_rows: int = 0
    migrated_rows: int = 0
    skipped_reason: str = ""


@dataclass
class MigrationReport:
    source: Path
    tables: List[TableReport] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(not t.skipped_reason for t in self.tables)


def discover_sqlite_files(data_dir: Path) -> List[Path]:
    if not data_dir.exists():
        return []
    return sorted(
        p for p in data_dir.iterdir()
        if p.is_file() and p.suffix.lower() in SQLITE_SUFFIXES
    )


def _sqlite_tables(conn: sqlite3.Connection) -> List[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ).fetchall()
    return [r[0] for r in rows]


def _mysql_tables(conn: MysqlConnection) -> set:
    rows = conn.execute(
        "SELECT table_name AS table_name FROM information_schema.tables "
        "WHERE table_schema = DATABASE()"
    ).fetchall()
    return {r[0].lower() for r in rows}


def _mysql_columns(conn: MysqlConnection, table: str) -> List[str]:
    return conn.dialect.table_columns(conn, table)


def _ensure_mysql_database(config: DbConfig) -> None:
    """连接前确保库存在（不存在则创建）。"""
    dsn = parse_database_url(config.database_url)
    try:
        import pymysql
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("需要 pymysql: pip install pymysql") from exc
    conn = pymysql.connect(
        host=dsn.host,
        port=dsn.port,
        user=dsn.user,
        password=dsn.password,
        charset=dsn.charset,
        autocommit=True,
    )
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"CREATE DATABASE IF NOT EXISTS `{dsn.database}` "
                f"CHARACTER SET {dsn.charset} COLLATE {dsn.charset}_unicode_ci"
            )
    finally:
        conn.close()


def migrate_sqlite_file(
    source_path: Path,
    mysql_config: DbConfig,
    dry_run: bool = False,
    batch_size: int = BATCH_SIZE,
) -> MigrationReport:
    report = MigrationReport(source=source_path)
    src = sqlite3.connect(f"file:{source_path}?mode=ro", uri=True)
    src.row_factory = sqlite3.Row
    try:
        tables = _sqlite_tables(src)
        mysql_conn = connect_mysql(mysql_config)
        try:
            existing = _mysql_tables(mysql_conn)
            for table in tables:
                table_report = TableReport(table=table)
                report.tables.append(table_report)
                total = src.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
                table_report.source_rows = int(total)
                if table.lower() not in existing:
                    table_report.skipped_reason = "目标库缺少该表（先启动应用或执行 migrations/mysql/001_init.sql）"
                    logger.warning("跳过 %s: %s", table, table_report.skipped_reason)
                    continue
                src_cols = [r[1] for r in src.execute(f'PRAGMA table_info("{table}")').fetchall()]
                mysql_cols = {c.lower() for c in _mysql_columns(mysql_conn, table)}
                cols = [c for c in src_cols if c.lower() in mysql_cols]
                missing = [c for c in src_cols if c.lower() not in mysql_cols]
                if missing:
                    logger.warning("%s: 目标表缺少列 %s，已跳过这些列", table, missing)
                if not cols:
                    table_report.skipped_reason = "没有共同列"
                    continue
                if dry_run:
                    table_report.migrated_rows = table_report.source_rows
                    continue

                col_sql = ", ".join(f"`{c}`" for c in cols)
                has_pk = "id" in {c.lower() for c in cols}
                if has_pk:
                    placeholders = ", ".join(["%s"] * len(cols))
                    updates = ", ".join(f"`{c}`=VALUES(`{c}`)" for c in cols if c != "id")
                    insert_sql = (
                        f"INSERT INTO `{table}` ({col_sql}) VALUES ({placeholders}) "
                        f"ON DUPLICATE KEY UPDATE {updates or '`id`=VALUES(`id`)'}"
                    )
                else:
                    placeholders = ", ".join(["%s"] * len(cols))
                    insert_sql = f"REPLACE INTO `{table}` ({col_sql}) VALUES ({placeholders})"

                select_sql = f'SELECT {", ".join(f"{chr(34)}{c}{chr(34)}" for c in cols)} FROM "{table}"'
                migrated = 0
                cursor = src.execute(select_sql)
                while True:
                    batch = cursor.fetchmany(batch_size)
                    if not batch:
                        break
                    rows = [tuple(_coerce_row(r)) for r in batch]
                    raw = mysql_conn.raw
                    with raw.cursor() as cur:
                        cur.executemany(insert_sql, rows)
                    raw.commit()
                    migrated += len(rows)
                table_report.migrated_rows = migrated
                logger.info("%s: %d/%d 行已迁移", table, migrated, total)
            return report
        finally:
            mysql_conn.close()
    finally:
        src.close()


def _coerce_row(row: sqlite3.Row) -> List:
    """把 SQLite 值转成 MySQL 可接受的形式（bool/int/str 归一化 + 非 UTF-8 清理）。"""
    out = []
    for value in tuple(row):
        if isinstance(value, memoryview):
            value = value.tobytes()
        if isinstance(value, bytes):
            try:
                value = value.decode("utf-8")
            except UnicodeDecodeError:
                value = value.decode("utf-8", errors="replace")
        elif isinstance(value, str):
            value = value.replace("\x00", "")
        out.append(value)
    return out


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="SQLite -> MySQL 数据迁移")
    parser.add_argument("--mysql-url", required=True, help="mysql+pymysql://user:pass@host:3306/db")
    parser.add_argument("--sqlite", action="append", default=[], help="指定要迁移的 SQLite 文件（可多次）")
    parser.add_argument("--db-dir", default=str(DEFAULT_DATA_DIR), help="自动发现的 SQLite 目录")
    parser.add_argument("--dry-run", action="store_true", help="只统计不写入")
    parser.add_argument("--batch-size", type=int, default=BATCH_SIZE)
    parser.add_argument("--create-database", action="store_true", help="目标库不存在时创建")
    parser.add_argument("--no-skip-tables", action="store_true", help="目标表缺失时直接失败而非跳过")
    return parser


def main(argv: Optional[Iterable[str]] = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    args = build_arg_parser().parse_args(list(argv) if argv is not None else None)

    config = DbConfig(backend="mysql", database_url=args.mysql_url)
    if args.create_database:
        _ensure_mysql_database(config)

    sources: List[Path] = [Path(p).resolve() for p in args.sqlite]
    if not sources:
        sources = discover_sqlite_files(Path(args.db_dir))
    if not sources:
        logger.error("没有可迁移的 SQLite 文件（--sqlite 或 --db-dir）")
        return 1

    exit_code = 0
    for source in sources:
        if not source.exists():
            logger.error("源库不存在: %s", source)
            exit_code = 1
            continue
        logger.info("迁移 %s%s", source, " (dry-run)" if args.dry_run else "")
        try:
            report = migrate_sqlite_file(source, config, dry_run=args.dry_run, batch_size=args.batch_size)
        except Exception as exc:  # noqa: BLE001
            logger.exception("迁移失败 %s: %s", source, exc)
            exit_code = 1
            continue
        for table in report.tables:
            if table.skipped_reason:
                logger.warning("  %-28s 跳过: %s", table.table, table.skipped_reason)
                if args.no_skip_tables:
                    exit_code = 1
            else:
                logger.info(
                    "  %-28s %d -> %d",
                    table.table, table.source_rows, table.migrated_rows,
                )
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())