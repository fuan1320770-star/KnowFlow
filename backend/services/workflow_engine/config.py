"""工作流引擎配置与特性开关（全部来自环境变量，默认关闭/回滚安全）。"""
from __future__ import annotations

import os
from dataclasses import dataclass

ENGINE_PYTHON = "python"
ENGINE_TEMPORAL = "temporal"

SCHEMA_VERSION = "workflow/v1"
EVENT_SCHEMA_VERSION = "progress-event/v1"


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


@dataclass
class WorkflowEngineConfig:
    # 新任务默认引擎：python（默认，回滚安全）| temporal
    default_engine: str = ENGINE_PYTHON
    # TS 服务地址与内部鉴权密钥
    ts_url: str = "http://127.0.0.1:8787"
    hmac_secret: str = "vibe-blog-workflow-dev-secret"
    # Temporal 资源（仅 TS 侧使用；Python 侧记录用于展示/对账）
    temporal_address: str = "127.0.0.1:7233"
    temporal_namespace: str = "default"
    temporal_task_queue: str = "vibe-blog-workflows"
    allow_compat_activities: bool = True
    # 审批超时（秒）：超时后任务按大纲超时失败（阶段 1 定义：失败草稿可见，用户重试起点=重新提交）
    approval_timeout_seconds: int = 1800
    # TS 客户端超时
    request_timeout_seconds: float = 15.0
    # 是否启用 Temporal 链路对账
    reconcile_enabled: bool = True

    @classmethod
    def from_env(cls) -> "WorkflowEngineConfig":
        engine = (os.getenv("WORKFLOW_ENGINE", ENGINE_PYTHON).strip().lower() or ENGINE_PYTHON)
        if engine not in (ENGINE_PYTHON, ENGINE_TEMPORAL):
            engine = ENGINE_PYTHON
        try:
            approval_timeout = int(os.getenv("WORKFLOW_APPROVAL_TIMEOUT_SECONDS", "1800"))
        except ValueError:
            approval_timeout = 1800
        return cls(
            default_engine=engine,
            ts_url=(os.getenv("WORKFLOW_TS_URL", "http://127.0.0.1:8787").strip() or "http://127.0.0.1:8787").rstrip("/"),
            hmac_secret=os.getenv("WORKFLOW_TS_HMAC_SECRET") or os.getenv("SECRET_KEY") or "vibe-blog-workflow-dev-secret",
            temporal_address=os.getenv("TEMPORAL_ADDRESS", "127.0.0.1:7233").strip(),
            temporal_namespace=os.getenv("TEMPORAL_NAMESPACE", "default").strip() or "default",
            temporal_task_queue=os.getenv("TEMPORAL_TASK_QUEUE", "vibe-blog-workflows").strip() or "vibe-blog-workflows",
            allow_compat_activities=_env_bool("TEMPORAL_ALLOW_COMPAT_ACTIVITIES", True),
            approval_timeout_seconds=approval_timeout,
            request_timeout_seconds=float(os.getenv("WORKFLOW_TS_TIMEOUT_SECONDS", "15")),
            reconcile_enabled=_env_bool("WORKFLOW_RECONCILE_ENABLED", True),
        )


def get_config() -> WorkflowEngineConfig:
    """每次读取环境变量（测试通过 monkeypatch 切换）。"""
    return WorkflowEngineConfig.from_env()


def is_temporal_engine_enabled() -> bool:
    return get_config().default_engine == ENGINE_TEMPORAL


def stable_workflow_id(task_id: str, *, prefix: str = "blog") -> str:
    """稳定的 Workflow ID：同一 task 重投/重试永远映射到同一个 Workflow 实例。"""
    safe = str(task_id or "").strip() or "unknown"
    return f"{prefix}-{safe}"
