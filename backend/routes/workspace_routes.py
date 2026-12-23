"""工作空间路由（阶段 3，方案 §9.1/§9.3）：空间列表/切换、成员管理、审批待办、任务列表、飞书组织同步与事件。

- GET  /api/workspaces                    当前用户可访问的空间（含角色、权限）
- POST /api/workspaces                    创建空间（admin 或租户管理员）
- GET  /api/workspaces/<id>               空间详情 + 当前用户在该空间的权限
- GET  /api/workspaces/<id>/members       成员列表（成员可读；管理操作需 workspace:admin）
- POST /api/workspaces/<id>/members       添加/更新成员（admin/approver/creator/member）
- DELETE /api/workspaces/<id>/members/<uid> 移出成员（立即失效）
- GET  /api/workspaces/<id>/tasks         空间任务列表（按映射 workspace_id 过滤）
- GET  /api/workspaces/<id>/approvals     待审批任务（pending_approval_round>0 且未终态）
- GET  /api/workspaces/<id>/usage         团队用量视图（任务数/终态分布/成本/降级，按空间汇总）
- POST /api/workspaces/feishu/sync        手动触发飞书部门→工作空间全量同步（admin）
- POST /api/workspaces/feishu/events      飞书通讯录变更事件（调岗/离职/移出部门 → 实时失效成员权限）
- GET  /api/workspaces/personal/ensure    确保当前用户有个人空间（兼容历史个人资源）
"""
from __future__ import annotations

import logging
import os

from flask import Blueprint, jsonify, request

logger = logging.getLogger(__name__)

workspace_bp = Blueprint("workspaces", __name__, url_prefix="/api/workspaces")


def _user():
    from services.auth.context import current_user_context

    return current_user_context()


def _tenant_of(user) -> str:
    return str(getattr(user, "tenant_id", None) or request.headers.get("X-Tenant-Id") or "default")


def _svc():
    from services.workspace_service import get_workspace_service

    return get_workspace_service()


def _workspace_access(workspace_id: str, user, permission: str = ""):
    """校验当前用户对空间的访问（成员 active + 权限）；admin 放行。返回 (space, perms) 或 (None, 响应)。"""
    svc = _svc()
    tenant = _tenant_of(user)
    space = svc.get(tenant, workspace_id)
    if space is None:
        return None, (jsonify({"success": False, "error": "空间不存在"}), 404)
    if bool(getattr(user, "is_admin", False)):
        return space, svc.permissions_for(tenant, workspace_id, user.user_id, is_admin=True)
    if not svc.is_member(tenant, workspace_id, user.user_id):
        return None, (jsonify({"success": False, "error": "空间不存在"}), 404)
    perms = svc.permissions_for(tenant, workspace_id, user.user_id)
    if permission and permission not in perms:
        return None, (jsonify({"success": False, "error": "空间权限不足", "required": permission}), 403)
    return space, perms


@workspace_bp.get("")
def list_workspaces():
    user = _user()
    tenant = _tenant_of(user)
    svc = _svc()
    spaces = svc.list_for_user(tenant, user.user_id)
    if bool(getattr(user, "is_admin", False)) and not spaces:
        spaces = svc.list_all(tenant)
    items = []
    for space in spaces:
        items.append({
            "id": space["id"], "name": space["name"], "description": space.get("description") or "",
            "kind": space.get("kind") or "team", "tenant_id": space.get("tenant_id"),
            "feishu_department_id": space.get("feishu_department_id") or "",
            "member_role": space.get("member_role") or ("admin" if getattr(user, "is_admin", False) else "member"),
            "permissions": svc.permissions_for(tenant, space["id"], user.user_id, is_admin=bool(getattr(user, "is_admin", False))),
        })
    return jsonify({"success": True, "workspaces": items, "current": str(getattr(user, "workspace_id", None) or "")})


@workspace_bp.post("")
def create_workspace():
    user = _user()
    tenant = _tenant_of(user)
    data = request.get_json(silent=True) or {}
    name = str(data.get("name") or "").strip()
    if not name:
        return jsonify({"success": False, "error": "name 必填"}), 400
    svc = _svc()
    space = svc.create_workspace(tenant, name, description=str(data.get("description") or ""), created_by=user.user_id,
                                 kind=str(data.get("kind") or "team"))
    svc.upsert_member(tenant, space["id"], user.user_id, "admin", source="creator")
    return jsonify({"success": True, "workspace": space}), 201


@workspace_bp.post("/personal/ensure")
@workspace_bp.get("/personal/ensure")
def ensure_personal():
    user = _user()
    tenant = _tenant_of(user)
    space = _svc().ensure_personal_workspace(tenant, user.user_id)
    return jsonify({"success": True, "workspace": space})


@workspace_bp.get("/<workspace_id>")
def get_workspace(workspace_id: str):
    user = _user()
    space, perms = _workspace_access(workspace_id, user)
    if space is None:
        return perms
    return jsonify({"success": True, "workspace": space, "permissions": perms})


@workspace_bp.get("/<workspace_id>/members")
def list_members(workspace_id: str):
    user = _user()
    space, perms = _workspace_access(workspace_id, user)
    if space is None:
        return perms
    members = _svc().list_members(_tenant_of(user), workspace_id)
    return jsonify({"success": True, "members": members})


@workspace_bp.post("/<workspace_id>/members")
def upsert_member(workspace_id: str):
    user = _user()
    space, perms = _workspace_access(workspace_id, user, permission="workspace:admin")
    if space is None:
        return perms
    data = request.get_json(silent=True) or {}
    target = str(data.get("user_id") or "").strip()
    role = str(data.get("role") or "member")
    if not target:
        return jsonify({"success": False, "error": "user_id 必填"}), 400
    if role not in ("admin", "creator", "approver", "member"):
        return jsonify({"success": False, "error": "非法角色"}), 400
    _svc().upsert_member(_tenant_of(user), workspace_id, target, role, source="manual")
    return jsonify({"success": True, "workspace_id": workspace_id, "user_id": target, "role": role})


@workspace_bp.delete("/<workspace_id>/members/<user_id>")
def remove_member(workspace_id: str, user_id: str):
    user = _user()
    space, perms = _workspace_access(workspace_id, user, permission="workspace:admin")
    if space is None:
        return perms
    removed = _svc().remove_member(_tenant_of(user), workspace_id, user_id)
    return jsonify({"success": True, "removed": removed, "workspace_id": workspace_id, "user_id": user_id})


@workspace_bp.get("/<workspace_id>/tasks")
def workspace_tasks(workspace_id: str):
    user = _user()
    space, perms = _workspace_access(workspace_id, user)
    if space is None:
        return perms
    from services.workflow_engine.ops import list_tasks

    result = list_tasks(
        tenant_id=_tenant_of(user), workspace_id=workspace_id,
        status=request.args.get("status", ""), engine=request.args.get("engine", ""),
        keyword=request.args.get("keyword", ""), page=int(request.args.get("page", 1)),
        page_size=int(request.args.get("page_size", 20)),
    )
    return jsonify({"success": True, "workspace_id": workspace_id, **result})


@workspace_bp.get("/<workspace_id>/approvals")
def workspace_approvals(workspace_id: str):
    user = _user()
    space, perms = _workspace_access(workspace_id, user)
    if space is None:
        return perms
    from services.workflow_engine.ops import list_tasks

    result = list_tasks(tenant_id=_tenant_of(user), workspace_id=workspace_id, page=1, page_size=100)
    items = [
        {k: it.get(k) for k in ("task_id", "name", "workflow_id", "owner_id", "pending_approval_round", "status", "progress", "current_stage", "created_at", "updated_at")}
        for it in result["items"]
        if int(it.get("pending_approval_round") or 0) > 0 and str(it.get("status") or "") not in ("completed", "failed", "cancelled")
    ]
    return jsonify({"success": True, "workspace_id": workspace_id, "items": items, "total": len(items),
                    "can_approve": "task:approve" in perms or bool(getattr(user, "is_admin", False))})


@workspace_bp.get("/<workspace_id>/usage")
def workspace_usage(workspace_id: str):
    user = _user()
    space, perms = _workspace_access(workspace_id, user)
    if space is None:
        return perms
    from services.workflow_engine.store import WorkflowStore

    store = WorkflowStore()
    tenant = _tenant_of(user)
    try:
        with store._scope() as conn:
            maps = conn.execute(
                "SELECT task_id, owner_id, engine, status, created_at, updated_at FROM workflow_task_map WHERE tenant_id = ? AND workspace_id = ?",
                (tenant, workspace_id),
            ).fetchall()
            task_ids = [m["task_id"] for m in maps]
            settlements = {}
            if task_ids:
                placeholders = ",".join("?" for _ in task_ids)
                for row in conn.execute(
                    f"SELECT task_id, status, settled_at FROM workflow_terminal_settlements WHERE task_id IN ({placeholders})",
                    tuple(task_ids),
                ).fetchall():
                    settlements[row["task_id"]] = dict(row)
            cost_by_owner = {}
            llm_calls = 0
            if task_ids:
                placeholders = ",".join("?" for _ in task_ids)
                rows = conn.execute(
                    f"SELECT owner_id, COUNT(*) AS calls, COALESCE(SUM(cost_usd),0) AS cost, COALESCE(SUM(degraded),0) AS degraded "
                    f"FROM workflow_llm_calls WHERE task_id IN ({placeholders}) GROUP BY owner_id",
                    tuple(task_ids),
                ).fetchall()
                for row in rows:
                    cost_by_owner[str(row["owner_id"] or "unknown")] = {
                        "calls": int(row["calls"]), "cost_usd": round(float(row["cost"] or 0), 6), "degraded": int(row["degraded"]),
                    }
                    llm_calls += int(row["calls"])
        status_counts = {}
        for m in maps:
            st = (settlements.get(m["task_id"]) or {}).get("status") or m["status"]
            status_counts[st] = status_counts.get(st, 0) + 1
        members = _svc().list_members(tenant, workspace_id)
        return jsonify({
            "success": True,
            "workspace_id": workspace_id,
            "summary": {
                "tasks": len(maps), "terminal_by_status": status_counts, "members": len(members),
                "llm_calls": llm_calls,
                "cost_usd": round(sum(v["cost_usd"] for v in cost_by_owner.values()), 6),
                "degraded_llm_calls": sum(v["degraded"] for v in cost_by_owner.values()),
                "by_owner": cost_by_owner,
            },
        })
    except Exception as exc:
        logger.warning("空间用量统计失败: %s", exc, exc_info=True)
        return jsonify({"success": False, "error": str(exc)}), 500


@workspace_bp.post("/feishu/sync")
def feishu_sync():
    user = _user()
    if not bool(getattr(user, "is_admin", False)):
        return jsonify({"success": False, "error": "需要管理员权限"}), 403
    from services.feishu_org_sync import sync_org_tree

    data = request.get_json(silent=True) or {}
    tenant_key = str(data.get("tenant_key") or os.getenv("FEISHU_TENANT_KEY", "") or "")
    if not tenant_key:
        return jsonify({"success": False, "error": "缺少 tenant_key（请求体或 FEISHU_TENANT_KEY）"}), 400
    try:
        stats = sync_org_tree(tenant_key)
        return jsonify({"success": True, "stats": stats})
    except Exception as exc:
        logger.warning("飞书组织同步失败: %s", exc, exc_info=True)
        return jsonify({"success": False, "error": str(exc)}), 502


@workspace_bp.post("/feishu/events")
def feishu_events():
    """飞书通讯录变更事件（需携带 token 或签名；未配置 FEISHU_VERIFICATION_TOKEN 时按内网回调处理）。"""
    from services.feishu_org_sync import handle_contact_event

    data = request.get_json(silent=True) or {}
    if "challenge" in data:
        return jsonify({"challenge": data["challenge"]})
    expected = os.getenv("FEISHU_VERIFICATION_TOKEN", "")
    if expected:
        token = data.get("token") or (data.get("header") or {}).get("token", "")
        if token != expected:
            return jsonify({"success": False, "error": "invalid token"}), 403
    header = data.get("header") or {}
    event_type = header.get("event_type") or data.get("type") or data.get("event_type") or ""
    try:
        result = handle_contact_event({"type": event_type, "event": data.get("event") or {}, "tenant_key": header.get("tenant_key") or ""})
        return jsonify({"code": 0, "success": True, "result": result})
    except Exception as exc:
        logger.warning("飞书通讯录事件处理失败: %s", exc, exc_info=True)
        return jsonify({"code": 0, "success": False, "error": str(exc)})
