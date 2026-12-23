"""
通知 Outbox（Transactional Outbox）—— 对应方案 §2.9。

- `NotificationOutbox.enqueue(...)`：业务侧在任务终态/阶段变更时调用；
  同一 `dedupe_key` 只入队一次（幂等）。
- `NotificationOutbox.claim_batch()`：分发器用租约认领（SQLite 用事务 + 条件
  UPDATE 模拟 SKIP LOCKED；MySQL 用 `FOR UPDATE SKIP LOCKED`）。
- `NotificationOutbox.mark_sent / mark_retry / mark_dead`：回写结果。
- `OutboxDispatcher`：后台线程按间隔认领并调用 `sender(kind, target, template,
  payload) -> bool`，失败按指数退避重试。

所有状态都在 MySQL/SQLite 的 `notification_outbox` 表中（阶段 A 已建表），
Redis 不参与；这保证「任务完成但进程崩溃」时通知仍可被重新投递且 dedupe 生效。
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, Optional

from services.db.connection import connection_scope, get_backend_dialect, resolve_db_config
from services.db.dialect import MYSQL

logger = logging.getLogger(__name__)

STATUS_PENDING = "pending"
STATUS_SENDING = "sending"
STATUS_SENT = "sent"
STATUS_DEAD = "dead"

# 重试退避（秒）：30s / 2m / 10m / 1h / 1h...
RETRY_BACKOFF_SECONDS = [30, 120, 600, 3600, 3600, 3600, 3600, 3600]


def _now() -> datetime:
    return datetime.now()


def _iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat() if dt else None


def make_dedupe_key(task_id: Optional[str], kind: str, stage: str, target: str = "") -> str:
    raw = f"{task_id or '-'}:{kind}:{stage}:{target or ''}"
    import hashlib

    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:40]


@dataclass
class OutboxItem:
    id: str
    kind: str
    target: Optional[str]
    template: Optional[str]
    payload_json: Optional[str]
    task_id: Optional[str]
    dedupe_key: str
    status: str
    attempts: int
    max_attempts: int
    user_id: Optional[str] = None
    channel: Optional[str] = None

    @property
    def payload(self) -> Dict[str, Any]:
        try:
            return json.loads(self.payload_json or "{}")
        except (TypeError, ValueError):
            return {}


# 进程内已确认建表的 SQLite 路径（懒建表，避免全新数据目录首次访问 500）
_schema_ready_paths: set = set()


def default_outbox_db_path() -> Optional[str]:
    """测试/嵌入可用 NOTIFICATION_OUTBOX_DB_PATH 覆盖默认库路径。"""
    value = os.getenv("NOTIFICATION_OUTBOX_DB_PATH", "").strip()
    return value or None


class NotificationOutbox:
    """Outbox 表的读写封装；`db_path` 仅在 SQLite 后端使用。"""

    def __init__(self, db_path: Optional[str] = None, lease_seconds: int = 120):
        self.db_path = db_path if db_path is not None else default_outbox_db_path()
        self.lease_seconds = lease_seconds
        self._backend = resolve_db_config().backend

    def _ensure_schema(self, conn) -> None:
        """表缺失时自动建表（幂等；MySQL 每次查 information_schema 成本高，走进程内缓存标记）。"""
        key = (self._backend, self.db_path or "")
        if key in _schema_ready_paths:
            return
        try:
            from services.db.dialect import apply_ddl, get_dialect
            from services.db.schema import INFRA_SCHEMA_SQL

            apply_ddl(conn, INFRA_SCHEMA_SQL, get_dialect(self._backend))
            _schema_ready_paths.add(key)
        except Exception as exc:
            logger.debug("NotificationOutbox 懒建表失败: %s", exc)

    def _scope(self):
        """连接作用域：首次访问时确保 notification_outbox 表存在（全新数据目录/CI 隔离）。"""
        conn_cm = connection_scope(self.db_path)

        class _Scoped:
            def __enter__(_self):
                c = conn_cm.__enter__()
                self._ensure_schema(c)
                return c

            def __exit__(_self, exc_type, exc, tb):
                return conn_cm.__exit__(exc_type, exc, tb)

        return _Scoped()

    # ── 入队 ──

    def enqueue(
        self,
        kind: str,
        target: Optional[str] = None,
        template: Optional[str] = None,
        payload: Optional[Dict[str, Any]] = None,
        task_id: Optional[str] = None,
        user_id: Optional[str] = None,
        channel: Optional[str] = None,
        stage: str = "",
        dedupe_key: Optional[str] = None,
        max_attempts: int = 5,
        next_retry_at: Optional[datetime] = None,
        conn=None,
    ) -> str:
        """写入一条待发通知；同 dedupe_key 已存在时不重复插入，返回已有/新 id。"""
        key = dedupe_key or make_dedupe_key(task_id, kind, stage or template or "", target or "")
        item_id = uuid.uuid4().hex[:16]
        payload_json = json.dumps(payload or {}, ensure_ascii=False)
        sql = """
            INSERT INTO notification_outbox
            (id, kind, target, template, payload_json, task_id, user_id, channel,
             dedupe_key, status, attempts, max_attempts, next_retry_at, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
        """
        args = (
            item_id, kind, target, template, payload_json, task_id, user_id, channel,
            key, STATUS_PENDING, max_attempts, _iso(next_retry_at or _now()), _iso(_now()),
        )

        def _run(c):
            try:
                c.execute(sql, args)
                return item_id
            except Exception as exc:
                if "unique" in str(exc).lower() or "duplicate" in str(exc).lower():
                    row = c.execute(
                        "SELECT id FROM notification_outbox WHERE dedupe_key = ?", (key,)
                    ).fetchone()
                    return row[0] if row else item_id
                raise

        if conn is not None:
            return _run(conn)
        with self._scope() as c:
            return _run(c)

    # ── 认领 ──

    def claim_batch(self, owner: str, limit: int = 10) -> List[OutboxItem]:
        """认领待发/租约过期的行；返回本次认领到的条目。"""
        now = _now()
        lease_until = now + timedelta(seconds=self.lease_seconds)
        backend = resolve_db_config().backend
        with self._scope() as conn:
            if backend == MYSQL:
                rows = conn.execute(
                    """
                    SELECT * FROM notification_outbox
                    WHERE (status = ? AND (next_retry_at IS NULL OR next_retry_at <= ?))
                       OR (status = ? AND lease_expires_at IS NOT NULL AND lease_expires_at < ?)
                    ORDER BY created_at ASC
                    LIMIT ? FOR UPDATE SKIP LOCKED
                    """,
                    (STATUS_PENDING, _iso(now), STATUS_SENDING, _iso(now), limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM notification_outbox
                    WHERE (status = ? AND (next_retry_at IS NULL OR next_retry_at <= ?))
                       OR (status = ? AND lease_expires_at IS NOT NULL AND lease_expires_at < ?)
                    ORDER BY created_at ASC
                    LIMIT ?
                    """,
                    (STATUS_PENDING, _iso(now), STATUS_SENDING, _iso(now), limit),
                ).fetchall()
            items: List[OutboxItem] = []
            for row in rows:
                d = dict(row)
                updated = conn.execute(
                    """
                    UPDATE notification_outbox
                    SET status = ?, lease_owner = ?, lease_expires_at = ?, attempts = attempts + 1
                    WHERE id = ? AND (status = ? OR status = ?)
                    """,
                    (STATUS_SENDING, owner, _iso(lease_until), d["id"], STATUS_PENDING, STATUS_SENDING),
                )
                if updated.rowcount == 0:
                    continue
                items.append(
                    OutboxItem(
                        id=d["id"], kind=d["kind"], target=d.get("target"),
                        template=d.get("template"), payload_json=d.get("payload_json"),
                        task_id=d.get("task_id"), dedupe_key=d["dedupe_key"],
                        status=STATUS_SENDING, attempts=int(d.get("attempts") or 0) + 1,
                        max_attempts=int(d.get("max_attempts") or 5),
                        user_id=d.get("user_id"), channel=d.get("channel"),
                    )
                )
            return items

    # ── 回写 ──

    def mark_sent(self, item_id: str) -> None:
        with self._scope() as conn:
            conn.execute(
                """
                UPDATE notification_outbox
                SET status = ?, sent_at = ?, lease_owner = NULL, lease_expires_at = NULL, last_error = NULL
                WHERE id = ?
                """,
                (STATUS_SENT, _iso(_now()), item_id),
            )

    def mark_retry(self, item_id: str, error: str, attempts: int) -> str:
        """可重试失败：指数退避后重新 pending；超过 max_attempts 进 dead。"""
        with self._scope() as conn:
            row = conn.execute(
                "SELECT attempts, max_attempts FROM notification_outbox WHERE id = ?", (item_id,)
            ).fetchone()
            attempts_now = int(row["attempts"]) if row else attempts
            max_attempts = int(row["max_attempts"]) if row else 5
            if attempts_now >= max_attempts:
                conn.execute(
                    "UPDATE notification_outbox SET status = ?, last_error = ?, lease_owner = NULL, lease_expires_at = NULL WHERE id = ?",
                    (STATUS_DEAD, error[:1000], item_id),
                )
                return STATUS_DEAD
            delay = RETRY_BACKOFF_SECONDS[min(max(attempts_now - 1, 0), len(RETRY_BACKOFF_SECONDS) - 1)]
            conn.execute(
                """
                UPDATE notification_outbox
                SET status = ?, next_retry_at = ?, last_error = ?, lease_owner = NULL, lease_expires_at = NULL
                WHERE id = ?
                """,
                (STATUS_PENDING, _iso(_now() + timedelta(seconds=delay)), error[:1000], item_id),
            )
            return STATUS_PENDING

    def mark_dead(self, item_id: str, error: str) -> None:
        with self._scope() as conn:
            conn.execute(
                "UPDATE notification_outbox SET status = ?, last_error = ?, lease_owner = NULL, lease_expires_at = NULL WHERE id = ?",
                (STATUS_DEAD, error[:1000], item_id),
            )

    # ── 查询/运维 ──

    def list_items(
        self, status: Optional[str] = None, task_id: Optional[str] = None,
        user_id: Optional[str] = None, limit: int = 100,
    ) -> List[Dict[str, Any]]:
        clauses, params = [], []
        if status and status != "all":
            clauses.append("status = ?")
            params.append(status)
        if task_id:
            clauses.append("task_id = ?")
            params.append(task_id)
        if user_id:
            clauses.append("user_id = ?")
            params.append(user_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        with self._scope() as conn:
            rows = conn.execute(
                f"SELECT * FROM notification_outbox {where} ORDER BY created_at DESC LIMIT ?",
                tuple(params),
            ).fetchall()
            return [dict(r) for r in rows]

    def stats(self) -> Dict[str, int]:
        with self._scope() as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS count FROM notification_outbox GROUP BY status"
            ).fetchall()
            out = {STATUS_PENDING: 0, STATUS_SENDING: 0, STATUS_SENT: 0, STATUS_DEAD: 0}
            for row in rows:
                out[row["status"]] = int(row["count"])
            return out

    def replay(self, item_id: str) -> bool:
        """把 dead/sent 的行重置为 pending（人工重放）。"""
        with self._scope() as conn:
            cursor = conn.execute(
                """
                UPDATE notification_outbox
                SET status = ?, attempts = 0, next_retry_at = ?, lease_owner = NULL,
                    lease_expires_at = NULL, last_error = NULL
                WHERE id = ?
                """,
                (STATUS_PENDING, _iso(_now()), item_id),
            )
            return cursor.rowcount > 0

    def get(self, item_id: str) -> Optional[Dict[str, Any]]:
        with self._scope() as conn:
            row = conn.execute(
                "SELECT * FROM notification_outbox WHERE id = ?", (item_id,)
            ).fetchone()
            return dict(row) if row else None


SenderFn = Callable[[OutboxItem], bool]


class OutboxDispatcher:
    """
    后台分发器：周期性认领 outbox 行并调用 sender。

    - sender 返回 True → mark_sent；返回 False 或抛异常 → mark_retry（指数退避/进 dead）。
    - 单进程线程即可；多 Worker 部署时靠 SKIP LOCKED / 租约保证不重复处理同一行。
    """

    def __init__(
        self,
        outbox: Optional[NotificationOutbox] = None,
        sender: Optional[SenderFn] = None,
        owner: Optional[str] = None,
        poll_interval: float = 2.0,
        batch_size: int = 10,
    ):
        self.outbox = outbox or NotificationOutbox()
        self.sender = sender
        self.owner = owner or f"dispatcher:{os.environ.get('HOSTNAME', 'local')}:{uuid.uuid4().hex[:6]}"
        self.poll_interval = poll_interval
        self.batch_size = batch_size
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="outbox-dispatcher", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                processed = self.process_once()
                if not processed:
                    self._stop.wait(self.poll_interval)
            except Exception as exc:  # pragma: no cover - 分发器不能因单次异常退出
                logger.error("Outbox 分发循环异常: %s", exc, exc_info=True)
                self._stop.wait(self.poll_interval)

    def process_once(self) -> int:
        """认领一批并处理；返回处理条数（测试同步驱动用）。"""
        if not self.sender:
            return 0
        items = self.outbox.claim_batch(self.owner, limit=self.batch_size)
        for item in items:
            self._deliver(item)
        return len(items)

    def _deliver(self, item: OutboxItem) -> None:
        try:
            ok = bool(self.sender(item))
        except Exception as exc:
            logger.warning("Outbox 发送异常 %s (%s): %s", item.id, item.kind, exc)
            self.outbox.mark_retry(item.id, str(exc), item.attempts)
            return
        if ok:
            self.outbox.mark_sent(item.id)
            logger.info("Outbox 已发送 %s (%s -> %s)", item.id, item.kind, item.target)
        else:
            status = self.outbox.mark_retry(item.id, "sender returned False", item.attempts)
            logger.warning("Outbox 发送失败 %s (%s)，状态=%s", item.id, item.kind, status)


# ══════════════════════════ 飞书 sender ══════════════════════════


def feishu_sender(item: OutboxItem) -> bool:
    """
    默认的飞书 sender：kind=feishu_card / feishu_text / webhook。
    通过 `routes.feishu_routes` 的发送函数（惰性导入，避免循环依赖）。
    """
    if item.kind == "webhook":
        url = item.target
        if not url:
            return False
        import requests

        resp = requests.post(url, json=item.payload, timeout=10)
        return resp.ok
    try:
        from routes.feishu_routes import _send_card, _send_feishu_message
    except Exception as exc:  # pragma: no cover - 导入失败视为不可发送
        logger.error("无法导入飞书发送函数: %s", exc)
        return False
    payload = item.payload
    if item.kind == "feishu_text":
        _send_feishu_message(item.target, payload.get("text", ""))
        return True
    if item.kind == "task_terminal":
        # 终态通知：发给该任务在飞书侧订阅过的 chat（没有订阅者则无事可做）
        targets = _feishu_targets_for_task(item.task_id)
        if not targets:
            return True
        status = payload.get("status", "")
        title = "✅ 写作完成" if status == "completed" else ("🚫 已取消" if status == "cancelled" else "❌ 生成失败")
        lines = [f"**任务 ID**：`{item.task_id}`"]
        if status == "completed":
            lines.append(f"**字数**：~{payload.get('word_count', 0)}\n**配图**：{payload.get('image_count', 0)}")
        elif payload.get("error"):
            lines.append(f"**错误**：{str(payload.get('error'))[:200]}")
        for chat_id in targets:
            _send_card(
                chat_id,
                title,
                [
                    {"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(lines)}},
                    {"tag": "hr"},
                    {"tag": "note", "elements": [{"tag": "lark_md", "content": "发送 **预览** 查看文章内容"}]},
                ],
                header_color="green" if status == "completed" else "red",
                template_key="completed" if status == "completed" else "failed",
                variables={
                    "topic": payload.get("topic", ""),
                    "word_count": str(payload.get("word_count", 0)),
                    "error": str(payload.get("error", ""))[:200],
                },
            )
        return True
    _send_card(
        item.target,
        payload.get("title", item.template or "通知"),
        payload.get("elements") or [],
        header_color=payload.get("header_color", "blue"),
        template_key=payload.get("template_key"),
        variables=payload.get("variables"),
    )
    return True


def _feishu_targets_for_task(task_id: Optional[str]) -> List[str]:
    """找出该任务写过的飞书 chat 目标（去重）。"""
    if not task_id:
        return []
    try:
        items = NotificationOutbox().list_items(status="all", task_id=task_id, limit=50)
    except Exception:
        return []
    return sorted({it.get("target") for it in items if it.get("channel") == "feishu" and it.get("target")})


_default_outbox: Optional[NotificationOutbox] = None


def reset_outbox_schema_cache() -> None:
    _schema_ready_paths.clear()


def get_outbox() -> NotificationOutbox:
    global _default_outbox
    if _default_outbox is None:
        _default_outbox = NotificationOutbox()
    return _default_outbox
