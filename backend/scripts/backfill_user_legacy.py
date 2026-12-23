"""
历史无主数据归属回填（阶段 H，§2.13）。

把多用户改造前遗留记录（user_id 为 NULL / 空串）显式标为 `legacy`，
避免列表查询时因 `user_id IS NULL` 落进"旧数据对所有用户可见"的宽容分支太久。

默认 dry-run 只统计；`--apply` 才执行 UPDATE。

用法：
    python scripts/backfill_user_legacy.py
    python scripts/backfill_user_legacy.py --apply
    python scripts/backfill_user_legacy.py --owner legacy --apply
"""
from __future__ import annotations

import argparse
import os
import sys

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

# 业务表 + 归属列（与 services/db/schema.py::OWNERSHIP_COLUMNS 保持一致，task_queue 单独处理）
BUSINESS_TABLES = [
    ("documents", "user_id"),
    ("knowledge_chunks", "user_id"),
    ("document_images", "user_id"),
    ("history_records", "user_id"),
    ("books", "user_id"),
    ("execution_history", "user_id"),
    ("scheduled_tasks", "user_id"),
    ("writing_sessions", "user_id"),
]


def _table_exists(conn, table: str) -> bool:
    try:
        row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name = ?", (table,)
        ).fetchone()
        if row is not None:
            return True
    except Exception:
        pass
    try:
        row = conn.execute(
            "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema = DATABASE() AND table_name = ?",
            (table,),
        ).fetchone()
        return bool(row and row[0])
    except Exception:
        return False


def _has_column(conn, table: str, column: str) -> bool:
    try:
        if conn.__class__.__name__ == "MySQLConnection":
            row = conn.execute(
                "SELECT COUNT(*) FROM information_schema.columns "
                "WHERE table_schema = DATABASE() AND table_name = ? AND column_name = ?",
                (table, column),
            ).fetchone()
            return bool(row and row[0])
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
        return any(r[1] == column for r in rows)
    except Exception:
        return False


def _backfill_connection(conn, owner: str, apply: bool) -> list:
    summary = []
    for table, column in BUSINESS_TABLES:
        if not _table_exists(conn, table) or not _has_column(conn, table, column):
            continue
        row = conn.execute(
            f"SELECT COUNT(*) FROM {table} WHERE {column} IS NULL OR {column} = ''"
        ).fetchone()
        pending = int(row[0] or 0)
        summary.append({"table": table, "pending": pending, "updated": 0})
        if apply and pending:
            cur = conn.execute(
                f"UPDATE {table} SET {column} = ? WHERE {column} IS NULL OR {column} = ''",
                (owner,),
            )
            try:
                conn.commit()
            except Exception:
                pass
            summary[-1]["updated"] = getattr(cur, "rowcount", pending)
    return summary


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="把历史无主数据归属回填为 legacy")
    parser.add_argument("--owner", default="legacy", help="回填目标 user_id（默认 legacy）")
    parser.add_argument("--apply", action="store_true", help="真正执行 UPDATE（默认 dry-run）")
    parser.add_argument("--include-task-queue", action="store_true", help="同时处理 task_queue.db 中的 tasks 表")
    args = parser.parse_args(argv)

    from services.database_service import get_db_service

    db = get_db_service()
    with db.get_connection() as conn:
        summary = _backfill_connection(conn, args.owner, args.apply)

    total_pending = sum(s["pending"] for s in summary)
    for s in summary:
        flag = "updated" if args.apply else "dry-run"
        print(f"[{flag}] {s['table']}: 待回填 {s['pending']}" + (f" → 已更新 {s['updated']}" if args.apply else ""))
    print(f"合计待回填 {total_pending} 条（目标 owner={args.owner}）")
    if not args.apply:
        print("dry-run：加 --apply 才会执行 UPDATE")

    if args.include_task_queue:
        import sqlite3

        from services.auth.quotas import default_task_db_path

        path = default_task_db_path()
        if os.path.exists(path):
            conn = sqlite3.connect(path)
            try:
                exists = conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='tasks'"
                ).fetchone()
                if exists:
                    row = conn.execute(
                        "SELECT COUNT(*) FROM tasks WHERE user_id IS NULL OR user_id = ''"
                    ).fetchone()
                    pending = int(row[0] or 0)
                    print(f"[{'updated' if args.apply else 'dry-run'}] tasks(task_queue): 待回填 {pending}")
                    if args.apply and pending:
                        conn.execute(
                            "UPDATE tasks SET user_id = ? WHERE user_id IS NULL OR user_id = ''",
                            (args.owner,),
                        )
                        conn.commit()
            finally:
                conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
