"""发布任务服务（阶段 4：Stagehand 发布的账号隔离、显式确认与远端回执对账）。

- 账号隔离：按 租户/空间/用户/平台/账号 解析独立登录态目录（`account_ref`），不信任调用方传入的路径；
  登录态文件必须位于 `PUBLISH_ACCOUNT_STATE_DIR` 之下。
- 显式确认：发布任务创建后处于 `awaiting_confirmation`，必须由具备 `publish:confirm` 权限的成员
  记录一次明确批准（round + request_id 去重）；未确认不得执行 `execute_publish`。
- 幂等与重复发布防护：每次尝试以稳定幂等标识 `job_id:attempt:<n>` 落库 `publish_attempts`；
  已发布/执行中/结果未知的尝试不会再次执行。
- 远端回执对账：结果未知（超时/网络中断）时先 `reconcile_publish` 核对远端/本地回执，再决定重试或转人工；
  核对不明确一律转人工（`manual_review`），不盲目重试。
- ModelGuard 接入：执行前 `before_tool_call("browser_publish", ...)`，执行后 `after_tool_call(...)`
  （enforce 模式下 deny 直接拒绝；会话 ID 按 租户/空间/用户/账号 隔离）。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from services.db.connection import connection_scope, is_mysql_backend
from services.db.dialect import apply_ddl, get_dialect

logger = logging.getLogger(__name__)

PUBLISH_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS publish_jobs (
    job_id TEXT PRIMARY KEY,
    workflow_id TEXT NOT NULL DEFAULT '',
    engine TEXT NOT NULL DEFAULT 'temporal',
    tenant_id TEXT NOT NULL DEFAULT 'default',
    workspace_id TEXT NOT NULL DEFAULT '',
    owner_id TEXT NOT NULL DEFAULT '',
    platform TEXT NOT NULL DEFAULT '',
    account_ref TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    history_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'created',
    pending_confirmation_round INTEGER NOT NULL DEFAULT 0,
    confirmation_round INTEGER NOT NULL DEFAULT 0,
    confirmed_request_id TEXT NOT NULL DEFAULT '',
    confirmed_actor TEXT NOT NULL DEFAULT '',
    attempts INTEGER NOT NULL DEFAULT 0,
    url TEXT NOT NULL DEFAULT '',
    remote_id TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '',
    last_idempotency_key TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL DEFAULT '',
    meta TEXT NOT NULL DEFAULT '{}',
    events TEXT NOT NULL DEFAULT '[]',
    created_at TIMESTAMP NOT NULL,
    updated_at TIMESTAMP NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_publish_jobs_tenant ON publish_jobs(tenant_id, created_at);
CREATE INDEX IF NOT EXISTS idx_publish_jobs_status ON publish_jobs(status);

CREATE TABLE IF NOT EXISTS publish_attempts (
    job_id TEXT NOT NULL,
    attempt INTEGER NOT NULL,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'in_flight',
    url TEXT NOT NULL DEFAULT '',
    remote_id TEXT NOT NULL DEFAULT '',
    receipt TEXT NOT NULL DEFAULT '{}',
    error TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMP NOT NULL,
    updated_at TIMESTAMP NOT NULL,
    PRIMARY KEY (job_id, attempt)
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_publish_attempts_idem ON publish_attempts(idempotency_key);

CREATE TABLE IF NOT EXISTS publish_confirmations (
    job_id TEXT NOT NULL,
    round INTEGER NOT NULL,
    request_id TEXT NOT NULL,
    action TEXT NOT NULL DEFAULT 'approve',
    actor TEXT NOT NULL DEFAULT '',
    comment TEXT NOT NULL DEFAULT '',
    platform TEXT NOT NULL DEFAULT '',
    account_ref TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMP NOT NULL,
    PRIMARY KEY (job_id, round, request_id)
);
"""

JOB_TERMINAL_STATUSES = ("published", "failed", "manual_review", "cancelled", "rejected", "timeout")
JOB_IDEMPOTENT_STATUSES = ("published",)
RECEIPT_PROBE_REGISTRY_ATTR = "_publish_receipt_probes"

# 执行器类型：默认调用 Publisher（Playwright 配置驱动 / Stagehand 桥接）；测试可注入
ExecutorFn = Callable[[Dict[str, Any]], Dict[str, Any]]
ReceiptProbeFn = Callable[[Dict[str, Any]], Dict[str, Any]]

_executor_factory: Optional[Callable[[], ExecutorFn]] = None
_receipt_probe: Optional[ReceiptProbeFn] = None


def register_publish_executor(factory: Optional[Callable[[], ExecutorFn]]) -> None:
    """注入发布执行器工厂（测试或 Stagehand 桥接用）；None 恢复默认 Publisher 执行器。"""
    global _executor_factory
    _executor_factory = factory


def register_receipt_probe(probe: Optional[ReceiptProbeFn]) -> None:
    """注入远端回执探测函数：返回 {status: published|not_published|unknown, url, remote_id, detail}。"""
    global _receipt_probe
    _receipt_probe = probe


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def publish_stagehand_enabled() -> bool:
    return _env_bool("PUBLISH_STAGEHAND_ENABLED", False)


def account_isolation_legacy_fallback() -> bool:
    return _env_bool("PUBLISH_ACCOUNT_LEGACY_SHARED", False)


def publish_engine() -> str:
    value = (os.getenv("PUBLISH_WORKFLOW_ENGINE", "temporal").strip().lower() or "temporal")
    return value if value in ("temporal", "python") else "temporal"


def confirmation_timeout_seconds() -> int:
    try:
        return max(1, int(os.getenv("PUBLISH_CONFIRMATION_TIMEOUT_SECONDS", "1800")))
    except ValueError:
        return 1800


def max_publish_attempts() -> int:
    try:
        return max(1, int(os.getenv("PUBLISH_MAX_ATTEMPTS", "2")))
    except ValueError:
        return 2


def _default_db_path() -> Optional[str]:
    if is_mysql_backend():
        return None
    from services.workflow_engine.store import default_workflow_db_path

    return default_workflow_db_path()


def ensure_publish_schema(conn=None) -> None:
    dialect = get_dialect()
    if conn is not None:
        apply_ddl(conn, PUBLISH_SCHEMA_SQL, dialect)
        return
    with connection_scope(_default_db_path()) as c:
        apply_ddl(c, PUBLISH_SCHEMA_SQL, dialect)


def _scope():
    return connection_scope(_default_db_path())


def _sanitize(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "_", str(value or "").strip())[:64] or "default"


# ══════════════════════════ 账号隔离 ══════════════════════════


def publish_state_base_dir() -> Path:
    root = Path(__file__).resolve().parents[1]
    return Path(os.getenv("PUBLISH_ACCOUNT_STATE_DIR", str(root / "data" / "publish_accounts")))


def resolve_account_ref(tenant_id: str, workspace_id: str, user_id: str, platform: str, account_id: str = "") -> str:
    """账号引用：按租户/空间/用户/账号隔离（确定性，不可被调用方伪造路径）。"""
    raw = "|".join([
        str(tenant_id or "default"),
        str(workspace_id or "none"),
        str(user_id or "anonymous"),
        str(platform or "").lower(),
        str(account_id or "default"),
    ])
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]
    return (
        f"t_{_sanitize(tenant_id or 'default')}__w_{_sanitize(workspace_id or 'none')}"
        f"__u_{_sanitize(user_id or 'anonymous')}__a_{_sanitize(account_id or 'default')}__{digest}"
    )


def isolated_state_path(account_ref: str, platform: str) -> Path:
    base = publish_state_base_dir().resolve()
    platform_id = _sanitize((platform or "").lower())
    target = (base / _sanitize(account_ref) / f"{platform_id}.json").resolve()
    if base not in target.parents and target.parent != base:
        raise ValueError("invalid publish account path")
    return target


def publish_session_id(tenant_id: str, workspace_id: str, user_id: str, account_ref: str) -> str:
    """ModelGuard 会话 ID：按租户/空间/用户/发布账号隔离。"""
    raw = f"pub|{tenant_id or 'default'}|{workspace_id or 'none'}|{user_id or 'anonymous'}|{account_ref or ''}"
    return f"vb_pub_{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:20]}"


def resolve_publish_account(
    *,
    platform: str,
    tenant_id: str = "default",
    workspace_id: str = "",
    user_id: str = "",
    account_id: str = "",
    job_id: str = "",
) -> Dict[str, Any]:
    """解析发布账号（服务端解析，不信任调用方路径）。返回 {ok, platform, account_ref, storage_state_path, isolated, error, code}。"""
    platform_id = (platform or "").strip().lower()
    if not platform_id:
        return {"ok": False, "error": "platform is required", "code": "invalid_platform"}
    try:
        from services.publishers import Publisher

        supported = Publisher().get_supported_platforms()
    except Exception:
        supported = []
    if supported and platform_id not in supported:
        return {"ok": False, "platform": platform_id, "error": f"unsupported platform: {platform_id}", "code": "unsupported_platform"}
    account_ref = resolve_account_ref(tenant_id, workspace_id, user_id, platform_id, account_id)
    try:
        path = isolated_state_path(account_ref, platform_id)
    except ValueError as exc:
        return {"ok": False, "platform": platform_id, "error": str(exc), "code": "invalid_account"}
    if not path.exists():
        # 兼容：显式开启共享遗留账号兜底（默认关闭，避免跨用户复用同一登录态）
        if account_isolation_legacy_fallback():
            legacy = publish_state_base_dir() / (os.getenv("PUBLISH_ACCOUNT_ID", "default").strip() or "default") / f"{platform_id}.json"
            if legacy.exists():
                return {
                    "ok": True,
                    "platform": platform_id,
                    "account_ref": account_ref,
                    "storage_state_path": str(legacy.resolve()),
                    "isolated": False,
                    "legacy_shared": True,
                }
        return {
            "ok": False,
            "platform": platform_id,
            "account_ref": account_ref,
            "error": "publish account not bound for current tenant/workspace/user",
            "code": "account_not_bound",
        }
    return {
        "ok": True,
        "platform": platform_id,
        "account_ref": account_ref,
        "storage_state_path": str(path),
        "isolated": True,
    }


# ══════════════════════════ 作业存储 ══════════════════════════


def _row_to_job(row: Any) -> Dict[str, Any]:
    job = dict(row)
    for key in ("meta", "events"):
        value = job.get(key)
        if isinstance(value, str):
            try:
                job[key] = json.loads(value) if value else ({} if key == "meta" else [])
            except json.JSONDecodeError:
                job[key] = {} if key == "meta" else []
    job["meta"] = job.get("meta") or {}
    job["events"] = job.get("events") or []
    job["pending_confirmation_round"] = int(job.get("pending_confirmation_round") or 0)
    job["confirmation_round"] = int(job.get("confirmation_round") or 0)
    job["attempts"] = int(job.get("attempts") or 0)
    return job


class PublishJobService:
    """发布任务存储与状态机（SQLite/MySQL 统一连接层；与 workflow 表同库）。"""

    def __init__(self):
        try:
            ensure_publish_schema()
        except Exception:
            logger.warning("publish schema 初始化失败（稍后重试）", exc_info=True)

    # ── 作业 ──

    def create_job(
        self,
        *,
        platform: str,
        title: str,
        content: str,
        tenant_id: str = "default",
        workspace_id: str = "",
        owner_id: str = "",
        account_id: str = "default",
        history_id: str = "",
        tags: Optional[List[str]] = None,
        category: str = "",
        article_type: str = "original",
        pub_type: str = "public",
        engine: str = "",
        job_id: str = "",
    ) -> Dict[str, Any]:
        now = _now()
        jid = job_id or f"pub_{uuid.uuid4().hex[:12]}"
        account_ref = resolve_account_ref(tenant_id, workspace_id, owner_id, platform, account_id)
        engine_value = engine if engine in ("temporal", "python") else publish_engine()
        workflow_id = f"publish-{jid}"
        meta = {"tags": tags or [], "category": category, "article_type": article_type, "pub_type": pub_type, "account_id": account_id or "default"}
        events = [{"type": "created", "at": now, "actor": owner_id or "anonymous"}]
        with _scope() as conn:
            ensure_publish_schema(conn)
            conn.execute(
                """INSERT INTO publish_jobs
                (job_id, workflow_id, engine, tenant_id, workspace_id, owner_id, platform, account_ref, title, history_id,
                 status, pending_confirmation_round, confirmation_round, confirmed_request_id, confirmed_actor, attempts,
                 url, remote_id, error, detail, last_idempotency_key, content, meta, events, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'created', 0, 0, '', '', 0, '', '', '', '', '', ?, ?, ?, ?, ?)""",
                (
                    jid, workflow_id, engine_value, tenant_id or "default", workspace_id or "", owner_id or "",
                    (platform or "").strip().lower(), account_ref, title or "", history_id or "", content or "",
                    json.dumps(meta, ensure_ascii=False), json.dumps(events, ensure_ascii=False), now, now,
                ),
            )
        return self.get_job(jid) or {}

    def get_job(self, job_id: str) -> Optional[Dict[str, Any]]:
        with _scope() as conn:
            ensure_publish_schema(conn)
            row = conn.execute("SELECT * FROM publish_jobs WHERE job_id = ?", (job_id,)).fetchone()
        return _row_to_job(row) if row else None

    def list_jobs(self, *, tenant_id: str = "", owner_id: str = "", status: str = "", workspace_id: str = "", limit: int = 50) -> List[Dict[str, Any]]:
        clauses, args = [], []
        if tenant_id:
            clauses.append("tenant_id = ?")
            args.append(tenant_id)
        if owner_id:
            clauses.append("owner_id = ?")
            args.append(owner_id)
        if workspace_id:
            clauses.append("workspace_id = ?")
            args.append(workspace_id)
        if status:
            clauses.append("status = ?")
            args.append(status)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        with _scope() as conn:
            ensure_publish_schema(conn)
            rows = conn.execute(
                f"SELECT * FROM publish_jobs{where} ORDER BY created_at DESC LIMIT ?", (*args, max(1, min(int(limit or 50), 200)))
            ).fetchall()
        return [_row_to_job(row) for row in rows]

    def update_job(self, job_id: str, **fields: Any) -> Optional[Dict[str, Any]]:
        allowed = {
            "status", "workflow_id", "engine", "pending_confirmation_round", "confirmation_round",
            "confirmed_request_id", "confirmed_actor", "attempts", "url", "remote_id", "error", "detail",
            "last_idempotency_key", "account_ref",
        }
        job = self.get_job(job_id)
        if not job:
            return None
        sets, args = [], []
        events = list(job.get("events") or [])
        event_type = fields.pop("event_type", None)
        event_detail = fields.pop("event_detail", None)
        event_actor = fields.pop("event_actor", None)
        for key, value in fields.items():
            if key not in allowed:
                continue
            sets.append(f"{key} = ?")
            args.append(value)
        if event_type:
            events.append({"type": event_type, "at": _now(), "actor": event_actor or "system", "detail": event_detail or ""})
            sets.append("events = ?")
            args.append(json.dumps(events, ensure_ascii=False))
        if not sets:
            return job
        sets.append("updated_at = ?")
        args.append(_now())
        args.append(job_id)
        with _scope() as conn:
            ensure_publish_schema(conn)
            conn.execute(f"UPDATE publish_jobs SET {', '.join(sets)} WHERE job_id = ?", tuple(args))
        return self.get_job(job_id)

    # ── 确认 ──

    def get_confirmation(self, job_id: str, round_no: int, request_id: str) -> Optional[Dict[str, Any]]:
        with _scope() as conn:
            ensure_publish_schema(conn)
            row = conn.execute(
                "SELECT * FROM publish_confirmations WHERE job_id = ? AND round = ? AND request_id = ?",
                (job_id, int(round_no or 0), request_id),
            ).fetchone()
        return dict(row) if row else None

    def record_confirmation(
        self,
        job_id: str,
        *,
        round_no: int,
        request_id: str,
        action: str,
        actor: str = "",
        comment: str = "",
        platform: str = "",
        account_ref: str = "",
    ) -> Tuple[bool, Optional[Dict[str, Any]]]:
        """登记确认（同 (job, round, request_id) 幂等）；返回 (inserted, job)。"""
        if action not in ("approve", "reject"):
            raise ValueError("action must be approve or reject")
        job = self.get_job(job_id)
        if not job:
            raise KeyError("publish job not found")
        now = _now()
        with _scope() as conn:
            ensure_publish_schema(conn)
            cur = conn.execute(
                """INSERT OR IGNORE INTO publish_confirmations
                (job_id, round, request_id, action, actor, comment, platform, account_ref, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (job_id, int(round_no or 0), request_id, action, actor or "", comment or "", platform or job.get("platform") or "", account_ref or job.get("account_ref") or "", now),
            )
            inserted = cur.rowcount > 0
        if inserted:
            events = list(job.get("events") or [])
            events.append({"type": "confirmation_recorded", "at": now, "actor": actor or "anonymous", "action": action, "request_id": request_id, "round": int(round_no or 0)})
            fields: Dict[str, Any] = {
                "confirmation_round": int(round_no or 0),
                "confirmed_request_id": request_id if action == "approve" else job.get("confirmed_request_id") or "",
                "confirmed_actor": actor or "",
                "pending_confirmation_round": 0,
                "events": json.dumps(events, ensure_ascii=False),
            }
            if action == "approve":
                fields["status"] = "publishing"
            else:
                fields["status"] = "rejected"
                fields["detail"] = comment or "发布被拒绝"
            sets = ", ".join(f"{k} = ?" for k in fields)
            with _scope() as conn:
                conn.execute(
                    f"UPDATE publish_jobs SET {sets}, updated_at = ? WHERE job_id = ?",
                    (*fields.values(), now, job_id),
                )
        return inserted, self.get_job(job_id)

    def has_valid_confirmation(self, job: Dict[str, Any], request_id: str) -> bool:
        if not request_id:
            return False
        with _scope() as conn:
            ensure_publish_schema(conn)
            row = conn.execute(
                "SELECT * FROM publish_confirmations WHERE job_id = ? AND request_id = ? AND action = 'approve' ORDER BY round DESC LIMIT 1",
                (job["job_id"], request_id),
            ).fetchone()
        return row is not None

    # ── 尝试（幂等/回执账本）──

    def get_attempt(self, job_id: str, attempt: int) -> Optional[Dict[str, Any]]:
        with _scope() as conn:
            ensure_publish_schema(conn)
            row = conn.execute("SELECT * FROM publish_attempts WHERE job_id = ? AND attempt = ?", (job_id, int(attempt))).fetchone()
        return self._attempt_row(row) if row else None

    def get_attempt_by_key(self, idempotency_key: str) -> Optional[Dict[str, Any]]:
        with _scope() as conn:
            ensure_publish_schema(conn)
            row = conn.execute("SELECT * FROM publish_attempts WHERE idempotency_key = ?", (idempotency_key,)).fetchone()
        return self._attempt_row(row) if row else None

    def list_attempts(self, job_id: str) -> List[Dict[str, Any]]:
        with _scope() as conn:
            ensure_publish_schema(conn)
            rows = conn.execute("SELECT * FROM publish_attempts WHERE job_id = ? ORDER BY attempt ASC", (job_id,)).fetchall()
        return [self._attempt_row(r) for r in rows]

    @staticmethod
    def _attempt_row(row: Any) -> Dict[str, Any]:
        item = dict(row)
        try:
            item["receipt"] = json.loads(item.get("receipt") or "{}")
        except json.JSONDecodeError:
            item["receipt"] = {}
        return item

    def begin_attempt(self, job_id: str, attempt: int, idempotency_key: str) -> Tuple[bool, Optional[Dict[str, Any]]]:
        """登记一次发布尝试（幂等键唯一）；返回 (inserted, existing_attempt)。"""
        now = _now()
        with _scope() as conn:
            ensure_publish_schema(conn)
            try:
                cur = conn.execute(
                    """INSERT OR IGNORE INTO publish_attempts
                    (job_id, attempt, idempotency_key, status, url, remote_id, receipt, error, created_at, updated_at)
                    VALUES (?, ?, ?, 'in_flight', '', '', '{}', '', ?, ?)""",
                    (job_id, int(attempt), idempotency_key, now, now),
                )
                if cur.rowcount > 0:
                    return True, None
            except Exception:
                logger.debug("登记发布尝试冲突 job=%s key=%s", job_id, idempotency_key, exc_info=True)
        existing = self.get_attempt_by_key(idempotency_key)
        return False, existing

    def finish_attempt(self, job_id: str, attempt: int, *, status: str, url: str = "", remote_id: str = "",
                       receipt: Optional[Dict[str, Any]] = None, error: str = "") -> None:
        with _scope() as conn:
            ensure_publish_schema(conn)
            conn.execute(
                """UPDATE publish_attempts
                SET status = ?, url = ?, remote_id = ?, receipt = ?, error = ?, updated_at = ?
                WHERE job_id = ? AND attempt = ?""",
                (
                    status, url or "", remote_id or "",
                    json.dumps(receipt or {}, ensure_ascii=False, default=str), (error or "")[:1000], _now(),
                    job_id, int(attempt),
                ),
            )

    def record_receipt(self, job_id: str, attempt: int, receipt: Dict[str, Any]) -> None:
        with _scope() as conn:
            ensure_publish_schema(conn)
            conn.execute(
                "UPDATE publish_attempts SET receipt = ?, updated_at = ? WHERE job_id = ? AND attempt = ?",
                (json.dumps(receipt or {}, ensure_ascii=False, default=str), _now(), job_id, int(attempt)),
            )


# ══════════════════════════ 执行 / 对账 ══════════════════════════


class PublishError(Exception):
    def __init__(self, message: str, code: str = "publish_failed", uncertain: bool = False):
        super().__init__(message)
        self.code = code
        self.uncertain = uncertain


def _default_executor(payload: Dict[str, Any]) -> Dict[str, Any]:
    """默认执行器：复用 Python Publisher（Playwright 配置驱动发布，Stagehand 桥接可替换）。"""
    from utils.async_runtime import run_coroutine_sync
    from services.publishers import Publisher

    publisher = Publisher()
    try:
        result = run_coroutine_sync(publisher.publish(
            platform_id=payload["platform"],
            cookies=[],
            title=payload["title"],
            content=payload["content"],
            tags=payload.get("tags") or None,
            category=payload.get("category") or None,
            article_type=payload.get("article_type") or "original",
            pub_type=payload.get("pub_type") or "public",
            headless=True,
            storage_state_path=payload["storage_state_path"],
        ))
    except TimeoutError as exc:
        raise PublishError(f"publish timeout: {exc}", code="timeout", uncertain=True) from exc
    except (ConnectionError, OSError) as exc:
        raise PublishError(f"publish network error: {exc}", code="network_error", uncertain=True) from exc
    result = result or {}
    if result.get("success"):
        return {"success": True, "url": result.get("url") or "", "message": result.get("message") or "发布成功", "receipt": {"platform_result": result}}
    message = str(result.get("message") or "publish failed")
    lower = message.lower()
    uncertain = "timeout" in lower or "超时" in message
    return {"success": False, "error": message, "code": "timeout" if uncertain else "publish_failed", "uncertain": uncertain, "receipt": {"platform_result": result}}


def _get_executor() -> ExecutorFn:
    if _executor_factory is not None:
        return _executor_factory()
    return _default_executor


def _modelguard_plugin():
    try:
        from integrations.modelguard import get_modelguard_plugin

        plugin = get_modelguard_plugin()
        return plugin if plugin is not None and plugin.enabled else None
    except Exception:
        return None


def _record_published_article(job: Dict[str, Any], url: str) -> None:
    try:
        from services.published_article_service import PublishedArticleService

        existing = PublishedArticleService().list_by_source_ids([job["job_id"]]).get(job["job_id"]) or []
        if any(item.get("url") == (url or "") and item.get("success") for item in existing):
            return
        PublishedArticleService().record(
            platform=job.get("platform") or "",
            title=job.get("title") or "",
            url=url or "",
            source="publish_job",
            source_id=job["job_id"],
            success=True,
            message="Stagehand 发布成功",
        )
    except Exception:
        logger.warning("记录已发布文章失败 job=%s", job.get("job_id"), exc_info=True)
    history_id = job.get("history_id") or ""
    if history_id:
        try:
            from services.database_service import get_db_service

            get_db_service().update_publish_platforms(history_id, job.get("platform") or "", {
                "status": "published",
                "url": url or "",
                "published_at": _now(),
                "message": "发布成功",
            })
        except Exception:
            logger.debug("更新历史发布平台失败 history=%s", history_id, exc_info=True)


def execute_publish(payload: Dict[str, Any]) -> Dict[str, Any]:
    """执行一次发布（TS Activity / Python 引擎回调）。

    校验顺序：作业归属 → 显式确认回执 → 账号解析（服务端隔离路径）→ 幂等账本 → ModelGuard → 执行 → 回执落库。
    返回 {success, url, remote_id, message, receipt, uncertain, already_published, error, code}。
    """
    service = PublishJobService()
    job_id = str(payload.get("job_id") or "")
    job = service.get_job(job_id)
    if not job:
        return {"success": False, "uncertain": False, "error": "publish job not found", "code": "job_not_found"}
    tenant_id = str(payload.get("tenant_id") or "")
    if tenant_id and str(job.get("tenant_id") or "default") != tenant_id:
        return {"success": False, "uncertain": False, "error": "tenant mismatch", "code": "tenant_denied"}
    request_id = str(payload.get("confirmation_request_id") or "")
    if not service.has_valid_confirmation(job, request_id):
        return {"success": False, "uncertain": False, "error": "explicit publish confirmation required", "code": "confirmation_required"}
    account_ref = str(job.get("account_ref") or "")
    resolved = resolve_publish_account(
        platform=job.get("platform") or "",
        tenant_id=job.get("tenant_id") or "default",
        workspace_id=job.get("workspace_id") or "",
        user_id=job.get("owner_id") or "",
        account_id=str((job.get("meta") or {}).get("account_id") or "default"),
    )
    if not resolved.get("ok"):
        return {"success": False, "uncertain": False, "error": resolved.get("error") or "account not bound", "code": resolved.get("code") or "account_not_bound"}
    if account_ref and resolved.get("account_ref") != account_ref:
        return {"success": False, "uncertain": False, "error": "account scope mismatch", "code": "account_mismatch"}
    if payload.get("account_ref") and payload.get("account_ref") != account_ref:
        return {"success": False, "uncertain": False, "error": "account scope mismatch", "code": "account_mismatch"}

    attempt = int(payload.get("attempt") or 0)
    idempotency_key = str(payload.get("idempotency_key") or f"{job_id}:attempt:{attempt}")
    existing = service.get_attempt_by_key(idempotency_key)
    if existing is None:
        inserted, existing = service.begin_attempt(job_id, attempt, idempotency_key)
        if not inserted:
            existing = existing or service.get_attempt_by_key(idempotency_key) or service.get_attempt(job_id, attempt)
    if existing is not None and str(existing.get("idempotency_key") or "") != idempotency_key:
        # 同一次尝试编号已存在但调用标识不同：拒绝，避免覆盖既有回执
        return {
            "success": False, "uncertain": False, "already_published": False,
            "error": "attempt number already used with a different idempotency key",
            "code": "attempt_conflict",
        }
    if existing is not None:
        status = existing.get("status")
        if status in ("published", "reconciled_published"):
            return {
                "success": True, "already_published": True, "uncertain": False,
                "url": existing.get("url") or "", "remote_id": existing.get("remote_id") or "",
                "message": "该次发布尝试已完成（幂等复用，不重复发布）", "receipt": existing.get("receipt") or {},
            }
        if status in ("in_flight", "uncertain"):
            # 同一次尝试结果未知/进行中：不得重复执行，交给对账决定（防重复发布）
            return {
                "success": False, "uncertain": True, "already_published": False,
                "error": "publish attempt already in flight or uncertain; reconcile before retry",
                "code": "attempt_uncertain", "receipt": existing.get("receipt") or {},
            }

    title = str(payload.get("title") or job.get("title") or "")
    content = str(payload.get("content") or job.get("content") or "")
    if not title or not content:
        service.finish_attempt(job_id, attempt, status="failed", error="title and content are required")
        return {"success": False, "uncertain": False, "error": "title and content are required", "code": "invalid_content"}
    if payload.get("platform") and str(payload.get("platform")).strip().lower() != str(job.get("platform") or "").lower():
        service.finish_attempt(job_id, attempt, status="failed", error="platform mismatch")
        return {"success": False, "uncertain": False, "error": "platform does not match publish job", "code": "account_mismatch"}

    session_id = publish_session_id(job.get("tenant_id") or "default", job.get("workspace_id") or "", job.get("owner_id") or "", account_ref)
    mg_plugin = _modelguard_plugin()
    mg_decision = None
    if mg_plugin is not None:
        try:
            mg_decision = mg_plugin.before_tool_call(
                "browser_publish",
                {"platform": job.get("platform"), "title": title, "account_ref": account_ref, "job_id": job_id},
                node="publish", task_id=session_id, step=f"publish.attempt.{attempt}", call_id=idempotency_key,
            )
        except Exception:
            logger.debug("ModelGuard before_tool_call 失败（忽略）", exc_info=True)
        if mg_decision is not None and not getattr(mg_decision, "allowed", True):
            service.finish_attempt(job_id, attempt, status="failed", error="modelguard denied")
            return {
                "success": False, "uncertain": False,
                "error": f"ModelGuard 拒绝发布: {getattr(mg_decision, 'reason', '') or 'denied'}",
                "code": "modelguard_denied",
                "receipt": {"modelguard": {"decision": getattr(mg_decision, "decision", ""), "reason": getattr(mg_decision, "reason", ""), "decision_id": getattr(mg_decision, "decision_id", None)}},
            }

    service.update_job(
        job_id, status="publishing", attempts=max(int(job.get("attempts") or 0), attempt), last_idempotency_key=idempotency_key,
        event_type="attempt_started", event_detail=f"attempt={attempt} key={idempotency_key}", event_actor="system",
    )
    started = _now()
    executor = _get_executor()
    try:
        result = executor({
            "job_id": job_id,
            "platform": job.get("platform") or "",
            "title": title,
            "content": content,
            "tags": (job.get("meta") or {}).get("tags") or [],
            "category": (job.get("meta") or {}).get("category") or "",
            "article_type": (job.get("meta") or {}).get("article_type") or "original",
            "pub_type": (job.get("meta") or {}).get("pub_type") or "public",
            "storage_state_path": resolved["storage_state_path"],
            "account_ref": account_ref,
            "session_id": session_id,
            "attempt": attempt,
            "idempotency_key": idempotency_key,
        }) or {}
    except PublishError as exc:
        result = {"success": False, "error": str(exc), "code": exc.code, "uncertain": exc.uncertain}
    except Exception as exc:  # 未知异常：结果未知（可能已发布）→ 对账
        logger.exception("发布执行异常 job=%s attempt=%s", job_id, attempt)
        result = {"success": False, "error": str(exc), "code": "unexpected_error", "uncertain": True}

    if mg_plugin is not None:
        try:
            mg_plugin.after_tool_call(
                "browser_publish",
                {"platform": job.get("platform"), "title": title, "account_ref": account_ref, "job_id": job_id},
                result={"success": bool(result.get("success")), "url": result.get("url") or ""},
                status="succeeded" if result.get("success") else "failed",
                task_id=session_id, node="publish", step=f"publish.attempt.{attempt}",
                decision=mg_decision, latency_ms=0, error=None if result.get("success") else str(result.get("error") or ""),
                call_id=idempotency_key,
            )
        except Exception:
            logger.debug("ModelGuard after_tool_call 失败（忽略）", exc_info=True)

    receipt = dict(result.get("receipt") or {})
    receipt.update({
        "job_id": job_id, "attempt": attempt, "idempotency_key": idempotency_key,
        "account_ref": account_ref, "session_id": session_id, "started_at": started, "finished_at": _now(),
    })
    if mg_decision is not None:
        receipt["modelguard"] = {
            "decision": getattr(mg_decision, "decision", ""), "reason": getattr(mg_decision, "reason", ""),
            "decision_id": getattr(mg_decision, "decision_id", None), "call_id": idempotency_key,
        }
    if result.get("success"):
        url = str(result.get("url") or "")
        remote_id = str(result.get("remote_id") or "")
        service.finish_attempt(job_id, attempt, status="published", url=url, remote_id=remote_id, receipt=receipt)
        _record_published_article(job, url)
        return {"success": True, "url": url, "remote_id": remote_id, "message": str(result.get("message") or "发布成功"), "receipt": receipt, "uncertain": False, "already_published": False}
    uncertain = bool(result.get("uncertain"))
    code = str(result.get("code") or ("result_unknown" if uncertain else "publish_failed"))
    error = str(result.get("error") or result.get("message") or "publish failed")
    service.finish_attempt(
        job_id, attempt,
        status="uncertain" if uncertain else "failed",
        receipt=receipt, error=error,
    )
    return {"success": False, "uncertain": uncertain, "already_published": False, "error": error[:500], "code": code, "receipt": receipt}


def _probe_remote(payload: Dict[str, Any]) -> Dict[str, Any]:
    """远端回执探测：注入的 probe > PUBLISH_RECEIPT_PROBE_URL > unknown。"""
    if _receipt_probe is not None:
        try:
            out = _receipt_probe(payload) or {}
            return out if isinstance(out, dict) else {"status": "unknown"}
        except Exception as exc:
            logger.warning("远端回执探测异常: %s", exc)
            return {"status": "unknown", "detail": str(exc)[:200]}
    url = os.getenv("PUBLISH_RECEIPT_PROBE_URL", "").strip()
    if url:
        try:
            import httpx

            timeout = float(os.getenv("PUBLISH_RECEIPT_PROBE_TIMEOUT_SECONDS", "10"))
            resp = httpx.post(url, json=payload, timeout=timeout)
            if resp.status_code < 400:
                data = resp.json()
                if isinstance(data, dict):
                    return data
            return {"status": "unknown", "detail": f"probe http {resp.status_code}"}
        except Exception as exc:
            return {"status": "unknown", "detail": str(exc)[:200]}
    return {"status": "unknown"}


def reconcile_publish(payload: Dict[str, Any]) -> Dict[str, Any]:
    """发布回执对账：核对本地账本（已发布文章/尝试记录）与远端探测结果。

    返回 {status: published|not_published|unknown, url, remote_id, detail, receipt}。
    """
    service = PublishJobService()
    job_id = str(payload.get("job_id") or "")
    job = service.get_job(job_id)
    if not job:
        return {"status": "unknown", "detail": "publish job not found"}
    tenant_id = str(payload.get("tenant_id") or "")
    if tenant_id and str(job.get("tenant_id") or "default") != tenant_id:
        return {"status": "unknown", "detail": "tenant mismatch"}
    idempotency_key = str(payload.get("idempotency_key") or "")
    attempt = service.get_attempt_by_key(idempotency_key) if idempotency_key else None
    if attempt:
        if attempt.get("status") in ("published", "reconciled_published"):
            return {"status": "published", "url": attempt.get("url") or "", "remote_id": attempt.get("remote_id") or "", "detail": "本地回执账本已记录发布成功", "receipt": attempt.get("receipt") or {}}
    try:
        from services.published_article_service import PublishedArticleService

        articles = PublishedArticleService().list_by_source_ids([job_id]).get(job_id) or []
        published = [a for a in articles if a.get("success") and a.get("url")]
        if published:
            latest = published[0]
            if attempt:
                service.finish_attempt(job_id, int(attempt["attempt"]), status="reconciled_published", url=latest.get("url") or "", remote_id=latest.get("id") or "", receipt={"reconciled_from": "published_articles"})
            return {"status": "published", "url": latest.get("url") or "", "remote_id": latest.get("id") or "", "detail": "已发布文章记录命中"}
    except Exception:
        logger.debug("查询已发布文章失败 job=%s", job_id, exc_info=True)

    probe = _probe_remote({**payload, "platform": job.get("platform"), "title": job.get("title"), "account_ref": job.get("account_ref")})
    status = str(probe.get("status") or "unknown").lower()
    if status not in ("published", "not_published"):
        status = "unknown"
    if status == "published":
        url = str(probe.get("url") or "")
        remote_id = str(probe.get("remote_id") or "")
        if attempt:
            service.finish_attempt(job_id, int(attempt["attempt"]), status="reconciled_published", url=url, remote_id=remote_id, receipt={"reconciled_from": "remote_probe", **probe})
        _record_published_article(job, url)
        return {"status": "published", "url": url, "remote_id": remote_id, "detail": str(probe.get("detail") or "远端回执确认已发布"), "receipt": probe}
    if status == "not_published":
        if attempt and attempt.get("status") in ("in_flight", "uncertain"):
            # 远端确认未发布：标记尝试已核对（不改变结果），允许工作流重试（新尝试编号）
            service.finish_attempt(job_id, int(attempt["attempt"]), status="reconciled_not_published", error=str(probe.get("detail") or "remote confirmed not published"))
        return {"status": "not_published", "detail": str(probe.get("detail") or "远端确认未发布"), "receipt": probe}
    # 明确失败的尝试不是“未知”：若本地已记录失败则视为未发布
    if attempt and attempt.get("status") == "failed":
        return {"status": "not_published", "detail": "本地回执记录为明确失败（未发布）", "receipt": attempt.get("receipt") or {}}
    return {"status": "unknown", "detail": str(probe.get("detail") or "无法确认远端状态，转人工核对"), "receipt": probe}


def record_outcome(payload: Dict[str, Any]) -> Dict[str, Any]:
    """终态回写（TS Workflow 的 publishRecordOutcomeActivity）：幂等，已发布不被非发布终态覆盖。"""
    service = PublishJobService()
    job_id = str(payload.get("job_id") or "")
    job = service.get_job(job_id)
    if not job:
        return {"recorded": False, "error": "publish job not found"}
    tenant_id = str(payload.get("tenant_id") or "")
    if tenant_id and str(job.get("tenant_id") or "default") != tenant_id:
        return {"recorded": False, "error": "tenant mismatch"}
    status = str(payload.get("status") or "")
    attempts = int(payload.get("attempts") or 0)
    if status == "retrying":
        service.update_job(
            job_id, status="publishing", attempts=max(int(job.get("attempts") or 0), attempts),
            detail=str(payload.get("detail") or ""), error=str(payload.get("error") or ""),
            event_type="retrying", event_detail=str(payload.get("detail") or ""),
        )
        return {"recorded": True}
    if job.get("status") == "published" and status != "published":
        return {"recorded": True, "ignored": True, "status": "published"}
    if status == "published":
        url = str(payload.get("url") or "")
        remote_id = str(payload.get("remote_id") or "")
        service.update_job(
            job_id, status="published", url=url, remote_id=remote_id, attempts=max(int(job.get("attempts") or 0), attempts),
            error="", detail=str(payload.get("detail") or "发布成功"),
            event_type="published", event_detail=f"url={url}", event_actor="system",
        )
        _record_published_article(job, url)
        return {"recorded": True, "status": "published"}
    if status not in JOB_TERMINAL_STATUSES:
        return {"recorded": False, "error": f"unsupported outcome status: {status}"}
    service.update_job(
        job_id, status=status, attempts=max(int(job.get("attempts") or 0), attempts),
        error=str(payload.get("error") or "")[:1000], detail=str(payload.get("detail") or "")[:500],
        event_type=status, event_detail=str(payload.get("detail") or payload.get("error") or ""), event_actor="system",
    )
    return {"recorded": True, "status": status}


# ══════════════════════════ Python 引擎回落（无 TS 时本地编排） ══════════════════════════


def _decide_after_uncertain(reconcile_status: str, attempts_done: int, max_attempts: int) -> str:
    if reconcile_status == "published":
        return "complete"
    if reconcile_status == "not_published":
        return "retry" if attempts_done < max_attempts else "manual"
    return "manual"


def _run_python_job(job_id: str, request_id: str, account_ref: str) -> None:
    service = PublishJobService()
    job = service.get_job(job_id)
    if not job:
        return
    max_attempts = max_publish_attempts()
    try:
        for attempt in range(1, max_attempts + 1):
            key = f"{job_id}:attempt:{attempt}"
            result = execute_publish({
                "job_id": job_id, "tenant_id": job.get("tenant_id") or "", "attempt": attempt,
                "idempotency_key": key, "confirmation_request_id": request_id, "account_ref": account_ref,
                "platform": job.get("platform") or "", "title": job.get("title") or "", "content": job.get("content") or "",
            })
            if result.get("success"):
                record_outcome({"job_id": job_id, "tenant_id": job.get("tenant_id") or "", "status": "published", "url": result.get("url") or "", "remote_id": result.get("remote_id") or "", "attempts": attempt, "detail": result.get("message") or "发布成功"})
                return
            if result.get("uncertain"):
                reconciled = reconcile_publish({"job_id": job_id, "tenant_id": job.get("tenant_id") or "", "platform": job.get("platform") or "", "title": job.get("title") or "", "account_ref": account_ref, "idempotency_key": key})
                decision = _decide_after_uncertain(reconciled.get("status") or "unknown", attempt, max_attempts)
                if decision == "complete":
                    record_outcome({"job_id": job_id, "tenant_id": job.get("tenant_id") or "", "status": "published", "url": reconciled.get("url") or "", "remote_id": reconciled.get("remote_id") or "", "attempts": attempt, "detail": reconciled.get("detail") or "远端核对已发布"})
                    return
                if decision == "retry":
                    record_outcome({"job_id": job_id, "tenant_id": job.get("tenant_id") or "", "status": "retrying", "attempts": attempt, "detail": "结果未知，远端核对未发布，允许重试"})
                    continue
                record_outcome({"job_id": job_id, "tenant_id": job.get("tenant_id") or "", "status": "manual_review", "attempts": attempt, "error": result.get("error") or "publish_uncertain", "detail": reconciled.get("detail") or "发布结果未知，转人工处理"})
                return
            retryable = result.get("code") not in ("invalid_content", "account_mismatch", "confirmation_required", "modelguard_denied")
            if retryable and attempt < max_attempts:
                record_outcome({"job_id": job_id, "tenant_id": job.get("tenant_id") or "", "status": "retrying", "attempts": attempt, "error": result.get("error") or "publish_failed", "detail": "发布失败，准备重试"})
                continue
            status = "failed" if result.get("code") in ("invalid_content", "account_mismatch", "confirmation_required", "modelguard_denied") else "manual_review"
            record_outcome({"job_id": job_id, "tenant_id": job.get("tenant_id") or "", "status": status, "attempts": attempt, "error": result.get("error") or "publish_failed", "detail": result.get("error") or "发布失败"})
            return
        record_outcome({"job_id": job_id, "tenant_id": job.get("tenant_id") or "", "status": "manual_review", "attempts": max_attempts, "detail": "发布尝试次数用尽"})
    except Exception as exc:
        logger.exception("Python 发布编排失败 job=%s", job_id)
        record_outcome({"job_id": job_id, "tenant_id": job.get("tenant_id") or "", "status": "failed", "error": str(exc)[:500], "detail": "发布编排失败"})


def start_python_job(job_id: str, request_id: str, account_ref: str) -> None:
    thread = threading.Thread(target=_run_python_job, args=(job_id, request_id, account_ref), daemon=True, name=f"publish-{job_id}")
    thread.start()


def get_publish_service() -> PublishJobService:
    return PublishJobService()
