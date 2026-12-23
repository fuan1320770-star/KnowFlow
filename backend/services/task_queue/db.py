"""
task_queue 数据库层 — 异步 CRUD（SQLite / MySQL 双后端）

功能：
- 任务 CRUD (save/get/count/list)
- 执行历史记录
- 定时任务配置 CRUD

同步的驱动调用（sqlite3 / pymysql）统一放进线程池执行，保持对外 async 接口不变。
"""
import asyncio
import json
import logging
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

from services.db.connection import (
    SqliteConnection,
    connect_mysql,
    is_mysql_backend,
    resolve_db_config,
)
from services.db.dialect import apply_ddl, get_dialect

from .models import (
    BlogTask, BlogGenerationConfig, ExecutionRecord,
    PublishConfig, QueueStatus, TriggerConfig,
    CronJob, CronJobState, CronJobStatus, CronSchedule, CronScheduleKind,
)

logger = logging.getLogger(__name__)


class TaskDB:
    def __init__(self, db_path: str = "data/task_queue.db", force_sqlite: bool = False):
        self.db_path = db_path
        self._force_sqlite = force_sqlite
        self._dialect = get_dialect("sqlite" if force_sqlite or not is_mysql_backend() else resolve_db_config().backend)
        if not (is_mysql_backend() and not force_sqlite):
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)

    @property
    def is_mysql(self) -> bool:
        return is_mysql_backend() and not self._force_sqlite

    def _connect(self):
        if self.is_mysql:
            return connect_mysql()
        return SqliteConnection(self.db_path)

    def _run(self, fn: Callable, *args):
        """在线程池里跑同步数据库操作（调用方需在事件循环内 await）。"""
        return asyncio.get_running_loop().run_in_executor(None, fn, *args)

    def _sync(self, fn: Callable, *args):
        conn = self._connect()
        try:
            result = fn(conn, *args)
            conn.commit()
            return result
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    async def init(self):
        """初始化数据库表"""
        schema_path = Path(__file__).parent / "schema.sql"
        script = open(schema_path, encoding="utf-8").read()

        def _init(conn):
            apply_ddl(conn, script, self._dialect)
            from services.db.schema import TASK_QUEUE_EXTRA_COLUMNS, ensure_columns
            ensure_columns(conn, self._dialect, [(t, c, d) for c, d in TASK_QUEUE_EXTRA_COLUMNS for t in ("task_queue",)])

        await self._run(self._sync, _init)

    # ── 任务 CRUD ──

    async def save_task(self, task: BlogTask):
        row = task.to_row_dict()
        columns = list(row.keys())
        sql = self._dialect.upsert_sql("task_queue", columns, key="id")
        await self._run(self._sync, lambda conn: conn.execute(sql, tuple(row[c] for c in columns)))

    async def get_task(self, task_id: str) -> Optional[BlogTask]:
        def _get(conn):
            row = conn.execute(
                "SELECT * FROM task_queue WHERE id = ?", (task_id,)
            ).fetchone()
            return self._row_to_task(dict(row)) if row else None
        return await self._run(self._sync, _get)

    async def get_task_by_idempotency_key(self, key: str) -> Optional[BlogTask]:
        def _get(conn):
            row = conn.execute(
                "SELECT * FROM task_queue WHERE idempotency_key = ?", (key,)
            ).fetchone()
            return self._row_to_task(dict(row)) if row else None
        try:
            return await self._run(self._sync, _get)
        except Exception:
            return None

    async def get_tasks_by_status(
        self, status: QueueStatus, limit: int = 50
    ) -> list[BlogTask]:
        def _get(conn):
            cursor = conn.execute(
                "SELECT * FROM task_queue WHERE status = ? "
                "ORDER BY priority DESC, created_at ASC LIMIT ?",
                (status.value, limit),
            )
            return [self._row_to_task(dict(r)) for r in cursor.fetchall()]
        return await self._run(self._sync, _get)

    async def count_by_status(self, status: QueueStatus) -> int:
        def _get(conn):
            row = conn.execute(
                "SELECT COUNT(*) AS count FROM task_queue WHERE status = ?",
                (status.value,),
            ).fetchone()
            return row[0] if row else 0
        return await self._run(self._sync, _get)

    async def count_completed_today(self) -> int:
        def _get(conn):
            row = conn.execute(
                "SELECT COUNT(*) AS count FROM task_queue "
                f"WHERE status = 'completed' AND {self._dialect.today_condition('completed_at')}",
            ).fetchone()
            return row[0] if row else 0
        return await self._run(self._sync, _get)

    # ── 执行历史 ──

    async def save_execution_record(self, record: ExecutionRecord):
        await self._run(self._sync, lambda conn: conn.execute("""
                INSERT INTO execution_history
                (id, task_id, task_name, status, started_at, completed_at,
                 duration_ms, triggered_by, output_url, output_summary,
                 error, published, publish_url)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
            """, (
                record.id, record.task_id, record.task_name,
                record.status.value, record.started_at.isoformat(),
                record.completed_at.isoformat() if record.completed_at else None,
                record.duration_ms, record.triggered_by,
                record.output_url, record.output_summary, record.error,
                1 if record.published else 0, record.publish_url,
            )))

    async def get_execution_history(
        self, task_id: Optional[str] = None, limit: int = 50
    ) -> list[ExecutionRecord]:
        def _get(conn):
            if task_id:
                sql = "SELECT * FROM execution_history WHERE task_id = ? ORDER BY started_at DESC LIMIT ?"
                params = (task_id, limit)
            else:
                sql = "SELECT * FROM execution_history ORDER BY started_at DESC LIMIT ?"
                params = (limit,)
            rows = conn.execute(sql, params).fetchall()
            return [self._row_to_record(dict(r)) for r in rows]
        return await self._run(self._sync, _get)

    # ── 定时任务 CRUD ──

    async def save_scheduled_task(self, config: dict):
        await self._run(self._sync, lambda conn: conn.execute("""
                INSERT OR REPLACE INTO scheduled_tasks
                (id, name, description, enabled, trigger_type,
                 cron_expression, scheduled_at, timezone, human_readable,
                 generation_config, publish_config, tags,
                 created_at, updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """, (
                config['id'], config['name'], config.get('description'),
                1 if config.get('enabled', True) else 0,
                config['trigger']['type'],
                config['trigger'].get('cron_expression'),
                config['trigger'].get('scheduled_at'),
                config['trigger'].get('timezone', 'Asia/Shanghai'),
                config['trigger'].get('human_readable'),
                json.dumps(config['generation']),
                json.dumps(config.get('publish', {})),
                json.dumps(config.get('tags', [])),
                datetime.now().isoformat(), datetime.now().isoformat(),
            )))

    async def get_scheduled_tasks(self) -> list[dict]:
        def _get(conn):
            rows = conn.execute(
                "SELECT * FROM scheduled_tasks ORDER BY created_at DESC"
            ).fetchall()
            return [dict(r) for r in rows]
        return await self._run(self._sync, _get)

    async def delete_scheduled_task(self, task_id: str):
        await self._run(self._sync, lambda conn: conn.execute(
            "DELETE FROM scheduled_tasks WHERE id = ?", (task_id,)
        ))

    # ── Cron Job CRUD ──

    async def save_cron_job(self, job: CronJob):
        await self._run(self._sync, lambda conn: conn.execute("""
                INSERT OR REPLACE INTO cron_jobs
                (id, name, description, enabled, delete_after_run,
                 schedule_kind, schedule_at, schedule_every_seconds,
                 schedule_anchor_at, schedule_expr, schedule_tz,
                 generation_config, publish_config, timeout_seconds,
                 next_run_at, running_at, last_run_at, last_status,
                 last_error, last_duration_ms, consecutive_errors,
                 schedule_error_count,
                 created_at, updated_at, tags, user_id)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """, (
                job.id, job.name, job.description,
                1 if job.enabled else 0,
                1 if job.delete_after_run else 0,
                job.schedule.kind.value,
                job.schedule.at.isoformat() if job.schedule.at else None,
                job.schedule.every_seconds,
                job.schedule.anchor_at.isoformat() if job.schedule.anchor_at else None,
                job.schedule.expr,
                job.schedule.tz,
                job.generation.model_dump_json(),
                job.publish.model_dump_json(),
                job.timeout_seconds,
                job.state.next_run_at.isoformat() if job.state.next_run_at else None,
                job.state.running_at.isoformat() if job.state.running_at else None,
                job.state.last_run_at.isoformat() if job.state.last_run_at else None,
                job.state.last_status.value if job.state.last_status else None,
                job.state.last_error,
                job.state.last_duration_ms,
                job.state.consecutive_errors,
                job.state.schedule_error_count,
                job.created_at.isoformat(),
                job.updated_at.isoformat(),
                json.dumps(job.tags),
                job.user_id,
            )))

    async def get_cron_job(self, job_id: str) -> Optional[CronJob]:
        def _get(conn):
            row = conn.execute(
                "SELECT * FROM cron_jobs WHERE id = ?", (job_id,)
            ).fetchone()
            return self._row_to_cron_job(dict(row)) if row else None
        return await self._run(self._sync, _get)

    async def get_cron_jobs(self, include_disabled: bool = True) -> list[CronJob]:
        def _get(conn):
            if include_disabled:
                sql = "SELECT * FROM cron_jobs ORDER BY created_at DESC"
                params = ()
            else:
                sql = "SELECT * FROM cron_jobs WHERE enabled = 1 ORDER BY created_at DESC"
                params = ()
            rows = conn.execute(sql, params).fetchall()
            return [self._row_to_cron_job(dict(r)) for r in rows]
        return await self._run(self._sync, _get)

    async def delete_cron_job(self, job_id: str) -> bool:
        def _del(conn):
            cursor = conn.execute(
                "DELETE FROM cron_jobs WHERE id = ?", (job_id,)
            )
            return cursor.rowcount > 0
        return await self._run(self._sync, _del)

    # ── 状态机（乐观锁） ──

    async def save_task_if_status(
        self, task: BlogTask, expected_statuses: Sequence[str]
    ) -> bool:
        """只有当前状态在 expected 内才整行覆盖（乐观锁，避免覆盖别人写入的终态）。"""
        row = task.to_row_dict()
        columns = list(row.keys())
        set_sql = ", ".join(f"{c} = ?" for c in columns if c != "id")
        values = [row[c] for c in columns if c != "id"] + [task.id]
        placeholders = ",".join("?" for _ in expected_statuses)
        sql = f"UPDATE task_queue SET {set_sql} WHERE id = ? AND status IN ({placeholders})"
        args = tuple(values) + tuple(expected_statuses)

        def _upd(conn):
            cursor = conn.execute(sql, args)
            return cursor.rowcount > 0

        return await self._run(self._sync, _upd)

    async def claim_task(
        self, task_id: str, worker_id: str, lease_seconds: int = 90,
        from_statuses: Sequence[str] = ("queued",),
        require_expired_lease: bool = False,
    ) -> Optional[BlogTask]:
        """认领：status ∈ from_statuses → running，写 worker_id/lease/attempts+1。

        `require_expired_lease=True` 用于崩溃接管：只接管租约已过期的行。
        """
        now = datetime.now()
        lease = now + timedelta(seconds=lease_seconds)
        placeholders = ",".join("?" for _ in from_statuses)
        lease_clause = ""
        extra = []
        if require_expired_lease:
            lease_clause = " AND (lease_expires_at IS NULL OR lease_expires_at < ?)"
            extra.append(now.isoformat())

        def _claim(conn):
            cursor = conn.execute(
                f"UPDATE task_queue SET status = 'running', worker_id = ?, lease_expires_at = ?, "
                f"heartbeat_at = ?, attempts = attempts + 1, started_at = COALESCE(started_at, ?), "
                f"updated_at = ? WHERE id = ? AND status IN ({placeholders}){lease_clause}",
                (
                    worker_id, lease.isoformat(), now.isoformat(), now.isoformat(),
                    now.isoformat(), task_id, *from_statuses, *extra,
                ),
            )
            if cursor.rowcount == 0:
                return None
            row = conn.execute("SELECT * FROM task_queue WHERE id = ?", (task_id,)).fetchone()
            return self._row_to_task(dict(row)) if row else None

        return await self._run(self._sync, _claim)

    async def renew_lease(self, task_id: str, worker_id: str, lease_seconds: int = 90) -> bool:
        now = datetime.now()
        lease = now + timedelta(seconds=lease_seconds)

        def _renew(conn):
            cursor = conn.execute(
                "UPDATE task_queue SET lease_expires_at = ?, heartbeat_at = ? "
                "WHERE id = ? AND worker_id = ? AND status = 'running'",
                (lease.isoformat(), now.isoformat(), task_id, worker_id),
            )
            return cursor.rowcount > 0

        return await self._run(self._sync, _renew)

    async def update_progress_fields(self, task_id: str, progress: int, stage: str = "", detail: str = "") -> bool:
        def _upd(conn):
            cursor = conn.execute(
                "UPDATE task_queue SET progress = ?, current_stage = ?, stage_detail = ?, updated_at = ? "
                "WHERE id = ? AND status IN ('running', 'interrupted')",
                (progress, stage, detail, datetime.now().isoformat(), task_id),
            )
            return cursor.rowcount > 0

        return await self._run(self._sync, _upd)

    async def finish_task(
        self, task_id: str, status: str, *, progress: int = None, stage: str = None,
        detail: str = None, error: str = None, output_url: str = None,
        output_word_count: int = None, output_image_count: int = None,
    ) -> bool:
        """写终态（completed/failed/cancelled），清 lease。"""
        now = datetime.now().isoformat()
        sets = ["status = ?", "completed_at = ?", "updated_at = ?", "lease_expires_at = NULL"]
        args = [status, now, now]
        if progress is not None:
            sets.append("progress = ?")
            args.append(progress)
        if stage is not None:
            sets.append("current_stage = ?")
            args.append(stage)
        if detail is not None:
            sets.append("stage_detail = ?")
            args.append(detail[:500])
        if error is not None:
            sets.append("error = ?")
            args.append(error[:2000])
        if output_url is not None:
            sets.append("output_url = ?")
            args.append(output_url)
        if output_word_count is not None:
            sets.append("output_word_count = ?")
            args.append(output_word_count)
        if output_image_count is not None:
            sets.append("output_image_count = ?")
            args.append(output_image_count)
        args.append(task_id)

        def _fin(conn):
            cursor = conn.execute(
                f"UPDATE task_queue SET {', '.join(sets)} WHERE id = ?", tuple(args)
            )
            return cursor.rowcount > 0

        return await self._run(self._sync, _fin)

    async def mark_interrupted(
        self, task_id: str, worker_id: str, ttl_seconds: int = 1800, force: bool = False
    ) -> bool:
        """标记 interrupted；force=True 时不校验 status/worker（进程内本地中断的兜底记录）。"""
        now = datetime.now()
        expires = now + timedelta(seconds=ttl_seconds)

        def _upd(conn):
            if force:
                cursor = conn.execute(
                    "UPDATE task_queue SET status = 'interrupted', interrupt_worker = ?, "
                    "interrupt_expires_at = ?, lease_expires_at = NULL, updated_at = ? "
                    "WHERE id = ? AND status IN ('running', 'queued', 'assigned')",
                    (worker_id, expires.isoformat(), now.isoformat(), task_id),
                )
            else:
                cursor = conn.execute(
                    "UPDATE task_queue SET status = 'interrupted', interrupt_worker = ?, "
                    "interrupt_expires_at = ?, lease_expires_at = NULL, updated_at = ? "
                    "WHERE id = ? AND status = 'running' AND worker_id = ?",
                    (worker_id, expires.isoformat(), now.isoformat(), task_id, worker_id),
                )
            return cursor.rowcount > 0

        return await self._run(self._sync, _upd)

    async def clear_interrupt(self, task_id: str, worker_id: str = None) -> bool:
        now = datetime.now().isoformat()
        args = [now, task_id]
        worker_clause = ""
        if worker_id:
            worker_clause = " AND interrupt_worker = ?"
            args.append(worker_id)

        def _upd(conn):
            cursor = conn.execute(
                f"UPDATE task_queue SET status = 'running', interrupt_worker = NULL, "
                f"interrupt_expires_at = NULL, updated_at = ? "
                f"WHERE id = ? AND status = 'interrupted'{worker_clause}",
                tuple(args),
            )
            return cursor.rowcount > 0

        return await self._run(self._sync, _upd)

    async def get_tasks_by_statuses(self, statuses: Sequence[str], limit: int = 100) -> list[BlogTask]:
        placeholders = ",".join("?" for _ in statuses)

        def _get(conn):
            rows = conn.execute(
                f"SELECT * FROM task_queue WHERE status IN ({placeholders}) "
                f"ORDER BY priority DESC, created_at ASC LIMIT ?",
                (*statuses, limit),
            ).fetchall()
            return [self._row_to_task(dict(r)) for r in rows]

        return await self._run(self._sync, _get)

    @staticmethod
    def _row_to_cron_job(row: dict) -> CronJob:
        schedule = CronSchedule(
            kind=CronScheduleKind(row['schedule_kind']),
            at=datetime.fromisoformat(row['schedule_at']) if row.get('schedule_at') else None,
            every_seconds=row.get('schedule_every_seconds'),
            anchor_at=datetime.fromisoformat(row['schedule_anchor_at']) if row.get('schedule_anchor_at') else None,
            expr=row.get('schedule_expr'),
            tz=row.get('schedule_tz') or 'Asia/Shanghai',
        )
        state = CronJobState(
            next_run_at=datetime.fromisoformat(row['next_run_at']) if row.get('next_run_at') else None,
            running_at=datetime.fromisoformat(row['running_at']) if row.get('running_at') else None,
            last_run_at=datetime.fromisoformat(row['last_run_at']) if row.get('last_run_at') else None,
            last_status=CronJobStatus(row['last_status']) if row.get('last_status') else None,
            last_error=row.get('last_error'),
            last_duration_ms=row.get('last_duration_ms'),
            consecutive_errors=row.get('consecutive_errors') or 0,
            schedule_error_count=row.get('schedule_error_count') or 0,
        )
        return CronJob(
            id=row['id'],
            name=row['name'],
            description=row.get('description'),
            enabled=bool(row.get('enabled', 1)),
            delete_after_run=bool(row.get('delete_after_run', 0)),
            schedule=schedule,
            generation=BlogGenerationConfig.model_validate_json(row['generation_config']),
            publish=PublishConfig.model_validate_json(row['publish_config']),
            timeout_seconds=row.get('timeout_seconds') or 600,
            state=state,
            created_at=row.get('created_at') or datetime.now().isoformat(),
            updated_at=row.get('updated_at') or datetime.now().isoformat(),
            tags=json.loads(row.get('tags') or '[]'),
            user_id=row.get('user_id'),
        )

    # ── 内部转换 ──

    @staticmethod
    def _parse_dt(value):
        if not value:
            return None
        if isinstance(value, datetime):
            return value
        try:
            return datetime.fromisoformat(str(value))
        except ValueError:
            return None

    @staticmethod
    def _row_to_task(row: dict) -> BlogTask:
        gen_data = json.loads(row['generation_config'] or '{}')
        payload = gen_data.pop('__payload__', None)
        return BlogTask(
            id=row['id'], name=row['name'],
            description=row['description'],
            trigger=TriggerConfig.model_validate_json(
                row['trigger_config'] or '{}'
            ),
            generation=BlogGenerationConfig.model_validate(gen_data),
            publish=PublishConfig.model_validate_json(
                row['publish_config'] or '{}'
            ),
            status=QueueStatus(row['status']),
            priority=row['priority'],
            queue_position=row['queue_position'],
            progress=row['progress'],
            current_stage=row['current_stage'] or '',
            stage_detail=row['stage_detail'] or '',
            output_url=row['output_url'],
            output_word_count=row['output_word_count'],
            output_image_count=row['output_image_count'],
            created_at=row['created_at'],
            updated_at=row['updated_at'],
            started_at=row['started_at'],
            completed_at=row['completed_at'],
            tags=json.loads(row['tags'] or '[]'),
            user_id=row.get('user_id'),
            kind=row.get('kind') or 'blog',
            attempts=int(row.get('attempts') or 0),
            worker_id=row.get('worker_id'),
            lease_expires_at=TaskDB._parse_dt(row.get('lease_expires_at')),
            heartbeat_at=TaskDB._parse_dt(row.get('heartbeat_at')),
            cancel_requested_at=TaskDB._parse_dt(row.get('cancel_requested_at')),
            idempotency_key=row.get('idempotency_key'),
            session_id=row.get('session_id'),
            error=row.get('error'),
            interrupt_worker=row.get('interrupt_worker'),
            interrupt_expires_at=TaskDB._parse_dt(row.get('interrupt_expires_at')),
            engine=row.get('engine') or 'python',
            workspace_id=row.get('workspace_id'),
            payload=payload,
        )

    @staticmethod
    def _row_to_record(row: dict) -> ExecutionRecord:
        return ExecutionRecord(
            id=row['id'], task_id=row['task_id'],
            task_name=row['task_name'],
            status=QueueStatus(row['status']),
            started_at=row['started_at'],
            completed_at=row['completed_at'],
            duration_ms=row['duration_ms'],
            triggered_by=row['triggered_by'],
            output_url=row['output_url'],
            output_summary=row['output_summary'],
            error=row['error'],
            published=bool(row['published']),
            publish_url=row['publish_url'],
        )
