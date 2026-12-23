"""工作流引擎持久化存储（业务库 SQLite / MySQL 同一路径）。

表：
- workflow_task_map        任务 -> 引擎 / 稳定 workflow_id / 租户 / 空间 / 所有者（重复提交或重投读取同一份映射）
- workflow_pending_events  事件先落库再投影（Redis 不可用时保留待投递记录，恢复后补发）
- workflow_applied_events  已投影事件 ID 与任务最大 seq（按 event_id 去重、拒绝 seq 倒退）
- workflow_task_params     静默输入已采用参数（值/来源/config_version）
- workflow_approval_requests 审批请求 (task_id, round, request_id) 去重 + 是否已投递 Signal
- workflow_terminal_settlements 终态回写 + 配额结算幂等记录（每任务唯一业务终态）
"""
from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional

from pathlib import Path

from services.db.connection import connection_scope, is_mysql_backend
from services.db.dialect import apply_ddl, get_dialect

logger = logging.getLogger(__name__)

WORKFLOW_ENGINE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS workflow_task_map (
    task_id TEXT PRIMARY KEY,
    workflow_id TEXT NOT NULL,
    engine TEXT NOT NULL DEFAULT 'temporal',
    tenant_id TEXT DEFAULT 'default',
    workspace_id TEXT DEFAULT '',
    owner_id TEXT DEFAULT '',
    schema_version TEXT DEFAULT 'workflow/v1',
    status TEXT DEFAULT 'submitted',
    current_step TEXT DEFAULT '',
    pending_approval_round INTEGER DEFAULT 0,
    approval_round INTEGER DEFAULT 0,
    config_version TEXT DEFAULT '',
    result_ref TEXT,
    started_at TIMESTAMP,
    last_sync_at TIMESTAMP,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_workflow_task_map_workflow ON workflow_task_map(workflow_id);

CREATE TABLE IF NOT EXISTS workflow_pending_events (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    event_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    seq INTEGER NOT NULL DEFAULT 0,
    payload TEXT NOT NULL DEFAULT '{}',
    event_ts TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER DEFAULT 0,
    last_error TEXT,
    received_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    delivered_at TIMESTAMP
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_workflow_event_event ON workflow_pending_events(task_id, event_id);
CREATE INDEX IF NOT EXISTS idx_workflow_event_status ON workflow_pending_events(status, seq);

CREATE TABLE IF NOT EXISTS workflow_applied_events (
    task_id TEXT NOT NULL,
    event_id TEXT NOT NULL,
    seq INTEGER NOT NULL DEFAULT 0,
    event_type TEXT NOT NULL DEFAULT '',
    applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (task_id, event_id)
);

CREATE TABLE IF NOT EXISTS workflow_task_params (
    task_id TEXT PRIMARY KEY,
    params_json TEXT NOT NULL DEFAULT '{}',
    config_version TEXT DEFAULT '',
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS workflow_approval_requests (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    round INTEGER NOT NULL DEFAULT 0,
    request_id TEXT NOT NULL,
    action TEXT NOT NULL DEFAULT 'accept',
    actor TEXT DEFAULT '',
    delivered INTEGER DEFAULT 0,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_workflow_approval_req ON workflow_approval_requests(task_id, round, request_id);

CREATE TABLE IF NOT EXISTS workflow_terminal_settlements (
    task_id TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    result_ref TEXT,
    quota_settled INTEGER DEFAULT 0,
    detail TEXT,
    settled_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS workflow_llm_calls (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    tenant_id TEXT DEFAULT 'default',
    workspace_id TEXT DEFAULT '',
    owner_id TEXT DEFAULT '',
    purpose TEXT DEFAULT '',
    caller TEXT DEFAULT '',
    model TEXT DEFAULT '',
    status TEXT NOT NULL DEFAULT 'ok',
    prompt_tokens INTEGER DEFAULT 0,
    completion_tokens INTEGER DEFAULT 0,
    total_tokens INTEGER DEFAULT 0,
    cost_usd REAL DEFAULT 0,
    latency_ms INTEGER DEFAULT 0,
    degraded INTEGER DEFAULT 0,
    error TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_workflow_llm_calls_task ON workflow_llm_calls(task_id);
CREATE INDEX IF NOT EXISTS idx_workflow_llm_calls_tenant ON workflow_llm_calls(tenant_id, created_at);

CREATE TABLE IF NOT EXISTS workflow_node_audit (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    tenant_id TEXT DEFAULT 'default',
    workspace_id TEXT DEFAULT '',
    node TEXT NOT NULL,
    logical_step_id TEXT DEFAULT '',
    engine TEXT DEFAULT 'ts',
    status TEXT DEFAULT 'ok',
    attempts INTEGER DEFAULT 1,
    duration_ms INTEGER DEFAULT 0,
    tool TEXT DEFAULT '',
    tool_version TEXT DEFAULT '',
    args_hash TEXT DEFAULT '',
    degraded INTEGER DEFAULT 0,
    error TEXT,
    payload_json TEXT DEFAULT '{}',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_workflow_node_audit_task ON workflow_node_audit(task_id, created_at);

CREATE TABLE IF NOT EXISTS workflow_rollout_decisions (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    tenant_id TEXT DEFAULT 'default',
    workspace_id TEXT DEFAULT '',
    owner_id TEXT DEFAULT '',
    engine TEXT NOT NULL,
    reason TEXT DEFAULT '',
    bucket INTEGER,
    detail_json TEXT DEFAULT '{}',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_workflow_rollout_task ON workflow_rollout_decisions(task_id);

CREATE TABLE IF NOT EXISTS workflow_retry_audit (
    id TEXT PRIMARY KEY,
    source_task_id TEXT NOT NULL,
    new_task_id TEXT NOT NULL,
    actor TEXT DEFAULT '',
    engine TEXT DEFAULT '',
    tenant_id TEXT DEFAULT 'default',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_workflow_retry_source ON workflow_retry_audit(source_task_id);
"""


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _now_us() -> str:
    """微秒精度时间戳（审计记录按写入顺序排序用）。"""
    return datetime.now().isoformat(timespec="microseconds")


def default_workflow_db_path():
    """SQLite 模式下工作流表与 task_queue 同库（backend/data/task_queue.db）；MySQL 模式返回 None（统一主库）。

    显式路径传给 sqlite3.connect 时不会自动创建父目录（connection.connect 只在 db_path=None 时 mkdir），
    全新检出 backend/data/ 不存在会导致 WorkflowStore 构造失败 → 审批/取消路由 503，因此这里先确保目录存在。
    """
    if is_mysql_backend():
        return None
    target = Path(__file__).resolve().parents[2] / "data" / "task_queue.db"
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        logger.debug("创建 workflow 数据目录失败: %s", target.parent, exc_info=True)
    return str(target)


def ensure_workflow_schema(conn=None, db_path=None) -> None:
    dialect = get_dialect()
    if conn is not None:
        apply_ddl(conn, WORKFLOW_ENGINE_SCHEMA_SQL, dialect)
        return
    target = db_path if db_path is not None else default_workflow_db_path()
    with connection_scope(target) as c:
        apply_ddl(c, WORKFLOW_ENGINE_SCHEMA_SQL, dialect)


class WorkflowStore:
    """业务库上的工作流映射/事件/审批/结算存储（SQLite 与 MySQL 同路径）。"""

    def __init__(self, db_path: Optional[str] = None):
        self.db_path = db_path
        try:
            ensure_workflow_schema(db_path=self._resolve_path())
        except Exception:
            logger.warning("workflow schema 初始化失败（稍后重试）", exc_info=True)

    def _resolve_path(self):
        return self.db_path if self.db_path is not None else default_workflow_db_path()

    def _scope(self):
        return connection_scope(self._resolve_path())

    # ── 任务映射 ──

    def create_or_get_map(
        self,
        task_id: str,
        *,
        workflow_id: str,
        engine: str = "temporal",
        tenant_id: str = "default",
        workspace_id: str = "",
        owner_id: str = "",
        schema_version: str = "workflow/v1",
        config_version: str = "",
        status: str = "submitted",
    ) -> Dict[str, Any]:
        """重复提交/重投：读取同一份映射（task_id 主键幂等）。"""
        existing = self.get_map(task_id)
        if existing is not None:
            return existing
        now = _now_us()
        with self._scope() as conn:
            conn.execute(
                """INSERT INTO workflow_task_map
                (task_id, workflow_id, engine, tenant_id, workspace_id, owner_id, schema_version,
                 status, config_version, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    task_id, workflow_id, engine, tenant_id or "default", workspace_id or "",
                    owner_id or "", schema_version, status, config_version or "", now, now,
                ),
            )
        return self.get_map(task_id) or {}

    def get_map(self, task_id: str) -> Optional[Dict[str, Any]]:
        with self._scope() as conn:
            row = conn.execute(
                "SELECT * FROM workflow_task_map WHERE task_id = ?", (task_id,)
            ).fetchone()
        return dict(row) if row else None

    def get_by_workflow_id(self, workflow_id: str) -> Optional[Dict[str, Any]]:
        with self._scope() as conn:
            row = conn.execute(
                "SELECT * FROM workflow_task_map WHERE workflow_id = ?", (workflow_id,)
            ).fetchone()
        return dict(row) if row else None

    def update_map(self, task_id: str, **fields: Any) -> None:
        allowed = {
            "status", "current_step", "pending_approval_round", "approval_round",
            "config_version", "result_ref", "started_at", "last_sync_at",
        }
        sets = []
        args: List[Any] = []
        for key, value in fields.items():
            if key not in allowed:
                continue
            sets.append(f"{key} = ?")
            args.append(value)
        if not sets:
            return
        sets.append("updated_at = ?")
        args.append(_now())
        args.append(task_id)
        with self._scope() as conn:
            conn.execute(
                f"UPDATE workflow_task_map SET {', '.join(sets)} WHERE task_id = ?", tuple(args)
            )

    def list_maps(self, statuses: Optional[List[str]] = None, limit: int = 200) -> List[Dict[str, Any]]:
        with self._scope() as conn:
            if statuses:
                placeholders = ",".join("?" for _ in statuses)
                rows = conn.execute(
                    f"SELECT * FROM workflow_task_map WHERE status IN ({placeholders}) "
                    "ORDER BY updated_at ASC LIMIT ?",
                    (*statuses, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM workflow_task_map ORDER BY updated_at DESC LIMIT ?", (limit,)
                ).fetchall()
        return [dict(r) for r in rows]

    # ── 事件（收件箱 + 去重 + 顺序）──

    def ingest_event(self, task_id: str, event_id: str, event_type: str, seq: int,
                     payload: Dict[str, Any], event_ts: str = "") -> bool:
        """写入待投递事件；同 (task_id, event_id) 只收一次（返回是否新事件）。"""
        existing = self._event_exists(task_id, event_id)
        if existing:
            return False
        with self._scope() as conn:
            conn.execute(
                """INSERT INTO workflow_pending_events
                (id, task_id, event_id, event_type, seq, payload, event_ts, status, received_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?)""",
                (
                    f"wev_{uuid.uuid4().hex[:12]}", task_id, event_id, event_type, int(seq or 0),
                    json.dumps(payload or {}, ensure_ascii=False, default=str), event_ts or _now(), _now(),
                ),
            )
        return True

    def _event_exists(self, task_id: str, event_id: str) -> bool:
        with self._scope() as conn:
            row = conn.execute(
                "SELECT 1 FROM workflow_pending_events WHERE task_id = ? AND event_id = ?",
                (task_id, event_id),
            ).fetchone()
        return row is not None

    def pending_events(self, task_id: Optional[str] = None, limit: int = 100) -> List[Dict[str, Any]]:
        with self._scope() as conn:
            if task_id:
                rows = conn.execute(
                    "SELECT * FROM workflow_pending_events WHERE task_id = ? AND status = 'pending' "
                    "ORDER BY seq ASC, received_at ASC LIMIT ?",
                    (task_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM workflow_pending_events WHERE status = 'pending' "
                    "ORDER BY received_at ASC, seq ASC LIMIT ?", (limit,)
                ).fetchall()
        out = []
        for row in rows:
            item = dict(row)
            try:
                item["payload"] = json.loads(item.get("payload") or "{}")
            except (TypeError, ValueError):
                item["payload"] = {}
            out.append(item)
        return out

    def task_events(self, task_id: str, limit: int = 500) -> List[Dict[str, Any]]:
        """任务的全部事件（按 seq 排序；用于 SSE 游标过期/缺口后以业务状态快照+事件恢复）。"""
        with self._scope() as conn:
            rows = conn.execute(
                "SELECT * FROM workflow_pending_events WHERE task_id = ? ORDER BY seq ASC, received_at ASC LIMIT ?",
                (task_id, limit),
            ).fetchall()
        out = []
        for row in rows:
            item = dict(row)
            try:
                item["payload"] = json.loads(item.get("payload") or "{}")
            except (TypeError, ValueError):
                item["payload"] = {}
            out.append(item)
        return out

    def mark_event_delivered(self, pending_id: str) -> None:
        with self._scope() as conn:
            conn.execute(
                "UPDATE workflow_pending_events SET status = 'delivered', attempts = attempts + 1, "
                "delivered_at = ?, last_error = NULL WHERE id = ?",
                (_now(), pending_id),
            )

    def mark_event_failed(self, pending_id: str, error: str) -> None:
        with self._scope() as conn:
            conn.execute(
                "UPDATE workflow_pending_events SET attempts = attempts + 1, last_error = ? WHERE id = ?",
                (str(error)[:500], pending_id),
            )

    def mark_applied(self, task_id: str, event_id: str, seq: int, event_type: str) -> None:
        with self._scope() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO workflow_applied_events (task_id, event_id, seq, event_type, applied_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (task_id, event_id, int(seq or 0), event_type or "", _now()),
            )

    def is_applied(self, task_id: str, event_id: str) -> bool:
        with self._scope() as conn:
            row = conn.execute(
                "SELECT 1 FROM workflow_applied_events WHERE task_id = ? AND event_id = ?",
                (task_id, event_id),
            ).fetchone()
        return row is not None

    def max_applied_seq(self, task_id: str) -> int:
        with self._scope() as conn:
            row = conn.execute(
                "SELECT MAX(seq) AS m FROM workflow_applied_events WHERE task_id = ?", (task_id,)
            ).fetchone()
        return int((row["m"] if row and row["m"] is not None else 0) or 0) if row else 0

    def last_applied_event(self, task_id: str) -> Optional[Dict[str, Any]]:
        """该任务最近一次已投影的事件（按 seq 最大；用于终态后旧进度防覆盖）。"""
        with self._scope() as conn:
            row = conn.execute(
                "SELECT event_id, seq, event_type, applied_at FROM workflow_applied_events "
                "WHERE task_id = ? ORDER BY seq DESC, applied_at DESC LIMIT 1",
                (task_id,),
            ).fetchone()
        return dict(row) if row else None

    # ── 静默输入参数 ──

    def save_params(self, task_id: str, params: Dict[str, Any], config_version: str = "") -> None:
        now = _now()
        with self._scope() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO workflow_task_params (task_id, params_json, config_version, updated_at) "
                "VALUES (?, ?, ?, ?)",
                (task_id, json.dumps(params or {}, ensure_ascii=False, default=str), config_version or "", now),
            )

    def load_params(self, task_id: str) -> Dict[str, Any]:
        with self._scope() as conn:
            row = conn.execute(
                "SELECT params_json, config_version FROM workflow_task_params WHERE task_id = ?", (task_id,)
            ).fetchone()
        if not row:
            return {}
        try:
            return json.loads(row["params_json"] or "{}")
        except (TypeError, ValueError):
            return {}

    # ── 审批请求去重 ──

    def register_approval(self, task_id: str, round_no: int, request_id: str, action: str, actor: str) -> bool:
        """登记审批请求；同 (task_id, round, request_id) 重复返回 False（只生效一次）。"""
        with self._scope() as conn:
            cur = conn.execute(
                """INSERT OR IGNORE INTO workflow_approval_requests
                (id, task_id, round, request_id, action, actor, delivered, created_at)
                VALUES (?, ?, ?, ?, ?, ?, 0, ?)""",
                (f"apr_{uuid.uuid4().hex[:12]}", task_id, int(round_no or 0), request_id, action, actor or "", _now()),
            )
            return cur.rowcount > 0

    def mark_approval_delivered(self, task_id: str, round_no: int, request_id: str) -> None:
        with self._scope() as conn:
            conn.execute(
                "UPDATE workflow_approval_requests SET delivered = 1 WHERE task_id = ? AND round = ? AND request_id = ?",
                (task_id, int(round_no or 0), request_id),
            )

    def get_approval(self, task_id: str, round_no: int, request_id: str) -> Optional[Dict[str, Any]]:
        with self._scope() as conn:
            row = conn.execute(
                "SELECT * FROM workflow_approval_requests WHERE task_id = ? AND round = ? AND request_id = ?",
                (task_id, int(round_no or 0), request_id),
            ).fetchone()
        return dict(row) if row else None

    # ── 终态结算 ──

    def get_settlement(self, task_id: str) -> Optional[Dict[str, Any]]:
        with self._scope() as conn:
            row = conn.execute(
                "SELECT * FROM workflow_terminal_settlements WHERE task_id = ?", (task_id,)
            ).fetchone()
        return dict(row) if row else None

    def try_insert_settlement(self, task_id: str, status: str, result_ref: str, detail: str = "") -> bool:
        """唯一终态：每任务只有第一次写入有效。"""
        with self._scope() as conn:
            cur = conn.execute(
                """INSERT OR IGNORE INTO workflow_terminal_settlements
                (task_id, status, result_ref, quota_settled, detail, settled_at)
                VALUES (?, ?, ?, 0, ?, ?)""",
                (task_id, status, result_ref or None, str(detail or "")[:500], _now()),
            )
            return cur.rowcount > 0

    def mark_quota_settled(self, task_id: str) -> None:
        with self._scope() as conn:
            conn.execute(
                "UPDATE workflow_terminal_settlements SET quota_settled = 1 WHERE task_id = ?", (task_id,)
            )

    # ── 模型调用审计与成本（阶段 2：模型及工具审计、成本观测）──

    def record_llm_call(
        self,
        task_id: str,
        *,
        purpose: str = "",
        caller: str = "",
        model: str = "",
        status: str = "ok",
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        total_tokens: int = 0,
        cost_usd: float = 0.0,
        latency_ms: int = 0,
        degraded: bool = False,
        error: str = "",
        tenant_id: str = "",
        workspace_id: str = "",
        owner_id: str = "",
    ) -> str:
        call_id = f"llm_{uuid.uuid4().hex[:14]}"
        with self._scope() as conn:
            conn.execute(
                """INSERT INTO workflow_llm_calls
                (id, task_id, tenant_id, workspace_id, owner_id, purpose, caller, model, status,
                 prompt_tokens, completion_tokens, total_tokens, cost_usd, latency_ms, degraded, error, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    call_id, task_id, tenant_id or "default", workspace_id or "", owner_id or "",
                    purpose or "", caller or "", model or "", status,
                    int(prompt_tokens or 0), int(completion_tokens or 0), int(total_tokens or 0),
                    float(cost_usd or 0.0), int(latency_ms or 0), 1 if degraded else 0,
                    str(error or "")[:500] or None, _now_us(),
                ),
            )
        return call_id

    def list_llm_calls(self, task_id: str, limit: int = 500) -> List[Dict[str, Any]]:
        with self._scope() as conn:
            rows = conn.execute(
                "SELECT * FROM workflow_llm_calls WHERE task_id = ? ORDER BY created_at ASC, id ASC LIMIT ?",
                (task_id, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def record_node_audit(
        self,
        task_id: str,
        node: str,
        *,
        logical_step_id: str = "",
        engine: str = "ts",
        status: str = "ok",
        attempts: int = 1,
        duration_ms: int = 0,
        tool: str = "",
        tool_version: str = "",
        args_hash: str = "",
        degraded: bool = False,
        error: str = "",
        payload: Optional[Dict[str, Any]] = None,
        tenant_id: str = "",
        workspace_id: str = "",
    ) -> str:
        audit_id = f"aud_{uuid.uuid4().hex[:14]}"
        with self._scope() as conn:
            conn.execute(
                """INSERT INTO workflow_node_audit
                (id, task_id, tenant_id, workspace_id, node, logical_step_id, engine, status, attempts,
                 duration_ms, tool, tool_version, args_hash, degraded, error, payload_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    audit_id, task_id, tenant_id or "default", workspace_id or "", node,
                    logical_step_id or "", engine or "ts", status, int(attempts or 0),
                    int(duration_ms or 0), tool or "", tool_version or "", args_hash or "",
                    1 if degraded else 0, str(error or "")[:500] or None,
                    json.dumps(payload or {}, ensure_ascii=False, default=str)[:4000], _now_us(),
                ),
            )
        return audit_id

    def list_node_audit(self, task_id: str, limit: int = 500) -> List[Dict[str, Any]]:
        with self._scope() as conn:
            rows = conn.execute(
                "SELECT * FROM workflow_node_audit WHERE task_id = ? ORDER BY created_at ASC, id ASC LIMIT ?",
                (task_id, limit),
            ).fetchall()
        out = []
        for row in rows:
            item = dict(row)
            try:
                item["payload"] = json.loads(item.get("payload_json") or "{}")
            except (TypeError, ValueError):
                item["payload"] = {}
            out.append(item)
        return out

    def record_rollout(self, task_id: str, engine: str, reason: str, bucket: Optional[int],
                       *, tenant_id: str = "", workspace_id: str = "", owner_id: str = "",
                       detail: Optional[Dict[str, Any]] = None) -> str:
        rid = f"rol_{uuid.uuid4().hex[:12]}"
        with self._scope() as conn:
            conn.execute(
                """INSERT INTO workflow_rollout_decisions
                (id, task_id, tenant_id, workspace_id, owner_id, engine, reason, bucket, detail_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (rid, task_id, tenant_id or "default", workspace_id or "", owner_id or "", engine, reason or "",
                 bucket, json.dumps(detail or {}, ensure_ascii=False, default=str), _now_us()),
            )
        return rid

    def list_rollout_decisions(self, tenant_id: Optional[str] = None, limit: int = 500) -> List[Dict[str, Any]]:
        with self._scope() as conn:
            if tenant_id:
                rows = conn.execute(
                    "SELECT * FROM workflow_rollout_decisions WHERE tenant_id = ? ORDER BY created_at DESC LIMIT ?",
                    (tenant_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM workflow_rollout_decisions ORDER BY created_at DESC LIMIT ?", (limit,)
                ).fetchall()
        return [dict(r) for r in rows]

    def cost_summary(self, task_id: str) -> Dict[str, Any]:
        """按任务的成本与调用汇总（阶段 2 成本观测）。"""
        calls = self.list_llm_calls(task_id)
        audit = self.list_node_audit(task_id)
        prompt_tokens = sum(int(c.get("prompt_tokens") or 0) for c in calls)
        completion_tokens = sum(int(c.get("completion_tokens") or 0) for c in calls)
        cost_usd = round(sum(float(c.get("cost_usd") or 0.0) for c in calls), 6)
        by_purpose: Dict[str, Dict[str, Any]] = {}
        for c in calls:
            bucket = by_purpose.setdefault(c.get("purpose") or "unknown", {"calls": 0, "tokens": 0, "cost_usd": 0.0, "degraded": 0})
            bucket["calls"] += 1
            bucket["tokens"] += int(c.get("total_tokens") or 0)
            bucket["cost_usd"] = round(bucket["cost_usd"] + float(c.get("cost_usd") or 0.0), 6)
            bucket["degraded"] += 1 if int(c.get("degraded") or 0) else 0
        return {
            "task_id": task_id,
            "llm_calls": len(calls),
            "node_events": len(audit),
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
            "cost_usd": cost_usd,
            "degraded_calls": sum(1 for c in calls if int(c.get("degraded") or 0)),
            "by_purpose": by_purpose,
        }


_store_lock = None


def get_workflow_store(db_path: Optional[str] = None) -> WorkflowStore:
    return WorkflowStore(db_path)
