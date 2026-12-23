"""进度事件幂等投影：TS 上报事件 -> 业务库待投递记录 -> Redis SSE。

规则（方案 §3）：
- 事件携带任务 ID、稳定事件 ID、类型、按任务分配的顺序号（seq）。
- 按 event_id 去重；按 seq 拒绝倒退（旧进度不能覆盖终态 / 不能倒退）。
- 终态与待审批状态从持久化业务状态补报（Redis 不可用时保留待投递记录，恢复后补发）。
- 终态事件已投影后，后续非终态事件全部丢弃（避免旧进度覆盖终态）。
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from .store import WorkflowStore

logger = logging.getLogger(__name__)

TERMINAL_EVENT_TYPES = {"complete", "cancelled"}
# 应用事件类型 -> Redis SSE 事件名（保持现有 SSE 契约不变）
SSE_EVENT_NAME = {
    "progress": "progress",
    "outline_ready": "progress",
    "awaiting_approval": "progress",
    "outline_confirmed": "progress",
    "section_done": "progress",
    "complete": "complete",
    "cancelled": "cancelled",
    "error": "error",
    "heartbeat": "heartbeat",
}


def _is_terminal_event(event_type: str, payload: Dict[str, Any]) -> bool:
    if event_type in TERMINAL_EVENT_TYPES:
        return True
    if event_type == "error" and not (payload or {}).get("recoverable", False):
        return True
    return False


class EventProjector:
    """把 TS 上报事件投影到 Redis 事件流，保证幂等、顺序与补发。"""

    def __init__(self, store: Optional[WorkflowStore] = None, stream=None):
        self.store = store or WorkflowStore()
        self._stream = stream

    @property
    def stream(self):
        if self._stream is None:
            from services.queue_redis import RedisEventStream

            self._stream = RedisEventStream()
        return self._stream

    # ── 收件 ──

    def receive(self, task_id: str, event: Dict[str, Any]) -> Dict[str, Any]:
        """TS -> Python 事件入口：落库（幂等）并立即尝试投影。"""
        event_id = str(event.get("event_id") or event.get("id") or "")
        event_type = str(event.get("type") or event.get("event") or "progress")
        seq = int(event.get("seq") or 0)
        payload = dict(event.get("data") or {})
        event_ts = str(event.get("ts") or event.get("_ts") or "")
        if not event_id:
            event_id = f"{task_id}:{event_type}:{seq}"
        inserted = self.store.ingest_event(task_id, event_id, event_type, seq, payload, event_ts)
        delivered = self.flush(task_id)
        return {"accepted": True, "duplicate": not inserted, "delivered": delivered}

    # ── 投影 ──

    def _should_skip(self, task_id: str, item: Dict[str, Any]) -> str:
        event_id = item["event_id"]
        if self.store.is_applied(task_id, event_id):
            return "duplicate"
        event_type = item["event_type"]
        seq = int(item.get("seq") or 0)
        max_seq = self.store.max_applied_seq(task_id)
        if seq and seq <= max_seq:
            return "stale_seq"
        terminal = self.store.get_settlement(task_id)
        if terminal and not _is_terminal_event(event_type, item.get("payload") or {}):
            return "after_terminal"
        # 已投影过终态事件（结算记录可能尚未由 terminal handler 写入）：后续旧进度一律丢弃
        last = self.store.last_applied_event(task_id)
        if last and _is_terminal_event(last.get("event_type") or "", {}) and not _is_terminal_event(event_type, item.get("payload") or {}):
            return "after_terminal"
        return ""

    def flush(self, task_id: Optional[str] = None, limit: int = 100) -> int:
        """把待投递事件按 seq 投影到 Redis；Redis 不可用时保留 pending 待补发。返回本次投递数。"""
        delivered = 0
        for item in self.store.pending_events(task_id=task_id, limit=limit):
            tid = item["task_id"]
            reason = self._should_skip(tid, item)
            if reason:
                # 重复 / 过期序号的待投递记录直接标记为已投递（跳过），保持队列收敛
                self.store.mark_event_delivered(item["id"])
                continue
            payload = dict(item.get("payload") or {})
            seq = int(item.get("seq") or 0)
            # 统一事件负载：保留 seq/event_id，供前端去重与排序
            data = {**payload, "seq": seq, "event_id": item["event_id"], "event_type": item["event_type"]}
            sse_event = SSE_EVENT_NAME.get(item["event_type"], "progress")
            try:
                self.stream.publish(tid, sse_event, data, event_id=item["event_id"])
            except Exception as exc:
                self.store.mark_event_failed(item["id"], str(exc))
                logger.warning("事件投影失败，保留待补发 task=%s event=%s: %s", tid, item["event_id"], exc)
                # Redis 不可用：后续事件不阻塞，保留 pending
                break
            self.store.mark_event_delivered(item["id"])
            self.store.mark_applied(tid, item["event_id"], seq, item["event_type"])
            delivered += 1
            if _is_terminal_event(item["event_type"], payload):
                self._try_update_map_terminal(tid, item["event_type"])
            elif item["event_type"] == "awaiting_approval":
                self._try_update_map_awaiting(tid, payload)
            elif item["event_type"] == "outline_confirmed":
                self._try_update_map_confirmed(tid, payload)
        return delivered

    def _try_update_map_awaiting(self, task_id: str, payload: Dict[str, Any]) -> None:
        """投影 awaiting_approval 时同步待审批轮次（工作台刷新/审批待办无需等待对账周期）。"""
        try:
            round_no = int(payload.get("round") or 0)
            if round_no > 0:
                self.store.update_map(task_id, status="interrupted", pending_approval_round=round_no)
        except Exception:
            logger.debug("同步待审批轮次失败 task=%s", task_id, exc_info=True)

    def _try_update_map_confirmed(self, task_id: str, payload: Dict[str, Any]) -> None:
        try:
            round_no = int(payload.get("round") or 0)
            fields: Dict[str, Any] = {"status": "running"}
            if round_no > 0:
                fields["approval_round"] = round_no
                # 当前待审批轮次已确认：清零，避免工作台仍显示待审批
                fields["pending_approval_round"] = 0
            self.store.update_map(task_id, **fields)
        except Exception:
            logger.debug("同步大纲确认状态失败 task=%s", task_id, exc_info=True)

    def flush_all(self, limit: int = 500) -> int:
        """Worker 周期补发：所有任务的全部待投递事件。"""
        return self.flush(task_id=None, limit=limit)

    def _try_update_map_terminal(self, task_id: str, event_type: str) -> None:
        try:
            status = "completed" if event_type == "complete" else ("cancelled" if event_type == "cancelled" else ("failed" if event_type == "error" else None))
            if status:
                self.store.update_map(task_id, status=status)
        except Exception:
            logger.debug("更新映射状态失败 task=%s", task_id, exc_info=True)

    # ── 状态补报（§3：终态和待审批状态从持久化业务状态补报）──

    def report_from_state(self, task_id: str, status: str, event_id: str, payload: Dict[str, Any],
                          event_type: Optional[str] = None, seq: Optional[int] = None) -> bool:
        """从业务状态补报事件（如终态/待审批）；已存在同 event_id 则不重复。"""
        if event_type is None:
            event_type = {
                "completed": "complete",
                "cancelled": "cancelled",
                "failed": "error",
                "interrupted": "awaiting_approval",
                "running": "progress",
                "queued": "progress",
            }.get(status, "progress")
        next_seq = seq if seq is not None else (self.store.max_applied_seq(task_id) + 1)
        inserted = self.store.ingest_event(task_id, event_id, event_type, next_seq, payload)
        self.flush(task_id)
        return inserted

    def task_snapshot(self, task_id: str) -> Dict[str, Any]:
        """SSE 游标过期/缺口时返回业务状态快照 + 游标（事件序列）。"""
        mapping = self.store.get_map(task_id)
        events = self.store.task_events(task_id)
        last_seq = max((int(e.get("seq") or 0) for e in events), default=0)
        return {
            "task_id": task_id,
            "workflow": mapping,
            "last_seq": last_seq,
            "events": [
                {
                    "event_id": e["event_id"],
                    "type": e["event_type"],
                    "seq": int(e.get("seq") or 0),
                    "data": e.get("payload") or {},
                    "ts": e.get("event_ts"),
                    "status": e.get("status"),
                }
                for e in events
            ],
        }


def get_projector(stream=None) -> EventProjector:
    return EventProjector(stream=stream)
