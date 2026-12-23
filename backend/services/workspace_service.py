"""团队工作空间与成员关系（方案 §9.1；阶段 2 多租户隔离需要，阶段 3 做完整工作空间 API/前端）。

- 租户下的业务协作单元：空间内组织知识库、写作任务、审批与产物；
- 成员关系写入 `workspace_members`（角色 admin/creator/approver/member），
  检索 ACL 与任务归属校验都按当前成员关系实时判定（调岗/离职/移出空间后立即失效）；
- 历史任务映射（workflow_task_map）在提交时持久化 tenant_id/workspace_id/owner_id，
  在途任务沿用其已绑定的执行上下文，但每次访问仍按当前权限复核。
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from services.db.connection import connection_scope, is_mysql_backend
from services.db.dialect import apply_ddl, get_dialect

logger = logging.getLogger(__name__)

WORKSPACE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS workspaces (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL DEFAULT 'default',
    name TEXT NOT NULL,
    description TEXT DEFAULT '',
    feishu_department_id TEXT DEFAULT '',
    kind TEXT DEFAULT 'team',
    status TEXT DEFAULT 'active',
    created_by TEXT DEFAULT '',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_workspaces_tenant_name ON workspaces(tenant_id, name);

CREATE TABLE IF NOT EXISTS workspace_members (
    id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL DEFAULT 'default',
    user_id TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'member',
    source TEXT DEFAULT 'manual',
    status TEXT DEFAULT 'active',
    synced_at TIMESTAMP,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_workspace_members ON workspace_members(workspace_id, user_id);
CREATE INDEX IF NOT EXISTS idx_workspace_members_user ON workspace_members(user_id, tenant_id);
"""

ROLE_PERMISSIONS: Dict[str, List[str]] = {
    "admin": ["workspace:admin", "task:create", "task:read", "task:approve", "task:cancel", "kb:read", "kb:write", "generate:write", "publish:write", "publish:confirm"],
    "creator": ["task:create", "task:read", "task:cancel", "kb:read", "generate:write", "publish:write"],
    "approver": ["task:read", "task:approve", "kb:read", "publish:confirm"],
    "member": ["task:read", "kb:read"],
}


def _default_scope():
    """SQLite：与 task_queue 同库（default_workflow_db_path 可被测试重定向）；MySQL：主库。"""
    if is_mysql_backend():
        return connection_scope()
    from services.workflow_engine.store import default_workflow_db_path

    return connection_scope(default_workflow_db_path())


def ensure_workspace_schema(conn=None) -> None:
    dialect = get_dialect()
    if conn is not None:
        apply_ddl(conn, WORKSPACE_SCHEMA_SQL, dialect)
        return
    try:
        with _default_scope() as c:
            apply_ddl(c, WORKSPACE_SCHEMA_SQL, dialect)
    except Exception:
        logger.warning("workspace schema 初始化失败", exc_info=True)


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


class WorkspaceService:
    def __init__(self, db_path: Optional[str] = None):
        self.db_path = db_path
        try:
            ensure_workspace_schema()
        except Exception:
            logger.debug("workspace schema 初始化失败（稍后重试）", exc_info=True)

    def _scope(self):
        if self.db_path is not None:
            return connection_scope(self.db_path)
        return _default_scope()

    # ── 空间 ──

    def create_workspace(self, tenant_id: str, name: str, *, description: str = "", created_by: str = "",
                         feishu_department_id: str = "", kind: str = "team", workspace_id: Optional[str] = None) -> Dict[str, Any]:
        """按 (tenant_id, name) 幂等创建；返回空间记录。"""
        existing = self.get_by_name(tenant_id, name)
        if existing:
            return existing
        wid = workspace_id or f"ws_{uuid.uuid4().hex[:12]}"
        now = _now()
        with self._scope() as conn:
            ensure_workspace_schema(conn)
            conn.execute(
                """INSERT OR IGNORE INTO workspaces
                (id, tenant_id, name, description, feishu_department_id, kind, status, created_by, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, 'active', ?, ?, ?)""",
                (wid, tenant_id or "default", name, description or "", feishu_department_id or "", kind or "team", created_by or "", now, now),
            )
        return self.get(tenant_id, wid) or self.get_by_name(tenant_id, name) or {}

    def get(self, tenant_id: str, workspace_id: str) -> Optional[Dict[str, Any]]:
        if not workspace_id:
            return None
        with self._scope() as conn:
            ensure_workspace_schema(conn)
            row = conn.execute(
                "SELECT * FROM workspaces WHERE id = ? AND tenant_id = ?", (workspace_id, tenant_id or "default")
            ).fetchone()
        return dict(row) if row else None

    def get_by_name(self, tenant_id: str, name: str) -> Optional[Dict[str, Any]]:
        with self._scope() as conn:
            ensure_workspace_schema(conn)
            row = conn.execute(
                "SELECT * FROM workspaces WHERE tenant_id = ? AND name = ?", (tenant_id or "default", name)
            ).fetchone()
        return dict(row) if row else None

    def list_for_user(self, tenant_id: str, user_id: str) -> List[Dict[str, Any]]:
        """用户可访问的空间（成员关系 active；个人空间 kind=personal 时 owner 成员）。"""
        with self._scope() as conn:
            ensure_workspace_schema(conn)
            rows = conn.execute(
                """SELECT w.*, m.role AS member_role FROM workspaces w
                JOIN workspace_members m ON m.workspace_id = w.id
                WHERE w.tenant_id = ? AND m.user_id = ? AND m.status = 'active' AND w.status = 'active'
                ORDER BY w.kind DESC, w.created_at ASC""",
                (tenant_id or "default", user_id),
            ).fetchall()
        return [dict(r) for r in rows]

    def list_all(self, tenant_id: str) -> List[Dict[str, Any]]:
        with self._scope() as conn:
            ensure_workspace_schema(conn)
            rows = conn.execute(
                "SELECT * FROM workspaces WHERE tenant_id = ? ORDER BY created_at ASC", (tenant_id or "default",)
            ).fetchall()
        return [dict(r) for r in rows]

    # ── 成员 ──

    def upsert_member(self, tenant_id: str, workspace_id: str, user_id: str, role: str = "member",
                      *, source: str = "manual", status: str = "active") -> None:
        if role not in ROLE_PERMISSIONS:
            role = "member"
        now = _now()
        with self._scope() as conn:
            ensure_workspace_schema(conn)
            existing = conn.execute(
                "SELECT id FROM workspace_members WHERE workspace_id = ? AND user_id = ?", (workspace_id, user_id)
            ).fetchone()
            if existing:
                conn.execute(
                    "UPDATE workspace_members SET role = ?, status = ?, source = ?, synced_at = ?, updated_at = ? WHERE id = ?",
                    (role, status, source, now, now, existing["id"]),
                )
            else:
                conn.execute(
                    """INSERT INTO workspace_members
                    (id, workspace_id, tenant_id, user_id, role, source, status, synced_at, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (f"wm_{uuid.uuid4().hex[:12]}", workspace_id, tenant_id or "default", user_id, role, source, status, now, now, now),
                )

    def remove_member(self, tenant_id: str, workspace_id: str, user_id: str) -> bool:
        """移出空间：状态置 removed（历史任务保留归属，但后续访问按当前权限拒绝）。"""
        with self._scope() as conn:
            cur = conn.execute(
                "UPDATE workspace_members SET status = 'removed', updated_at = ? WHERE workspace_id = ? AND user_id = ? AND status = 'active'",
                (_now(), workspace_id, user_id),
            )
            return cur.rowcount > 0

    def list_members(self, tenant_id: str, workspace_id: str) -> List[Dict[str, Any]]:
        with self._scope() as conn:
            rows = conn.execute(
                "SELECT * FROM workspace_members WHERE tenant_id = ? AND workspace_id = ? AND status = 'active' ORDER BY created_at ASC",
                (tenant_id or "default", workspace_id),
            ).fetchall()
        return [dict(r) for r in rows]

    def is_member(self, tenant_id: str, workspace_id: str, user_id: str) -> bool:
        if not workspace_id:
            return True
        try:
            with self._scope() as conn:
                ensure_workspace_schema(conn)
                row = conn.execute(
                    "SELECT 1 FROM workspace_members WHERE tenant_id = ? AND workspace_id = ? AND user_id = ? AND status = 'active'",
                    (tenant_id or "default", workspace_id, user_id),
                ).fetchone()
            return row is not None
        except Exception:
            return False

    def permissions_for(self, tenant_id: str, workspace_id: str, user_id: str, *, is_admin: bool = False) -> List[str]:
        if is_admin:
            return list(ROLE_PERMISSIONS["admin"])
        if not workspace_id:
            return ["task:create", "task:read", "task:approve", "task:cancel", "kb:read", "generate:write", "publish:write", "publish:confirm"]
        try:
            with self._scope() as conn:
                ensure_workspace_schema(conn)
                row = conn.execute(
                    "SELECT role FROM workspace_members WHERE tenant_id = ? AND workspace_id = ? AND user_id = ? AND status = 'active'",
                    (tenant_id or "default", workspace_id, user_id),
                ).fetchone()
        except Exception:
            return []
        if not row:
            return []
        return list(ROLE_PERMISSIONS.get(str(row["role"]), ROLE_PERMISSIONS["member"]))

    def roles_for_member(self, tenant_id: str, workspace_id: str, user_id: str) -> List[str]:
        """空间成员角色（映射到检索 ACL 的 role/group 维度；个人空间/无空间时返回空）。"""
        if not workspace_id:
            return []
        try:
            with self._scope() as conn:
                ensure_workspace_schema(conn)
                row = conn.execute(
                    "SELECT role FROM workspace_members WHERE tenant_id = ? AND workspace_id = ? AND user_id = ? AND status = 'active'",
                    (tenant_id or "default", workspace_id, user_id),
                ).fetchone()
            return [f"workspace:{row['role']}", f"ws:{workspace_id}"] if row else []
        except Exception:
            return []

    def ensure_personal_workspace(self, tenant_id: str, user_id: str) -> Dict[str, Any]:
        """个人空间（兼容历史个人资源：仅本人可访问）。"""
        name = f"个人空间-{user_id}"
        ws = self.create_workspace(tenant_id, name, created_by=user_id, kind="personal", workspace_id=f"personal_{user_id}")
        self.upsert_member(tenant_id, ws["id"], user_id, "admin", source="system")
        return ws


_workspace_service: Optional[WorkspaceService] = None


def get_workspace_service() -> WorkspaceService:
    global _workspace_service
    if _workspace_service is None:
        _workspace_service = WorkspaceService()
    return _workspace_service


def roles_for_member(tenant_id: str, workspace_id: str, user_id: str) -> List[str]:
    try:
        return get_workspace_service().roles_for_member(tenant_id, workspace_id, user_id)
    except Exception:
        return []


def resolve_workspace_for_request(user, requested_workspace_id: str = "", *, permission: str = "task:create",
                                  tenant_id: str = "") -> Tuple[Optional[str], Optional[str]]:
    """解析新建任务/操作所属空间（阶段 3）：

    - 优先请求显式指定空间；否则用认证会话令牌里的当前空间；都没有 → 空（历史个人任务）。
    - 指定了空间时校验：空间存在且同租户 + 当前用户是 active 成员且有权限（admin 放行）。
    返回 (workspace_id, error_code)；error_code ∈ {None, workspace_not_found, tenant_denied, workspace_denied, permission_denied}。
    """
    tenant = tenant_id or str(getattr(user, "tenant_id", None) or "default")
    ws = (requested_workspace_id or "").strip() or str(getattr(user, "workspace_id", None) or "")
    if not ws:
        return "", None
    svc = get_workspace_service()
    space = svc.get(tenant, ws)
    if space is None:
        return None, "workspace_not_found"
    if str(space.get("tenant_id") or "default") != tenant and not bool(getattr(user, "is_admin", False)):
        return None, "tenant_denied"
    if bool(getattr(user, "is_admin", False)):
        return ws, None
    if not svc.is_member(tenant, ws, str(getattr(user, "user_id", "") or "")):
        return None, "workspace_denied"
    if permission and permission not in svc.permissions_for(tenant, ws, str(getattr(user, "user_id", "") or "")):
        return None, "permission_denied"
    return ws, None


def check_workspace_access(tenant_id: str, workspace_id: str, user_id: str, *, is_admin: bool = False,
                           permission: str = "") -> bool:
    """空间访问校验：admin 放行；未绑定空间（历史/个人任务）按所有者校验由调用方处理；
    已绑定空间要求当前成员关系 active 且具备所需权限。"""
    if is_admin or not workspace_id:
        return True
    svc = get_workspace_service()
    if not svc.is_member(tenant_id, workspace_id, user_id):
        return False
    if permission:
        return permission in svc.permissions_for(tenant_id, workspace_id, user_id, is_admin=is_admin)
    return True
