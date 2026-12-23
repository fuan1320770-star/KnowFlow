"""任务访问校验（阶段 3）：按「认证身份 → 工作空间成员/角色 → 任务所有者」统一判定任务读取、审批、取消等操作权限。

- 任务有工作流映射且绑定工作空间：当前用户须为该空间 active 成员，并具备所需权限（如 approver 的 `task:approve`）；
  调岗、离职、移出空间后成员关系立即失效（按当前组织架构与权限处理后续操作）。
- 任务有映射且未绑定空间（历史/个人任务）：所有者或 admin 可访问。
- 无映射（旧引擎任务/不存在）：由调用方回落到 task_queue.user_id 归属校验。

判定三态（见 `decide_access`）：
- "allow"    → 空间成员有权限（放行）；
- "deny"     → 任务绑定空间但当前用户非成员/缺权限/跨租户（拒绝）；
- "fallback" → 无映射、未绑定空间或 admin（交由路由层既有所有者校验处理）。
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

PERMISSION_READ = "task:read"
PERMISSION_APPROVE = "task:approve"
PERMISSION_CANCEL = "task:cancel"
ACTION_PERMISSIONS = {
    "read": PERMISSION_READ,
    "approve": PERMISSION_APPROVE,
    "cancel": PERMISSION_CANCEL,
    "create": "task:create",
}


def task_mapping(task_id: str) -> Optional[Dict[str, Any]]:
    try:
        from services.workflow_engine.store import WorkflowStore

        return WorkflowStore().get_map(task_id)
    except Exception:
        return None


def decide_access(user, task_id: str, permission: str = "") -> Tuple[str, Dict[str, Any]]:
    """返回 (decision, mapping)：decision ∈ {"allow", "deny", "fallback"}。"""
    mapping = task_mapping(task_id)
    if not mapping:
        return "fallback", {}
    workspace_id = str(mapping.get("workspace_id") or "")
    if not workspace_id:
        return "fallback", mapping
    if bool(getattr(user, "is_admin", False)):
        return "fallback", mapping
    tenant = str(getattr(user, "tenant_id", None) or "default")
    mapped_tenant = str(mapping.get("tenant_id") or "default")
    if tenant != mapped_tenant:
        return "deny", mapping
    try:
        from services.workspace_service import get_workspace_service

        svc = get_workspace_service()
        actor = str(getattr(user, "user_id", "") or "")
        if not actor or not svc.is_member(mapped_tenant, workspace_id, actor):
            return "deny", mapping
        if permission and permission not in svc.permissions_for(mapped_tenant, workspace_id, actor):
            return "deny", mapping
        return "allow", mapping
    except Exception:
        logger.debug("空间任务访问判定异常 task=%s", task_id, exc_info=True)
        return "fallback", mapping


def task_permissions(user, task_id: str) -> List[str]:
    """当前用户在该任务上的可用操作权限（供工作台按权限渲染审批/取消按钮）。"""
    if bool(getattr(user, "is_admin", False)):
        return ["task:read", "task:approve", "task:cancel", "task:create"]
    mapping = task_mapping(task_id) or {}
    workspace_id = str(mapping.get("workspace_id") or "")
    if not workspace_id:
        if mapping:
            owner = str(mapping.get("owner_id") or "")
            return ["task:read", "task:approve", "task:cancel"] if owner and owner == str(getattr(user, "user_id", "")) else ["task:read"]
        return ["task:read", "task:approve", "task:cancel"]
    tenant = str(getattr(user, "tenant_id", None) or "default")
    if tenant != str(mapping.get("tenant_id") or "default"):
        return []
    try:
        from services.workspace_service import get_workspace_service

        svc = get_workspace_service()
        actor = str(getattr(user, "user_id", "") or "")
        if not actor or not svc.is_member(tenant, workspace_id, actor):
            return []
        perms = svc.permissions_for(tenant, workspace_id, actor)
        return [p for p in ("task:read", "task:approve", "task:cancel", "task:create", "publish:write", "publish:confirm") if p == "task:read" or p in perms]
    except Exception:
        return []


def access_denied_response(user, task_id: str, permission: str = ""):
    """路由层共用：decide_access 为 deny 时返回 404 响应；allow/fallback 返回 None。

    调用方在返回 None 后仍需执行既有的所有者校验（对 fallback 情形生效；allow 时所有者校验会放行同空间成员需特殊处理，
    见 `resolve_task_access`）。
    """
    from flask import jsonify

    decision, _ = decide_access(user, task_id, permission)
    if decision == "deny":
        return jsonify({"success": False, "error": "任务不存在"}), 404
    return None
