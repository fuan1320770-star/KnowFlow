"""Enterprise workflow persistence and state transitions."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
from threading import RLock
from typing import Any
from uuid import uuid4
import json
import logging
import os

logger = logging.getLogger(__name__)


TEMPLATES = [
    {
        "id": "knowledge_qa",
        "name": "Knowledge Q&A",
        "display_name": "知识问答",
        "description": "基于授权资料直接回答业务问题，输出结论与可追溯的依据。",
        "steps": ["intake", "retrieve", "answer", "human_review"],
        "generation_step": "answer",
        "review_required": True,
        "required_sections": ["结论", "依据"],
        "prompt": (
            "你是企业知识助手，负责回答员工或客户提出的业务问题。\n"
            "只能依据下方提供的授权资料作答，不得编造资料中没有的信息；资料不足时明确说明「授权资料不足以回答」。\n\n"
            "回答要求：\n"
            "1. 先用 1-3 句话给出直接结论；\n"
            "2. 再分条列出依据，每条依据后标注来源 [document_id:chunk_id]；\n"
            "3. 如资料之间存在冲突，指出冲突并说明采信哪一条。\n\n"
            "输出 Markdown，包含以下二级标题：\n"
            "## 结论\n## 依据\n"
        ),
    },
    {
        "id": "solution_proposal",
        "name": "Solution Proposal",
        "display_name": "方案提案",
        "description": "把客户或业务请求整理成一份待审核的方案提案，包含背景、方案、实施计划与风险。",
        "steps": ["intake", "retrieve", "draft", "quality_check", "human_review"],
        "generation_step": "draft",
        "review_required": True,
        "required_sections": ["背景", "方案", "实施", "风险"],
        "prompt": (
            "你是企业解决方案顾问。请把客户或业务请求整理成一份可供人工审核的方案提案。\n"
            "只能引用下方授权资料中的事实，引用处保留 [document_id:chunk_id]；资料不足的部分用「待确认」标注，不要编造。\n\n"
            "输出 Markdown，必须包含以下二级标题：\n"
            "## 背景与需求\n## 方案设计\n## 实施计划\n## 风险与应对\n## 参考依据\n"
        ),
    },
    {
        "id": "document_review",
        "name": "Document Review",
        "display_name": "文档审查",
        "description": "对审查对象做合规与质量审查，记录发现的问题、风险与修改建议。",
        "steps": ["intake", "retrieve", "analyze", "quality_check", "human_review"],
        "generation_step": "analyze",
        "review_required": True,
        "required_sections": ["审查范围", "关键发现", "风险", "修改建议"],
        "prompt": (
            "你是企业文档审查员。请对审查对象进行合规与质量审查，记录发现并给出修改建议。\n"
            "审查结论必须可追溯：每一条发现都要标注严重级别（高/中/低）与来源 [document_id:chunk_id]；"
            "不得编造资料中没有的问题。\n\n"
            "输出 Markdown，必须包含以下二级标题：\n"
            "## 审查范围\n## 关键发现\n## 风险\n## 修改建议\n"
        ),
    },
]


def get_template(template_id: str) -> dict[str, Any] | None:
    return next((item for item in TEMPLATES if item["id"] == template_id), None)


def list_template_summaries() -> list[dict[str, Any]]:
    """对外暴露的模板信息（不含完整提示词正文）。"""
    keys = ("id", "name", "display_name", "description", "steps", "review_required", "generation_step")
    return [{key: deepcopy(item[key]) for key in keys if key in item} for item in TEMPLATES]


class EnterpriseWorkflowStore:
    """Development fallback store with the same contract as PostgreSQL."""

    def __init__(self) -> None:
        self._runs: dict[str, dict[str, Any]] = {}
        self._lock = RLock()

    def list_templates(self) -> list[dict[str, Any]]:
        return list_template_summaries()

    def create_run(
        self,
        template_id: str,
        name: str,
        input_data: dict[str, Any],
        created_by: str,
        *,
        tenant_id: str = "default",
        workspace_id: str = "",
        engine: str = "python",
    ) -> dict[str, Any]:
        template = get_template(template_id)
        if not template:
            raise ValueError("unknown workflow template")
        now = _now()
        run_id = f"wf_{uuid4().hex[:12]}"
        temporal = (engine or "python") == "temporal"
        steps = [
            {"name": step, "status": ("pending" if temporal else ("pending" if index else "completed"))}
            for index, step in enumerate(template["steps"])
        ]
        run = {
            "id": run_id,
            "template_id": template_id,
            "template_name": template["name"],
            "name": name.strip() or template["name"],
            "input": input_data,
            "created_by": created_by or "anonymous",
            "status": "queued" if temporal else "pending_review",
            "current_step": "intake" if temporal else "human_review",
            "progress": 0 if temporal else 80,
            "created_at": now,
            "updated_at": now,
            "steps": steps,
            "approval": None,
            "events": [{"type": "created", "at": now, "actor": created_by or "anonymous"}],
            "engine": "temporal" if temporal else "python",
            "workflow_id": f"enterprise-{run_id}" if temporal else "",
            "tenant_id": tenant_id or "default",
            "workspace_id": workspace_id or "",
            "pending_approval_round": 0,
            "approval_round": 0,
            "revision_round": 0,
            "last_request_id": "",
        }
        with self._lock:
            self._runs[run_id] = run
            return deepcopy(run)

    def list_runs(self, principal: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        with self._lock:
            return sorted(
                (deepcopy(run) for run in self._runs.values() if _can_access(run, principal)),
                key=lambda run: run["updated_at"],
                reverse=True,
            )

    def get_run(self, run_id: str, principal: dict[str, Any] | None = None) -> dict[str, Any] | None:
        with self._lock:
            run = self._runs.get(run_id)
            return deepcopy(run) if run and _can_access(run, principal) else None

    def approve(self, run_id: str, action: str, comment: str, actor: str) -> dict[str, Any]:
        if action not in {"approve", "revise", "reject"}:
            raise ValueError("action must be approve, revise, or reject")
        with self._lock:
            run = self._runs.get(run_id)
            if not run:
                raise KeyError("workflow run not found")
            if run["status"] != "pending_review":
                raise ValueError("workflow run is not awaiting review")
            now = _now()
            run["approval"] = {"action": action, "comment": comment, "actor": actor or "anonymous", "at": now}
            run["events"].append({"type": action, "at": now, "actor": actor or "anonymous", "comment": comment})
            run["updated_at"] = now
            if action == "approve":
                run["status"] = "completed"
                run["current_step"] = "completed"
                run["progress"] = 100
                run["steps"][-1]["status"] = "completed"
            elif action == "reject":
                run["status"] = "rejected"
                run["current_step"] = "human_review"
                run["progress"] = 80
            else:
                # 返工：按模板的生成步骤重新进入生成阶段（answer / draft / analyze）
                generation_step = (get_template(run.get("template_id") or "") or {}).get("generation_step") or "draft"
                run["status"] = "running"
                run["current_step"] = generation_step
                run["progress"] = 60
                run["input"] = {**(run.get("input") or {})}
                quality = run["input"].pop("quality_check", None)
                if isinstance(quality, dict) and quality.get("issues"):
                    run["input"]["quality_issues"] = [str(item) for item in quality["issues"]]
                for step in run["steps"]:
                    if step["name"] == generation_step:
                        step["status"] = "running"
                    elif step["name"] == "human_review":
                        step["status"] = "pending"
                    elif step["name"] not in ("intake", "retrieve"):
                        step["status"] = "pending"
            return deepcopy(run)

    def cancel(self, run_id: str, actor: str) -> dict[str, Any]:
        with self._lock:
            run = self._runs.get(run_id)
            if not run:
                raise KeyError("workflow run not found")
            if run["status"] in {"completed", "rejected", "cancelled"}:
                raise ValueError("workflow run cannot be cancelled")
            now = _now()
            run["status"] = "cancelled"
            run["current_step"] = "cancelled"
            run["updated_at"] = now
            run["events"].append({"type": "cancelled", "at": now, "actor": actor or "anonymous"})
            return deepcopy(run)

    def clear(self) -> None:
        with self._lock:
            self._runs.clear()

    def update_execution(self, run_id: str, **changes: Any) -> dict[str, Any]:
        with self._lock:
            run = self._runs.get(run_id)
            if not run:
                raise KeyError("workflow run not found")
            run.update(changes, updated_at=_now())
            return deepcopy(run)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


workflow_store = EnterpriseWorkflowStore()


def _can_access(run: dict[str, Any], principal: dict[str, Any] | None) -> bool:
    """Apply a small RBAC/department filter before data reaches a retriever or UI."""
    principal = principal or {"id": "anonymous", "roles": [], "department": ""}
    if "admin" in principal.get("roles", []):
        return True
    if run.get("created_by") == principal.get("id"):
        return True
    department = run.get("input", {}).get("department")
    return not department or department == principal.get("department")


ENTERPRISE_WORKFLOW_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS enterprise_workflow_runs (
    id TEXT PRIMARY KEY,
    template_id TEXT NOT NULL,
    template_name TEXT NOT NULL,
    name TEXT NOT NULL,
    input TEXT NOT NULL DEFAULT '{}',
    created_by TEXT NOT NULL,
    status TEXT NOT NULL,
    current_step TEXT NOT NULL,
    progress INTEGER NOT NULL DEFAULT 0,
    steps TEXT NOT NULL DEFAULT '[]',
    approval TEXT,
    events TEXT NOT NULL DEFAULT '[]',
    created_at TIMESTAMP NOT NULL,
    updated_at TIMESTAMP NOT NULL,
    engine TEXT NOT NULL DEFAULT 'python',
    workflow_id TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT 'default',
    workspace_id TEXT NOT NULL DEFAULT '',
    pending_approval_round INTEGER NOT NULL DEFAULT 0,
    approval_round INTEGER NOT NULL DEFAULT 0,
    revision_round INTEGER NOT NULL DEFAULT 0,
    last_request_id TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_enterprise_workflow_status ON enterprise_workflow_runs(status);
CREATE INDEX IF NOT EXISTS idx_enterprise_workflow_created_by ON enterprise_workflow_runs(created_by);
"""

# 阶段 4：旧库升级（已存在表缺少的列，幂等补列）
ENTERPRISE_WORKFLOW_MIGRATION_COLUMNS = (
    ("engine", "TEXT NOT NULL DEFAULT 'python'"),
    ("workflow_id", "TEXT NOT NULL DEFAULT ''"),
    ("tenant_id", "TEXT NOT NULL DEFAULT 'default'"),
    ("workspace_id", "TEXT NOT NULL DEFAULT ''"),
    ("pending_approval_round", "INTEGER NOT NULL DEFAULT 0"),
    ("approval_round", "INTEGER NOT NULL DEFAULT 0"),
    ("revision_round", "INTEGER NOT NULL DEFAULT 0"),
    ("last_request_id", "TEXT NOT NULL DEFAULT ''"),
)

ENTERPRISE_STATUSES = ("queued", "running", "pending_review", "completed", "rejected", "cancelled", "failed", "handoff_failed")


class SqlWorkflowStore(EnterpriseWorkflowStore):
    """统一存储层（SQLite / MySQL）上的企业工作流存储，接口与内存版一致。

    存储后端与业务库共用 `services.db.connection`（DB_BACKEND / DATABASE_URL），
    不再依赖独立的 PostgreSQL。
    """

    def __init__(self, db_path: str | None = None) -> None:
        super().__init__()
        self.db_path = db_path
        self._init_schema()

    def _connect(self):
        from services.db.connection import connection_scope

        return connection_scope(self.db_path)

    def _init_schema(self) -> None:
        from services.db.dialect import apply_ddl, ensure_column, get_dialect

        dialect = get_dialect()
        with self._connect() as conn:
            apply_ddl(conn, ENTERPRISE_WORKFLOW_SCHEMA_SQL, dialect)
            for column, decl in ENTERPRISE_WORKFLOW_MIGRATION_COLUMNS:
                ensure_column(conn, "enterprise_workflow_runs", column, decl, dialect)

    _COLUMNS = (
        "id, template_id, template_name, name, input, created_by, status, "
        "current_step, progress, steps, approval, events, created_at, updated_at, "
        "engine, workflow_id, tenant_id, workspace_id, pending_approval_round, approval_round, revision_round, last_request_id"
    )

    @staticmethod
    def _dump(run: dict[str, Any]) -> tuple:
        return (
            run["id"],
            run["template_id"],
            run["template_name"],
            run["name"],
            json.dumps(run.get("input") or {}, ensure_ascii=False),
            run["created_by"],
            run["status"],
            run["current_step"],
            int(run.get("progress") or 0),
            json.dumps(run.get("steps") or [], ensure_ascii=False),
            json.dumps(run["approval"], ensure_ascii=False) if run.get("approval") is not None else None,
            json.dumps(run.get("events") or [], ensure_ascii=False),
            run["created_at"],
            run["updated_at"],
            run.get("engine") or "python",
            run.get("workflow_id") or "",
            run.get("tenant_id") or "default",
            run.get("workspace_id") or "",
            int(run.get("pending_approval_round") or 0),
            int(run.get("approval_round") or 0),
            int(run.get("revision_round") or 0),
            run.get("last_request_id") or "",
        )

    @staticmethod
    def _load(row: Any) -> dict[str, Any]:
        run = dict(row)
        for key in ("input", "steps", "approval", "events"):
            value = run.get(key)
            if isinstance(value, str):
                run[key] = json.loads(value) if value else (None if key == "approval" else ([] if key in ("steps", "events") else {}))
        for key in ("created_at", "updated_at"):
            value = run.get(key)
            run[key] = value.isoformat() if hasattr(value, "isoformat") else str(value)
        run["input"] = run.get("input") or {}
        run["steps"] = run.get("steps") or []
        run["events"] = run.get("events") or []
        run["progress"] = int(run.get("progress") or 0)
        run["engine"] = run.get("engine") or "python"
        run["workflow_id"] = run.get("workflow_id") or ""
        run["tenant_id"] = run.get("tenant_id") or "default"
        run["workspace_id"] = run.get("workspace_id") or ""
        run["pending_approval_round"] = int(run.get("pending_approval_round") or 0)
        run["approval_round"] = int(run.get("approval_round") or 0)
        run["revision_round"] = int(run.get("revision_round") or 0)
        run["last_request_id"] = run.get("last_request_id") or ""
        return run

    def create_run(self, template_id: str, name: str, input_data: dict[str, Any], created_by: str,
                   *, tenant_id: str = "default", workspace_id: str = "", engine: str = "python") -> dict[str, Any]:
        template = get_template(template_id)
        if not template:
            raise ValueError("unknown workflow template")
        now = _now()
        run_id = f"wf_{uuid4().hex[:12]}"
        temporal = (engine or "python") == "temporal"
        run = {
            "id": run_id,
            "template_id": template_id,
            "template_name": template["name"],
            "name": name.strip() or template["name"],
            "input": input_data,
            "created_by": created_by or "anonymous",
            "status": "queued",
            "current_step": "intake",
            "progress": 0,
            "steps": [{"name": step, "status": "pending"} for step in template["steps"]],
            "approval": None,
            "events": [{"type": "created", "at": now, "actor": created_by or "anonymous"}],
            "created_at": now,
            "updated_at": now,
            "engine": "temporal" if temporal else "python",
            "workflow_id": f"enterprise-{run_id}" if temporal else "",
            "tenant_id": tenant_id or "default",
            "workspace_id": workspace_id or "",
            "pending_approval_round": 0,
            "approval_round": 0,
            "revision_round": 0,
            "last_request_id": "",
        }
        with self._connect() as conn:
            conn.execute(
                f"""INSERT INTO enterprise_workflow_runs ({self._COLUMNS})
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                self._dump(run),
            )
        return deepcopy(run)

    def list_runs(self, principal: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT {self._COLUMNS} FROM enterprise_workflow_runs ORDER BY updated_at DESC"
            ).fetchall()
        return [run for row in rows if _can_access(run := self._load(row), principal)]

    def get_run(self, run_id: str, principal: dict[str, Any] | None = None) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                f"SELECT {self._COLUMNS} FROM enterprise_workflow_runs WHERE id = ?", (run_id,)
            ).fetchone()
        if not row:
            return None
        run = self._load(row)
        return run if _can_access(run, principal) else None

    def clear(self) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM enterprise_workflow_runs")

    def _update(self, run: dict[str, Any]) -> dict[str, Any]:
        with self._connect() as conn:
            conn.execute(
                """UPDATE enterprise_workflow_runs
                SET status=?, current_step=?, progress=?, steps=?, input=?, approval=?, events=?, updated_at=?,
                    engine=?, workflow_id=?, tenant_id=?, workspace_id=?,
                    pending_approval_round=?, approval_round=?, revision_round=?, last_request_id=?
                WHERE id=?""",
                (
                    run["status"],
                    run["current_step"],
                    int(run.get("progress") or 0),
                    json.dumps(run.get("steps") or [], ensure_ascii=False),
                    json.dumps(run.get("input") or {}, ensure_ascii=False),
                    json.dumps(run["approval"], ensure_ascii=False) if run.get("approval") is not None else None,
                    json.dumps(run.get("events") or [], ensure_ascii=False),
                    run["updated_at"],
                    run.get("engine") or "python",
                    run.get("workflow_id") or "",
                    run.get("tenant_id") or "default",
                    run.get("workspace_id") or "",
                    int(run.get("pending_approval_round") or 0),
                    int(run.get("approval_round") or 0),
                    int(run.get("revision_round") or 0),
                    run.get("last_request_id") or "",
                    run["id"],
                ),
            )
        return run

    def approve(self, run_id: str, action: str, comment: str, actor: str) -> dict[str, Any]:
        if action not in {"approve", "revise", "reject"}:
            raise ValueError("action must be approve, revise, or reject")
        run = self.get_run(run_id, {"id": "system", "roles": ["admin"]})
        if not run:
            raise KeyError("workflow run not found")
        if run["status"] != "pending_review":
            raise ValueError("workflow run is not awaiting review")
        now = _now()
        run["approval"] = {"action": action, "comment": comment, "actor": actor or "anonymous", "at": now}
        run["events"].append({"type": action, "at": now, "actor": actor or "anonymous", "comment": comment})
        run["updated_at"] = now
        if action == "approve":
            run["status"] = "completed"
            run["current_step"] = "completed"
            run["progress"] = 100
            if run["steps"]:
                run["steps"][-1]["status"] = "completed"
        elif action == "reject":
            run["status"] = "rejected"
            run["current_step"] = "human_review"
            run["progress"] = 80
        else:
            generation_step = (get_template(run.get("template_id") or "") or {}).get("generation_step") or "draft"
            run["status"] = "running"
            run["current_step"] = generation_step
            run["progress"] = 60
            input_data = {**(run.get("input") or {})}
            quality = input_data.pop("quality_check", None)
            if isinstance(quality, dict) and quality.get("issues"):
                input_data["quality_issues"] = [str(item) for item in quality["issues"]]
            run["input"] = input_data
            for step in run["steps"]:
                if step["name"] == generation_step:
                    step["status"] = "running"
                elif step["name"] == "human_review":
                    step["status"] = "pending"
        return deepcopy(self._update(run))

    def cancel(self, run_id: str, actor: str) -> dict[str, Any]:
        run = self.get_run(run_id, {"id": "system", "roles": ["admin"]})
        if not run:
            raise KeyError("workflow run not found")
        if run["status"] in {"completed", "rejected", "cancelled"}:
            raise ValueError("workflow run cannot be cancelled")
        now = _now()
        run["status"] = "cancelled"
        run["current_step"] = "cancelled"
        run["updated_at"] = now
        run["events"].append({"type": "cancelled", "at": now, "actor": actor or "anonymous"})
        return deepcopy(self._update(run))

    def update_execution(self, run_id: str, **changes: Any) -> dict[str, Any]:
        run = self.get_run(run_id, {"id": "system", "roles": ["admin"]})
        if not run:
            raise KeyError("workflow run not found")
        run.update(changes, updated_at=_now())
        return deepcopy(self._update(run))


def create_workflow_store() -> Any:
    """企业工作流存储选择。

    - DB_BACKEND=mysql（生产主库）或 ENTERPRISE_WORKFLOW_STORE=sql：统一 SQL 存储层（MySQL / SQLite）；
    - 其余（本地开发与测试默认 SQLite）：沿用进程内存储，保持既有同步执行语义。
    已移除独立 PostgreSQL（psycopg）依赖。
    """
    mode = os.getenv("ENTERPRISE_WORKFLOW_STORE", "").strip().lower()
    if mode in ("sql", "mysql", "db") or _is_mysql():
        try:
            store = SqlWorkflowStore()
            logger.info("Enterprise workflow storage: SQL (%s)", "mysql" if _is_mysql() else "sqlite")
            return store
        except Exception:
            logger.exception("SQL workflow storage unavailable; using in-memory fallback")
    return workflow_store


def _is_mysql() -> bool:
    try:
        from services.db.connection import is_mysql_backend

        return is_mysql_backend()
    except Exception:
        return False


def init_workflow_store() -> Any:
    global workflow_store
    workflow_store = create_workflow_store()
    return workflow_store
