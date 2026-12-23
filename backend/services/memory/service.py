"""
MemoryService — 长期记忆门面（阶段 G，§2.8）。

职责：
- 单例访问 `get_memory_service()`；`MEMORY_ENABLED=false` 时所有方法安全返回空/no-op；
- 组装 Repository + VectorSync + Recall + Extractor；
- 对上层（generator 注入点、blog_service 完成后抽取、API 路由、Worker 同步器）提供最小接口：
  - `format_for_injection(user_id, query="")`：召回窗口（混合召回；无 query 或空结果时退化为画像事实）；
  - `add_fact(...)`、`delete_fact(...)`、`list_facts(...)`、`approve_fact(...)`；
  - `extract_from_task(task_id, user_id, task_info)`：任务完成时抽取（异步安全的同步实现，失败不抛）；
  - `sync_pending(limit)`：向量 outbox 同步（Worker 周期调用）。
"""
from __future__ import annotations

import logging
import os
from typing import Any, Dict, List, Optional

from services.memory.config import MemorySettings
from services.memory.extractor import MemoryExtractor
from services.memory.recall import MemoryRecall
from services.memory.repository import MemoryRepository
from services.memory.vector_index import MemoryVectorOutbox, MemoryVectorSync

logger = logging.getLogger(__name__)


class MemoryService:
    def __init__(
        self,
        settings: Optional[MemorySettings] = None,
        db_path: Optional[str] = None,
        vector_index=None,
        redis_client=None,
        llm_call=None,
    ):
        self.settings = settings or MemorySettings.from_env()
        self.repository = MemoryRepository(db_path=db_path, settings=self.settings)
        self.vector_sync = MemoryVectorSync(self.repository, index=vector_index, settings=self.settings)
        if redis_client is None and self.settings.cache_enabled:
            try:
                from services.redis_client import get_redis
                redis_client = get_redis()
            except Exception:
                redis_client = None
        self.recall = MemoryRecall(
            self.repository, vector_index=vector_index, settings=self.settings, redis_client=redis_client,
        )
        self.extractor = MemoryExtractor(
            self.repository, settings=self.settings, llm_call=llm_call,
        )

    @property
    def enabled(self) -> bool:
        return bool(self.settings.enabled)

    # ── 读（注入点） ──

    def format_for_injection(self, user_id: str, query: str = "", max_tokens: Optional[int] = None) -> str:
        """生成注入片段：有 query 走混合召回；无 query 退回画像+高置信事实（兼容旧调用）。"""
        user_id = str(user_id or "default")
        try:
            if query:
                injection = self.recall.build_window(user_id, query, max_tokens=max_tokens)
                if injection:
                    return injection
            facts = self.repository.list_facts(user_id, limit=10)
            profile = self.repository.get_profile_row(user_id)
            parts: List[str] = []
            lines = self.recall._profile_lines(profile)
            if lines:
                parts.append("用户写作偏好:\n" + "\n".join(lines))
            if facts:
                parts.append("关键事实:\n" + "\n".join(
                    f"- [{f.get('category', 'behavior')}] {f.get('content', '')}" for f in facts[:10]
                ))
            if not parts:
                return ""
            return "<user-memory>\n" + "\n\n".join(parts) + "\n</user-memory>"
        except Exception as exc:
            logger.debug("记忆注入生成失败: %s", exc)
            return ""

    def has_memory(self, user_id: str) -> bool:
        try:
            return self.repository.count_active(user_id) > 0 or bool(
                self.recall._profile_lines(self.repository.get_profile_row(user_id))
            )
        except Exception:
            return False

    # ── 写 ──

    def add_fact(
        self, user_id: str, content: str, category: str = "preference",
        confidence: float = 0.9, source: str = "", subject: str = "",
        source_task_id: Optional[str] = None,
        max_facts: Optional[int] = None,
    ) -> Optional[str]:
        try:
            fid, _created = self.repository.add_fact(
                user_id, content, category=category, confidence=confidence,
                source=source, subject=subject, source_task_id=source_task_id,
            )
            self.repository.evict_if_needed(user_id, max_facts=max_facts)
            return fid
        except Exception as exc:
            logger.debug("记忆事实写入跳过: %s", exc)
            return None

    def delete_fact(self, user_id: str, fact_id: str) -> bool:
        try:
            return self.repository.delete_fact(user_id, fact_id)
        except Exception:
            return False

    def approve_fact(self, user_id: str, fact_id: str) -> bool:
        try:
            return self.repository.approve_fact(user_id, fact_id)
        except Exception:
            return False

    def update_profile_field(self, user_id: str, section: str, field: str, summary: str) -> bool:
        try:
            return self.repository.update_profile_field(user_id, section, field, summary)
        except Exception as exc:
            logger.debug("记忆画像更新跳过: %s", exc)
            return False

    def list_facts(self, user_id: str, status: str = "active", category: Optional[str] = None,
                   limit: int = 200) -> List[Dict[str, Any]]:
        try:
            return self.repository.list_facts(user_id, status=status, category=category, limit=limit)
        except Exception:
            return []

    # ── 抽取 / 同步 ──

    def extract_from_task(self, task_id: str, user_id: str, task_info: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        try:
            result = self.extractor.extract_from_task(task_id, user_id, task_info)
            return {
                "run_id": result.run_id, "candidates": result.candidates,
                "accepted": result.accepted, "merged": result.merged,
                "rejected": result.rejected, "error": result.error,
            }
        except Exception as exc:
            logger.debug("记忆抽取跳过: %s", exc)
            return None

    def sync_pending(self, limit: int = 20) -> int:
        try:
            return self.vector_sync.process_once(limit=limit)
        except Exception as exc:
            logger.debug("记忆向量同步跳过: %s", exc)
            return 0


_memory_service: Optional[MemoryService] = None


def get_memory_service(settings: Optional[MemorySettings] = None) -> MemoryService:
    global _memory_service
    if _memory_service is None:
        _memory_service = MemoryService(settings=settings)
    return _memory_service


def set_memory_service(service: Optional[MemoryService]) -> None:
    """测试注入；None 重置。"""
    global _memory_service
    _memory_service = service


def reset_memory_service() -> None:
    set_memory_service(None)


def memory_enabled() -> bool:
    return os.getenv("MEMORY_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on")
