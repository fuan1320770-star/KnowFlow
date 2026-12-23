"""ModelGuard 接入插件（阶段 F，§2.11）：默认 no-op，MODELGUARD_ENABLED=true 时启用。"""
from .config import ModelGuardConfig
from .plugin import (
    DECISION_ALLOW,
    DECISION_DENY,
    DECISION_REQUIRE_APPROVAL,
    ModelGuardPlugin,
    ToolDecision,
    current_task_id,
    current_user_id,
    get_modelguard_plugin,
    reset_modelguard_plugin,
    reset_task_context,
    session_id_for,
    set_modelguard_plugin,
    set_task_context,
)

__all__ = [
    "DECISION_ALLOW",
    "DECISION_DENY",
    "DECISION_REQUIRE_APPROVAL",
    "ModelGuardConfig",
    "ModelGuardPlugin",
    "ToolDecision",
    "current_task_id",
    "current_user_id",
    "get_modelguard_plugin",
    "reset_modelguard_plugin",
    "reset_task_context",
    "session_id_for",
    "set_modelguard_plugin",
    "set_task_context",
]
