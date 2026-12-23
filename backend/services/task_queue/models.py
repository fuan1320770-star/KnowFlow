"""
task_queue 数据模型 — Pydantic v2

核心模型：
- BlogTask: 博客生成任务（排队/执行/结果）
- TriggerConfig: 触发配置（手动/Cron/一次性）
- BlogGenerationConfig: 生成参数
- PublishConfig: 发布配置
- ExecutionRecord: 执行历史记录
- SchedulerConfig: 全局调度配置
"""
import json
import uuid
from datetime import datetime
from enum import Enum
from typing import Optional

from pydantic import BaseModel, Field


class TriggerType(str, Enum):
    MANUAL = "manual"
    CRON = "cron"
    ONCE = "once"


class QueueStatus(str, Enum):
    QUEUED = "queued"
    ASSIGNED = "assigned"
    RUNNING = "running"
    INTERRUPTED = "interrupted"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


TERMINAL_STATUSES = (
    QueueStatus.COMPLETED.value,
    QueueStatus.FAILED.value,
    QueueStatus.CANCELLED.value,
)


class TaskKind(str, Enum):
    BLOG = "blog"
    XHS = "xhs"
    CHAT = "chat"


class TaskPriority(int, Enum):
    LOW = 0
    NORMAL = 5
    HIGH = 10


class TriggerConfig(BaseModel):
    type: TriggerType = TriggerType.MANUAL
    cron_expression: Optional[str] = None
    scheduled_at: Optional[datetime] = None
    timezone: str = "Asia/Shanghai"
    human_readable: Optional[str] = None


class BlogGenerationConfig(BaseModel):
    topic: str = ""
    article_type: str = "tutorial"
    target_length: str = "medium"
    image_style: Optional[str] = None
    generate_cover_video: bool = False
    custom_sections: Optional[int] = None
    custom_images: Optional[int] = None
    custom_code_blocks: Optional[int] = None
    custom_word_count: Optional[int] = None


class PublishConfig(BaseModel):
    auto_publish: bool = False
    platform: Optional[str] = None
    platforms: list[str] = Field(default_factory=list)
    history_id: Optional[str] = None
    require_review: bool = False
    skip_quality_check: bool = False
    notify_on_complete: bool = True
    notify_channel: Optional[str] = None
    notify_target: Optional[str] = None


class BlogTask(BaseModel):
    """博客生成任务"""
    id: str = Field(default_factory=lambda: str(uuid.uuid4())[:8])
    name: str
    description: Optional[str] = None

    trigger: TriggerConfig = Field(default_factory=TriggerConfig)
    generation: BlogGenerationConfig
    publish: PublishConfig = Field(default_factory=PublishConfig)

    status: QueueStatus = QueueStatus.QUEUED
    priority: TaskPriority = TaskPriority.NORMAL
    queue_position: Optional[int] = None

    # 进度
    progress: int = 0
    current_stage: str = ""
    stage_detail: str = ""

    # 结果
    output_url: Optional[str] = None
    output_word_count: Optional[int] = None
    output_image_count: Optional[int] = None

    # 时间戳
    created_at: datetime = Field(default_factory=datetime.now)
    updated_at: datetime = Field(default_factory=datetime.now)
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None

    tags: list[str] = Field(default_factory=list)
    user_id: Optional[str] = None

    # ── 持久化扩展（§2.7 权威状态） ──
    kind: str = "blog"
    attempts: int = 0
    worker_id: Optional[str] = None
    lease_expires_at: Optional[datetime] = None
    heartbeat_at: Optional[datetime] = None
    cancel_requested_at: Optional[datetime] = None
    idempotency_key: Optional[str] = None
    session_id: Optional[str] = None
    error: Optional[str] = None
    interrupt_worker: Optional[str] = None
    interrupt_expires_at: Optional[datetime] = None
    # 引擎归属：python（旧 LangGraph 路径）/ temporal（TS + Temporal 持久化执行）
    engine: str = "python"
    # 团队工作空间归属（阶段 3：空间内组织知识库/任务/审批/产物；空 = 历史个人任务）
    workspace_id: Optional[str] = None
    payload: Optional[dict] = None  # 生成参数（JSON，存于 generation_config 的 __payload__ 键）

    def to_row_dict(self) -> dict:
        """序列化为 task_queue 表的扁平列。"""
        gen = self.generation.model_dump()
        payload = dict(self.payload or {})
        if payload:
            gen = {**gen, "__payload__": payload}
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "trigger_config": self.trigger.model_dump_json(),
            "generation_config": json.dumps(gen, ensure_ascii=False),
            "publish_config": self.publish.model_dump_json(),
            "status": self.status.value,
            "priority": self.priority.value,
            "queue_position": self.queue_position,
            "progress": self.progress,
            "current_stage": self.current_stage,
            "stage_detail": self.stage_detail,
            "output_url": self.output_url,
            "output_word_count": self.output_word_count,
            "output_image_count": self.output_image_count,
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "completed_at": self.completed_at.isoformat() if self.completed_at else None,
            "tags": json.dumps(self.tags, ensure_ascii=False),
            "user_id": self.user_id,
            "kind": self.kind,
            "attempts": self.attempts,
            "worker_id": self.worker_id,
            "lease_expires_at": self.lease_expires_at.isoformat() if self.lease_expires_at else None,
            "heartbeat_at": self.heartbeat_at.isoformat() if self.heartbeat_at else None,
            "cancel_requested_at": self.cancel_requested_at.isoformat() if self.cancel_requested_at else None,
            "idempotency_key": self.idempotency_key,
            "session_id": self.session_id,
            "error": self.error,
            "interrupt_worker": self.interrupt_worker,
            "interrupt_expires_at": self.interrupt_expires_at.isoformat() if self.interrupt_expires_at else None,
            "engine": self.engine,
            "workspace_id": self.workspace_id,
        }


class ExecutionRecord(BaseModel):
    """每次执行的历史记录"""
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    task_id: str
    task_name: str

    status: QueueStatus
    started_at: datetime
    completed_at: Optional[datetime] = None
    duration_ms: Optional[int] = None

    triggered_by: str = "manual"

    output_url: Optional[str] = None
    output_summary: Optional[str] = None
    error: Optional[str] = None

    published: bool = False
    publish_url: Optional[str] = None


class SchedulerConfig(BaseModel):
    """全局调度配置"""
    max_concurrent_tasks: int = 2
    default_timeout: int = 1800
    log_retention_days: int = 30
    max_execution_history: int = 100
    default_timezone: str = "Asia/Shanghai"


# ── Cron 调度器模型（对应 OpenClaw src/cron/types.ts）──


class CronScheduleKind(str, Enum):
    AT = "at"          # 一次性：指定绝对时间
    EVERY = "every"    # 固定间隔
    CRON = "cron"      # cron 表达式


class CronJobStatus(str, Enum):
    OK = "ok"
    ERROR = "error"
    SKIPPED = "skipped"


class CronSchedule(BaseModel):
    """调度配置 — 对应 OpenClaw CronSchedule"""
    kind: CronScheduleKind
    at: Optional[datetime] = None              # kind="at"
    every_seconds: Optional[int] = None        # kind="every"
    anchor_at: Optional[datetime] = None       # kind="every"
    expr: Optional[str] = None                 # kind="cron"
    tz: str = "Asia/Shanghai"


class CronJobState(BaseModel):
    """运行时状态 — 对应 OpenClaw CronJobState"""
    next_run_at: Optional[datetime] = None
    running_at: Optional[datetime] = None
    last_run_at: Optional[datetime] = None
    last_status: Optional[CronJobStatus] = None
    last_error: Optional[str] = None
    last_duration_ms: Optional[int] = None
    consecutive_errors: int = 0
    schedule_error_count: int = 0


class CronJob(BaseModel):
    """定时任务 — 对应 OpenClaw CronJob"""
    id: str = Field(default_factory=lambda: str(uuid.uuid4())[:8])
    name: str
    description: Optional[str] = None
    enabled: bool = True
    delete_after_run: bool = False

    schedule: CronSchedule
    generation: BlogGenerationConfig
    publish: PublishConfig = Field(default_factory=PublishConfig)

    timeout_seconds: int = 600

    state: CronJobState = Field(default_factory=CronJobState)

    created_at: datetime = Field(default_factory=datetime.now)
    updated_at: datetime = Field(default_factory=datetime.now)

    tags: list[str] = Field(default_factory=list)
    user_id: Optional[str] = None
