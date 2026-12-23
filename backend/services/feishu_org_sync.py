"""飞书组织架构同步（方案 §9.1 首期 P0）：部门树 → 团队工作空间、成员关系 → workspace_members。

- 基于现有 FEISHU_APP_ID / FEISHU_APP_SECRET 调 open-apis 通讯录接口：
  - 部门列表：`GET /contact/v3/departments`（按 parent_department_id 逐层拉取 + `page_token` 分页）；
  - 部门成员：`GET /contact/v3/users/find_by_department`；
  - 用户信息：`GET /contact/v3/users/:user_id`（union_id / open_id / name / email / status.is_resigned）；
- 部门 → 工作空间：`workspaces`（tenant_id, name, feishu_department_id）幂等创建；部门成员写入 `workspace_members`
  （`source=feishu`，角色按部门负责人/普通成员映射：部门负责人 → approver/admin，成员 → member/creator）；
- 增量对齐 `sync_all(tenant_id, ...)`：拉取全量后对比已有成员，新增/恢复/移除（离职、调岗、移出部门 → status=removed）
  实时失效成员权限（`check_task_access` 按当前 `workspace_members.status='active'` 判定，立即生效）；
- 通讯录变更事件 `handle_contact_event(event)`：`contact.user.deleted` / `contact.user.updated`（部门变更）/
  `contact.department.deleted` 等 → 增量更新成员关系；
- 登录时 `sync_user_departments`：按用户的 union_id/open_id 查其所在部门并加入对应空间成员（双团队试点用）。
"""
from __future__ import annotations

import logging
import os
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

import httpx

logger = logging.getLogger(__name__)

FEISHU_API_BASE = "https://open.feishu.cn/open-apis"


def _env(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


def tenant_id_for_feishu(tenant_key: str) -> str:
    return f"feishu:{tenant_key}" if tenant_key else _env("SSO_DEFAULT_TENANT_ID", "default")


def _app_token() -> str:
    app_id, app_secret = _env("FEISHU_APP_ID"), _env("FEISHU_APP_SECRET")
    if not app_id or not app_secret:
        raise RuntimeError("FEISHU_APP_ID / FEISHU_APP_SECRET 未配置")
    try:
        from routes.feishu_routes import _get_tenant_access_token

        token = _get_tenant_access_token()
        if token:
            return token
    except Exception:
        pass
    resp = httpx.post(
        f"{FEISHU_API_BASE}/auth/v3/tenant_access_token/internal",
        json={"app_id": app_id, "app_secret": app_secret}, timeout=10,
    )
    data = resp.json()
    if data.get("code") != 0:
        raise RuntimeError(f"获取飞书 tenant_access_token 失败: {data}")
    return data["tenant_access_token"]


def _get(path: str, params: Optional[Dict[str, Any]] = None, *, transport=None, timeout: float = 15.0) -> Dict[str, Any]:
    token = _app_token()
    kwargs: Dict[str, Any] = {}
    if transport is not None:
        kwargs["transport"] = transport
    resp = httpx.get(
        f"{FEISHU_API_BASE}{path}", params=params or {},
        headers={"Authorization": f"Bearer {token}"}, timeout=timeout, **kwargs,
    )
    data = resp.json()
    if data.get("code") not in (0, None):
        raise RuntimeError(f"飞书接口失败 {path}: {data.get('msg') or data}")
    return data.get("data") or {}


def list_departments(parent_department_id: str = "0", department_id_type: str = "open_department_id",
                     *, transport=None) -> List[Dict[str, Any]]:
    """拉取部门（BFS 逐层 + page_token 分页）。"""
    departments: List[Dict[str, Any]] = []
    queue = [parent_department_id]
    seen = set()
    while queue:
        parent = queue.pop(0)
        page_token = ""
        while True:
            params = {
                "parent_department_id": parent,
                "department_id_type": department_id_type,
                "page_size": 50,
                "fetch_child": "false",
            }
            if page_token:
                params["page_token"] = page_token
            data = _get("/contact/v3/departments", params, transport=transport)
            items = data.get("items") or []
            for dept in items:
                dept_id = str(dept.get("open_department_id") or dept.get("department_id") or "")
                if not dept_id or dept_id in seen:
                    continue
                seen.add(dept_id)
                departments.append(dept)
                queue.append(dept_id)
            page_token = data.get("page_token") or ""
            if not data.get("has_more") or not page_token:
                break
    return departments


def list_department_users(department_id: str, department_id_type: str = "open_department_id",
                          *, transport=None) -> List[Dict[str, Any]]:
    users: List[Dict[str, Any]] = []
    page_token = ""
    while True:
        params = {
            "department_id": department_id,
            "department_id_type": department_id_type,
            "user_id_type": "union_id",
            "page_size": 50,
        }
        if page_token:
            params["page_token"] = page_token
        data = _get("/contact/v3/users/find_by_department", params, transport=transport)
        users.extend(data.get("items") or [])
        page_token = data.get("page_token") or ""
        if not data.get("has_more") or not page_token:
            break
    return users


def _user_id_from(user: Dict[str, Any]) -> str:
    return str(user.get("union_id") or user.get("open_id") or user.get("user_id") or "")


def _user_is_active(user: Dict[str, Any]) -> bool:
    status = user.get("status") or {}
    if isinstance(status, dict):
        if status.get("is_resigned"):
            return False
        if status.get("is_frozen"):
            return False
    return True


def department_role(dept: Dict[str, Any], user: Dict[str, Any]) -> str:
    """角色映射：部门负责人（leader_user_id）→ approver；其余成员 → creator（可创建任务/写作）。"""
    leader = str(dept.get("leader_user_id") or dept.get("open_department_id") and dept.get("leader_user_id") or "")
    uid = _user_id_from(user)
    if leader and uid == leader:
        return "approver"
    return "creator"


def sync_org_tree(
    tenant_key: str,
    *,
    transport=None,
    workspace_service=None,
    list_departments_fn: Optional[Callable[..., List[Dict[str, Any]]]] = None,
    list_users_fn: Optional[Callable[..., List[Dict[str, Any]]]] = None,
) -> Dict[str, Any]:
    """全量同步：部门树 → 工作空间 + 成员关系（增量对齐：新增/恢复/移除）。返回统计。"""
    from services.workspace_service import WorkspaceService

    ws = workspace_service or WorkspaceService()
    tenant_id = tenant_id_for_feishu(tenant_key)
    depts = (list_departments_fn or list_departments)(transport=transport)
    list_users = list_users_fn or list_department_users
    stats = {"tenant_id": tenant_id, "departments": len(depts), "workspaces_created": 0, "workspaces_existing": 0,
             "members_added": 0, "members_removed": 0, "seen_members": 0}
    for dept in depts:
        dept_id = str(dept.get("open_department_id") or dept.get("department_id") or "")
        if not dept_id:
            continue
        name = str(dept.get("name") or dept_id)
        before = ws.get(tenant_id, f"feishu_dept_{dept_id}")
        workspace = ws.create_workspace(
            tenant_id, name, created_by="feishu_sync", feishu_department_id=dept_id,
            kind="team", workspace_id=before["id"] if before else f"feishu_dept_{dept_id}",
        )
        if before is None:
            stats["workspaces_created"] += 1
        else:
            stats["workspaces_existing"] += 1
        workspace_id = workspace["id"]
        members = list_users(dept_id, transport=transport) if transport is not None else list_users(dept_id)
        seen = set()
        for user in members:
            uid = _user_id_from(user)
            if not uid:
                continue
            seen.add(uid)
            if not _user_is_active(user):
                # 离职/停用成员从空间移除
                if ws.remove_member(tenant_id, workspace_id, uid):
                    stats["members_removed"] += 1
                continue
            role = department_role(dept, user)
            existing_members = {m["user_id"]: m for m in ws.list_members(tenant_id, workspace_id)}
            prev = existing_members.get(uid)
            ws.upsert_member(tenant_id, workspace_id, uid, role, source="feishu", status="active")
            if prev is None or prev.get("status") != "active" or prev.get("role") != role:
                stats["members_added"] += 1
            stats["seen_members"] += 1
        # 增量移除：空间内不再属于该部门的 active 成员（调岗/移出部门）
        for member in ws.list_members(tenant_id, workspace_id):
            if member["user_id"] not in seen:
                if ws.remove_member(tenant_id, workspace_id, member["user_id"]):
                    stats["members_removed"] += 1
    return stats


def sync_user_departments(tenant_id: str, user_info: Dict[str, Any], workspace_service=None,
                          *, transport=None, list_users_fn: Optional[Callable[..., List[Dict[str, Any]]]] = None) -> List[Dict[str, Any]]:
    """登录时按用户（union_id/open_id）加入其所在部门对应空间；返回加入的空间列表。

    实现：遍历已同步的飞书部门空间（workspaces.feishu_department_id），查询部门成员判断是否包含该用户；
    若无已同步空间则跳过（由定时 sync 或事件驱动补齐）。
    """
    from services.workspace_service import WorkspaceService

    ws = workspace_service or WorkspaceService()
    uid_candidates = {str(user_info.get(k) or "") for k in ("user_id", "union_id", "open_id")} - {""}
    if not uid_candidates:
        return []
    joined: List[Dict[str, Any]] = []
    list_users = list_users_fn or list_department_users
    for space in ws.list_all(tenant_id):
        dept_id = str(space.get("feishu_department_id") or "")
        if not dept_id:
            continue
        try:
            members = list_users(dept_id, transport=transport) if transport is not None else list_users(dept_id)
        except Exception:
            continue
        for member in members:
            if _user_id_from(member) in uid_candidates and _user_is_active(member):
                ws.upsert_member(tenant_id, space["id"], str(user_info["user_id"]), "creator", source="feishu_login", status="active")
                joined.append({"workspace_id": space["id"], "name": space.get("name")})
                break
    return joined


def handle_contact_event(event: Dict[str, Any], *, workspace_service=None) -> Dict[str, Any]:
    """飞书通讯录变更事件 → 增量失效/同步成员权限。

    支持事件类型（event_type）：
    - contact.user.deleted：用户离职/删除 → 所有空间成员关系置 removed；
    - contact.user.updated：用户信息/部门变更 → 将用户从不在新部门的旧空间移出（若事件带 department_ids），
      再按新部门加入；
    - contact.department.deleted：部门删除 → 对应飞书空间置 inactive。
    失败不影响 webhook 返回（记录日志）。
    """
    from services.workspace_service import WorkspaceService

    ws = workspace_service or WorkspaceService()
    event_type = str(event.get("type") or event.get("event_type") or "")
    payload = event.get("event") or event.get("payload") or event
    tenant_key = str((event.get("tenant_key") or payload.get("tenant_key") or "")) or ""
    tenant_id = tenant_id_for_feishu(tenant_key)
    user = payload.get("user") or payload
    user_ids = {str(user.get(k) or "") for k in ("union_id", "open_id", "user_id")} - {""}
    result: Dict[str, Any] = {"event_type": event_type, "tenant_id": tenant_id, "affected": 0}

    if event_type in ("contact.user.deleted", "user.deleted"):
        for space in ws.list_all(tenant_id):
            for member in ws.list_members(tenant_id, space["id"]):
                if member["user_id"] in user_ids or (member.get("user_id") and any(member["user_id"] in oid for oid in user_ids)):
                    if ws.remove_member(tenant_id, space["id"], member["user_id"]):
                        result["affected"] += 1
        return result

    if event_type in ("contact.user.updated", "user.updated"):
        new_dept_ids = {str(d) for d in ((user.get("department_ids") or event.get("department_ids") or [])) if d}
        if not new_dept_ids:
            return result
        spaces = ws.list_all(tenant_id)
        for uid in user_ids:
            for space in spaces:
                dept_id = str(space.get("feishu_department_id") or "")
                if not dept_id:
                    continue
                member_ids = {m["user_id"] for m in ws.list_members(tenant_id, space["id"])}
                in_new = dept_id in new_dept_ids
                if in_new and not (member_ids & user_ids):
                    ws.upsert_member(tenant_id, space["id"], uid, "creator", source="feishu_event", status="active")
                    result["affected"] += 1
                elif not in_new and (member_ids & user_ids):
                    if ws.remove_member(tenant_id, space["id"], uid):
                        result["affected"] += 1
        return result

    if event_type in ("contact.department.deleted", "department.deleted"):
        dept_id = str(payload.get("open_department_id") or payload.get("department_id") or event.get("open_department_id") or "")
        for space in ws.list_all(tenant_id):
            if str(space.get("feishu_department_id") or "") == dept_id:
                for member in ws.list_members(tenant_id, space["id"]):
                    if ws.remove_member(tenant_id, space["id"], member["user_id"]):
                        result["affected"] += 1
        return result

    return result
