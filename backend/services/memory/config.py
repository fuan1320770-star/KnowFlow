"""
长期记忆配置（阶段 G，§2.8）。

所有参数都可以通过环境变量覆盖；`MEMORY_ENABLED` 默认 false（与现状一致），
开启后由 `MemoryService` 接管（MySQL/SQLite 权威 + Chroma 索引 + Outbox + 混合召回）。
"""
from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from typing import List


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


@dataclass
class MemorySettings:
    enabled: bool = False
    storage_backend: str = "hybrid"  # hybrid（MySQL/SQLite + 向量 + 混合召回）| json（legacy）
    min_confidence: float = 0.7
    candidate_min_confidence: float = 0.5
    merge_similarity: float = 0.92
    max_facts: int = 200
    half_life_days: float = 90.0
    vector_top_k: int = 20
    vector_min_similarity: float = 0.15
    keyword_top_k: int = 20
    recall_top_k: int = 8
    window_tokens: int = 1500
    cache_ttl_seconds: int = 300
    recall_cache_ttl_seconds: int = 60
    vector_collection: str = "memory_facts"
    vector_enabled: bool = True
    cache_enabled: bool = False

    @classmethod
    def from_env(cls) -> "MemorySettings":
        return cls(
            enabled=_env_bool("MEMORY_ENABLED", False),
            storage_backend=(os.getenv("MEMORY_STORAGE_BACKEND", "hybrid").strip().lower() or "hybrid"),
            min_confidence=_env_float("MEMORY_MIN_CONFIDENCE", 0.7),
            candidate_min_confidence=_env_float("MEMORY_CANDIDATE_MIN_CONFIDENCE", 0.5),
            merge_similarity=_env_float("MEMORY_MERGE_SIMILARITY", 0.92),
            max_facts=_env_int("MEMORY_MAX_FACTS", 200),
            half_life_days=_env_float("MEMORY_HALF_LIFE_DAYS", 90.0),
            vector_top_k=_env_int("MEMORY_VECTOR_TOP_K", 20),
            vector_min_similarity=_env_float("MEMORY_VECTOR_MIN_SIMILARITY", 0.15),
            keyword_top_k=_env_int("MEMORY_KEYWORD_TOP_K", 20),
            recall_top_k=_env_int("MEMORY_RECALL_TOP_K", 8),
            window_tokens=_env_int("MEMORY_WINDOW_TOKENS", 1500),
            cache_ttl_seconds=_env_int("MEMORY_CACHE_TTL_SECONDS", 300),
            recall_cache_ttl_seconds=_env_int("MEMORY_RECALL_CACHE_TTL_SECONDS", 60),
            vector_collection=(os.getenv("MEMORY_VECTOR_COLLECTION", "memory_facts").strip() or "memory_facts"),
            vector_enabled=_env_bool("MEMORY_VECTOR_ENABLED", True),
            cache_enabled=_env_bool(
                "MEMORY_CACHE_ENABLED",
                bool(os.getenv("REDIS_URL"))
                or os.getenv("QUEUE_BACKEND", "local").lower() == "redis",
            ),
        )


# ── 小工具（供 Repository / Recall / Extractor 复用） ──


def normalize_content(text: str) -> str:
    return " ".join((text or "").strip().split())


def content_hash(text: str) -> str:
    return hashlib.sha1(normalize_content(text).lower().encode("utf-8")).hexdigest()


def tokenize(text: str) -> List[str]:
    """与 DocumentEmbeddingService 一致的轻量分词：英文词 + 中文单字。"""
    import re

    text = (text or "").lower()
    word_tokens = re.findall(r"[a-z0-9_+\-./#]{2,}", text)
    cjk_tokens = re.findall(r"[\u4e00-\u9fff]", text)
    return word_tokens + cjk_tokens


def estimate_tokens(text: str) -> int:
    """粗略 token 估算：中文 1 字 ≈ 1 token，其余按 4 字符 ≈ 1 token。"""
    import re

    cjk = len(re.findall(r"[\u4e00-\u9fff]", text or ""))
    rest = len(text or "") - cjk
    return cjk + max(1, (rest + 3) // 4) if (text or "") else 0
