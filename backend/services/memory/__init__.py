"""
长期记忆模块（阶段 G，§2.8）：MySQL/SQLite 权威 + Chroma 向量索引 + Outbox 同步 +
LLM 抽取 + 向量/关键字 RRF 混合召回。
"""
from .config import MemorySettings, content_hash, estimate_tokens, normalize_content, tokenize
from .repository import (
    FACT_STATUS_ACTIVE,
    FACT_STATUS_CANDIDATE,
    FACT_STATUS_DELETED,
    FACT_STATUS_SUPERSEDED,
    MemoryRepository,
)
from .vector_index import (
    ChromaMemoryCollection,
    InMemoryVectorIndex,
    MemoryVectorOutbox,
    MemoryVectorIndex,
    MemoryVectorSync,
    NullVectorIndex,
    get_memory_vector_index,
    set_memory_vector_index,
)
from .recall import MemoryRecall
from .extractor import (
    ExtractionResult,
    MemoryExtractor,
    PROMPT_VERSION,
    build_task_summary,
    parse_fact_candidates,
    render_extract_prompt,
)
from .service import (
    MemoryService,
    get_memory_service,
    memory_enabled,
    reset_memory_service,
    set_memory_service,
)

__all__ = [
    "MemorySettings", "content_hash", "estimate_tokens", "normalize_content", "tokenize",
    "FACT_STATUS_ACTIVE", "FACT_STATUS_CANDIDATE", "FACT_STATUS_DELETED",
    "FACT_STATUS_SUPERSEDED", "MemoryRepository",
    "ChromaMemoryCollection", "InMemoryVectorIndex", "MemoryVectorOutbox",
    "MemoryVectorIndex", "MemoryVectorSync", "NullVectorIndex",
    "get_memory_vector_index", "set_memory_vector_index",
    "MemoryRecall",
    "ExtractionResult", "MemoryExtractor", "PROMPT_VERSION",
    "build_task_summary", "parse_fact_candidates", "render_extract_prompt",
    "MemoryService", "get_memory_service", "memory_enabled",
    "reset_memory_service", "set_memory_service",
]
