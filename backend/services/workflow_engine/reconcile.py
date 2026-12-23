"""对账（方案 §2 第 5 条、§10.1）：修复执行已结束但业务状态尚未更新（或终态未写）的任务。

三种窗口（§10.1）：
1. 数据库提交后入队失败：task_queue 为 queued 但映射为 submitted 且长时间未启动 → 重新交接（按同一 workflow_id）；
2. Temporal 启动成功但回执丢失：映射状态 submitted，TS 侧已有 Workflow → 同步状态；
3. 终态回写失败：TS 侧执行已结束（completed/failed/cancelled）而业务状态非终态 → 用 terminal handler 幂等结算。

另：审批 Signal 已持久化未投递 → 补投（approval.retry_undelivered）；待投递事件 → 补发（events.flush）。

由 Worker 周期运行（`WORKFLOW_RECONCILE_INTERVAL_SECONDS`，默认 60s；WORKFLOW_RECONCILE_ENABLED=true 时启用）。
"""
from __future__ import annotations

import logging
import os
from typing import Any, Dict, Optional

from .approval import ApprovalHandler
from .client import WorkflowClientError, WorkflowTsClient
from .events import EventProjector
from .store import WorkflowStore
from .terminal import TerminalHandler

logger = logging.getLogger(__name__)

_STATUS_TO_LOCAL = {
    "completed": "completed",
    "failed": "failed",
    "canceled": "cancelled",
    "cancelled": "cancelled",
    "terminated": "failed",
    "timedout": "failed",
}


class Reconciler:
    def __init__(self, store: Optional[WorkflowStore] = None, client: Optional[WorkflowTsClient] = None,
                 projectors: Optional[EventProjector] = None, terminal: Optional[TerminalHandler] = None,
                 approval: Optional[ApprovalHandler] = None):
        self.store = store or WorkflowStore()
        self.client = client or WorkflowTsClient()
        self.projector = projectors or EventProjector(store=self.store)
        self.terminal = terminal or TerminalHandler(store=self.store)
        self.approval = approval or ApprovalHandler(store=self.store, client=self.client, terminal=self.terminal)

    def run_once(self) -> Dict[str, Any]:
        stats = {"checked": 0, "settled": 0, "synced": 0, "approvals_resent": 0, "events_flushed": 0, "errors": 0}
        # 1) 待投递事件补发
        try:
            stats["events_flushed"] = self.projector.flush_all(limit=200)
        except Exception:
            stats["errors"] += 1
            logger.debug("对账：事件补发失败", exc_info=True)
        # 2) 审批 Signal 补投
        try:
            stats["approvals_resent"] = self.approval.retry_undelivered(limit=20)
        except Exception:
            stats["errors"] += 1
        # 3) Temporal 任务状态对账
        maps = self.store.list_maps(statuses=["submitted", "running", "interrupted", "waiting_approval"], limit=100)
        for mapping in maps:
            stats["checked"] += 1
            task_id = mapping["task_id"]
            workflow_id = mapping.get("workflow_id")
            if not workflow_id:
                continue
            try:
                info = self.client.describe_workflow(workflow_id)
            except Exception as exc:
                stats["errors"] += 1
                logger.debug("对账查询失败 task=%s: %s", task_id, exc)
                continue
            if not info:
                continue
            remote = str(info.get("status") or "").lower()
            local = _STATUS_TO_LOCAL.get(remote)
            if local is None:
                # 仍在运行：同步待审批轮次
                pending_round = int(info.get("pending_approval_round") or 0)
                if pending_round and pending_round != int(mapping.get("pending_approval_round") or 0):
                    self.store.update_map(task_id, pending_approval_round=pending_round)
                    stats["synced"] += 1
                continue
            # Temporal 已结束：幂等结算终态（唯一业务终态；已完成副作用按实际结果登记）
            outcome = self.terminal.settle(
                task_id,
                local,
                result_ref=(info.get("result_ref") or None),
                detail="对账修复终态",
                source="reconcile",
            )
            if outcome.get("settled"):
                stats["settled"] += 1
                try:
                    self.projector.report_from_state(
                        task_id, local, f"{task_id}:reconcile:{local}",
                        {"stage": "reconcile", "status": local, "message": "对账补齐终态"},
                    )
                except Exception:
                    pass
            elif not int((self.store.get_settlement(task_id) or {}).get("quota_settled") or 0):
                self.terminal.settle(task_id, local, detail="对账补结算", source="reconcile")
        return stats

    def reconcile_task(self, task_id: str) -> Dict[str, Any]:
        """单任务对账（运维入口/测试用）。"""
        mapping = self.store.get_map(task_id)
        if not mapping:
            return {"found": False}
        info = None
        try:
            info = self.client.describe_workflow(mapping["workflow_id"])
        except WorkflowClientError:
            pass
        if not info:
            return {"found": True, "remote": None}
        remote = str(info.get("status") or "").lower()
        local = _STATUS_TO_LOCAL.get(remote)
        if local:
            return self.terminal.settle(task_id, local, result_ref=info.get("result_ref") or None, detail="对账修复", source="reconcile")
        pending_round = int(info.get("pending_approval_round") or 0)
        if pending_round:
            self.store.update_map(task_id, pending_approval_round=pending_round)
        return {"found": True, "remote": remote, "pending_approval_round": pending_round}


def reconcile_enabled() -> bool:
    return os.getenv("WORKFLOW_RECONCILE_ENABLED", "true").lower() != "false"
