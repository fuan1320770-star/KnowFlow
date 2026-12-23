"""
记忆向量索引（Chroma，可插拔）+ Outbox 同步器（阶段 G，§2.8.1 / §2.8.2）。

- Chroma 只存 embedding + 最小 metadata（user_id/category/status/content_hash），原文永远从 MySQL 读。
- 向量写入不直接发生：事实写入时同事务写 `memory_vector_outbox`，同步器认领 pending 行执行 upsert/delete，
  失败指数退避，超限 dead（可 replay / 全量 reindex）。
- 测试/无 Chroma 环境可注入 fake collection，或用 `InMemoryVectorIndex`（哈希 embedding + 余弦相似度）。
"""
from __future__ import annotations

import json
import logging
import math
import os
import threading
import time
import uuid
from datetime import datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from services.db.connection import connection_scope
from services.memory.config import MemorySettings, estimate_tokens

logger = logging.getLogger(__name__)


# ══════════════════════════ 向量索引接口与实现 ══════════════════════════


class MemoryVectorIndex:
    """向量索引最小接口（Chroma collection 语义）。"""

    def upsert(self, ids: Sequence[str], embeddings: Sequence[Sequence[float]],
               documents: Sequence[str], metadatas: Sequence[Dict[str, Any]]) -> None:
        raise NotImplementedError

    def delete(self, ids: Sequence[str]) -> None:
        raise NotImplementedError

    def query(self, embedding: Sequence[float], n_results: int,
              where: Optional[Dict[str, Any]] = None) -> List[Tuple[str, float]]:
        """返回 [(id, similarity 0..1)]，按相似度降序。"""
        raise NotImplementedError

    def count(self, where: Optional[Dict[str, Any]] = None) -> int:
        raise NotImplementedError

    def get_ids(self, where: Optional[Dict[str, Any]] = None) -> List[str]:
        raise NotImplementedError


def _embed_text(text: str, dim: int = 256) -> List[float]:
    """与 DocumentEmbeddingService 相同思路的本地哈希 embedding（无需外部 API）。"""
    import hashlib
    import re

    vec = [0.0] * dim
    tokens = re.findall(r"[a-z0-9_+\-./#]{2,}", (text or "").lower())
    tokens += re.findall(r"[\u4e00-\u9fff]", text or "")
    for token in tokens:
        digest = hashlib.md5(token.encode("utf-8")).hexdigest()
        idx = int(digest[:8], 16) % dim
        sign = 1.0 if int(digest[8:10], 16) % 2 == 0 else -1.0
        vec[idx] += sign
    norm = math.sqrt(sum(v * v for v in vec))
    return [v / norm for v in vec] if norm else vec


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0 or nb == 0:
        return 0.0
    return dot / (na * nb)


class InMemoryVectorIndex(MemoryVectorIndex):
    """测试/降级用的内存向量索引（进程内；不持久化）。"""

    def __init__(self, dim: int = 256):
        self.dim = dim
        self._items: Dict[str, Dict[str, Any]] = {}
        self._lock = threading.Lock()

    def _matches(self, meta: Dict[str, Any], where: Optional[Dict[str, Any]]) -> bool:
        if not where:
            return True
        for key, value in where.items():
            if meta.get(key) != value:
                return False
        return True

    def upsert(self, ids, embeddings, documents, metadatas) -> None:
        with self._lock:
            for i, fid in enumerate(ids):
                self._items[str(fid)] = {
                    "id": str(fid),
                    "embedding": list(embeddings[i]),
                    "document": documents[i],
                    "metadata": dict(metadatas[i]),
                }

    def delete(self, ids) -> None:
        with self._lock:
            for fid in ids:
                self._items.pop(str(fid), None)

    def query(self, embedding, n_results, where=None):
        scored = []
        with self._lock:
            items = list(self._items.values())
        for item in items:
            if not self._matches(item["metadata"], where):
                continue
            sim = _cosine(embedding, item["embedding"])
            scored.append((item["id"], max(0.0, sim)))
        scored.sort(key=lambda x: x[1], reverse=True)
        return scored[: max(0, int(n_results))]

    def count(self, where=None) -> int:
        with self._lock:
            if not where:
                return len(self._items)
            return sum(1 for it in self._items.values() if self._matches(it["metadata"], where))

    def get_ids(self, where=None) -> List[str]:
        with self._lock:
            return [it["id"] for it in self._items.values() if self._matches(it["metadata"], where)]


class ChromaMemoryCollection(MemoryVectorIndex):
    """基于 Chroma PersistentClient 的 `memory_facts` 集合（与 document_vector_store 同配置目录）。"""

    def __init__(self, collection_name: str = "memory_facts", persist_dir: Optional[str] = None,
                 client=None, embedding_fn=None):
        self.collection_name = collection_name
        self.persist_dir = persist_dir or os.getenv("CHROMA_PERSIST_DIR", "").strip() or os.path.join(
            os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "data", "chroma"
        )
        self._client = client
        self._collection = None
        self._embedding_fn = embedding_fn

    def _get_collection(self):
        if self._collection is not None:
            return self._collection
        if self._client is None:
            import chromadb
            from pathlib import Path

            Path(self.persist_dir).mkdir(parents=True, exist_ok=True)
            self._client = chromadb.PersistentClient(path=self.persist_dir)
        self._collection = self._client.get_or_create_collection(
            name=self.collection_name, metadata={"hnsw:space": "cosine"},
        )
        return self._collection

    @property
    def collection(self):
        return self._get_collection()

    def upsert(self, ids, embeddings, documents, metadatas) -> None:
        self.collection.upsert(ids=list(ids), embeddings=list(embeddings),
                               documents=list(documents), metadatas=list(metadatas))

    def delete(self, ids) -> None:
        ids = list(ids)
        if ids:
            self.collection.delete(ids=ids)

    def query(self, embedding, n_results, where=None):
        res = self.collection.query(
            query_embeddings=[list(embedding)],
            n_results=max(1, int(n_results)),
            where=where or None,
            include=["distances"],
        )
        ids = (res.get("ids") or [[]])[0]
        dists = (res.get("distances") or [[]])[0]
        out = []
        for i, fid in enumerate(ids):
            dist = float(dists[i]) if i < len(dists) and dists[i] is not None else 1.0
            out.append((str(fid), max(0.0, 1.0 - dist)))
        return out

    def count(self, where=None) -> int:
        if where:
            return len(self.get_ids(where))
        return int(self.collection.count())

    def get_ids(self, where=None) -> List[str]:
        res = self.collection.get(where=where or None, include=[])
        return [str(i) for i in (res.get("ids") or [])]


class NullVectorIndex(MemoryVectorIndex):
    """向量库不可用时的空索引（召回自动退化为仅关键字）。"""

    def upsert(self, ids, embeddings, documents, metadatas) -> None:
        return None

    def delete(self, ids) -> None:
        return None

    def query(self, embedding, n_results, where=None):
        return []

    def count(self, where=None) -> int:
        return 0

    def get_ids(self, where=None) -> List[str]:
        return []


# 全局索引（可被测试替换；首次按配置创建）
_vector_index: Optional[MemoryVectorIndex] = None
_index_lock = threading.Lock()


def get_memory_vector_index(settings: Optional[MemorySettings] = None) -> MemoryVectorIndex:
    """按环境创建/缓存向量索引；创建失败返回 NullVectorIndex（不阻断）。"""
    global _vector_index
    settings = settings or MemorySettings.from_env()
    with _index_lock:
        if _vector_index is not None:
            return _vector_index
        if not settings.vector_enabled:
            _vector_index = NullVectorIndex()
            return _vector_index
        try:
            idx = ChromaMemoryCollection(settings.vector_collection)
            idx.count()  # 触发客户端/集合初始化，确认可用
            _vector_index = idx
            logger.info("记忆向量索引已启用: chroma/%s", settings.vector_collection)
        except Exception as exc:
            logger.warning("记忆向量索引不可用，召回将退化为仅关键字: %s", exc)
            _vector_index = NullVectorIndex()
        return _vector_index


def set_memory_vector_index(index: Optional[MemoryVectorIndex]) -> None:
    """测试注入；None 重置为按环境重建。"""
    global _vector_index
    with _index_lock:
        _vector_index = index


# ══════════════════════════ Outbox 同步器 ══════════════════════════


class MemoryVectorOutbox:
    """`memory_vector_outbox` 表的认领/回写（SQLite 条件更新 / MySQL SKIP LOCKED）。"""

    def __init__(self, db_path: Optional[str] = None, lease_seconds: int = 120):
        self.db_path = db_path
        self.lease_seconds = lease_seconds

    def claim_batch(self, owner: str, limit: int = 20, now: Optional[datetime] = None) -> List[Dict[str, Any]]:
        from services.db.connection import resolve_db_config
        from services.db.dialect import MYSQL

        now = now or datetime.now()
        now_iso = now.isoformat()
        lease_iso = (now + timedelta(seconds=self.lease_seconds)).isoformat()
        backend = resolve_db_config().backend
        with connection_scope(self.db_path) as conn:
            if backend == MYSQL:
                rows = conn.execute(
                    """
                    SELECT * FROM memory_vector_outbox
                    WHERE (status = 'pending' AND (next_retry_at IS NULL OR next_retry_at <= ?))
                       OR (status = 'sending' AND lease_expires_at IS NOT NULL AND lease_expires_at < ?)
                    ORDER BY created_at ASC LIMIT ? FOR UPDATE SKIP LOCKED
                    """,
                    (now_iso, now_iso, int(limit)),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM memory_vector_outbox
                    WHERE (status = 'pending' AND (next_retry_at IS NULL OR next_retry_at <= ?))
                       OR (status = 'sending' AND lease_expires_at IS NOT NULL AND lease_expires_at < ?)
                    ORDER BY created_at ASC LIMIT ?
                    """,
                    (now_iso, now_iso, int(limit)),
                ).fetchall()
            claimed = []
            for row in rows:
                d = dict(row)
                updated = conn.execute(
                    """
                    UPDATE memory_vector_outbox
                    SET status = 'sending', lease_owner = ?, lease_expires_at = ?, attempts = attempts + 1
                    WHERE id = ? AND status IN ('pending', 'sending')
                    """,
                    (owner, lease_iso, d["id"]),
                )
                if updated.rowcount > 0:
                    d["attempts"] = int(d.get("attempts") or 0) + 1
                    d["status"] = "sending"
                    claimed.append(d)
            return claimed

    def mark_sent(self, item_id: str) -> None:
        with connection_scope(self.db_path) as conn:
            conn.execute(
                "UPDATE memory_vector_outbox SET status = 'sent', sent_at = ?, lease_owner = NULL, "
                "lease_expires_at = NULL, last_error = NULL WHERE id = ?",
                (datetime.now().isoformat(), item_id),
            )

    def mark_retry(self, item_id: str, error: str) -> str:
        now = datetime.now()
        backoff = [30, 120, 600, 3600]
        with connection_scope(self.db_path) as conn:
            row = conn.execute(
                "SELECT attempts, max_attempts FROM memory_vector_outbox WHERE id = ?", (item_id,)
            ).fetchone()
            attempts = int(row["attempts"]) if row else 1
            max_attempts = int(row["max_attempts"]) if row else 5
            if attempts >= max_attempts:
                conn.execute(
                    "UPDATE memory_vector_outbox SET status = 'dead', last_error = ?, "
                    "lease_owner = NULL, lease_expires_at = NULL WHERE id = ?",
                    (str(error)[:1000], item_id),
                )
                return "dead"
            delay = backoff[min(max(attempts - 1, 0), len(backoff) - 1)]
            conn.execute(
                "UPDATE memory_vector_outbox SET status = 'pending', next_retry_at = ?, last_error = ?, "
                "lease_owner = NULL, lease_expires_at = NULL WHERE id = ?",
                ((now + timedelta(seconds=delay)).isoformat(), str(error)[:1000], item_id),
            )
            return "pending"

    def stats(self) -> Dict[str, int]:
        with connection_scope(self.db_path) as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS c FROM memory_vector_outbox GROUP BY status"
            ).fetchall()
        out = {"pending": 0, "sending": 0, "sent": 0, "dead": 0}
        for row in rows:
            out[row["status"]] = int(row["c"])
        return out

    def replay(self, statuses: Sequence[str] = ("dead", "pending", "sending")) -> int:
        placeholders = ",".join("?" for _ in statuses)
        with connection_scope(self.db_path) as conn:
            cur = conn.execute(
                f"UPDATE memory_vector_outbox SET status = 'pending', attempts = 0, next_retry_at = ?, "
                f"lease_owner = NULL, lease_expires_at = NULL, last_error = NULL WHERE status IN ({placeholders})",
                tuple([datetime.now().isoformat(), *statuses]),
            )
            return cur.rowcount


class MemoryVectorSync:
    """
    消费 `memory_vector_outbox` → 写向量索引；同时提供 `sync_fact`（事实写入后立即可查的可选加速）
    与 `reindex_all`（全量重建：扫描 MySQL active 事实 → upsert → 清空 outbox）。
    """

    def __init__(self, repository, index: Optional[MemoryVectorIndex] = None,
                 outbox: Optional[MemoryVectorOutbox] = None, settings: Optional[MemorySettings] = None,
                 embed_fn=None):
        self.repository = repository
        self.settings = settings or repository.settings
        self.index = index
        self.outbox = outbox or MemoryVectorOutbox(db_path=repository.db_path)
        self._embed_fn = embed_fn

    @property
    def vector_index(self) -> MemoryVectorIndex:
        if self.index is None:
            self.index = get_memory_vector_index(self.settings)
        return self.index

    def _embed(self, fact: Dict[str, Any]) -> List[float]:
        text = f"{fact.get('subject') or ''} {fact.get('content') or ''}".strip()
        if self._embed_fn is not None:
            return self._embed_fn(text)
        return _embed_text(text)

    def sync_fact(self, fact_id: str) -> bool:
        """按事实当前状态 upsert（active）或 delete（其他状态）。失败抛异常。"""
        fact = self.repository.get_fact(fact_id)
        if fact is None or fact.get("status") != "active":
            self.vector_index.delete([fact_id])
            return True
        self.vector_index.upsert(
            ids=[fact_id],
            embeddings=[self._embed(fact)],
            documents=[fact.get("content") or ""],
            metadatas=[{
                "user_id": str(fact.get("user_id") or ""),
                "category": str(fact.get("category") or ""),
                "status": str(fact.get("status") or ""),
                "content_hash": str(fact.get("content_hash") or ""),
            }],
        )
        return True

    def process_once(self, owner: Optional[str] = None, limit: int = 20) -> int:
        """认领一批 outbox 并同步；返回处理条数。"""
        owner = owner or f"vecsync:{uuid.uuid4().hex[:6]}"
        items = self.outbox.claim_batch(owner, limit=limit)
        for item in items:
            try:
                self.sync_fact(item["fact_id"])
                self.outbox.mark_sent(item["id"])
            except Exception as exc:
                logger.warning("记忆向量同步失败 fact=%s: %s", item["fact_id"], exc)
                self.outbox.mark_retry(item["id"], str(exc))
        return len(items)

    def replay_dead(self) -> int:
        return self.outbox.replay(("dead",))

    def pending_count(self) -> int:
        return self.outbox.stats().get("pending", 0) + self.outbox.stats().get("sending", 0)

    def reindex_all(self, batch: int = 200) -> Dict[str, Any]:
        """全量重建：清空集合 → 扫描所有 active 事实 → upsert；并在 outbox 记 sent。"""
        idx = self.vector_index
        if not hasattr(idx, "get_ids"):
            raise RuntimeError("向量索引不支持全量重建")
        removed = 0
        existing = idx.get_ids()
        if existing:
            idx.delete(existing)
            removed = len(existing)
        total = 0
        offset = 0
        while True:
            with connection_scope(self.repository.db_path) as conn:
                rows = conn.execute(
                    "SELECT * FROM memory_facts WHERE status = 'active' ORDER BY id LIMIT ? OFFSET ?",
                    (int(batch), int(offset)),
                ).fetchall()
            if not rows:
                break
            facts = [dict(r) for r in rows]
            ids = [f["id"] for f in facts]
            idx.upsert(
                ids=ids,
                embeddings=[self._embed(f) for f in facts],
                documents=[f.get("content") or "" for f in facts],
                metadatas=[{
                    "user_id": str(f.get("user_id") or ""),
                    "category": str(f.get("category") or ""),
                    "status": "active",
                    "content_hash": str(f.get("content_hash") or ""),
                } for f in facts],
            )
            total += len(facts)
            offset += len(facts)
            if len(facts) < batch:
                break
        return {"reindexed": total, "removed": removed, "indexed": idx.count()}
