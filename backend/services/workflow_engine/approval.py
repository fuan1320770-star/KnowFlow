"""审批（大纲确认）与取消的转发：Web / 飞书恢复入口按任务映射分派（方案 §2 第 4 条）。

- Temporal 路径：用审批轮次（round）+ 请求 ID（request_id）去重，以当前待审批版本为准；
  先持久化审批请求（含当时空间/成员/轮次），再可靠投递 Signal（TS 侧按同一 round/request_id 去重）。
- 旧任务（无映射或 engine=python）：返回 `handled=False`，调用方走原 Worker 恢复通道。
- 取消：请求 Temporal 取消并等待确认；确认后写唯一业务终态（由 terminal handler 结算）。
"""
from __future__ import annotations

import logging
import time
from typing import Any, Dict, Optional, Tuple

from .client import WorkflowClientError, WorkflowTsClient
from .store import WorkflowStore
from .terminal import TerminalHandler

logger = logging.getLogger(__name__)


class ApprovalHandler:
    def __init__(self, store: Optional[WorkflowStore] = None, client: Optional[WorkflowTsClient] = None,
                 terminal: Optional[TerminalHandler] = None):
        self.store = store or WorkflowStore()
        self.client = client or WorkflowTsClient()
        self.terminal = terminal or TerminalHandler(store=self.store)

    def is_temporal_task(self, task_id: str) -> bool:
        mapping = self.store.get_map(task_id)
        return bool(mapping and (mapping.get("engine") or "") == "temporal")

    def submit_approval(
        self,
        task_id: str,
        action: str,
        outline: Optional[Dict[str, Any]] = None,
        *,
        request_id: str = "",
        actor: str = "",
        round_no: Optional[int] = None,
        tenant_id: str = "",
        is_admin: bool = False,
    ) -> Tuple[int, Dict[str, Any]]:
        """转发审批；返回 (http_status, body)。

        - 重复的 (task_id, round, request_id) 不重复投递（幂等 200）。
        - 已投递但重复请求同一 round 的不同 request_id：以当前待审批版本为准，拒绝旧轮次（409）。
        """
        mapping = self.store.get_map(task_id)
        if not mapping or (mapping.get("engine") or "") != "temporal":
            return 404, {"success": False, "error": "任务不在 Temporal 引擎上"}

        # 多租户/空间权限复核（审批期间调岗、离职、移出空间或撤权 → 立即拒绝）
        # 仅在任务绑定空间时强制空间成员校验；未绑定空间的历史/个人任务沿用路由层所有者校验
        if (actor or tenant_id) and str(mapping.get("workspace_id") or ""):
            ok, code, _ = self._check_access(task_id, actor=actor, tenant_id=tenant_id, permission="task:approve", is_admin=is_admin)
            if not ok:
                return 403, {"success": False, "error": "无权审批该任务（空间成员关系或权限已变更）", "code": code or "permission_denied"}

        current_round = int(mapping.get("pending_approval_round") or 0)
        target_round = int(round_no if round_no is not None else current_round)
        if current_round and target_round and target_round != current_round:
            return 409, {"success": False, "error": "审批轮次已变化，请刷新后基于当前待审批版本操作", "current_round": current_round}
        if target_round <= 0 and int(mapping.get("approval_round") or 0) > 0:
            return 409, {"success": False, "error": "当前没有待审批的大纲"}

        rid = str(request_id or f"req-{int(time.time() * 1000)}")
        inserted = self.store.register_approval(task_id, target_round, rid, action, actor)
        if not inserted:
            existing = self.store.get_approval(task_id, target_round, rid)
            return 200, {
                "success": True, "duplicate": True, "delivered": bool(existing and existing.get("delivered")),
                "round": target_round, "request_id": rid, "message": "审批请求已处理（幂等）",
            }

        workflow_id = mapping["workflow_id"]
        try:
            self.client.signal_approval(workflow_id, {
                "task_id": task_id,
                "round": target_round,
                "request_id": rid,
                "action": action,
                "outline": outline or {},
                "actor": actor,
            })
        except WorkflowClientError as exc:
            # 请求已持久化；Signal 未确认投递时保留 delivered=0 供对账/重试补投
            logger.warning("审批 Signal 投递失败 task=%s workflow=%s: %s", task_id, workflow_id, exc)
            return 503, {"success": False, "error": "审批请求已记录，但工作流服务暂不可用，请稍后重试", "retryable": True, "request_id": rid}

        self.store.mark_approval_delivered(task_id, target_round, rid)
        if action in ("accept", "edit"):
            self.store.update_map(task_id, approval_round=target_round, status="running", current_step="writer")
        return 202, {"success": True, "duplicate": False, "delivered": True, "round": target_round, "request_id": rid, "message": "审批已提交"}

    def retry_undelivered(self, limit: int = 50) -> int:
        """对账：已持久化但未确认投递的审批请求补投 Signal。"""
        from services.db.connection import connection_scope

        with connection_scope() as conn:
            rows = conn.execute(
                "SELECT * FROM workflow_approval_requests WHERE delivered = 0 ORDER BY created_at ASC LIMIT ?",
                (limit,),
            ).fetchall()
        resent = 0
        for row in rows:
            data = dict(row)
            mapping = self.store.get_map(data["task_id"])
            if not mapping:
                continue
            try:
                # 仅重放最近一轮的待投递审批
                if int(data.get("round") or 0) and int(mapping.get("pending_approval_round") or 0) not in (0, int(data["round"])):
                    continue
                self.client.signal_approval(mapping["workflow_id"], {
                    "task_id": data["task_id"],
                    "round": int(data.get("round") or 0),
                    "request_id": data["request_id"],
                    "action": data.get("action") or "accept",
                })
                self.store.mark_approval_delivered(data["task_id"], int(data.get("round") or 0), data["request_id"])
                resent += 1
            except Exception as exc:
                logger.debug("补投审批 Signal 失败 task=%s: %s", data.get("task_id"), exc)
        return resent

    def cancel(self, task_id: str, *, request_id: str = "", wait_seconds: float = 5.0,
               actor: str = "", tenant_id: str = "", is_admin: bool = False) -> Tuple[int, Dict[str, Any]]:
        """请求 Temporal 取消并等待确认；确认后写唯一业务终态。"""
        mapping = self.store.get_map(task_id)
        if not mapping or (mapping.get("engine") or "") != "temporal":
            return 404, {"success": False, "error": "任务不在 Temporal 引擎上"}
        if (actor or tenant_id) and str(mapping.get("workspace_id") or ""):
            ok, code, _ = self._check_access(task_id, actor=actor, tenant_id=tenant_id, permission="task:cancel", is_admin=is_admin)
            if not ok:
                return 403, {"success": False, "error": "无权取消该任务（空间成员关系或权限已变更）", "code": code or "permission_denied"}
        if mapping.get("status") in ("completed", "failed", "cancelled"):
            return 400, {"success": False, "error": f"任务已处于终态: {mapping['status']}"}

        workflow_id = mapping["workflow_id"]
        rid = request_id or f"cancel-{int(time.time() * 1000)}"
        try:
            resp = self.client.cancel_workflow(workflow_id, {"task_id": task_id, "request_id": rid})
        except WorkflowClientError as exc:
            # 取消请求未知结果：先查询再决定
            try:
                state = self.client.describe_workflow(workflow_id)
            except Exception:
                return 503, {"success": False, "error": "取消请求暂不可达，稍后重试", "retryable": True}
            remote = (state.get("status") or state.get("workflow_status") or "").lower()
            if remote in ("cancelled", "canceled"):
                self._settle_cancelled(task_id, "取消确认（查询）")
                return 200, {"success": True, "message": "任务已取消", "task_id": task_id}
            if remote in ("completed", "failed"):
                return 409, {"success": False, "error": f"任务已进入终态: {remote}"}
            return 503, {"success": False, "error": str(exc), "retryable": True}

        if resp.get("cancelled") or resp.get("status") == "cancelled":
            self._settle_cancelled(task_id, "取消确认")
            return 200, {"success": True, "message": "任务已取消", "task_id": task_id}

        # 请求已接收但尚未确认：轮询等待（短轮询，避免阻塞 API 线程过久）
        deadline = time.time() + max(0.0, wait_seconds)
        status = ""
        while time.time() < deadline:
            try:
                state = self.client.describe_workflow(workflow_id)
                status = (state.get("status") or state.get("workflow_status") or "").lower()
            except Exception:
                break
            if status in ("cancelled", "canceled"):
                self._settle_cancelled(task_id, "取消确认（轮询）")
                return 200, {"success": True, "message": "任务已取消", "task_id": task_id}
            if status in ("completed", "failed"):
                return 409, {"success": False, "error": f"任务已进入终态: {status}"}
            time.sleep(0.2)
        return 202, {"success": True, "pending": True, "message": "取消请求已提交，等待工作流确认后回写终态", "task_id": task_id}

    @staticmethod
    def _check_access(task_id: str, *, actor: str, tenant_id: str, permission: str, is_admin: bool = False):
        from .compat import check_task_access

        return check_task_access(task_id, caller_tenant_id=tenant_id, caller_user_id=actor, permission=permission, is_admin=is_admin)

    def _settle_cancelled(self, task_id: str, detail: str) -> None:
        self.terminal.settle(
            task_id, "cancelled", detail=detail, stage="cancelled", progress=None, source="cancel",
        )
        try:
            from .events import get_projector

            get_projector().report_from_state(
                task_id, "cancelled", f"{task_id}:cancel:{int(time.time() * 1000)}",
                {"stage": "cancelled", "message": detail},
            )
        except Exception:
            logger.debug("取消事件补报失败 task=%s", task_id, exc_info=True)


def get_approval_handler() -> ApprovalHandler:
    return ApprovalHandler()
