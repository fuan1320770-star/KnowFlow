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
        "description": "Retrieve governed enterprise knowledge and produce a cited answer.",
        "steps": ["intake", "retrieve", "answer", "human_review"],
        "review_required": True,
    },
    {
        "id": "solution_proposal",
        "name": "Solution Proposal",
        "description": "Turn a customer request into a reviewed solution proposal.",
        "steps": ["intake", "retrieve", "draft", "quality_check", "human_review"],
        "review_required": True,
    },
    {
        "id": "document_review",
        "name": "Document Review",
        "description": "Analyze a document, record findings, and route it for approval.",
        "steps": ["intake", "analyze", "quality_check", "human_review"],
        "review_required": True,
    },
]


class EnterpriseWorkflowStore:
    """Development fallback store with the same contract as PostgreSQL."""

    def __init__(self) -> None:
        self._runs: dict[str, dict[str, Any]] = {}
        self._lock = RLock()

    def list_templates(self) -> list[dict[str, Any]]:
        return deepcopy(TEMPLATES)

    def create_run(
        self,
        template_id: str,
        name: str,
        input_data: dict[str, Any],
        created_by: str,
    ) -> dict[str, Any]:
        template = next((item for item in TEMPLATES if item["id"] == template_id), None)
        if not template:
            raise ValueError("unknown workflow template")
        now = _now()
        run_id = f"wf_{uuid4().hex[:12]}"
        steps = [
            {"name": step, "status": "pending" if index else "completed"}
            for index, step in enumerate(template["steps"])
        ]
        run = {
            "id": run_id,
            "template_id": template_id,
            "template_name": template["name"],
            "name": name.strip() or template["name"],
            "input": input_data,
            "created_by": created_by or "anonymous",
            "status": "pending_review",
            "current_step": "human_review",
            "progress": 80,
            "created_at": now,
            "updated_at": now,
            "steps": steps,
            "approval": None,
            "events": [{"type": "created", "at": now, "actor": created_by or "anonymous"}],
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
                run["status"] = "running"
                run["current_step"] = "draft"
                run["progress"] = 60
                for step in run["steps"]:
                    if step["name"] == "draft":
                        step["status"] = "running"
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


class PostgresWorkflowStore:
    """PostgreSQL-backed store. Requires psycopg and DATABASE_URL."""

    def __init__(self, dsn: str) -> None:
        try:
            import psycopg
        except ImportError as exc:  # pragma: no cover - depends on deployment extras
            raise RuntimeError("PostgreSQL workflow storage requires psycopg[binary]") from exc
        self._psycopg = psycopg
        self.dsn = dsn
        self._init_schema()

    def _connect(self):
        return self._psycopg.connect(self.dsn)

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS enterprise_workflow_runs (
                    id TEXT PRIMARY KEY,
                    template_id TEXT NOT NULL,
                    template_name TEXT NOT NULL,
                    name TEXT NOT NULL,
                    input JSONB NOT NULL DEFAULT '{}'::jsonb,
                    created_by TEXT NOT NULL,
                    status TEXT NOT NULL,
                    current_step TEXT NOT NULL,
                    progress INTEGER NOT NULL DEFAULT 0,
                    steps JSONB NOT NULL DEFAULT '[]'::jsonb,
                    approval JSONB,
                    events JSONB NOT NULL DEFAULT '[]'::jsonb,
                    created_at TIMESTAMPTZ NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_enterprise_workflow_status ON enterprise_workflow_runs(status)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_enterprise_workflow_created_by ON enterprise_workflow_runs(created_by)")

    @staticmethod
    def _dump(run: dict[str, Any]) -> tuple[Any, ...]:
        return (
            run["id"], run["template_id"], run["template_name"], run["name"],
            json.dumps(run["input"], ensure_ascii=False), run["created_by"], run["status"],
            run["current_step"], run["progress"], json.dumps(run["steps"]),
            json.dumps(run["approval"]) if run["approval"] is not None else None,
            json.dumps(run["events"], ensure_ascii=False), run["created_at"], run["updated_at"],
        )

    @staticmethod
    def _load(row: Any) -> dict[str, Any]:
        names = ["id", "template_id", "template_name", "name", "input", "created_by", "status", "current_step", "progress", "steps", "approval", "events", "created_at", "updated_at"]
        run = dict(zip(names, row))
        for key in ("input", "steps", "approval", "events"):
            if isinstance(run[key], str):
                run[key] = json.loads(run[key])
        for key in ("created_at", "updated_at"):
            run[key] = run[key].isoformat() if hasattr(run[key], "isoformat") else str(run[key])
        return run

    def list_templates(self) -> list[dict[str, Any]]:
        return deepcopy(TEMPLATES)

    def create_run(self, template_id: str, name: str, input_data: dict[str, Any], created_by: str) -> dict[str, Any]:
        template = next((item for item in TEMPLATES if item["id"] == template_id), None)
        if not template:
            raise ValueError("unknown workflow template")
        now = _now()
        run = {
            "id": f"wf_{uuid4().hex[:12]}", "template_id": template_id,
            "template_name": template["name"], "name": name.strip() or template["name"],
            "input": input_data, "created_by": created_by or "anonymous",
            "status": "queued", "current_step": "intake", "progress": 0,
            "steps": [{"name": step, "status": "pending"} for step in template["steps"]],
            "approval": None, "events": [{"type": "created", "at": now, "actor": created_by or "anonymous"}],
            "created_at": now, "updated_at": now,
        }
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO enterprise_workflow_runs
                (id, template_id, template_name, name, input, created_by, status, current_step, progress, steps, approval, events, created_at, updated_at)
                VALUES (%s, %s, %s, %s, %s::jsonb, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s::jsonb, %s, %s)""",
                self._dump(run),
            )
        return deepcopy(run)

    def list_runs(self, principal: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT id, template_id, template_name, name, input, created_by, status, current_step, progress, steps, approval, events, created_at, updated_at FROM enterprise_workflow_runs ORDER BY updated_at DESC").fetchall()
        return [run for row in rows if _can_access(run := self._load(row), principal)]

    def get_run(self, run_id: str, principal: dict[str, Any] | None = None) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT id, template_id, template_name, name, input, created_by, status, current_step, progress, steps, approval, events, created_at, updated_at FROM enterprise_workflow_runs WHERE id = %s", (run_id,)).fetchone()
        if not row:
            return None
        run = self._load(row)
        return run if _can_access(run, principal) else None

    def _transition(self, run_id: str, action: str, comment: str, actor: str) -> dict[str, Any]:
        run = self.get_run(run_id, {"id": actor, "roles": ["admin"]})
        if not run:
            raise KeyError("workflow run not found")
        if action not in {"approve", "revise", "reject", "cancel"}:
            raise ValueError("invalid workflow action")
        if action != "cancel" and run["status"] != "pending_review":
            raise ValueError("workflow run is not awaiting review")
        now = _now()
        run["events"].append({"type": action, "at": now, "actor": actor or "anonymous", "comment": comment})
        run["updated_at"] = now
        if action == "approve":
            run.update(status="completed", current_step="completed", progress=100)
            run["steps"][-1]["status"] = "completed"
        elif action == "reject":
            run.update(status="rejected", current_step="human_review", progress=80)
        elif action == "revise":
            run.update(status="running", current_step="draft", progress=60)
        else:
            if run["status"] in {"completed", "rejected", "cancelled"}:
                raise ValueError("workflow run cannot be cancelled")
            run.update(status="cancelled", current_step="cancelled")
        run["approval"] = {"action": action, "comment": comment, "actor": actor or "anonymous", "at": now} if action != "cancel" else run.get("approval")
        with self._connect() as conn:
            conn.execute("""UPDATE enterprise_workflow_runs SET status=%s, current_step=%s, progress=%s, approval=%s::jsonb, events=%s::jsonb, updated_at=%s WHERE id=%s""", (run["status"], run["current_step"], run["progress"], json.dumps(run["approval"]), json.dumps(run["events"], ensure_ascii=False), now, run_id))
        return run

    def approve(self, run_id: str, action: str, comment: str, actor: str) -> dict[str, Any]:
        return self._transition(run_id, action, comment, actor)

    def cancel(self, run_id: str, actor: str) -> dict[str, Any]:
        return self._transition(run_id, "cancel", "", actor)

    def update_execution(self, run_id: str, **changes: Any) -> dict[str, Any]:
        run = self.get_run(run_id, {"id": "system", "roles": ["admin"]})
        if not run:
            raise KeyError("workflow run not found")
        run.update(changes, updated_at=_now())
        with self._connect() as conn:
            conn.execute("UPDATE enterprise_workflow_runs SET status=%s, current_step=%s, progress=%s, steps=%s::jsonb, input=%s::jsonb, events=%s::jsonb, updated_at=%s WHERE id=%s", (run["status"], run["current_step"], run["progress"], json.dumps(run["steps"]), json.dumps(run["input"], ensure_ascii=False), json.dumps(run["events"], ensure_ascii=False), run["updated_at"], run_id))
        return run


def create_workflow_store() -> Any:
    dsn = os.getenv("DATABASE_URL", "").strip()
    if dsn:
        try:
            store = PostgresWorkflowStore(dsn)
            logger.info("Enterprise workflow storage: PostgreSQL")
            return store
        except Exception:
            logger.exception("PostgreSQL workflow storage unavailable; using development fallback")
    return workflow_store


def init_workflow_store() -> Any:
    global workflow_store
    workflow_store = create_workflow_store()
    return workflow_store
