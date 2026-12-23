"""
混合召回（阶段 G，§2.8.4）：向量召回 + 关键字 BM25 → RRF 融合 → confidence×衰减 加权 → Top K 记忆窗口。

- 向量召回只返回 fact_id；原文一律回读 `memory_facts`（防漂移）。
- 向量库不可用时退化为仅关键字召回；两者都空时退化为写作画像拼装。
- 召回结果可按 query 缓存到 Redis（`vb:mem:vec:<hash>`，TTL 60s）；缓存存储的是 fact_id 列表。
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import time
from collections import Counter
from typing import Any, Dict, List, Optional, Sequence

from services.document_hybrid_retrieval_service import DocumentHybridRetrievalService
from services.memory.config import MemorySettings, estimate_tokens, tokenize
from services.memory.repository import FACT_STATUS_ACTIVE, MemoryRepository

logger = logging.getLogger(__name__)


def _rank_bm25(query: str, items: List[Dict[str, Any]], text_key: str, top_k: int,
               k1: float = 1.5, b: float = 0.75) -> List[Dict[str, Any]]:
    """与 DocumentHybridRetrievalService.rank_bm25 同算法，但文本取自 item[text_key]（记忆事实）。"""
    if not query or not items:
        return []
    query_terms = tokenize(query)
    if not query_terms:
        return []
    tokenized = [tokenize(str(item.get(text_key) or "")) for item in items]
    doc_count = len(tokenized)
    avg_len = sum(len(t) for t in tokenized) / doc_count if doc_count else 0.0
    if avg_len == 0:
        return []
    df = Counter()
    for tokens in tokenized:
        df.update(set(tokens))
    scored = []
    for item, tokens in zip(items, tokenized):
        if not tokens:
            continue
        tf = Counter(tokens)
        score = 0.0
        for term in query_terms:
            f = tf.get(term, 0)
            if not f:
                continue
            n_qi = df.get(term, 0)
            idf = math.log(1 + (doc_count - n_qi + 0.5) / (n_qi + 0.5))
            denom = f + k1 * (1 - b + b * len(tokens) / avg_len)
            score += idf * (f * (k1 + 1)) / denom
        if score > 0:
            out = dict(item)
            out["_bm25_score"] = round(score, 6)
            scored.append(out)
    scored.sort(key=lambda x: x.get("_bm25_score", 0.0), reverse=True)
    for rank, item in enumerate(scored, 1):
        item["_bm25_rank"] = rank
    return scored[:top_k]


class MemoryRecall:
    """面向 `user_id` 的混合召回与记忆窗口组装。"""

    def __init__(
        self,
        repository: MemoryRepository,
        vector_index=None,
        settings: Optional[MemorySettings] = None,
        redis_client=None,
        embed_fn=None,
        hybrid: Optional[DocumentHybridRetrievalService] = None,
    ):
        self.repository = repository
        self.settings = settings or repository.settings
        self._vector_index = vector_index
        self._redis = redis_client
        self._embed_fn = embed_fn
        self.hybrid = hybrid or DocumentHybridRetrievalService()

    @property
    def vector_index(self):
        if self._vector_index is None:
            from services.memory.vector_index import get_memory_vector_index
            self._vector_index = get_memory_vector_index(self.settings)
        return self._vector_index

    def _embed(self, query: str) -> List[float]:
        if self._embed_fn is not None:
            return self._embed_fn(query)
        from services.memory.vector_index import _embed_text
        return _embed_text(query)

    # ── 缓存（Redis 可用时） ──

    def _cache_key(self, user_id: str, query: str) -> str:
        digest = hashlib.sha1(f"{user_id}|{query.strip()}".encode("utf-8")).hexdigest()[:24]
        return f"vb:mem:vec:{digest}"

    def _cache_get(self, key: str) -> Optional[List[str]]:
        if self._redis is None or not self.settings.cache_enabled:
            return None
        try:
            raw = self._redis.get(key)
            if raw is None:
                return None
            return json.loads(raw)
        except Exception:
            return None

    def _cache_set(self, key: str, ids: List[str]) -> None:
        if self._redis is None or not self.settings.cache_enabled:
            return
        try:
            self._redis.setex(key, int(self.settings.recall_cache_ttl_seconds), json.dumps(ids))
        except Exception:
            pass

    # ── 召回 ──

    def weighted_score(self, fact: Dict[str, Any]) -> float:
        """rrf_score × (0.5 + 0.5×confidence) × decay(age)。"""
        rrf = float(fact.get("_rrf_score") or 0.0)
        confidence = float(fact.get("confidence") or 0.0)
        decay = self.repository.eviction_score(fact) / max(confidence, 1e-9) if confidence > 0 else 0.0
        return rrf * (0.5 + 0.5 * confidence) * (decay if decay > 0 else 1.0)

    def recall(self, user_id: str, query: str, top_k: Optional[int] = None) -> List[Dict[str, Any]]:
        """返回融合后的事实列表（带 `_rrf_score` / `_retrieval_sources` / `_final_score`）。"""
        top_k = int(top_k or self.settings.recall_top_k)
        query = (query or "").strip()
        if not query:
            return []

        cache_key = self._cache_key(user_id, query)
        cached_ids = self._cache_get(cache_key)
        if cached_ids is not None:
            facts = self.repository.get_facts_by_ids(user_id, cached_ids)
            return facts[:top_k]

        ranked_lists: Dict[str, List[Dict[str, Any]]] = {}

        # 1) 向量召回（过滤低相似度，避免哈希 embedding 的弱相关结果挤占窗口）
        vector_ids: List[str] = []
        try:
            idx = self.vector_index
            if idx is not None and idx.count() > 0:
                hits = idx.query(
                    self._embed(query),
                    n_results=self.settings.vector_top_k,
                    where={"user_id": user_id, "status": FACT_STATUS_ACTIVE},
                )
                vector_ids = [fid for fid, sim in hits if sim >= self.settings.vector_min_similarity]
        except Exception as exc:
            logger.debug("记忆向量召回失败，降级关键字: %s", exc)
            vector_ids = []

        vector_facts = self.repository.get_facts_by_ids(user_id, vector_ids)
        if vector_facts:
            ranked_lists["vector"] = vector_facts

        # 2) 关键字召回（MySQL 子串候选 → 应用层 BM25）
        try:
            candidates = self.repository.keyword_candidates(
                user_id, query, limit=max(200, self.settings.keyword_top_k * 10)
            )
            keyword_facts = _rank_bm25(
                query,
                [{**f, "_text": f"{f.get('subject') or ''} {f.get('content') or ''}"} for f in candidates],
                "_text",
                self.settings.keyword_top_k,
            )
            for f in keyword_facts:
                f.pop("_text", None)
            if keyword_facts:
                ranked_lists["keyword"] = keyword_facts
        except Exception as exc:
            logger.warning("记忆关键字召回失败: %s", exc)

        if not ranked_lists:
            return []

        fused = self.hybrid.reciprocal_rank_fusion(ranked_lists, top_k=max(top_k * 2, top_k))
        # 回读权威原文（列表中的 dict 是 MySQL 原文；RRF 已按 id 合并）
        for f in fused:
            f["_final_score"] = round(self.weighted_score(f), 6)
        fused.sort(key=lambda x: x.get("_final_score", 0.0), reverse=True)
        result = fused[:top_k]

        if result:
            self._cache_set(cache_key, [f["id"] for f in result])
        return result

    # ── 记忆窗口（token 预算） ──

    def build_window(self, user_id: str, query: str, max_tokens: Optional[int] = None,
                     top_k: Optional[int] = None) -> str:
        """召回 + 截断到 token 预算，输出 `<user-memory>` 片段（与 legacy 格式兼容）。"""
        budget = int(max_tokens or self.settings.window_tokens)
        facts = self.recall(user_id, query, top_k=top_k)

        parts: List[str] = []
        profile = self.repository.get_profile_row(user_id)
        profile_lines = self._profile_lines(profile)
        if profile_lines:
            parts.append("用户写作偏好:\n" + "\n".join(profile_lines))

        if facts:
            used = sum(estimate_tokens(p) for p in parts)
            fact_lines: List[str] = []
            for f in facts:
                line = f"- [{f.get('category', 'behavior')}] {f.get('content', '')}"
                cost = estimate_tokens(line)
                if used + cost > budget and fact_lines:
                    break
                fact_lines.append(line)
                used += cost
            if fact_lines:
                parts.append("关键事实:\n" + "\n".join(fact_lines))

        if not parts:
            return ""
        return "<user-memory>\n" + "\n\n".join(parts) + "\n</user-memory>"

    @staticmethod
    def _profile_lines(profile: Dict[str, Any]) -> List[str]:
        lines: List[str] = []
        wp = profile.get("writingProfile") or {}
        for key, label in [
            ("preferredStyle", "写作风格"),
            ("preferredLength", "文章长度"),
            ("preferredAudience", "目标受众"),
            ("preferredImageStyle", "配图风格"),
        ]:
            summary = (wp.get(key) or {}).get("summary", "") if isinstance(wp.get(key), dict) else ""
            if summary:
                lines.append(f"- {label}: {summary}")
        th = profile.get("topicHistory") or {}
        for key, label in [
            ("recentTopics", "近期主题"),
            ("topicClusters", "核心领域"),
            ("avoidTopics", "已写主题"),
        ]:
            summary = (th.get(key) or {}).get("summary", "") if isinstance(th.get(key), dict) else ""
            if summary:
                lines.append(f"- {label}: {summary}")
        return lines
