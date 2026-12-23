"""
用户配额与角色（阶段 H，§2.13）：`user_quotas` / `user_roles` / `user_channels` 基础设施表 + 每用户并发/日配额。

配额计数使用 Redis（`vb:user:<uid>:active` 当前进行中任务、`vb:user:<uid>:daily:<yyyymmdd>` 当日提交数）：
- Redis 不可用或未启用（RATE_LIMIT_BACKEND/QUEUE_BACKEND 非 redis）时退化为 MySQL 计数（task_queue 表按 user_id 统计），
  保证 `USER_MAX_CONCURRENT_TASKS` / `USER_DAILY_TASK_LIMIT` 在本地模式也能生效且可测。
- 每用户限流：`vb:rl:user:<uid>:<domain>` 令牌桶（`acquire_user_token`）。
"""
from __future__ import annotations

import logging
import os
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

# 配额状态（task_queue / Redis active）
ACTIVE_TASK_STATUSES = ("queued", "assigned", "running", "interrupted")


def default_task_db_path() -> str:
    """task_queue 默认 SQLite 路径（与 TaskDB / api 初始化一致：backend/data/task_queue.db）。"""
    base = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    return os.path.join(base, "data", "task_queue.db")

USER_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS user_quotas (
    user_id TEXT PRIMARY KEY,
    max_concurrent INTEGER DEFAULT 2,
    daily_task_limit INTEGER DEFAULT 50,
    daily_token_limit INTEGER DEFAULT 2000000,
    tier TEXT DEFAULT 'default',
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS user_roles (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'user',
    granted_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_user_roles ON user_roles(user_id, role);

CREATE TABLE IF NOT EXISTS user_channels (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'feishu_chat_id',
    address TEXT NOT NULL,
    verified INTEGER DEFAULT 0,
    enabled INTEGER DEFAULT 1,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_user_channels_user ON user_channels(user_id, kind);
"""


@dataclass
class QuotaDecision:
    allowed: bool
    reason: str = ""
    retry_after: int = 0
    limit: int = 0
    used: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "allowed": self.allowed, "reason": self.reason,
            "retry_after": self.retry_after, "limit": self.limit, "used": self.used,
        }


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


def _redis_quota_enabled() -> bool:
    return (
        os.getenv("QUEUE_BACKEND", "local").lower() == "redis"
        or os.getenv("RATE_LIMIT_BACKEND", "local").lower() == "redis"
        or os.getenv("USER_QUOTA_REDIS", "false").lower() == "true"
    )


def _today() -> str:
    return datetime.now().strftime("%Y%m%d")


def _user_daily_key(user_id: str, day: Optional[str] = None) -> str:
    return f"vb:user:{user_id}:daily:{day or _today()}"


def _user_active_key(user_id: str) -> str:
    return f"vb:user:{user_id}:active"


class UserQuotaService:
    """每用户配额（并发上限 + 日任务上限 + 日 token 上限）与管理员角色。"""

    def __init__(self, db_path: Optional[str] = None, redis_client=None):
        self.db_path = db_path
        self._redis = redis_client

    # ── schema ──

    def ensure_schema(self, conn=None) -> None:
        from services.db.connection import connection_scope
        from services.db.dialect import apply_ddl, get_dialect
        from services.db.connection import resolve_db_config

        dialect = get_dialect(resolve_db_config().backend)
        if conn is not None:
            apply_ddl(conn, USER_SCHEMA_SQL, dialect)
            return
        with connection_scope(self.db_path) as c:
            apply_ddl(c, USER_SCHEMA_SQL, dialect)

    @property
    def redis(self):
        if self._redis is not None:
            return self._redis
        if not _redis_quota_enabled():
            return None
        try:
            from services.redis_client import get_redis
            self._redis = get_redis()
            return self._redis
        except Exception:
            return None

    # ── 配额读 ──

    def get_quota_row(self, user_id: str) -> Dict[str, Any]:
        """用户配额（表无记录时返回环境变量默认值）。"""
        defaults = {
            "user_id": user_id,
            "max_concurrent": _env_int("USER_MAX_CONCURRENT_TASKS", 2),
            "daily_task_limit": _env_int("USER_DAILY_TASK_LIMIT", 50),
            "daily_token_limit": _env_int("USER_DAILY_TOKEN_LIMIT", 2000000),
            "tier": "default",
        }
        try:
            self.ensure_schema()
            from services.db.connection import connection_scope
            with connection_scope(self.db_path) as conn:
                row = conn.execute(
                    "SELECT * FROM user_quotas WHERE user_id = ?", (user_id,)
                ).fetchone()
            if row:
                d = dict(row)
                defaults.update({
                    "max_concurrent": int(d.get("max_concurrent") if d.get("max_concurrent") is not None else defaults["max_concurrent"]),
                    "daily_task_limit": int(d.get("daily_task_limit") if d.get("daily_task_limit") is not None else defaults["daily_task_limit"]),
                    "daily_token_limit": int(d.get("daily_token_limit") if d.get("daily_token_limit") is not None else defaults["daily_token_limit"]),
                    "tier": d.get("tier") or "default",
                })
        except Exception as exc:
            logger.debug("读取 user_quotas 失败（用默认值）: %s", exc)
        return defaults

    def set_quota(
        self, user_id: str, max_concurrent: Optional[int] = None,
        daily_task_limit: Optional[int] = None, daily_token_limit: Optional[int] = None,
        tier: Optional[str] = None,
    ) -> Dict[str, Any]:
        self.ensure_schema()
        current = self.get_quota_row(user_id)
        values = {
            "max_concurrent": max_concurrent if max_concurrent is not None else current["max_concurrent"],
            "daily_task_limit": daily_task_limit if daily_task_limit is not None else current["daily_task_limit"],
            "daily_token_limit": daily_token_limit if daily_token_limit is not None else current["daily_token_limit"],
            "tier": tier or current.get("tier") or "default",
        }
        from services.db.connection import connection_scope
        with connection_scope(self.db_path) as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO user_quotas
                (user_id, max_concurrent, daily_task_limit, daily_token_limit, tier, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (user_id, values["max_concurrent"], values["daily_task_limit"],
                 values["daily_token_limit"], values["tier"], datetime.now().isoformat()),
            )
        values["user_id"] = user_id
        return values

    # ── 计数 ──

    def active_count(self, user_id: str) -> int:
        """当前进行中任务数（以 task_queue 表为权威，SQLite/MySQL 同一口径）。"""
        return self._db_active_count(user_id)

    def _db_active_count(self, user_id: str) -> int:
        from services.db.connection import connection_scope, resolve_db_config
        
        try:
            db_path = self.db_path or default_task_db_path()
            if resolve_db_config().backend == "mysql":
                db_path = None
            placeholders = ",".join("?" for _ in ACTIVE_TASK_STATUSES)
            with connection_scope(db_path) as conn:
                row = conn.execute(
                    f"SELECT COUNT(*) AS c FROM task_queue WHERE user_id = ? AND status IN ({placeholders})",
                    (user_id, *ACTIVE_TASK_STATUSES),
                ).fetchone()
            return int(row["c"]) if row else 0
        except Exception:
            return 0

    def daily_count(self, user_id: str, day: Optional[str] = None) -> int:
        client = self.redis
        if client is not None:
            try:
                return int(client.get(_user_daily_key(user_id, day)) or 0)
            except Exception:
                pass
        return self._db_daily_count(user_id, day)

    def _db_daily_count(self, user_id: str, day: Optional[str] = None) -> int:
        from services.db.connection import connection_scope, resolve_db_config
        
        day = day or _today()
        try:
            db_path = self.db_path or default_task_db_path()
            if resolve_db_config().backend == "mysql":
                db_path = None
            like = f"{day[:4]}-{day[4:6]}-{day[6:8]}%"
            with connection_scope(db_path) as conn:
                row = conn.execute(
                    "SELECT COUNT(*) AS c FROM task_queue WHERE user_id = ? AND created_at LIKE ?",
                    (user_id, like),
                ).fetchone()
            return int(row["c"]) if row else 0
        except Exception:
            return 0

    def increment_active(self, user_id: str, delta: int = 1) -> None:
        client = self.redis
        if client is None:
            return
        try:
            key = _user_active_key(user_id)
            value = int(client.incrby(key, delta))
            if value <= 0:
                client.delete(key)
            else:
                client.expire(key, 24 * 3600)
        except Exception:
            pass

    def increment_daily(self, user_id: str, delta: int = 1) -> None:
        client = self.redis
        if client is None:
            return
        try:
            key = _user_daily_key(user_id)
            client.incrby(key, delta)
            client.expire(key, 48 * 3600)
        except Exception:
            pass

    # ── 判定 ──

    def check_can_submit(self, user_id: str, is_admin: bool = False) -> QuotaDecision:
        """入队前检查：并发上限 → 日任务上限。返回 QuotaDecision（allowed=False 时带 retry_after）。"""
        if is_admin or not user_id:
            return QuotaDecision(allowed=True)
        if os.getenv("USER_QUOTA_ENABLED", "true").lower() == "false":
            return QuotaDecision(allowed=True)
        quota = self.get_quota_row(user_id)
        max_concurrent = int(quota["max_concurrent"])
        if max_concurrent > 0:
            used = self.active_count(user_id)
            if used >= max_concurrent:
                return QuotaDecision(False, "concurrent_limit", retry_after=30, limit=max_concurrent, used=used)
        daily_limit = int(quota["daily_task_limit"])
        if daily_limit > 0:
            used_today = self.daily_count(user_id)
            if used_today >= daily_limit:
                return QuotaDecision(False, "daily_task_limit", retry_after=3600, limit=daily_limit, used=used_today)
        return QuotaDecision(allowed=True)

    def record_submit(self, user_id: str) -> None:
        """提交成功后记账：Redis 日计数自增（并发数由 task_queue 权威表统计）。"""
        self.increment_daily(user_id, 1)

    def record_finish(self, user_id: str) -> None:
        """任务终态（目前无需额外记账：进行中数按 task_queue 状态统计）。"""
        return None

    # ── 角色 ──

    def grant_role(self, user_id: str, role: str = "user") -> None:
        self.ensure_schema()
        from services.db.connection import connection_scope
        with connection_scope(self.db_path) as conn:
            existing = conn.execute(
                "SELECT id FROM user_roles WHERE user_id = ? AND role = ?", (user_id, role)
            ).fetchone()
            if existing is None:
                conn.execute(
                    "INSERT INTO user_roles (id, user_id, role, granted_at) VALUES (?, ?, ?, ?)",
                    (f"role_{uuid.uuid4().hex[:12]}", user_id, role, datetime.now().isoformat()),
                )

    def roles_for(self, user_id: str) -> List[str]:
        try:
            self.ensure_schema()
            from services.db.connection import connection_scope
            with connection_scope(self.db_path) as conn:
                rows = conn.execute(
                    "SELECT role FROM user_roles WHERE user_id = ?", (user_id,)
                ).fetchall()
            return [r["role"] for r in rows]
        except Exception:
            return []

    def is_admin(self, user_id: str) -> bool:
        from services.auth.context import admin_ids
        if user_id in admin_ids():
            return True
        return "admin" in self.roles_for(user_id)

    # ── 渠道 ──

    def register_channel(self, user_id: str, kind: str, address: str, verified: bool = False) -> str:
        self.ensure_schema()
        cid = f"ch_{uuid.uuid4().hex[:12]}"
        from services.db.connection import connection_scope
        with connection_scope(self.db_path) as conn:
            conn.execute(
                "INSERT INTO user_channels (id, user_id, kind, address, verified, enabled, created_at) "
                "VALUES (?, ?, ?, ?, ?, 1, ?)",
                (cid, user_id, kind, address, 1 if verified else 0, datetime.now().isoformat()),
            )
        return cid

    def list_channels(self, user_id: str, kind: Optional[str] = None) -> List[Dict[str, Any]]:
        self.ensure_schema()
        from services.db.connection import connection_scope
        with connection_scope(self.db_path) as conn:
            if kind:
                rows = conn.execute(
                    "SELECT * FROM user_channels WHERE user_id = ? AND kind = ? AND enabled = 1",
                    (user_id, kind),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM user_channels WHERE user_id = ? AND enabled = 1", (user_id,)
                ).fetchall()
        return [dict(r) for r in rows]

    # ── 每用户限流（Redis 令牌桶，键 vb:rl:user:<uid>:<domain>） ──

    def acquire_user_token(self, user_id: str, domain: str = "generate", rate: Optional[float] = None) -> bool:
        """每用户限流：RATE_LIMIT_PER_USER=true 且 Redis 可用时按令牌桶判定；未启用时恒为 True。"""
        if os.getenv("RATE_LIMIT_PER_USER", "true").lower() == "false":
            return True
        client = self.redis
        if client is None:
            return True
        try:
            from services.queue_redis import RedisTokenBucket
            rpm = float(os.getenv("USER_RATE_LIMIT_PER_MINUTE", "20"))
            rate_value = rate if rate is not None else max(rpm / 60.0, 1e-6)
            bucket = RedisTokenBucket(f"user:{user_id}:{domain}", rate=rate_value, burst=float(os.getenv("USER_RATE_LIMIT_BURST", "5")), client=client)
            return bucket.try_acquire()
        except Exception as exc:
            logger.debug("每用户限流检查失败（放行）: %s", exc)
            return True

    # ── 知识库每用户配额（文档数 / 存储字节 / 日上传解析上限） ──

    def get_kb_quota_limits(self) -> Dict[str, int]:
        max_docs = _env_int("KB_USER_MAX_DOCUMENTS", 200)
        max_storage_mb = _env_int("KB_USER_MAX_STORAGE_MB", 500)
        daily_uploads = _env_int("KB_USER_DAILY_UPLOAD_LIMIT", 100)
        return {
            "max_documents": max_docs,
            "max_storage_bytes": max(0, max_storage_mb) * 1024 * 1024,
            "daily_upload_limit": daily_uploads,
        }

    def check_kb_upload_quota(
        self,
        user_id: str,
        incoming_bytes: int = 0,
        is_admin: bool = False,
        db_service=None,
    ) -> QuotaDecision:
        """检查用户上传文档是否超出知识库配额（文档总数 / 总存储空间 / 日上传次数）。"""
        if is_admin or os.getenv("USER_QUOTA_ENABLED", "true").lower() == "false":
            return QuotaDecision(allowed=True)
        uid = (user_id or "").strip()
        if not uid or uid == "anonymous":
            return QuotaDecision(allowed=True)

        limits = self.get_kb_quota_limits()
        if db_service is None:
            from services.database_service import get_db_service
            db_service = get_db_service()

        usage = db_service.get_user_kb_usage(uid)
        max_docs = limits["max_documents"]
        if max_docs > 0 and usage["document_count"] >= max_docs:
            return QuotaDecision(
                allowed=False,
                reason="kb_max_documents_exceeded",
                retry_after=3600,
                limit=max_docs,
                used=usage["document_count"],
            )

        max_bytes = limits["max_storage_bytes"]
        if max_bytes > 0 and (usage["total_bytes"] + max(0, int(incoming_bytes))) > max_bytes:
            return QuotaDecision(
                allowed=False,
                reason="kb_storage_limit_exceeded",
                retry_after=3600,
                limit=max_bytes,
                used=usage["total_bytes"],
            )

        daily_limit = limits["daily_upload_limit"]
        if daily_limit > 0 and usage["daily_uploads"] >= daily_limit:
            return QuotaDecision(
                allowed=False,
                reason="kb_daily_upload_limit_exceeded",
                retry_after=3600,
                limit=daily_limit,
                used=usage["daily_uploads"],
            )

        return QuotaDecision(
            allowed=True,
            limit=max_docs,
            used=usage["document_count"],
        )


def get_user_quota_service() -> UserQuotaService:
    global _quota_service
    if _quota_service is None:
        _quota_service = UserQuotaService()
    return _quota_service


def set_user_quota_service(service: Optional[UserQuotaService]) -> None:
    """测试注入；None 重置。"""
    global _quota_service
    _quota_service = service


_quota_service: Optional[UserQuotaService] = None
