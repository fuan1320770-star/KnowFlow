"""
会话归档服务（阶段 E，§2.10）：热 → 温 → 冷分层、按需回读、过期清理。

数据落地：
- 每条历史记录导出为一个 gzip JSON 文档（`history/<yyyy>/<yyyy-mm>/<history_id>.json.gz`），
  内含整行 history_records + 关联 book_chapters 引用 + task_queue/execution_history/
  tool_calls/notification_outbox（按 task_id）。
- 归档后 `history_records` 只保留轻列，大字段（markdown_content/outline/citations/
  xhs_image_urls/xhs_copy_text/xhs_hashtags）置空，写 `archived_at`/`archive_uri`/`storage_tier`。
- 写归档 → 校验 checksum → 再 UPDATE 置空（两阶段）；`archived_at IS NULL` 乐观锁保证幂等可重入。
- 回读：`get_history` 发现大字段已置空且 `archive_uri` 非空时调用 `ArchiveService.read_history`，
  优先读 Redis 缓存 `vb:archive:<history_id>`（TTL `ARCHIVE_CACHE_TTL_SECONDS` 默认 900s）。
"""
from __future__ import annotations

import gzip
import hashlib
import json
import logging
import os
import uuid
from datetime import datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Tuple

from services.db.connection import connection_scope
from services.db.dialect import MYSQL

from .config import ArchiveSettings, resolve_archive_dir
from .store import ArchiveStore, ArchiveStoreError, LocalArchiveStore, build_archive_store

logger = logging.getLogger(__name__)

HOT = "hot"
WARM = "warm"
COLD = "cold"

# 归档时从 history_records 置空的大字段
HISTORY_BLOB_COLUMNS = (
    "markdown_content",
    "outline",
    "citations",
    "xhs_image_urls",
    "xhs_copy_text",
    "xhs_hashtags",
)

ARCHIVE_TASK_QUEUE_DB_NAME = "task_queue.db"


def _now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _parse_ts(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    text = str(value).strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(text[:19], fmt)
        except ValueError:
            continue
    return None


def default_task_queue_db_path(db_path: Optional[str] = None) -> str:
    if db_path:
        return db_path
    base = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    return os.path.join(base, "data", ARCHIVE_TASK_QUEUE_DB_NAME)


class ArchiveService:
    """归档导出 / 回读 / 清理 + archive_runs 审计。"""

    def __init__(
        self,
        settings: Optional[ArchiveSettings] = None,
        store: Optional[ArchiveStore] = None,
        db_path: Optional[str] = None,
        task_db_path: Optional[str] = None,
        redis_client=None,
    ):
        self.settings = settings or ArchiveSettings.from_env()
        self.store = store or build_archive_store(self.settings)
        self.db_path = db_path
        self.task_db_path = task_db_path or default_task_queue_db_path(db_path)
        self._redis = redis_client
        self._backend = "mysql" if self._is_mysql() else "sqlite"

    def _is_mysql(self) -> bool:
        try:
            from services.db.connection import is_mysql_backend

            return is_mysql_backend()
        except Exception:
            return False

    # ── 公共入口 ──

    def run(
        self,
        dry_run: bool = False,
        now: Optional[datetime] = None,
        enable_cleanup: bool = True,
    ) -> Dict[str, Any]:
        """执行一轮归档：热→温→冷（历史记录）、长尾清理、文档 embedding 归档、outputs 清理。"""
        now = now or datetime.now()
        run_id = f"archive-{now.strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6]}"
        result: Dict[str, Any] = {
            "run_id": run_id,
            "dry_run": dry_run,
            "now": now.strftime("%Y-%m-%d %H:%M:%S"),
            "history": {
                "warm_candidates": 0,
                "cold_candidates": 0,
                "exported": 0,
                "archived_warm": 0,
                "archived_cold": 0,
                "skipped": 0,
                "errors": 0,
                "bytes_before": 0,
                "bytes_after": 0,
            },
            "cleanup": {},
            "documents": {},
            "outputs": {},
            "errors": [],
        }
        if not dry_run:
            self._write_audit_start(run_id, now, result)

        try:
            self._archive_history(run_id, now, dry_run, result)
            if enable_cleanup:
                self._cleanup_long_tail(now, dry_run, result)
                self._archive_document_embeddings(now, dry_run, result)
                self._cleanup_outputs(now, dry_run, result)
        except Exception as exc:  # 归档失败不删源数据
            logger.error("归档任务异常: %s", exc, exc_info=True)
            result["errors"].append(str(exc))
            if not dry_run:
                self._finish_audit(run_id, "failed", error=str(exc), result=result)
            return result

        if not dry_run:
            status = "completed" if not result["errors"] else "partial"
            self._finish_audit(run_id, status, result=result)
        return result

    # ── 历史记录归档 ──

    def _archive_history(self, run_id: str, now: datetime, dry_run: bool, result: Dict[str, Any]) -> None:
        hot_cutoff = now - timedelta(days=float(self.settings.hot_days))
        cold_cutoff = now - timedelta(days=float(self.settings.cold_days))
        batch = max(1, int(self.settings.batch_size))

        rows = self._select_history_candidates(hot_cutoff, batch)
        hist = result["history"]
        for row in rows:
            hid = row["id"]
            created_at = _parse_ts(row.get("created_at")) or now
            is_cold = created_at < cold_cutoff
            before_bytes = self._row_bytes(row)
            if is_cold:
                hist["cold_candidates"] += 1
            else:
                hist["warm_candidates"] += 1

            if dry_run:
                continue

            try:
                exported = self._export_history(hid, row, is_cold)
                if exported is None:
                    hist["skipped"] += 1
                    continue
                uri, checksum, payload_bytes = exported
                hist["exported"] += 1
                updated = self._soft_delete_history_blobs(hid, uri, COLD if is_cold else WARM)
                if not updated:
                    hist["skipped"] += 1
                    continue
                if is_cold:
                    hist["archived_cold"] += 1
                else:
                    hist["archived_warm"] += 1
                hist["bytes_before"] += before_bytes
                after_row = self._load_history_row(hid) or {}
                hist["bytes_after"] += self._row_bytes(after_row)
                self._invalidate_cache(hid)
                logger.info(
                    "归档历史记录 %s → %s (%s, %d bytes, checksum=%s)",
                    hid, uri, COLD if is_cold else WARM, payload_bytes, checksum[:12],
                )
            except Exception as exc:
                hist["errors"] += 1
                result["errors"].append(f"{hid}: {exc}")
                logger.warning("归档历史记录失败 %s: %s", hid, exc)

    def _select_history_candidates(self, hot_cutoff: datetime, limit: int) -> List[Dict[str, Any]]:
        """按 created_at 升序，取热窗口之外且尚未归档（archived_at IS NULL）的记录。"""
        cutoff_iso = hot_cutoff.strftime("%Y-%m-%d %H:%M:%S")
        with connection_scope(self.db_path) as conn:
            cursor = conn.execute(
                "SELECT * FROM history_records "
                "WHERE archived_at IS NULL AND created_at < ? "
                "ORDER BY created_at ASC LIMIT ?",
                (cutoff_iso, limit),
            )
            return [dict(r) for r in cursor.fetchall()]

    def _load_history_row(self, history_id: str) -> Optional[Dict[str, Any]]:
        with connection_scope(self.db_path) as conn:
            row = conn.execute(
                "SELECT * FROM history_records WHERE id = ?", (history_id,)
            ).fetchone()
            return dict(row) if row else None

    @staticmethod
    def _row_bytes(row: Dict[str, Any]) -> int:
        total = 0
        for col in HISTORY_BLOB_COLUMNS:
            val = row.get(col)
            if val:
                total += len(val.encode("utf-8")) if isinstance(val, str) else len(str(val))
        return total

    def _export_history(self, history_id: str, row: Dict[str, Any], is_cold: bool) -> Optional[Tuple[str, str, int]]:
        """导出单条历史记录为 gzip JSON 并写入 ArchiveStore；返回 (uri, checksum, size)。"""
        created_at = _parse_ts(row.get("created_at")) or datetime.now()
        key = f"history/{created_at:%Y}/{created_at:%Y-%m}/{history_id}.json.gz"
        doc = self._build_archive_document(history_id, row, is_cold)
        raw = json.dumps(doc, ensure_ascii=False, default=str).encode("utf-8")
        blob = gzip.compress(raw, compresslevel=6)
        checksum = hashlib.sha256(raw).hexdigest()
        # 先写对象，再校验可读回
        uri = self.store.put(key, blob)
        fetched = self.store.get(uri)
        if hashlib.sha256(gzip.decompress(fetched)).hexdigest() != checksum:
            raise ArchiveStoreError(f"归档校验失败: {history_id}")
        return uri, checksum, len(raw)

    def _build_archive_document(self, history_id: str, row: Dict[str, Any], is_cold: bool) -> Dict[str, Any]:
        doc: Dict[str, Any] = {
            "schema": "vibe-blog.history-archive.v1",
            "history_id": history_id,
            "archived_at": _now_iso(),
            "tier": COLD if is_cold else WARM,
            "record": dict(row),
            "book_chapters": self._related_book_chapters(history_id),
            "task_queue": None,
            "execution_history": [],
            "tool_calls": [],
            "notification_outbox": [],
        }
        task_row = self._load_task_row(history_id)
        if task_row is not None:
            doc["task_queue"] = task_row
            doc["execution_history"] = self._load_task_related(
                "execution_history", "task_id", history_id
            )
        doc["tool_calls"] = self._load_task_related("tool_calls", "task_id", history_id)
        doc["notification_outbox"] = self._load_task_related(
            "notification_outbox", "task_id", history_id
        )
        return doc

    def _related_book_chapters(self, history_id: str) -> List[Dict[str, Any]]:
        with connection_scope(self.db_path) as conn:
            try:
                rows = conn.execute(
                    "SELECT * FROM book_chapters WHERE blog_id = ? ORDER BY book_id, chapter_index, section_index",
                    (history_id,),
                ).fetchall()
                return [dict(r) for r in rows]
            except Exception:
                return []

    def _load_task_related(self, table: str, column: str, value: str) -> List[Dict[str, Any]]:
        """按表所在库读取关联行：task 相关表在 task_queue.db（SQLite）或主库（MySQL）。"""
        mysql = self._backend == MYSQL
        if table in ("execution_history",):
            if not mysql:
                try:
                    with connection_scope(self.task_db_path) as conn:
                        rows = conn.execute(
                            f"SELECT * FROM {table} WHERE {column} = ?", (value,)
                        ).fetchall()
                        return [dict(r) for r in rows]
                except Exception:
                    return []
        try:
            with connection_scope(self.db_path) as conn:
                rows = conn.execute(
                    f"SELECT * FROM {table} WHERE {column} = ?", (value,)
                ).fetchall()
                return [dict(r) for r in rows]
        except Exception:
            return []

    def _load_task_row(self, task_id: str) -> Optional[Dict[str, Any]]:
        try:
            with connection_scope(self.task_db_path) as conn:
                row = conn.execute(
                    "SELECT * FROM task_queue WHERE id = ?", (task_id,)
                ).fetchone()
                return dict(row) if row else None
        except Exception:
            return None

    def _soft_delete_history_blobs(self, history_id: str, uri: str, tier: str) -> bool:
        """乐观锁：仅当 archived_at IS NULL 时置空大字段并写归档指针。"""
        set_cols = ", ".join(f"{col} = NULL" for col in HISTORY_BLOB_COLUMNS)
        with connection_scope(self.db_path) as conn:
            cursor = conn.execute(
                f"UPDATE history_records SET {set_cols}, archived_at = ?, archive_uri = ?, "
                "storage_tier = ? WHERE id = ? AND archived_at IS NULL",
                (_now_iso(), uri, tier, history_id),
            )
            return cursor.rowcount > 0

    # ── 回读 ──

    def _cache_key(self, history_id: str) -> str:
        return f"vb:archive:{history_id}"

    def _cache_get(self, history_id: str) -> Optional[Dict[str, Any]]:
        client = self._get_redis()
        if client is None or not self.settings.cache_enabled:
            return None
        try:
            raw = client.get(self._cache_key(history_id))
            if raw:
                return json.loads(raw)
        except Exception:
            return None
        return None

    def _cache_set(self, history_id: str, record: Dict[str, Any]) -> None:
        client = self._get_redis()
        if client is None or not self.settings.cache_enabled:
            return
        try:
            client.setex(
                self._cache_key(history_id),
                int(self.settings.cache_ttl_seconds),
                json.dumps(record, ensure_ascii=False, default=str),
            )
        except Exception:
            pass

    def _invalidate_cache(self, history_id: str) -> None:
        client = self._get_redis()
        if client is None:
            return
        try:
            client.delete(self._cache_key(history_id))
        except Exception:
            pass

    def _get_redis(self):
        if self._redis is not None:
            return self._redis
        if not self.settings.cache_enabled:
            return None
        try:
            from services.redis_client import get_redis

            self._redis = get_redis()
            return self._redis
        except Exception:
            return None

    def read_history(self, history_id: str) -> Optional[Dict[str, Any]]:
        """从归档对象回读完整历史记录（含大字段）；缓存命中直接返回。"""
        cached = self._cache_get(history_id)
        if cached is not None:
            return cached
        row = self._load_history_row(history_id)
        if not row or not row.get("archive_uri"):
            return None
        try:
            raw = self.store.get(row["archive_uri"])
            doc = json.loads(gzip.decompress(raw).decode("utf-8"))
        except Exception as exc:
            logger.warning("回读归档失败 %s (%s): %s", history_id, row.get("archive_uri"), exc)
            return None
        # 只回填大字段（归档时置空的列）；其余列以当前行为准（避免旧值覆盖 archived_at/archive_uri 等）
        record = dict(row)
        archived_row = doc.get("record") or {}
        for col in HISTORY_BLOB_COLUMNS:
            if not record.get(col) and archived_row.get(col) is not None:
                record[col] = archived_row.get(col)
        self._cache_set(history_id, record)
        return record

    def delete_history_archive(self, history_id: str) -> bool:
        """删除历史记录前清理归档对象（不存在时返回 False，不报错）。"""
        row = self._load_history_row(history_id)
        if not row or not row.get("archive_uri"):
            self._invalidate_cache(history_id)
            return False
        ok = False
        try:
            ok = self.store.delete(row["archive_uri"])
        except Exception as exc:
            logger.warning("删除归档对象失败 %s: %s", row.get("archive_uri"), exc)
        self._invalidate_cache(history_id)
        return ok

    # ── 清理（热层长尾表） ──

    def _cleanup_long_tail(self, now: datetime, dry_run: bool, result: Dict[str, Any]) -> None:
        cleanup: Dict[str, Any] = result["cleanup"]
        main_tables = [
            ("tool_calls", self.settings.tool_calls_days, "created_at", self.db_path),
            # SQLite 模式下 execution_history 在 task_queue.db；MySQL 下在主库
            ("execution_history", self.settings.execution_history_days, "started_at", None),
        ]
        for table, days, column, db_path in main_tables:
            if not days or days <= 0:
                cleanup[table] = {"skipped": True}
                continue
            cutoff = (now - timedelta(days=float(days))).strftime("%Y-%m-%d %H:%M:%S")
            if db_path is None:
                target_db = self.db_path if self._table_exists(self.db_path, table) else self.task_db_path
            else:
                target_db = db_path
            cleanup[table] = self._delete_older_than(table, column, cutoff, dry_run, db_path=target_db)
        # task_queue 终态 90 天：先归档再删除（仅删除终态行）
        if self.settings.task_queue_days and self.settings.task_queue_days > 0:
            cutoff = (now - timedelta(days=float(self.settings.task_queue_days))).strftime("%Y-%m-%d %H:%M:%S")
            cleanup["task_queue"] = self._cleanup_task_queue(cutoff, dry_run)
        else:
            cleanup["task_queue"] = {"skipped": True}

    def _table_exists(self, db_path: Optional[str], table: str) -> bool:
        try:
            with connection_scope(db_path) as conn:
                row = conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name = ?", (table,)
                ).fetchone()
                if row is not None:
                    return True
        except Exception:
            pass
        try:
            with connection_scope(db_path) as conn:
                row = conn.execute(
                    "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema = DATABASE() AND table_name = ?",
                    (table,),
                ).fetchone()
                return bool(row and row[0])
        except Exception:
            return False

    def _delete_older_than(self, table: str, column: str, cutoff: str, dry_run: bool,
                           db_path: Optional[str] = None) -> Dict[str, Any]:
        target_db = db_path or self.db_path
        if not self._table_exists(target_db, table):
            return {"skipped": True, "reason": "table-missing"}
        with connection_scope(target_db) as conn:
            row = conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE {column} IS NOT NULL AND {column} < ?",
                (cutoff,),
            ).fetchone()
            pending = int(row[0] or 0) if row else 0
            deleted = 0
            if not dry_run and pending:
                cur = conn.execute(
                    f"DELETE FROM {table} WHERE {column} IS NOT NULL AND {column} < ?",
                    (cutoff,),
                )
                deleted = cur.rowcount
        return {"pending": pending, "deleted": deleted, "cutoff": cutoff}

    def _cleanup_task_queue(self, cutoff: str, dry_run: bool) -> Dict[str, Any]:
        """终态（completed/failed/cancelled）任务：先打包归档再删除。"""
        if not self._table_exists(self.task_db_path, "task_queue"):
            return {"skipped": True, "reason": "table-missing"}
        with connection_scope(self.task_db_path) as conn:
            rows = conn.execute(
                "SELECT * FROM task_queue WHERE status IN ('completed','failed','cancelled') "
                "AND completed_at IS NOT NULL AND completed_at < ? ORDER BY completed_at ASC LIMIT ?",
                (cutoff, max(1, int(self.settings.batch_size))),
            ).fetchall()
        tasks = [dict(r) for r in rows]
        if dry_run:
            return {"pending": len(tasks), "archived": 0, "deleted": 0, "cutoff": cutoff}
        if not tasks:
            return {"pending": 0, "archived": 0, "deleted": 0, "cutoff": cutoff}
        archived = 0
        ids = [t["id"] for t in tasks]
        try:
            payload = json.dumps({"schema": "vibe-blog.task-queue-archive.v1", "tasks": tasks}, ensure_ascii=False, default=str).encode("utf-8")
            blob = gzip.compress(payload, compresslevel=6)
            key = f"tasks/{cutoff[:7].replace('-', '/')}/tasks-{uuid.uuid4().hex[:8]}.json.gz"
            self.store.put(key, blob)
            archived = len(tasks)
        except Exception as exc:
            logger.warning("归档 task_queue 失败，跳过删除: %s", exc)
            return {"pending": len(tasks), "archived": 0, "deleted": 0, "error": str(exc)}
        with connection_scope(self.task_db_path) as conn:
            placeholders = ",".join("?" for _ in ids)
            cur = conn.execute(f"DELETE FROM task_queue WHERE id IN ({placeholders})", tuple(ids))
            deleted = cur.rowcount
        return {"pending": len(tasks), "archived": archived, "deleted": deleted}

    # ── 文档 embedding 归档（长期未检索的文档） ──

    def _archive_document_embeddings(self, now: datetime, dry_run: bool, result: Dict[str, Any]) -> None:
        days = float(self.settings.document_archive_days or 0)
        if days <= 0 or not self._table_exists(self.db_path, "documents"):
            result["documents"] = {"skipped": True}
            return
        cutoff = (now - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
        with connection_scope(self.db_path) as conn:
            rows = conn.execute(
                "SELECT id FROM documents WHERE COALESCE(vector_archived, 0) = 0 "
                "AND COALESCE(last_retrieved_at, updated_at, created_at) < ? LIMIT ?",
                (cutoff, max(1, int(self.settings.batch_size))),
            ).fetchall()
            doc_ids = [r[0] for r in rows]
        if dry_run or not doc_ids:
            result["documents"] = {"candidates": len(doc_ids), "archived": 0}
            return
        archived = 0
        with connection_scope(self.db_path) as conn:
            placeholders = ",".join("?" for _ in doc_ids)
            conn.execute(
                f"UPDATE knowledge_chunks SET embedding = NULL WHERE document_id IN ({placeholders})",
                tuple(doc_ids),
            )
            try:
                conn.execute(
                    f"UPDATE document_images SET image_embedding = NULL WHERE document_id IN ({placeholders})",
                    tuple(doc_ids),
                )
            except Exception:
                pass
            conn.execute(
                f"UPDATE documents SET embedding = NULL, vector_archived = 1 WHERE id IN ({placeholders})",
                tuple(doc_ids),
            )
            archived = len(doc_ids)
        result["documents"] = {"candidates": len(doc_ids), "archived": archived}
        logger.info("归档长期未检索文档 embedding: %d", archived)

    # ── 本地 outputs 清理 ──

    def _cleanup_outputs(self, now: datetime, dry_run: bool, result: Dict[str, Any]) -> None:
        days = float(self.settings.outputs_retention_days or 0)
        out_dir = self.settings.outputs_dir
        if days <= 0 or not out_dir or not os.path.isdir(out_dir):
            result["outputs"] = {"skipped": True}
            return
        cutoff = (now - timedelta(days=days)).timestamp()
        stale: List[str] = []
        for sub in ("images", "covers", "videos"):
            sub_dir = os.path.join(out_dir, sub)
            if not os.path.isdir(sub_dir):
                continue
            for root, _dirs, files in os.walk(sub_dir):
                for name in files:
                    full = os.path.join(root, name)
                    try:
                        if os.path.getmtime(full) < cutoff:
                            stale.append(full)
                    except OSError:
                        continue
        if dry_run:
            result["outputs"] = {"pending": len(stale), "deleted": 0}
            return
        deleted = 0
        out_abs = os.path.abspath(out_dir)
        for full in stale:
            abs_full = os.path.abspath(full)
            if not abs_full.startswith(out_abs + os.sep):
                continue
            try:
                os.remove(abs_full)
                deleted += 1
            except OSError:
                continue
        result["outputs"] = {"pending": len(stale), "deleted": deleted}

    # ── archive_runs 审计 ──

    def _ensure_audit_table(self, conn) -> None:
        from services.db.schema import INFRA_SCHEMA_SQL, apply_ddl
        from services.db.dialect import SQLITE_DIALECT, get_dialect, resolve_db_config

        dialect = get_dialect(resolve_db_config().backend)
        apply_ddl(conn, INFRA_SCHEMA_SQL, dialect)

    def _write_audit_start(self, run_id: str, now: datetime, result: Dict[str, Any]) -> None:
        sql = (
            "INSERT INTO archive_runs (id, run_id, window_start, window_end, exported_count, status, started_at) "
            "VALUES (?, ?, ?, ?, 0, 'running', ?)"
        )
        args = (
            uuid.uuid4().hex, run_id,
            (now - timedelta(days=float(self.settings.hot_days))).strftime("%Y-%m-%d %H:%M:%S"),
            now.strftime("%Y-%m-%d %H:%M:%S"),
            _now_iso(),
        )
        for attempt in (1, 2):
            try:
                with connection_scope(self.db_path) as conn:
                    conn.execute(sql, args)
                return
            except Exception as exc:
                if attempt == 1:
                    try:
                        with connection_scope(self.db_path) as conn:
                            self._ensure_audit_table(conn)
                    except Exception:
                        pass
                    continue
                logger.debug("写 archive_runs 失败（忽略）: %s", exc)

    def _finish_audit(self, run_id: str, status: str, result: Optional[Dict[str, Any]] = None, error: Optional[str] = None) -> None:
        result = result or {}
        hist = result.get("history", {})
        sql = (
            "UPDATE archive_runs SET exported_count = ?, status = ?, error = ?, finished_at = ? "
            "WHERE run_id = ?"
        )
        args = (
            int(hist.get("exported", 0) or 0),
            status,
            (error or "; ".join(result.get("errors", [])) or None),
            _now_iso(),
            run_id,
        )
        for attempt in (1, 2):
            try:
                with connection_scope(self.db_path) as conn:
                    conn.execute(sql, args)
                return
            except Exception as exc:
                if attempt == 1:
                    try:
                        with connection_scope(self.db_path) as conn:
                            self._ensure_audit_table(conn)
                    except Exception:
                        pass
                    continue
                logger.debug("更新 archive_runs 失败（忽略）: %s", exc)

    def list_runs(self, limit: int = 20) -> List[Dict[str, Any]]:
        try:
            with connection_scope(self.db_path) as conn:
                rows = conn.execute(
                    "SELECT * FROM archive_runs ORDER BY started_at DESC LIMIT ?", (limit,)
                ).fetchall()
                return [dict(r) for r in rows]
        except Exception:
            try:
                with connection_scope(self.db_path) as conn:
                    self._ensure_audit_table(conn)
                    rows = conn.execute(
                        "SELECT * FROM archive_runs ORDER BY started_at DESC LIMIT ?", (limit,)
                    ).fetchall()
                    return [dict(r) for r in rows]
            except Exception:
                return []


# ── 全局单例（供 DatabaseService.get_history 回读） ──

_archive_service: Optional[ArchiveService] = None


def get_archive_service() -> Optional[ArchiveService]:
    global _archive_service
    if _archive_service is None:
        try:
            settings = ArchiveSettings.from_env()
            _archive_service = ArchiveService(settings=settings)
        except Exception as exc:
            logger.debug("ArchiveService 初始化失败: %s", exc)
            return None
    return _archive_service


def set_archive_service(service: Optional[ArchiveService]) -> None:
    global _archive_service
    _archive_service = service
