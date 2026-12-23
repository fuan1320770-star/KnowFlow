"""
MemoryRepository — 长期记忆的结构化权威存储（阶段 G，§2.8）。

- 权威数据在 `user_memories`（用户画像，带 version 乐观锁）与 `memory_facts`（事实原文）。
- 写入事实时在同一事务里写 `memory_vector_outbox`（op=upsert/delete），由向量同步器消费。
- 读路径永远以本表为准：向量召回只返回 fact_id，原文回读一律走这里。
- 使用 `services.db.connection.connection_scope`，SQLite / MySQL 共用同一套 SQL（`?` 占位符）。
"""
from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Sequence, Tuple

from services.db.connection import connection_scope
from services.db.schema import apply_infra_schema
from services.memory.config import MemorySettings, content_hash, normalize_content

logger = logging.getLogger(__name__)

PROFILE_SECTIONS = {
    "writingProfile": "writing_profile",
    "topicHistory": "topic_history",
    "qualityPreferences": "quality_preferences",
}

FACT_STATUS_ACTIVE = "active"
FACT_STATUS_CANDIDATE = "candidate"
FACT_STATUS_SUPERSEDED = "superseded"
FACT_STATUS_DELETED = "deleted"


def _now_iso() -> str:
    return datetime.now().isoformat()


def _new_fact_id() -> str:
    return f"fact_{uuid.uuid4().hex[:12]}"


class MemoryRepository:
    """记忆事实 + 用户画像的读写封装。"""

    def __init__(self, db_path: Optional[str] = None, settings: Optional[MemorySettings] = None):
        self.db_path = db_path
        self.settings = settings or MemorySettings.from_env()
        self._schema_ready = False

    # ── schema ──

    def ensure_schema(self, conn=None) -> None:
        if self._schema_ready and conn is None:
            return
        from services.db.dialect import get_dialect
        from services.db.connection import resolve_db_config

        dialect = get_dialect(resolve_db_config().backend)
        if conn is not None:
            apply_infra_schema(conn, dialect)
        else:
            with connection_scope(self.db_path) as c:
                apply_infra_schema(c, dialect)
        self._schema_ready = True

    # ── 用户画像 ──

    def get_profile_row(self, user_id: str) -> Dict[str, Any]:
        self.ensure_schema()
        with connection_scope(self.db_path) as conn:
            row = conn.execute(
                "SELECT user_id, version, writing_profile, topic_history, quality_preferences, last_updated "
                "FROM user_memories WHERE user_id = ?",
                (user_id,),
            ).fetchone()
        if not row:
            return {
                "user_id": user_id,
                "version": 0,
                "writingProfile": {},
                "topicHistory": {},
                "qualityPreferences": {},
                "last_updated": None,
            }
        out = {"user_id": user_id, "version": int(row["version"] or 0), "last_updated": row["last_updated"]}
        for key, column in PROFILE_SECTIONS.items():
            out[key] = self._parse_json_obj(row[column])
        return out

    def get_version(self, user_id: str) -> int:
        row = self.get_profile_row(user_id)
        return int(row.get("version") or 0)

    @staticmethod
    def _parse_json_obj(raw: Any) -> Dict[str, Any]:
        if not raw:
            return {}
        if isinstance(raw, dict):
            return raw
        try:
            value = json.loads(raw)
            return value if isinstance(value, dict) else {}
        except (TypeError, ValueError):
            return {}

    def _bump_version(self, conn, user_id: str) -> int:
        conn.execute(
            "INSERT OR IGNORE INTO user_memories (user_id, version, last_updated) VALUES (?, 0, ?)",
            (user_id, _now_iso()),
        )
        conn.execute(
            "UPDATE user_memories SET version = version + 1, last_updated = ? WHERE user_id = ?",
            (_now_iso(), user_id),
        )
        row = conn.execute(
            "SELECT version FROM user_memories WHERE user_id = ?", (user_id,)
        ).fetchone()
        return int(row["version"]) if row else 0

    def update_profile_field(
        self, user_id: str, section: str, field: str, summary: str,
        retries: int = 3,
    ) -> bool:
        """更新画像字段（乐观锁 version 冲突重试）。section 使用 legacy camelCase 名。"""
        column = PROFILE_SECTIONS.get(section)
        if not column:
            return False
        self.ensure_schema()
        for _ in range(max(1, retries)):
            with connection_scope(self.db_path) as conn:
                conn.execute(
                    "INSERT OR IGNORE INTO user_memories (user_id, version, last_updated) VALUES (?, 0, ?)",
                    (user_id, _now_iso()),
                )
                row = conn.execute(
                    f"SELECT version, {column} FROM user_memories WHERE user_id = ?", (user_id,)
                ).fetchone()
                version = int(row["version"] or 0)
                data = self._parse_json_obj(row[column])
                data[field] = {"summary": summary, "updatedAt": _now_iso()}
                updated = conn.execute(
                    f"UPDATE user_memories SET {column} = ?, version = version + 1, last_updated = ? "
                    "WHERE user_id = ? AND version = ?",
                    (json.dumps(data, ensure_ascii=False), _now_iso(), user_id, version),
                )
                if updated.rowcount > 0:
                    return True
        return False

    # ── 事实 ──

    def _row_to_fact(self, row) -> Dict[str, Any]:
        d = dict(row)
        d["confidence"] = float(d.get("confidence") or 0.0)
        return d

    def get_fact(self, fact_id: str, user_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        self.ensure_schema()
        with connection_scope(self.db_path) as conn:
            if user_id is not None:
                row = conn.execute(
                    "SELECT * FROM memory_facts WHERE id = ? AND user_id = ?", (fact_id, user_id)
                ).fetchone()
            else:
                row = conn.execute("SELECT * FROM memory_facts WHERE id = ?", (fact_id,)).fetchone()
        return self._row_to_fact(row) if row else None

    def list_facts(
        self, user_id: str, status: str = FACT_STATUS_ACTIVE,
        category: Optional[str] = None, limit: int = 200,
    ) -> List[Dict[str, Any]]:
        self.ensure_schema()
        clauses = ["user_id = ?"]
        params: List[Any] = [user_id]
        if status and status != "all":
            clauses.append("status = ?")
            params.append(status)
        if category:
            clauses.append("category = ?")
            params.append(category)
        params.append(int(limit))
        sql = (
            "SELECT * FROM memory_facts WHERE " + " AND ".join(clauses)
            + " ORDER BY confidence DESC, updated_at DESC LIMIT ?"
        )
        with connection_scope(self.db_path) as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
        return [self._row_to_fact(r) for r in rows]

    def count_active(self, user_id: str) -> int:
        self.ensure_schema()
        with connection_scope(self.db_path) as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS c FROM memory_facts WHERE user_id = ? AND status = ?",
                (user_id, FACT_STATUS_ACTIVE),
            ).fetchone()
        return int(row["c"]) if row else 0

    def get_facts_by_ids(
        self, user_id: str, ids: Sequence[str], status: str = FACT_STATUS_ACTIVE
    ) -> List[Dict[str, Any]]:
        ids = [str(i) for i in ids if i]
        if not ids:
            return []
        self.ensure_schema()
        placeholders = ",".join("?" for _ in ids)
        sql = (
            f"SELECT * FROM memory_facts WHERE user_id = ? AND status = ? AND id IN ({placeholders})"
        )
        with connection_scope(self.db_path) as conn:
            rows = conn.execute(sql, tuple([user_id, status, *ids])).fetchall()
        by_id = {r["id"]: self._row_to_fact(r) for r in rows}
        # 保持传入顺序（向量相似度顺序）
        return [by_id[i] for i in ids if i in by_id]

    def find_by_hash(self, user_id: str, content: str) -> Optional[Dict[str, Any]]:
        self.ensure_schema()
        with connection_scope(self.db_path) as conn:
            row = conn.execute(
                "SELECT * FROM memory_facts WHERE user_id = ? AND content_hash = ?",
                (user_id, content_hash(content)),
            ).fetchone()
        return self._row_to_fact(row) if row else None

    def add_fact(
        self,
        user_id: str,
        content: str,
        category: str = "preference",
        confidence: float = 0.9,
        source: str = "",
        subject: str = "",
        scope: str = "user",
        evidence: str = "",
        status: str = FACT_STATUS_ACTIVE,
        source_task_id: Optional[str] = None,
        fact_id: Optional[str] = None,
    ) -> Tuple[str, bool]:
        """
        写入一条事实（幂等：同 user + content_hash 已存在 active 行则直接返回原 id）。
        同一事务内写 version 递增与 memory_vector_outbox(upsert)。
        返回 (fact_id, created)。
        """
        self.ensure_schema()
        content_norm = normalize_content(content)
        if not content_norm:
            raise ValueError("记忆内容不能为空")
        digest = content_hash(content_norm)
        now = _now_iso()
        with connection_scope(self.db_path) as conn:
            existing = conn.execute(
                "SELECT id, status FROM memory_facts WHERE user_id = ? AND content_hash = ?",
                (user_id, digest),
            ).fetchone()
            if existing is not None:
                existing_id = existing["id"]
                if existing["status"] == status:
                    return existing_id, False
                # 曾被淘汰/删除的同一事实重新激活
                conn.execute(
                    "UPDATE memory_facts SET status = ?, confidence = ?, updated_at = ? WHERE id = ?",
                    (status, float(confidence), now, existing_id),
                )
                conn.execute(
                    "UPDATE memory_facts SET superseded_by = NULL WHERE id = ?", (existing_id,)
                )
                self._bump_version(conn, user_id)
                self._enqueue_vector_op(conn, existing_id, "upsert")
                return existing_id, True

            fid = fact_id or _new_fact_id()
            conn.execute(
                """
                INSERT INTO memory_facts
                (id, user_id, scope, category, subject, content, content_hash, confidence,
                 status, source_task_id, source, evidence, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    fid, user_id, scope, category, subject, content_norm, digest,
                    float(confidence), status, source_task_id, source, evidence, now, now,
                ),
            )
            self._bump_version(conn, user_id)
            self._enqueue_vector_op(conn, fid, "upsert")
            return fid, True

    def _enqueue_vector_op(self, conn, fact_id: str, op: str) -> str:
        outbox_id = uuid.uuid4().hex[:16]
        conn.execute(
            """
            INSERT INTO memory_vector_outbox
            (id, fact_id, op, dedupe_key, status, attempts, max_attempts, next_retry_at, created_at)
            VALUES (?, ?, ?, ?, 'pending', 0, 5, ?, ?)
            """,
            (outbox_id, fact_id, op, f"{fact_id}:{op}:{outbox_id[:8]}", _now_iso(), _now_iso()),
        )
        return outbox_id

    def update_fact_status(
        self, user_id: str, fact_id: str, status: str, superseded_by: Optional[str] = None
    ) -> bool:
        """状态迁移（active→superseded/deleted/candidate 等），并写 outbox(delete 或 upsert)。"""
        self.ensure_schema()
        with connection_scope(self.db_path) as conn:
            row = conn.execute(
                "SELECT id, status FROM memory_facts WHERE id = ? AND user_id = ?", (fact_id, user_id)
            ).fetchone()
            if not row:
                return False
            conn.execute(
                "UPDATE memory_facts SET status = ?, superseded_by = COALESCE(?, superseded_by), updated_at = ? "
                "WHERE id = ?",
                (status, superseded_by, _now_iso(), fact_id),
            )
            self._bump_version(conn, user_id)
            op = "upsert" if status == FACT_STATUS_ACTIVE else "delete"
            self._enqueue_vector_op(conn, fact_id, op)
            return True

    def delete_fact(self, user_id: str, fact_id: str) -> bool:
        """删除（幂等）：已删除的返回 False，不再重复写 outbox。"""
        existing = self.get_fact(fact_id, user_id=user_id)
        if existing is None or existing.get("status") == FACT_STATUS_DELETED:
            return False
        return self.update_fact_status(user_id, fact_id, FACT_STATUS_DELETED)

    def approve_fact(self, user_id: str, fact_id: str) -> bool:
        return self.update_fact_status(user_id, fact_id, FACT_STATUS_ACTIVE)

    def delete_by_source_task(self, task_id: str, user_id: Optional[str] = None) -> int:
        """按 source_task_id 回滚抽取结果（软删除 + outbox delete）。"""
        self.ensure_schema()
        with connection_scope(self.db_path) as conn:
            if user_id is not None:
                rows = conn.execute(
                    "SELECT id FROM memory_facts WHERE source_task_id = ? AND user_id = ? AND status != ?",
                    (task_id, user_id, FACT_STATUS_DELETED),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id FROM memory_facts WHERE source_task_id = ? AND status != ?",
                    (task_id, FACT_STATUS_DELETED),
                ).fetchall()
            count = 0
            for row in rows:
                conn.execute(
                    "UPDATE memory_facts SET status = ?, updated_at = ? WHERE id = ?",
                    (FACT_STATUS_DELETED, _now_iso(), row["id"]),
                )
                self._enqueue_vector_op(conn, row["id"], "delete")
                count += 1
            return count

    def touch_recall(self, fact_ids: Sequence[str]) -> None:
        """批量累加 recall_count / last_recalled_at（单条 UPDATE 遍历）。"""
        ids = [i for i in fact_ids if i]
        if not ids:
            return
        self.ensure_schema()
        now = _now_iso()
        with connection_scope(self.db_path) as conn:
            for fid in ids:
                conn.execute(
                    "UPDATE memory_facts SET recall_count = recall_count + 1, last_recalled_at = ? WHERE id = ?",
                    (now, fid),
                )

    # ── 检索（关键字候选，BM25 由应用层打分） ──

    @staticmethod
    def keyword_terms(query: str, max_terms: int = 16) -> List[str]:
        """从 query 提取关键字召回词：英文词(>=2 字符) + 中文二字组（无二字组时用单字）。"""
        from services.memory.config import tokenize

        terms: List[str] = []
        seen = set()
        ascii_terms = [t for t in tokenize(query) if t.isascii() and len(t) >= 2]
        cjk_chars = "".join(ch for ch in (query or "") if "\u4e00" <= ch <= "\u9fff")
        bigrams = [cjk_chars[i : i + 2] for i in range(len(cjk_chars) - 1)] if len(cjk_chars) >= 2 else []
        if not bigrams and cjk_chars:
            bigrams = list(cjk_chars)
        for term in ascii_terms + bigrams:
            if term and term not in seen:
                seen.add(term)
                terms.append(term)
            if len(terms) >= max_terms:
                break
        return terms

    def keyword_candidates(
        self, user_id: str, query: str, limit: int = 200, fallback_all: bool = True
    ) -> List[Dict[str, Any]]:
        """
        关键字候选：按词项做 `subject LIKE ? OR content LIKE ?` 的 OR 匹配；
        没有命中且 fallback_all 时回退到该用户全部 active 事实（由应用层 BM25 打分）。
        """
        self.ensure_schema()
        terms = self.keyword_terms(query)
        rows: List[Any] = []
        if terms:
            clauses = []
            params: List[Any] = [user_id, FACT_STATUS_ACTIVE]
            for term in terms:
                like = f"%{term}%"
                clauses.append("(subject LIKE ? OR content LIKE ?)")
                params.extend([like, like])
            params.append(int(limit))
            sql = (
                "SELECT * FROM memory_facts WHERE user_id = ? AND status = ? AND ("
                + " OR ".join(clauses)
                + ") ORDER BY confidence DESC, updated_at DESC LIMIT ?"
            )
            with connection_scope(self.db_path) as conn:
                rows = conn.execute(sql, tuple(params)).fetchall()
        if not rows and fallback_all:
            with connection_scope(self.db_path) as conn:
                rows = conn.execute(
                    "SELECT * FROM memory_facts WHERE user_id = ? AND status = ? "
                    "ORDER BY confidence DESC, updated_at DESC LIMIT ?",
                    (user_id, FACT_STATUS_ACTIVE, int(limit)),
                ).fetchall()
        return [self._row_to_fact(r) for r in rows]

    # ── 容量与衰减 ──

    def eviction_score(self, fact: Dict[str, Any], now: Optional[datetime] = None) -> float:
        now = now or datetime.now()
        confidence = float(fact.get("confidence") or 0.0)
        created = self._parse_dt(fact.get("updated_at") or fact.get("created_at"))
        if created is None:
            age_days = 0.0
        else:
            age_days = max(0.0, (now - created).total_seconds() / 86400.0)
        half_life = max(1.0, float(self.settings.half_life_days))
        decay = 0.5 ** (age_days / half_life)
        return confidence * decay

    @staticmethod
    def _parse_dt(value: Any) -> Optional[datetime]:
        if value is None:
            return None
        if isinstance(value, datetime):
            return value
        try:
            return datetime.fromisoformat(str(value).replace("Z", "+00:00")).replace(tzinfo=None)
        except ValueError:
            return None

    def evict_if_needed(self, user_id: str, max_facts: Optional[int] = None) -> List[str]:
        """活跃事实超过容量时按「置信度 × 时间衰减」淘汰最低分（标 superseded）。"""
        limit = max_facts if max_facts is not None else self.settings.max_facts
        facts = self.list_facts(user_id, status=FACT_STATUS_ACTIVE, limit=10000)
        overflow = len(facts) - int(limit)
        if overflow <= 0:
            return []
        if limit <= 0:
            overflow = len(facts)
        scored = sorted(facts, key=self.eviction_score)
        evicted = [f["id"] for f in scored[:overflow]]
        for fid in evicted:
            self.update_fact_status(user_id, fid, FACT_STATUS_SUPERSEDED)
        return evicted

    # ── 抽取审计 ──

    def record_extract_run(
        self,
        run_id: str,
        task_id: Optional[str],
        user_id: Optional[str],
        model: str,
        prompt_version: str,
        candidates: int,
        accepted: int,
        merged: int,
        rejected: int,
        cost: float = 0.0,
        raw_response: str = "",
        error: Optional[str] = None,
    ) -> None:
        self.ensure_schema()
        with connection_scope(self.db_path) as conn:
            conn.execute(
                """
                INSERT INTO memory_extract_runs
                (id, task_id, user_id, model, prompt_version, candidates, accepted, merged,
                 rejected, cost, raw_response, error, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id, task_id, user_id, model, prompt_version, candidates, accepted,
                    merged, rejected, float(cost), (raw_response or "")[:20000], error, _now_iso(),
                ),
            )

    def list_extract_runs(self, task_id: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
        self.ensure_schema()
        with connection_scope(self.db_path) as conn:
            if task_id:
                rows = conn.execute(
                    "SELECT * FROM memory_extract_runs WHERE task_id = ? ORDER BY created_at DESC LIMIT ?",
                    (task_id, int(limit)),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM memory_extract_runs ORDER BY created_at DESC LIMIT ?",
                    (int(limit),),
                ).fetchall()
        return [dict(r) for r in rows]
