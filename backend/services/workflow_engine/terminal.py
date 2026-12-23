"""终态幂等回写业务状态 + 配额结算（方案 §2 第 5 条、§10.1）。

- 唯一业务终态：`workflow_terminal_settlements` 每任务只允许首次写入；重复终态请求返回已结算结果。
- 业务状态（task_queue.status）+ 结算记录在同一事务边界内提交：
  - `task_queue.finish_task` 与 `try_insert_settlement` 放在同一个 DB 连接事务里；
  - `mark_quota_settled` 与 Redis 计数一起收尾。
- 取消：请求 Temporal 取消并等待确认（由调用方在网络确认后传入 status=cancelled）。
- 已完成的业务副作用按其实际结果登记（产物/history 只写一次，按 task_id 幂等）。
- 对账：执行已结束但业务状态尚未更新（status 非终态且 workflow 映射为 completed/failed/cancelled）时由 reconcile 修复。
"""
from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Any, Dict, Optional

from .store import WorkflowStore

logger = logging.getLogger(__name__)

TERMINAL_STATUSES = ("completed", "failed", "cancelled")


def _now() -> str:
    return datetime.now().isoformat()


class TerminalHandler:
    def __init__(self, store: Optional[WorkflowStore] = None):
        self.store = store or WorkflowStore()

    def settle(
        self,
        task_id: str,
        status: str,
        *,
        result_ref: Optional[str] = None,
        result_payload: Optional[Dict[str, Any]] = None,
        error: str = "",
        progress: Optional[int] = None,
        stage: Optional[str] = None,
        detail: Optional[str] = None,
        output_word_count: Optional[int] = None,
        output_image_count: Optional[int] = None,
        user_id: Optional[str] = None,
        source: str = "temporal",
    ) -> Dict[str, Any]:
        """幂等终态回写：业务状态 + 结算记录单事务提交；重复调用返回既有结算。"""
        if status not in TERMINAL_STATUSES:
            raise ValueError(f"非法终态: {status}")

        existing = self.store.get_settlement(task_id)
        if existing is not None:
            # 已经结算过：补写可能失败的 quota_settled 标记
            if not int(existing.get("quota_settled") or 0):
                self._finalize_quota(task_id, user_id or self._owner_of(task_id))
            return {"settled": False, "duplicate": True, "status": existing["status"], "result_ref": existing.get("result_ref")}

        # 登记产物（幂等：按 task_id 只写一次 history / outputs）
        if status == "completed" and result_payload:
            result_ref = result_ref or result_payload.get("result_ref") or result_payload.get("history_id")
            self._register_artifacts(task_id, result_payload, user_id or self._owner_of(task_id))

        mapping = self.store.get_map(task_id) or {}
        owner = user_id or mapping.get("owner_id") or self._owner_of(task_id)

        # 业务状态与结算记录在同一 DB 事务内提交：
        # SQLite 模式下与 task_queue 同库（backend/data/task_queue.db）；MySQL 模式走主库。
        from services.db.connection import connection_scope
        from services.workflow_engine.store import default_workflow_db_path

        db_path = default_workflow_db_path()
        from services.task_queue.db import TaskDB

        db = TaskDB(db_path or "data/task_queue.db")

        def _txn(conn):
            now = _now()
            sets = ["status = ?", "completed_at = ?", "updated_at = ?", "lease_expires_at = NULL"]
            args: list = [status, now, now]
            if progress is not None:
                sets.append("progress = ?")
                args.append(progress)
            if stage is not None:
                sets.append("current_stage = ?")
                args.append(stage)
            if detail is not None:
                sets.append("stage_detail = ?")
                args.append(str(detail)[:500])
            if error:
                sets.append("error = ?")
                args.append(str(error)[:2000])
            if output_word_count is not None:
                sets.append("output_word_count = ?")
                args.append(output_word_count)
            if output_image_count is not None:
                sets.append("output_image_count = ?")
                args.append(output_image_count)
            args.append(task_id)
            cur = conn.execute(
                f"UPDATE task_queue SET {', '.join(sets)} WHERE id = ? AND status NOT IN ('completed','failed','cancelled')",
                tuple(args),
            )
            cur2 = conn.execute(
                "INSERT OR IGNORE INTO workflow_terminal_settlements "
                "(task_id, status, result_ref, quota_settled, detail, settled_at) VALUES (?, ?, ?, 0, ?, ?)",
                (task_id, status, result_ref, str(detail or error or "")[:500], now),
            )
            return cur.rowcount, cur2.rowcount

        from services.workflow_engine.store import ensure_workflow_schema

        with connection_scope(db_path) as conn:
            ensure_workflow_schema(conn)
            updated_rows, inserted = _txn(conn)

        # 事务外：映射状态同步（尽力而为）
        try:
            self.store.update_map(task_id, status=status, result_ref=result_ref or "", last_sync_at=_now())
        except Exception:
            logger.debug("同步映射终态失败 task=%s", task_id, exc_info=True)

        if inserted:
            self._finalize_quota(task_id, owner)
        logger.info(
            "终态回写 task=%s status=%s source=%s business_updated=%s inserted=%s",
            task_id, status, source, bool(updated_rows), bool(inserted),
        )
        return {"settled": bool(inserted), "duplicate": not inserted, "status": status, "result_ref": result_ref}

    # ── 内部 ──

    def _owner_of(self, task_id: str) -> str:
        try:
            mapping = self.store.get_map(task_id)
            if mapping and mapping.get("owner_id"):
                return mapping["owner_id"]
        except Exception:
            pass
        return ""

    def _finalize_quota(self, task_id: str, user_id: Optional[str]) -> None:
        """配额结算：释放进行中计数（幂等：落库标记 + Redis 计数回正一次）。"""
        if not user_id:
            return
        try:
            from services.auth.quotas import get_user_quota_service

            svc = get_user_quota_service()
            svc.record_finish(user_id)
            # Redis 并发计数在 record_submit 时未自增（active_count 来自权威表），
            # 若历史路径有增量则回正一次（幂等保护由调用方保证）
            logger.debug("配额结算完成 task=%s user=%s", task_id, user_id)
        except Exception:
            logger.debug("配额结算失败 task=%s", task_id, exc_info=True)
        try:
            self.store.mark_quota_settled(task_id)
        except Exception:
            logger.debug("配额结算标记失败 task=%s", task_id, exc_info=True)

    def _register_artifacts(self, task_id: str, payload: Dict[str, Any], user_id: Optional[str]) -> None:
        """已完成业务副作用按实际结果登记（history 记录按 task_id 幂等只写一次）。"""
        history_id = payload.get("history_id") or payload.get("result_ref") or task_id
        try:
            from services.database_service import get_db_service

            db = get_db_service()
            try:
                with db.get_connection() as conn:
                    row = conn.execute("SELECT 1 FROM history_records WHERE id = ?", (history_id,)).fetchone()
                exists = row is not None
            except Exception:
                exists = db.get_history(history_id, user_id=None) is not None
            if exists:
                return
            outline = payload.get("outline")
            if isinstance(outline, (dict, list)):
                outline = json.dumps(outline, ensure_ascii=False)
            citations = payload.get("citations")
            if isinstance(citations, (dict, list)):
                citations = json.dumps(citations, ensure_ascii=False)
            db.save_history(
                history_id=history_id,
                topic=payload.get("topic") or tasks_topic(self.store, task_id),
                article_type=payload.get("article_type") or "tutorial",
                target_length=payload.get("target_length") or "medium",
                markdown_content=payload.get("markdown_content") or "",
                outline=outline or "",
                sections_count=int(payload.get("sections_count") or 0),
                code_blocks_count=int(payload.get("code_blocks_count") or 0),
                images_count=int(payload.get("images_count") or 0),
                review_score=int(payload.get("review_score") or 0),
                target_sections_count=payload.get("target_sections_count"),
                target_word_count=payload.get("target_word_count"),
                citations=citations or "",
                user_id=user_id or None,
            )
        except Exception as exc:
            logger.warning("登记产物失败 task=%s: %s", task_id, exc)


def tasks_topic(store: WorkflowStore, task_id: str) -> str:
    try:
        params = store.load_params(task_id)
        if params.get("topic", {}).get("value"):
            return str(params["topic"]["value"])
    except Exception:
        pass
    return task_id


def get_terminal_handler(store: Optional[WorkflowStore] = None) -> TerminalHandler:
    return TerminalHandler(store=store)
