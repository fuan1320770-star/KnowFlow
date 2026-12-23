"""
会话归档配置（阶段 E，§2.10）。

所有参数都可由环境变量覆盖；`ARCHIVE_ENABLED` 默认 false（关闭时无任何行为变化）。
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[2]


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


def resolve_archive_dir(raw: str | None = None) -> str:
    """ARCHIVE_DIR：相对路径按 backend/ 解析（与 ARCHIVE_DIR=backend/archive 示例一致）。"""
    value = (raw if raw is not None else os.getenv("ARCHIVE_DIR", "")).strip()
    if not value:
        return str(BACKEND_DIR / "archive")
    p = Path(value)
    if not p.is_absolute():
        # 允许写成 backend/archive（仓库根相对）或 archive（backend 相对）
        candidate = BACKEND_DIR.parent / p if p.parts and p.parts[0] == BACKEND_DIR.name else BACKEND_DIR / p
        return str(candidate)
    return str(p)


@dataclass
class ArchiveSettings:
    enabled: bool = False
    hot_days: float = 7.0
    cold_days: float = 90.0
    retention_days: float = 365.0  # 0 = 永不删除
    cron: str = "30 3 * * *"
    archive_dir: str = ""
    store_backend: str = "auto"  # auto | local | oss
    oss_prefix: str = "archive/"
    batch_size: int = 500
    document_archive_days: float = 180.0
    cache_ttl_seconds: int = 900
    cache_enabled: bool = False
    # 清理策略（天；0 = 禁用对应清理）
    tool_calls_days: float = 90.0
    execution_history_days: float = 180.0
    task_queue_days: float = 90.0
    outputs_retention_days: float = 30.0
    outputs_dir: str = ""

    @classmethod
    def from_env(cls) -> "ArchiveSettings":
        archive_dir = resolve_archive_dir()
        outputs_dir = os.getenv("ARCHIVE_OUTPUTS_DIR", "").strip() or str(BACKEND_DIR / "outputs")
        return cls(
            enabled=_env_bool("ARCHIVE_ENABLED", False),
            hot_days=_env_float("ARCHIVE_HOT_DAYS", 7.0),
            cold_days=_env_float("ARCHIVE_COLD_DAYS", 90.0),
            retention_days=_env_float("ARCHIVE_RETENTION_DAYS", 365.0),
            cron=(os.getenv("ARCHIVE_CRON", "30 3 * * *").strip() or "30 3 * * *"),
            archive_dir=archive_dir,
            store_backend=(os.getenv("ARCHIVE_STORE", "auto").strip().lower() or "auto"),
            oss_prefix=(os.getenv("ARCHIVE_OSS_PREFIX", "archive/").strip() or "archive/"),
            batch_size=max(1, _env_int("ARCHIVE_BATCH_SIZE", 500)),
            document_archive_days=_env_float("DOCUMENT_ARCHIVE_DAYS", 180.0),
            cache_ttl_seconds=max(0, _env_int("ARCHIVE_CACHE_TTL_SECONDS", 900)),
            cache_enabled=_env_bool(
                "ARCHIVE_CACHE_ENABLED",
                os.getenv("QUEUE_BACKEND", "local").lower() == "redis"
                or os.getenv("RATE_LIMIT_BACKEND", "local").lower() == "redis",
            ),
            tool_calls_days=_env_float("ARCHIVE_TOOL_CALLS_DAYS", 90.0),
            execution_history_days=_env_float("ARCHIVE_EXECUTION_HISTORY_DAYS", 180.0),
            task_queue_days=_env_float("ARCHIVE_TASK_QUEUE_DAYS", 90.0),
            outputs_retention_days=_env_float("ARCHIVE_OUTPUTS_RETENTION_DAYS", 30.0),
            outputs_dir=outputs_dir,
        )
