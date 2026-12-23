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
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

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
        return asyncio.get_event_loop().run_in_executor(None, fn, *args)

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

        await self._run(self._sync, _init)

    # ── 任务 CRUD ──

    async def save_task(self, task: BlogTask):
        await self._run(self._sync, lambda conn: conn.execute("""
                INSERT OR REPLACE INTO task_queue
                (id, name, description, trigger_config, generation_config,
                 publish_config, status, priority, queue_position,
                 progress, current_stage, stage_detail,
                 output_url, output_word_count, output_image_count,
                 created_at, updated_at, started_at, completed_at,
                 tags, user_id)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """, (
                task.id, task.name, task.description,
                task.trigger.model_dump_json(),
                task.generation.model_dump_json(),
                task.publish.model_dump_json(),
                task.status.value, task.priority.value, task.queue_position,
                task.progress, task.current_stage, task.stage_detail,
                task.output_url, task.output_word_count, task.output_image_count,
                task.created_at.isoformat(), task.updated_at.isoformat(),
                task.started_at.isoformat() if task.started_at else None,
                task.completed_at.isoformat() if task.completed_at else None,
                json.dumps(task.tags), task.user_id,
            )))

    async def get_task(self, task_id: str) -> Optional[BlogTask]:
        def _get(conn):
            row = conn.execute(
                "SELECT * FROM task_queue WHERE id = ?", (task_id,)
            ).fetchone()
            return self._row_to_task(dict(row)) if row else None
        return await self._run(self._sync, _get)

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
    def _row_to_task(row: dict) -> BlogTask:
        return BlogTask(
            id=row['id'], name=row['name'],
            description=row['description'],
            trigger=TriggerConfig.model_validate_json(
                row['trigger_config']
            ),
            generation=BlogGenerationConfig.model_validate_json(
                row['generation_config']
            ),
            publish=PublishConfig.model_validate_json(
                row['publish_config']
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
            user_id=row['user_id'],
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
